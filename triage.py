"""Review-first support inbox replay. Standard library only; no network or send path."""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from html import escape
from pathlib import Path

BASE = Path(__file__).resolve().parent
MAX_EXPORT_AGE = timedelta(hours=24)  # Replay threshold; not a live-send SLA.
TICKET_REF = re.compile(r"(?<![\w])SR(?:\s*-\s*|\s+)(\d+)(?![\w])", re.I)
VALID_TICKET = re.compile(r"SR-\d{5}")
VALID_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
PRIORITIES = ("urgent", "high", "normal", "low")

# Both subject and body must look like a simple status query. Anything outside
# these deliberately narrow templates is a manual review, not a guessed intent.
STATUS_SUBJECTS = {
    "status", "status please", "status update needed", "status of my service request",
    "service request", "service request status", "technician visit", "service date",
    "when will my service happen",
}
STATUS_BODIES = (
    r"(?:hi )?could you share the status of ticket(?: thanks)?",
    r"(?:ticket )?ticket please confirm the date",
    r"ticket status please",
    r"(?:hi )?ticket any update",
    r"can you tell me when ticket is scheduled(?: i need to take leave from work)?",
    r"my service ticket is it confirmed for tomorrow",
    r"(?:ticket )?ticket when is the visit",
    r"(?:please )?(?:share|confirm|check|provide) (?:the )?(?:status|visit date|schedule|appointment) (?:of|for) (?:ticket )?ticket(?: please| thanks)?",
    r"ticket kab hoga please batao",
)
STATUS_BODY = re.compile("(?:" + "|".join(STATUS_BODIES) + ")")

# Safety signals precede status/draft eligibility. These patterns intentionally
# favor recall; the default for unrecognized input is human review anyway.
RULES = (
    ("safety", "urgent", r"\b(?:burning|smoke|sparks?|electric shock|electrocut\w*|fire|overheat\w*|gas leak|unsafe|safe to use)\b",
     "Possible appliance safety incident.", "Escalate to the safety lead immediately. Use the approved safety procedure; do not suggest continued use."),
    ("privacy", "high", r"\b(?:aadhaar|aadhar|passport|pan card|identity document|social security|credit card|otp)\b",
     "Identity or other sensitive information in message.", "Restrict access; follow the approved secure-document and retention process. Do not forward the raw text to a model."),
    ("complaint", "high", r"\b(?:consumer forum|legal action|lawyer|third visit|third mail|rude|misconduct|behaviour|behavior|extra in cash|bribe|leaking again|disappointed)\b",
     "Complaint, repeat failure, conduct or legal escalation signal.", "Review history with a supervisor; investigate and respond personally. Do not promise resolution or assert policy without evidence."),
    ("refund", "normal", r"\b(?:refund|returned|return status|money back)\b",
     "Refund or return question; no order/refund system supplied.", "Check authenticated order, return and payment records. Confirm only verified refund status."),
    ("cancellation", "high", r"\b(?:cancel|cancellation)\b",
     "Request changes a service booking.", "Verify identity and booking, check cancellation policy and update via the authorized system. No cancellation has been performed."),
    ("vendor_finance", "normal", r"\b(?:payment reminder|invoice\s+\d+|overdue|arrange payment)\b",
     "Supplier payment request, not a customer service status query.", "Route to Accounts Payable; verify invoice and supplier independently."),
    ("sales", "low", r"\b(?:partnership|sales pitch|ai customer support platform)\b",
     "Sales outreach rather than a service request.", "Route to the commercial inbox or archive after reviewer confirmation; no customer reply needed."),
    ("installation", "normal", r"\b(?:installation|install a|install my)\b",
     "New installation request; booking workflow not in export.", "Use the approved installation and eligibility process; request only necessary details through the authorized channel."),
    ("dispatch", "high", r"\b(?:nobody|no one|still waiting|kal se wait|follow(?:ing)? up|when he will come|technician kab aayega)\b",
     "Dispatch/arrival issue rather than a simple status lookup.", "Verify current technician assignment and ETA with dispatch; do not infer a live arrival from the scheduled slot."),
)


def parse_timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("timestamps must include a UTC offset")
    return result


def references(text: str) -> tuple[list[str], bool]:
    """Normalize separators/case only; never complete or fuzzy-match an ID."""
    digits = [m.group(1) for m in TICKET_REF.finditer(text)]
    return sorted({f"SR-{d}" for d in digits if len(d) == 5}), any(len(d) != 5 for d in digits)


def normalize(text: str) -> str:
    text = TICKET_REF.sub("ticket", text.casefold())
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def safe_evidence(ticket: dict | None, export_time: datetime) -> dict | None:
    """Only schema-checked facts; never copy message text, product/free-text fields."""
    if ticket is None:
        return None
    status = ticket.get("status")
    if status not in {"scheduled", "awaiting_part", "unassigned", "closed", "awaiting_documents"}:
        status = "unknown"
    visit_date, slot = ticket.get("visit_date"), ticket.get("slot")
    try:
        if not isinstance(visit_date, str) or date.fromisoformat(visit_date).isoformat() != visit_date:
            visit_date = None
    except ValueError:
        visit_date = None
    if not valid_slot(slot):
        slot = None
    schedule_fields_valid = (ticket.get("visit_date") is None or visit_date is not None) and (ticket.get("slot") is None or slot is not None)
    return {
        "ticket": ticket["ticket"], "status": status, "visit_date": visit_date,
        "slot": slot, "exported_at": export_time.isoformat(),
        "schedule_fields_valid": schedule_fields_valid,
    }


def valid_slot(slot: object) -> bool:
    if not isinstance(slot, str) or not re.fullmatch(r"\d{2}:\d{2}-\d{2}:\d{2}", slot):
        return False
    try:
        start, end = (time.fromisoformat(x) for x in slot.split("-"))
        return start < end
    except ValueError:
        return False


def load_dataset(path: Path) -> tuple[list[dict], dict[str, dict], datetime]:
    with path.open(encoding="utf-8") as f:
        data = json.load(f)
    inbox = data["inbox"]
    export = data["open_tickets_export"]
    exported_at = parse_timestamp(export["exported_at"])
    if not isinstance(inbox, list) or not isinstance(export["tickets"], list):
        raise ValueError("inbox and tickets must be lists")
    ids = set()
    for msg in inbox:
        mid = msg["id"]
        if not isinstance(mid, str) or not VALID_ID.fullmatch(mid) or mid in ids:
            raise ValueError("invalid or duplicate message id")
        ids.add(mid)
        parse_timestamp(msg["received"])
        if not all(isinstance(msg[k], str) for k in ("subject", "body")):
            raise ValueError("subject and body must be strings")
    tickets = {}
    for ticket in export["tickets"]:
        ref = ticket["ticket"]
        if not isinstance(ref, str) or not VALID_TICKET.fullmatch(ref) or ref in tickets:
            raise ValueError("invalid or duplicate ticket id")
        tickets[ref] = ticket
    return inbox, tickets, exported_at


def status_draft(evidence: dict, received: datetime, *, hindi: bool) -> str | None:
    """Render only known fields; dates/slots are never guessed."""
    ref, status = evidence["ticket"], evidence["status"]
    if not evidence["schedule_fields_valid"]:
        return None
    snapshot = parse_timestamp(evidence["exported_at"]).strftime("%d %b %Y %H:%M %z")
    if status == "scheduled":
        if not evidence["visit_date"] or not evidence["slot"]:
            return None
        visit = date.fromisoformat(evidence["visit_date"])
        # The scheduled day itself needs current dispatch confirmation. Older
        # visits cannot be presented as upcoming. Compare in export timezone.
        if visit <= received.astimezone(parse_timestamp(evidence["exported_at"]).tzinfo).date():
            return None
        visit_label = visit.strftime("%d %b %Y")
        start, end = evidence["slot"].split("-")
        if hindi:
            return (f"Namaste, ticket {ref} ke liye {snapshot} ke record mein service "
                    f"{visit_label}, {start} se {end} tak scheduled hai. Yeh scheduled "
                    "slot hai, technician ke pahunchne ka confirmed time nahi. Dhanyavaad, Kelvin Support")
        return (f"Hello, the service record for {ref} (as of {snapshot}) lists a visit on "
                f"{visit_label}, {start}–{end}. This is the scheduled window, not a confirmed "
                "arrival time. Thank you, Kelvin Support")
    if status in {"awaiting_part", "unassigned"} and evidence["visit_date"] is None and evidence["slot"] is None:
        if hindi:
            detail = "part ka intezar hai" if status == "awaiting_part" else "technician abhi assign nahi hua hai"
            return (f"Namaste, ticket {ref} ke liye {snapshot} ke record mein {detail}. "
                    "Abhi koi visit date confirm nahi hai. Dhanyavaad, Kelvin Support")
        detail = "a part is awaited" if status == "awaiting_part" else "a technician has not yet been assigned"
        return (f"Hello, the record for {ref} (as of {snapshot}) indicates that {detail}. "
                "There is no visit date listed in that record. Thank you, Kelvin Support")
    return None


def triage(inbox: list[dict], tickets: dict[str, dict], exported_at: datetime) -> list[dict]:
    # Chronological replay even if mailbox file order changes; preserve input order
    # in result so every message can be audited by its original ID.
    linked = defaultdict(list)
    output = {}
    for msg in sorted(inbox, key=lambda m: (parse_timestamp(m["received"]), m["id"])):
        received, mid = parse_timestamp(msg["received"]), msg["id"]
        text = msg["subject"] + "\n" + msg["body"]
        refs, malformed = references(text)
        ref = refs[0] if len(refs) == 1 and not malformed else None
        evidence = safe_evidence(tickets.get(ref), exported_at)
        related = list(linked[ref]) if ref else []
        if ref:
            linked[ref].append(mid)
        age = received - exported_at
        age_ok = timedelta(0) <= age <= MAX_EXPORT_AGE
        result = {
            "message_id": mid, "received": received.isoformat(),
            "priority": "normal", "route": "manual_review",
            "decision": "human_review", "reason": "", "next_action": "",
            "ticket_refs": refs, "malformed_ticket_ref": malformed,
            "ticket_evidence": evidence, "export_age_minutes": round(age.total_seconds() / 60, 1),
            "related_earlier_message_ids": related,
            "related_message_ids": [], "draft": None, "risk_flags": [],
            "send": False,
        }

        def decide(route: str, priority: str, reason: str, action: str,
                   draft: str | None = None) -> None:
            result.update(route=route, priority=priority, reason=reason, next_action=action,
                          draft=draft, decision="draft_for_review" if draft else "human_review")

        hits = [(route, priority, reason, action) for route, priority, pattern, reason, action in RULES
                if re.search(pattern, text, flags=re.I)]
        result["risk_flags"] = [hit[0] for hit in hits]
        if hits:
            decide(*hits[0])
        else:
            if malformed or len(refs) > 1:
                decide("ticket_clarification", "normal", "Malformed or ambiguous service ticket reference.",
                       "Ask for the complete reference and verify customer identity; do not guess which ticket they meant.")
            elif ref and related:
                decide("follow_up", "high", "An earlier message references the same ticket; sender/thread identity is unavailable.",
                       "Review linked messages together and verify sender/thread before replying; check the live ticket and avoid duplicate replies.")
            elif not ref:
                decide("manual_review", "normal", "No single recognized service ticket reference or supported intent.",
                       "Read the original message and identify the appropriate owner and authenticated customer record.")
            elif evidence is None:
                decide("ticket_lookup", "normal", "Exact service ticket not present in this export.",
                       "Look up the exact reference in the live system or clarify with the customer. Missing from the export does not mean invalid.")
            elif not age_ok:
                decide("stale_export", "high", "Ticket snapshot is older than 24 hours or after message receipt.",
                       "Refresh the ticket from the live system before preparing any status reply.")
            elif normalize(msg["subject"]) not in STATUS_SUBJECTS or not STATUS_BODY.fullmatch(normalize(msg["body"])):
                decide("manual_review", "normal", "Known ticket, but message is outside the narrow status-query allowlist.",
                       "Check the original email and current ticket; handle additional requests manually.")
            else:
                draft = status_draft(evidence, received, hindi="kab hoga" in normalize(msg["body"]))
                if draft:
                    decide("service_status", "normal", "Simple status query with one exact ticket and a usable snapshot.",
                           "Verify sender entitlement, refresh live ticket and edit/approve this draft. Never send from the replay.", draft)
                else:
                    decide("service_status", "high", "Status is unsupported, inconsistent, same-day/past, or lacks a valid schedule.",
                           "Check current ticket/dispatch and compose a verified response manually.")
        output[mid] = result

    # Link ALL messages that share an exact ticket, but never infer sender identity
    # or silently drop earlier messages. Hold any draft in a multi-message case.
    for group in linked.values():
        if len(group) < 2:
            continue
        for mid in group:
            row = output[mid]
            row["related_message_ids"] = [other for other in group if other != mid]
            if row["draft"] is not None:
                row["draft"] = None
                row["route"] = "follow_up"
                row["decision"] = "human_review"
                row["priority"] = "high"
                row["reason"] = "Other inbox messages reference this ticket; draft held until thread/sender is verified."
                row["next_action"] = "Review linked messages together, verify identity and refresh the live ticket before composing one appropriate response."
    return [output[msg["id"]] for msg in inbox]


def write_reports(rows: list[dict], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    counts = Counter(row["route"] for row in rows)
    summary = {
        "messages": len(rows), "drafts_for_review": sum(row["draft"] is not None for row in rows),
        "human_review_without_draft": sum(row["draft"] is None for row in rows),
        "sent": 0, "routes": dict(sorted(counts.items())),
    }
    (output_dir / "results.json").write_text(json.dumps({"summary": summary, "messages": rows}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    fields = ["message_id", "received", "priority", "route", "decision", "ticket_refs",
              "malformed_ticket_ref", "ticket_evidence", "export_age_minutes",
              "related_message_ids", "related_earlier_message_ids", "risk_flags", "reason", "next_action", "draft", "send"]
    with (output_dir / "review.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(row[key], ensure_ascii=False) if isinstance(row[key], (dict, list)) else row[key] for key in fields})
    write_html(rows, summary, output_dir / "review.html")


def write_html(rows: list[dict], summary: dict, path: Path) -> None:
    def h(value: object) -> str:
        return escape(str(value), quote=True)

    cards = []
    for row in sorted(rows, key=lambda x: (PRIORITIES.index(x["priority"]), x["received"], x["message_id"])):
        ev = row["ticket_evidence"]
        facts = "No matching ticket evidence" if ev is None else " · ".join(
            str(ev[k]) for k in ("ticket", "status", "visit_date", "slot") if ev[k] is not None
        ) + f" · export {ev['exported_at']}"
        related = ", ".join(row["related_message_ids"]) or "None"
        flags = ", ".join(row["risk_flags"]) or "None"
        draft = f'<div class="draft"><strong>Draft — verify before use</strong><p>{h(row["draft"])}</p></div>' if row["draft"] else ""
        cards.append(f"""<article data-decision="{h(row['decision'])}" data-priority="{h(row['priority'])}">
<header><div><strong>{h(row['message_id'])}</strong> <span class="pill {h(row['priority'])}">{h(row['priority'])}</span>
<span class="route">{h(row['route'].replace('_',' '))}</span></div><small>{h(row['received'])}</small></header>
<p>{h(row['reason'])}</p><p class="facts">{h(facts)}<br>Related ticket references: {h(related)} (not verified threads)<br>Rule flags: {h(flags)}</p>
<p><strong>Next:</strong> {h(row['next_action'])}</p>{draft}</article>""")
    html = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kelvin | Inbox review</title><style>
:root{color-scheme:light;--ink:#182b32;--muted:#52646b;--paper:#f5f7f6;--line:#d8e1de}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.5 system-ui,sans-serif}
main{max-width:1040px;margin:auto;padding:32px 20px 64px}h1{font-size:2rem;line-height:1.15;margin:0 0 8px}
.intro{color:var(--muted);margin:0 0 24px}.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:12px;margin-bottom:24px}
.stat{padding:16px;border:1px solid var(--line);border-radius:10px;background:white}.stat b{font-size:1.8rem;display:block}
.controls{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:20px 0}button{font:inherit;color:inherit;background:white;border:1px solid #b4c3be;padding:7px 12px;border-radius:6px;cursor:pointer}
button[aria-pressed=true]{background:#214c46;color:white;border-color:#214c46}article{background:white;border:1px solid var(--line);border-radius:10px;padding:18px;margin-bottom:12px}
article header{display:flex;gap:12px;justify-content:space-between;flex-wrap:wrap}article p{margin:9px 0}small,.facts{color:var(--muted);font-size:0.88rem} .pill{display:inline-block;border-radius:12px;padding:2px 9px;font-size:.8rem}
.urgent{background:#fbe2e0;color:#99201c}.high{background:#ffedce;color:#765005}.normal{background:#e2efed;color:#245c52}.low{background:#eceeed;color:#46504d}
.route{color:var(--muted);margin-left:8px}.draft{margin-top:14px;padding:12px 16px;border-left:4px solid #388273;background:#edf6f3;border-radius:4px}.draft p{white-space:pre-line}
</style></head><body><main><h1>Kelvin inbox review</h1><p class="intro">Historical sample · draft-only replay · no emails sent. Review the original email by message ID and verify live facts before replying.</p>
"""
    html += '<div class="stats">' + "".join(
        f'<div class="stat"><b>{h(summary[key])}</b>{label}</div>'
        for key, label in (("messages", "Messages"), ("drafts_for_review", "Drafts ready for review"),
                           ("human_review_without_draft", "Manual handling"), ("sent", "Emails sent"))
    ) + '</div>'
    html += """<div class="controls" aria-label="Filter messages">
<button data-filter="all" aria-pressed="true">All</button><button data-filter="urgent" aria-pressed="false">Urgent / high</button>
<button data-filter="draft_for_review" aria-pressed="false">Drafts</button><button data-filter="human_review" aria-pressed="false">Manual handling</button>
<span id="count" role="status"></span></div><section id="queue">"""
    html += "\n".join(cards)
    html += """</section></main><script>
const buttons=[...document.querySelectorAll("[data-filter]")], cards=[...document.querySelectorAll("article")];
function filter(value){let shown=0;for(const card of cards){let visible=value==="all"||(value==="urgent"?["urgent","high"].includes(card.dataset.priority):card.dataset.decision===value);card.hidden=!visible;shown+=visible?1:0;}document.getElementById("count").textContent=shown+" shown";for(const b of buttons)b.setAttribute("aria-pressed",String(b.dataset.filter===value));}
buttons.forEach(b=>b.addEventListener("click",()=>filter(b.dataset.filter)));filter("all");
</script></body></html>"""
    path.write_text(html, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=BASE / "data/client-inbox.json")
    parser.add_argument("--output", type=Path, default=BASE / "output")
    args = parser.parse_args()
    try:
        inbox, tickets, exported_at = load_dataset(args.input)
        rows = triage(inbox, tickets, exported_at)
        write_reports(rows, args.output)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Input or output error: {type(exc).__name__}; check dataset schema and paths.\n")
    print(f"Processed {len(rows)} messages | {sum(r['draft'] is not None for r in rows)} drafts for review | "
          f"{sum(r['draft'] is None for r in rows)} manual handling | 0 sent")
    print(f"Reports: {args.output.resolve()}")


if __name__ == "__main__":
    main()
