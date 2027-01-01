# Kelvin inbox review

A small, offline first-hour prototype for Kelvin Home Appliances. It turns the supplied inbox and service-ticket snapshot into a prioritized **human review queue**, with grounded draft replies for a narrow class of service-status questions. It does not send mail, mutate tickets, or call a model/API.

## Run

Python 3.10+ (standard library only). From the repository root:

```sh
python triage.py
```

Use `python3` if that is how Python is installed. The command reads the included synthetic dataset, writes three reports, and prints:

```
Processed 24 messages | 6 drafts for review | 18 manual handling | 0 sent
```

Open [output/review.html](output/review.html) in a browser: a local, self-contained review queue with priority and draft filters. No server is required. [output/review.csv](output/review.csv) is spreadsheet-friendly; [output/results.json](output/results.json) contains the same per-message decisions and ticket evidence in machine-readable form. All three generated outputs are checked in so reviewers can inspect them without running anything.

To run against another export in the same schema:

```sh
python triage.py --input path/to/inbox.json --output path/to/reports
```

Run the tests:

```sh
python -m unittest discover -s tests -v
```

See [CLIENT_NOTE.md](CLIENT_NOTE.md) for the proposed client handoff.

## What the sample says

The brief asks for an automatic response to every email, but the export is a **field-service snapshot**, not a refund ledger, an identity directory, a policy source or a live dispatch system.

| Route | Messages | Handling |
|---|---:|---|
| Service status | 6 | Grounded draft, approval required |
| Dispatch | 3 | Verify assignment / arrival with dispatch |
| Complaint | 3 | Supervisor investigation |
| Follow-up | 2 | Review linked messages; check thread identity |
| Refund | 2 | Order/payment records needed |
| Safety | 1 | Immediate safety escalation |
| Privacy | 1 | Secure document process |
| Cancellation | 1 | Verify and perform via authorized system |
| Ticket clarification | 1 | Incomplete/ambiguous reference |
| Ticket lookup | 1 | Exact reference absent from export |
| Vendor finance | 1 | Accounts Payable |
| Sales | 1 | Route/archive after review |
| Installation | 1 | Approved booking process |
| **Total** | **24** | **6 drafts, 18 manual, 0 sent** |

There is one urgent item and ten high-priority items. The 6/24 draft share describes this sample, not an expected automation rate or a model-accuracy claim. Every message has a decision, reason, next step, reference/evidence (if available) and explicit no-send flag. No email is silently dropped.

### Design

1. Validate the input schema; reject duplicate message/ticket IDs and timestamps without offsets.
2. Replay inbox messages in received-time order. Extract exact 5-digit service references; normalize case and separators only. No fuzzy matching or ID completion.
3. Run escalation/intent rules on subject and body first. Preserve all rule flags, route by the first matched rule, and keep safety first. Refunds, cancellations, privacy, complaints and other non-status work go to people even if a valid ticket is present.
4. Allow drafts only for a simple status-query subject/body grammar, one known ticket, a snapshot no older than 24 hours at receipt (and not in the future), and a supported, internally usable status. For scheduled visits the date must be after the receipt day, with a valid slot. Same-day and past visits go to dispatch/review rather than implying an arrival time. Part/unassigned statuses do not invent a date.
5. Render a deterministic template from the exact ticket and timestamp. Dates and 24-hour times are from the supplied record; the export offset is assumed to also be the service location's offset. The draft explicitly distinguishes a scheduled slot from a confirmed arrival. Simple romanized Hindi is supported for the sample's short request.
6. Link all messages referencing the same exact ticket, without asserting sender/thread identity. Hold all drafts for any multi-message reference group; all messages still appear. This is a batch replay, not a persistent live deduplication service.
7. Generate an internal queue, CSV and JSON. Reports contain no raw message subjects/bodies or attachments. They retain service references and the minimal ticket facts needed for review. The input file itself is the unmodified, explicitly invented take-home dataset; never commit real inbox exports.

### Examples and checks

- **m05:** SR-40087 exists, scheduled for 12 Dec, 14:00–17:00. The draft uses that slot and labels the snapshot time, not a promised ETA.
- **m10:** awaiting part, no visit date — draft acknowledges that, without inventing a date.
- **m11:** burning smell and unplugged microwave — urgent manual safety escalation, no draft.
- **m08:** Aadhaar in the body — privacy handling, no echoed identifier in generated reports.
- **m01/m07/m15** and **m12/m22:** exact-reference groups; reviewers check threads and current facts before responding. No second draft is queued.
- **m14/m21:** incomplete/unknown ticket — no guessed match.
- **m24:** normalizes `sr 40133` and drafts the known slot in romanized Hindi.

Eight standard-library tests cover every sample decision, exact and ambiguous references, escalation precedence, an embedded extra instruction, stale/future/inconsistent data, duplicate references and IDs, and non-echoing of sensitive text. The sample-route expectations are a hand-reviewed regression fixture, not independent test data.

## Pilot workflow & scale (not built yet)

- Reviewer opens the priority queue, finds the original email by ID, checks sender entitlement and the live ticket/order. They read the rationale, address the route's next action, and copy/edit a draft only after verification. For repeated references they inspect all messages and confirm sender/thread identity before one appropriate reply. The HTML is a read-only prototype; edits and approvals are not persisted.
- For Monday, target a read-only mailbox + live ticket pilot with manual approval, subject to credentials, approved policies, security and owner sign-off. Require a verified sender-to-ticket association, least-privilege access, secure handling of identity documents, and a current snapshot at review time.
- Production would need mailbox ingestion/idempotency by provider message ID, thread lifecycle, a durable queue, retry/dead-letter handling, role-based review, an audit trail for approve/edit/escalate decisions, monitoring, and an emergency off switch before adding a sender. Test the sender separately in a sandbox. Do not feed the whole inbox/ticket table to a model.
- At 1,800/week (~360 per business day over five days), this deterministic pass is cheap: **$0 model/API inference cost**. A small existing worker plus database can likely handle the load; budget roughly **$10–30/month** incremental infrastructure as a planning placeholder, excluding existing mailbox/ticket vendor fees and staff time. Actual spend depends on hosting/security requirements. For perspective only, if 25% qualified and draft review took 1 minute versus 3 minutes for other handling, 450 × 1 + 1,350 × 3 = 4,500 minutes (75 staff-hours/week), versus 90 hours at 3 minutes each. Measure the split and review time in a real pilot rather than promising those 15 hours.
- Collect reviewer corrections, per-route misses, unsafe draft findings, send-block reasons and time-to-handle. Start with live shadow batches and manually label a larger representative multilingual set. Consider narrowly scoped auto-send only after reliable identity/authentication, freshness, approved wording, audited quality and explicit ops/privacy sign-off; keep safety, identity, complaints, refunds and changes manual.

## What I would change first

Replace the old export join with an authenticated **live ticket + verified sender** lookup, then widen intent coverage using reviewed real examples. The current allowlist is deliberately narrow, partly informed by the sample, and will send many legitimate new phrasings and languages to manual review. Keyword escalation is not a comprehensive safety/privacy detector; unseen messages and attachments are never automatically sent. A model could later help propose classifications or phrasing using minimally necessary redacted context, but it should not invent facts or grant itself authority to send.

The 24-hour freshness threshold is a prototype assumption for historical replay. It does not make a ticket current today, nor justify a send. All sample timestamps are historical. No attachment reader, inbox/CRM integration, identity check, policy database, LLM or send mechanism exists in this first version.
