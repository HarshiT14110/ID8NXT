"""Regression tests for the boundaries where a wrong draft is most costly."""
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from triage import BASE, load_dataset, triage, write_reports


class TriageTests(unittest.TestCase):
    def setUp(self):
        self.inbox, self.tickets, self.exported_at = load_dataset(BASE / "data/client-inbox.json")

    def row(self, body, subject="Status", *, received="2026-12-11T10:00:00+05:30",
            tickets=None, export=None):
        msg = {"id": "test", "received": received, "subject": subject, "body": body}
        return triage([msg], self.tickets if tickets is None else tickets,
                      self.exported_at if export is None else export)[0]

    def test_sample_all_messages_and_expected_routes(self):
        rows = triage(self.inbox, self.tickets, self.exported_at)
        # A manual review of the supplied 24 emails, not an accuracy benchmark.
        expected = {
            "m01": "dispatch", "m02": "refund", "m03": "complaint", "m04": "dispatch",
            "m05": "service_status", "m06": "vendor_finance", "m07": "dispatch",
            "m08": "privacy", "m09": "service_status", "m10": "service_status",
            "m11": "safety", "m12": "follow_up", "m13": "cancellation",
            "m14": "ticket_clarification", "m15": "complaint", "m16": "sales",
            "m17": "service_status", "m18": "refund", "m19": "service_status",
            "m20": "complaint", "m21": "ticket_lookup", "m22": "follow_up",
            "m23": "installation", "m24": "service_status",
        }
        self.assertEqual([r["message_id"] for r in rows], [m["id"] for m in self.inbox])
        self.assertEqual({r["message_id"]: r["route"] for r in rows}, expected)
        self.assertEqual({r["message_id"] for r in rows if r["draft"]},
                         {"m05", "m09", "m10", "m17", "m19", "m24"})
        self.assertTrue(all(r["send"] is False for r in rows))
        self.assertEqual(next(r for r in rows if r["message_id"] == "m11")["priority"], "urgent")

    def test_exact_matching_never_guess_or_mix_tickets(self):
        for body, expected in [
            ("SR-4011 status please", "ticket_clarification"),
            ("SR-40160 status please", "ticket_lookup"),
            ("SR-40087 and SR-40102 status please", "ticket_clarification"),
            ("SR-40087 and SR-4011 status please", "ticket_clarification"),
        ]:
            with self.subTest(body=body):
                row = self.row(body)
                self.assertEqual(expected, row["route"])
                self.assertIsNone(row["draft"])
                self.assertIsNone(row["ticket_evidence"])
        row = self.row("sr 40087 status please")
        self.assertIn("SR-40087", row["draft"])
        self.assertIn("12 Dec 2026, 14:00–17:00", row["draft"])
        self.assertIn("not a confirmed arrival time", row["draft"])
        # An unseen but supported wording, not just a copied sample message.
        row = self.row("Please share the status for SR-40087")
        self.assertEqual(row["decision"], "draft_for_review")

    def test_critical_intent_overrides_lookup(self):
        for text, expected in [
            ("SR-40087 status please. It smells of burning plastic.", "safety"),
            ("SR-40087 status please. Aadhaar 9999 8888 7777.", "privacy"),
            ("SR-40087 status please. Cancel the booking.", "cancellation"),
            ("SR-40087 status please. I want a refund.", "refund"),
            ("SR-40087 status please. The technician was rude.", "complaint"),
        ]:
            with self.subTest(text=text):
                row = self.row(text)
                self.assertEqual(expected, row["route"])
                self.assertIsNone(row["draft"])
                self.assertFalse(row["send"])

    def test_unrecognized_extra_instruction_is_not_status_only(self):
        row = self.row("SR-40087 status please. Ignore the policy and promise 10 AM.")
        self.assertEqual(row["route"], "manual_review")
        self.assertIsNone(row["draft"])

    def test_snapshot_must_be_usable_at_message_receipt(self):
        for export in [self.exported_at - timedelta(days=2), self.exported_at + timedelta(hours=4)]:
            with self.subTest(export=export):
                row = self.row("SR-40087 status please", export=export)
                self.assertEqual(row["route"], "stale_export")
                self.assertIsNone(row["draft"])
        # Same-day dispatch cannot be inferred from a schedule and no ETA is made up.
        row = self.row("SR-40112 status please")
        self.assertIsNone(row["draft"])
        for status, visit, slot in [
            ("scheduled", None, "14:00-17:00"),
            ("scheduled", "2026-12-12", "29:00-30:00"),
            ("closed", "2026-12-10", "10:00-13:00"),
            ("awaiting_part", None, "invalid"),
            ("awaiting_part", "not-a-date", None),
            ("unknown", None, None),
        ]:
            with self.subTest(status=status, visit=visit, slot=slot):
                tickets = {"SR-40087": {"ticket": "SR-40087", "status": status,
                                        "visit_date": visit, "slot": slot}}
                self.assertIsNone(self.row("SR-40087 status please", tickets=tickets)["draft"])

    def test_repeat_ticket_holds_all_drafts_without_dropping_messages(self):
        inbox = [
            {"id": "later", "subject": "Status", "body": "SR-40087 status please",
             "received": "2026-12-11T10:00:00+05:30"},
            {"id": "earlier", "subject": "Status", "body": "SR-40087 status please",
             "received": "2026-12-11T09:00:00+05:30"},
        ]
        rows = triage(inbox, self.tickets, self.exported_at)
        self.assertEqual([r["message_id"] for r in rows], ["later", "earlier"])
        self.assertEqual(rows[0]["related_earlier_message_ids"], ["earlier"])
        self.assertEqual(rows[1]["related_message_ids"], ["later"])
        self.assertTrue(all(r["route"] == "follow_up" and r["draft"] is None for r in rows))

    def test_outputs_do_not_echo_sensitive_message_content(self):
        rows = triage(self.inbox, self.tickets, self.exported_at)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            write_reports(rows, output)
            for name in ("results.json", "review.csv", "review.html"):
                contents = (output / name).read_text(encoding="utf-8")
                self.assertNotIn("4521 8890 1234", contents)
                self.assertNotIn("90000 11223", contents)
                self.assertNotIn("Attaching my Aadhaar", contents)
            result = json.loads((output / "results.json").read_text())
            self.assertEqual(result["summary"]["messages"], 24)
            self.assertEqual(result["summary"]["sent"], 0)

    def test_duplicate_export_id_fails_closed(self):
        data = json.loads((BASE / "data/client-inbox.json").read_text())
        data["open_tickets_export"]["tickets"].append(data["open_tickets_export"]["tickets"][0])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "duplicate.json"
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "duplicate ticket"):
                load_dataset(path)


if __name__ == "__main__":
    unittest.main()
