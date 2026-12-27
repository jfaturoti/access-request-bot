# Requesting database access

Type `/access request <entitlement> <days> <reason>` in Slack to ask for access. For example:
`/access request billing-read 7 Covering month-end billing reconciliation`.

Type `/access list` to see every entitlement you can request and the longest time each can be granted.

Every request opens a ticket. The approvers for that entitlement get a message with Approve and Deny
buttons. You cannot approve your own request.

Access is removed automatically when the approved number of days runs out. You can hold one temporary
grant at a time, so to keep access longer, submit a new request after the current one ends.
