# Design

## Goal

Temporary access should be easy to ask for, approved by the right owner, recorded on a ticket, and gone
on time without anyone remembering to remove it. The bot is the front door. Provisioning stays with
[db-jml-provisioning](https://github.com/jfaturoti/db-jml-provisioning), which already validates feed
lines and maps job codes to database profiles. The bot never connects to the database.

## Flow

1. `/access request <entitlement> <days> <reason>` arrives signed from Slack. The bot acknowledges at
   once (Slack allows three seconds) and finishes on a worker thread.
2. Checks: requester is in the directory, entitlement is in the catalog, days are within its limit,
   the reason is at least 10 characters, the person does not already have it through their job, and
   they have no other temporary grant.
3. A ServiceNow ticket is created with `correlation_id = arb-<Slack trigger id>`.
   This is the only step that waits on ServiceNow, because the ticket number is part of the record.
   If ServiceNow is down, nothing is saved and the person is told to retry.
4. Each approver in the entitlement's group, except the requester, gets Approve and Deny buttons.
5. On Approve: approver group and self-approval checks, then a compare-and-set from `pending` to
   `approved`. Only the winner writes the grant feed file:
   `change,<hr_id>,<username>,<entitlement job code>`.
6. `arb expire` (cron) finds approved requests past `expires_at`, writes
   `change,<hr_id>,<username>,<current base job code>`, and marks them `expired`.
   `/access revoke` does the same at any time. Before writing a removal, the caller claims it in
   SQLite, so an expiry and a revoke at the same moment produce one file. A claim with no file after
   five minutes (a crash between claiming and writing) is taken over on the next run.
7. `arb reconcile` compares the bot's records with an export of the accounts and exits 1 on drift.

## Outbox

Ticket notes, ticket states and Slack messages are written to an `outbox` table and sent by
`deliver()`: the server's background loop every five seconds, and `arb expire` and `arb renewals` at
the end of each run. Failed sends are retried with backoff (30 seconds doubling to one hour) and marked
`dead` after 10 attempts, which is written to the audit log and shown on `/healthz`.

Updates that share a key (one ticket, one Slack message) are sent strictly in order. If the approval
note fails and the expiry note is queued behind it, the expiry note waits, so the ticket never ends up
"in process" after it was closed.

## ServiceNow fields

* Requests go to `sc_request`. The bot sets `request_state` (`requested`, `in_process`,
  `closed_complete`, `closed_incomplete`, `closed_cancelled`) and `approval` (`requested`, `approved`,
  `rejected`), and writes each decision as a work note. Instances that add `closed_rejected`, or that
  record approvals in `sysapproval_approver`, change `config/servicenow.json`.
* Renewal reminders go to `sc_task` with `due_date`, `assignment_group` (by name, resolved with
  `sysparm_input_display_value=true`) and `urgency`, closed with `state = 3`.
* Both use `correlation_id`, which every task-based table has, as the idempotency key.

## Renewal reminders

* One task per item and due date (`correlation_id = renew-<item>-<due>`), opened when the item comes
  within the largest threshold (90 days by default).
* Each later threshold adds a work note, raises urgency (3 at 90 days, 2 at 30, 1 at 7 and overdue) and
  messages the owner. Reruns on the same day do nothing.
* A changed due date closes the old task as renewed. An item removed from the register closes its task.
* For certificates with a `tls` endpoint, the expiry comes from a verified TLS connection. A
  certificate that fails verification (expired, wrong name, untrusted chain) is treated as due today.
  If the endpoint can't be reached, the register date is used; with no register date, the item is
  reported as `check_failed` and the run exits 1.
* Certificates that aren't served over TLS (SAML signing certificates, code signing, client certs) use
  the register date.

## Why temporary access is a job-code change

db-jml-provisioning grants a database profile from a job code. Granting temporary access by moving the
account to another job code, and back at expiry, reuses its validation, its runner and its audit trail
instead of adding a second path to the database. The cost:

* A person can hold one temporary grant at a time.
* While the grant is active the person has the entitlement's profile, not their own profile plus the
  extra access. Entitlements should be chosen so that is acceptable, or the catalog should map to
  combined profiles.
* If HR moves the person during a grant, the HR feed and the bot both write `change` lines. The revoke
  uses the directory's current job code, and reconciliation catches anything left over. The directory
  file should be generated from the HR feed so it stays current.

## Answers from the knowledge base

* BM25 over paragraphs of the Markdown files in `kb/`. A paragraph must score at least 2.0 and share
  at least two meaningful words with the question, or the bot says it has no approved answer.
* An optional local model can reword the matched paragraph. The result is used only if each sentence
  is mostly words from the paragraph and it adds no numbers, links, paths or commands. Otherwise the
  paragraph is sent as written. The model sees only the question and that paragraph and has no tools.
* Every answer is stored with its source and score. In `review` mode a reviewer approves each answer
  before it is sent. In `live` mode answers go straight out only while the last 20 reviewed answers are
  at least 95% correct; one bad week puts it back behind review automatically.

## Threat model

| Threat | Mitigation |
|---|---|
| Forged or replayed Slack requests | Signing secret HMAC, 5 minute window, constant-time compare; body size limit 64 KB |
| Requester approves their own access | Requester removed from the approver list and refused at click time |
| Someone outside the approver group clicks Approve on a forwarded message | Group membership checked server-side for every click |
| Two approvals at once write two grants | Compare-and-set status change in SQLite; only one caller wins |
| Injection into the feed (commas, newlines, SQL) | Same regexes as `run_feed.sh`; the catalog is validated at start-up |
| Half-written feed file picked up by the runner | Temp file, fsync, rename; the runner also waits for files to settle |
| Duplicate tickets from retries | Search by correlation id before every create; POSTs are never retried blindly |
| Leaked or rotated ServiceNow token | Client-credentials token kept in memory only; refreshed once on 401, then fails closed |
| Secrets in the repo or logs | Secrets from the environment only; request logs hold method, path and status, not bodies; gitleaks in CI |
| Slack markup in reasons (`<!channel>`, links) | Control characters and angle brackets removed before storing or posting |
| Prompt injection through a question | The model can only reword one approved paragraph, has no tools, and its output must pass the grounding check |
| Audit log edited after the fact | Each record hashes the previous one; `arb audit-verify` finds edits, deletions and gaps. Someone who can rewrite the whole file can rebuild the chain, so ship the log to write-once storage or record the last hash elsewhere daily |
| Access never removed because cron stopped | `arb reconcile` reports grants past expiry; alert on its exit code |
| Access never removed because ServiceNow or Slack is down | Removals are written first; notifications wait in the outbox |
| Two removal files for one grant | Claim in SQLite before writing; one caller wins |
| Renewal missed because the register is wrong | Live TLS check for served certificates; reminders start 90 days out and escalate |
| Fake renewal register entries opening tickets | The register is a reviewed file in the repo, validated at load; owners must be Slack IDs, groups are plain names |

## Least privilege for the bot's accounts

* Slack bot scopes: `commands`, `chat:write`, `app_mentions:read`, `im:write`. No channel history.
* ServiceNow: one integration user with read and write on the request table only, through an OAuth
  client-credentials application.
* File system: write access to the db-jml inbox only. The bot has no database credentials.

## Limits and roadmap

* One process, one SQLite file. Running two instances needs a shared database (PostgreSQL) for the
  compare-and-set and the event de-duplication.
* Tickets are mirrored from Slack to ServiceNow. Approving in ServiceNow does not yet flow back to Slack.
* Microsoft Teams: the workflow is independent of Slack (`Bot` takes a messaging client), so a Teams
  adapter needs its own request verification and card format, not changes to the rules.
* Renewal register sources other than a file, such as a certificate manager's API or the CMDB.
