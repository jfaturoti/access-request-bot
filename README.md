# access-request-bot

A Slack bot for temporary database access and renewal reminders.

* **Access requests.** People ask for access in Slack. The bot opens a ServiceNow ticket, asks the
  right approvers, writes the approved grant into the
  [db-jml-provisioning](https://github.com/jfaturoti/db-jml-provisioning) feed, and removes the access
  when the approved period ends, or earlier if someone revokes it.
* **Renewal reminders.** A register of certificates, licenses, contracts, subscriptions and credential
  rotations. Anything due within 90 days gets one ServiceNow task for its owning group, and the owner is
  reminded at 60, 30, 14 and 7 days and when it is overdue. TLS certificates are checked against the live
  endpoint, so the register can't drift from what is deployed.
* **Approved answers.** Common access questions are answered only from approved articles, and a reviewer
  checks answers until they are accurate enough to send on their own.

At work I changed ServiceNow access-request and approval workflows and built an integration that opens
tickets automatically. This repo carries that pattern into chat: a request, an approval, and a scheduled
change that removes itself. The Slack front end is new here, and all data is made up.

```
 Slack                    access-request-bot                         db-jml-provisioning
 ─────                    ──────────────────                         ───────────────────
 /access request ──────▶  check catalog, directory, limits
                          open ServiceNow ticket (one per request)
 approver DM  ◀─────────  Approve / Deny buttons
 Approve ──────────────▶  check approver group, no self-approval
                          write feed file into inbox  ─────────────▶ scheduled_feed.sh
                          queue ticket note + state (outbox)         run_feed.sh changes the
                                                                     account's job code
 /access revoke ───────▶  write the reverse change now  ───────────▶ back to the normal profile
 cron: arb expire  ────▶  write the reverse change at expiry  ─────▶ back to the normal profile
 cron: arb renewals ───▶  register + live TLS dates → ServiceNow tasks and owner reminders
 cron: arb reconcile ──▶  compare records with a database export, exit 1 on drift
```

## What it enforces

| Control | Where |
|---|---|
| Every Slack request is signed and less than 5 minutes old (HMAC-SHA256, constant-time compare) | `arb/slack_verify.py` |
| Only people in the directory can ask, only for catalog entitlements, only up to each entitlement's maximum days | `arb/workflow.py` |
| Nobody approves their own request; only the entitlement's approver group can approve | `arb/workflow.py` |
| A request is decided once, even if two approvers click together (compare-and-set in SQLite) | `arb/store.py` |
| One removal file per grant, even if expiry and a revoke happen at the same moment (claimed before writing; a claim left by a crash is taken over after 5 minutes) | `Bot._write_revoke` |
| Removals never wait on ServiceNow or Slack; ticket and Slack updates go through an outbox, retried with backoff and kept in order per ticket | `Bot.deliver` |
| One failed record never stops other grants from ending | `Bot.expire_due` |
| Access can be ended early by the holder, the entitlement's approvers or the security team | `Bot.revoke` |
| The removal returns the person to their current job's profile, even if HR moved them during the grant | `Bot._write_revoke` |
| Feed values pass the same checks as `run_feed.sh`; files appear in the inbox whole (temp file, fsync, rename), mode 0600 | `arb/feed.py` |
| One ticket per request or renewal cycle, even when a create times out after ServiceNow saved it | `arb/itsm.py` |
| OAuth client-credentials tokens are cached and refreshed when rotated or revoked | `arb/itsm.py` |
| Hash-chained audit log; editing or deleting a line breaks the chain | `arb/audit.py` |
| Answers come only from approved articles; no match means "I don't have an approved answer" | `arb/kb.py` |
| Answers wait for a human reviewer until the last 20 reviewed answers are at least 95% correct | `Bot.review_gate` |
| A certificate that fails TLS verification is treated as due today | `arb/renewals.py` |
| Daily drift report: grants missing, removals not applied, job codes with no request behind them | `arb/reconcile.py` |

## Try it

No dependencies beyond Python 3.11 or later.

```bash
python -m arb demo
```

```
ACCESS REQUESTS
1. Jordan asks for claims write access for 3 days
    Request #1 is open as REQ0001001. I've asked 1 approver(s).
2. Jordan tries to approve the request
    You can't decide your own request.
3. The claims owner approves it, while ServiceNow is down
    Approved.
    Slack messages sent: 3; ticket updates waiting for ServiceNow: 1
4. Three days later, with ServiceNow still down, expiry ends 1 grant(s), 0 error(s)
    feed req1-grant.csv: change,100201,JSMITH,CLAIMS_PROCESSOR
    feed req1-revoke.csv: change,100201,JSMITH,CLAIMS_ANALYST
5. ServiceNow is back: 3 queued update(s) delivered in order, 0 still waiting
    ticket REQ0001001: request_state=closed_complete approval=approved
     - Approved by U04RCHEN
     - Access ended

RENEWAL REMINDERS
item                         due         days  action        ticket
svc-reporting-rotation       2027-01-20    20  opened        TASK0001006
vuln-scanner-subscription    2027-01-31    31  opened        TASK0001005
tls-claims-portal            2027-02-14    45  opened        TASK0001002
saml-signing-cert            2027-02-28    59  opened        TASK0001003
db-support-license           2027-03-15    74  opened        TASK0001004
example-domain               2027-11-30   334  ok
    5 reminder task(s) opened; a second run opens none: 0
```

Tests:

```bash
pip install pytest ruff
ruff check .
pytest -q
# with a db-jml-provisioning checkout, also check the feed files against run_feed.sh --check
DJP_DIR=../db-jml-provisioning pytest -q
```

The tests include a stub ServiceNow that returns 503s, saves a ticket and then times out, and revokes
tokens mid-session; signed and unsigned Slack requests; ServiceNow and Slack outages during expiry;
expiry racing a revoke; and the full reminder cycle from 90 days to overdue.

## Renewal register

`config/renewals.json`:

```json
{
  "thresholds": [90, 60, 30, 14, 7],
  "items": [
    {"id": "tls-claims-portal", "name": "TLS certificate for the claims portal", "kind": "certificate",
     "tls": "claims.example.test:443", "due": "2027-02-14",
     "owner": "U04RCHEN", "assignment_group": "Database Engineering"},
    {"id": "db-support-license", "name": "Database support and license renewal", "kind": "license",
     "due": "2027-03-15", "owner": "U04RCHEN", "assignment_group": "Database Engineering"}
  ]
}
```

Kinds: `certificate`, `license`, `contract`, `subscription`, `secret_rotation`, `domain`, `other`.
When a renewal is done, update `due` (or deploy the new certificate). The next run closes the old task
and starts a new cycle when the new date comes within the window.

```bash
python -m arb renewals --dry-run   # show what would happen; opens nothing
python -m arb renewals             # exit 0 nothing due, 1 something due/overdue/uncheckable, 2 bad register
```

## Running it for real

1. Create a Slack app from `deploy/slack-manifest.yml`, set the request URLs to your host, and install it.
2. Create a ServiceNow OAuth application (client credentials) for an integration user that can only read
   and write the request table and the reminder table. Adjust `config/servicenow.json` if your instance
   uses custom tables or state values.
3. Point `ARB_INBOX` at the inbox that `db-jml-provisioning/bin/scheduled_feed.sh` watches.
4. Set secrets in the environment (a secrets manager or systemd credentials, never the repo):

```bash
export SLACK_SIGNING_SECRET=... SLACK_BOT_TOKEN=...
export SNOW_URL=https://<instance>.service-now.com SNOW_CLIENT_ID=... SNOW_CLIENT_SECRET=...
export ARB_HOME=/var/lib/arb ARB_INBOX=/var/lib/db-jml/inbox
python -m arb serve --host 127.0.0.1 --port 8080   # behind a TLS reverse proxy
```

5. Schedule expiry, renewals, reconciliation and the audit check (`deploy/arb.cron`).

| Command | Purpose | Exit codes |
|---|---|---|
| `python -m arb serve` | Slack endpoints and the delivery loop | |
| `python -m arb expire` | end grants that are due, then deliver queued updates | 0 ok, 1 a record failed |
| `python -m arb renewals` | open and update renewal reminders | 0 nothing due, 1 due, 2 bad register |
| `python -m arb deliver` | send queued updates (when not running `serve`) | 0 |
| `python -m arb reconcile accounts.csv` | drift report against a database export | 0 clean, 1 drift, 2 bad input |
| `python -m arb review-report` | answer accuracy and whether live answers are allowed | 0 |
| `python -m arb audit-verify` | check the audit chain | 0 intact, 1 broken |

Commands people use in Slack:

```
/access list
/access request billing-read 7 Covering month-end billing reconciliation
/access status
/access revoke 12 Month-end close finished early
/access renewals
@access-bot when does my temporary access end?
```

## Layout

```
arb/            the bot (standard library only)
config/         entitlement catalog, directory, renewal register, ServiceNow mapping (sample data)
kb/             approved knowledge base articles (sample content)
deploy/         Slack manifest and cron entries
docs/design.md  design, threat model and limits
tests/          pytest, including stub ServiceNow and signed Slack requests
```

## Limits

Read [docs/design.md](docs/design.md). In short: grants are job-code changes, so a person holds one
temporary grant at a time; state is one SQLite file, so it runs as one instance; approvals in ServiceNow
do not flow back to Slack yet; Microsoft Teams is on the roadmap, not built.

All names, IDs, hosts and articles here are made up.

## Releases and supply chain

* Every GitHub Action in CI is pinned to a full commit hash, and Dependabot proposes updates
  weekly.
* Tagging a version (`git tag v0.1.0 && git push --tags`) publishes the tagged source as a
  release with SHA-256 checksums, an SPDX SBOM, and build-provenance and SBOM attestations
  signed through Sigstore, with no long-lived signing keys. Check a download with:

  ```bash
  gh attestation verify access-request-bot-0.1.0.tar.gz --repo jfaturoti/access-request-bot
  ```
