import base64

from odoo import fields
from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestReconciliation(OaAirtimeTestCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.aggregator = cls.env["oa.telco.aggregator"].create(
            {
                "name": "Test Aggregator",
                "code": "TEST_AGG",
                "adapter_model": "oa.telco.adapter",
                "supports_bulk_send": True,
            }
        )

    def _make_settled_line(self, msisdn, aggregator_reference, final_state):
        self._topup(1000.0)
        batch = self._make_batch(amount=100.0, msisdn=msisdn)
        line = batch.line_ids[0]
        line._action_reserve()
        attempt = self.env["oa.disbursement.line.attempt"].create(
            {
                "line_id": line.id,
                "attempt_no": 1,
                "aggregator_id": self.aggregator.id,
                "idempotency_key": f"recon:{msisdn}",
                "aggregator_reference": aggregator_reference,
                "outcome": "success" if final_state == "success" else "failed",
                "started_at": fields.Datetime.now(),
            }
        )
        if final_state == "success":
            line._action_settle_success()
        else:
            line._action_fail(error_code="declined", error_message="Declined")
        return line, attempt

    def test_statement_says_failed_for_our_success_auto_chargebacks(self):
        line, _attempt = self._make_settled_line("254700000010", "req-success-but-failed", "success")
        run = self.env["oa.reconciliation.run"].create(
            {"aggregator_id": self.aggregator.id, "source": "statement_upload"}
        )
        content = "requestId,phoneNumber,amount,status\nreq-success-but-failed,254700000010,100,Failed\n"
        run.statement_attachment_id = self.env["ir.attachment"].create(
            {
                "name": "statement.csv",
                "datas": base64.b64encode(content.encode()),
            }
        )
        # Use the abstract adapter's own CSV parsing directly since this test aggregator has no real
        # connector installed.
        rows = [
            {
                "aggregator_reference": "req-success-but-failed",
                "msisdn": "254700000010",
                "amount": 100.0,
                "statement_status": "failed",
                "raw_row": content,
            }
        ]
        for statement_line in rows:
            self.env["oa.reconciliation.statement.line"].create(dict(statement_line, run_id=run.id))
        run.state = "running"
        run._run_statement_diff()
        run.state = "done"
        self.assertEqual(line.state, "reversed")
        mismatch = run.mismatch_ids
        self.assertEqual(mismatch.mismatch_type, "success_statement_failed")
        self.assertEqual(mismatch.resolution_state, "auto_resolved")

    def test_statement_says_success_for_our_failed_requires_manual_review(self):
        line, _attempt = self._make_settled_line("254700000011", "req-failed-but-success", "failed")
        run = self.env["oa.reconciliation.run"].create(
            {"aggregator_id": self.aggregator.id, "source": "statement_upload"}
        )
        self.env["oa.reconciliation.statement.line"].create(
            {
                "run_id": run.id,
                "aggregator_reference": "req-failed-but-success",
                "msisdn": "254700000011",
                "amount": 100.0,
                "statement_status": "success",
            }
        )
        run._run_statement_diff()
        mismatch = run.mismatch_ids
        self.assertEqual(mismatch.mismatch_type, "failed_statement_success")
        self.assertEqual(mismatch.resolution_state, "manual_review")
        # never auto-resolved: no ledger movement should have happened as a side effect
        self.assertEqual(line.state, "failed")
