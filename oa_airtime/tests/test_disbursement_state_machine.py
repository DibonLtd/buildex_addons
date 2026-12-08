from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestDisbursementStateMachine(OaAirtimeTestCommon):
    def test_full_success_walk(self):
        self._topup(500.0)
        batch = self._make_batch(amount=100.0)
        batch.action_submit()
        self.assertEqual(batch.state, "ready")
        batch.action_start_processing()
        self.assertEqual(batch.state, "processing")
        line = batch.line_ids[0]
        self.assertEqual(line.state, "pending")
        line._action_reserve()
        self.assertEqual(line.state, "processing")
        line._action_settle_success()
        self.assertEqual(line.state, "success")
        self.assertEqual(batch.state, "completed")

    def test_start_processing_wakes_the_dispatcher(self):
        """A send must go out right away, not on the dispatcher's next scheduled run."""
        cron = self.env.ref("oa_airtime.cron_oa_dispatch_due_lines")
        self._topup(500.0)
        batch = self._make_batch(amount=100.0)
        batch.action_submit()
        triggers = self.env["ir.cron.trigger"].search_count([("cron_id", "=", cron.id)])
        batch.action_start_processing()
        self.assertEqual(
            self.env["ir.cron.trigger"].search_count([("cron_id", "=", cron.id)]), triggers + 1
        )

    def test_failure_walk_refunds_and_completes_batch_as_failed(self):
        self._topup(500.0)
        batch = self._make_batch(amount=100.0)
        batch.action_submit()
        batch.action_start_processing()
        line = batch.line_ids[0]
        line._action_reserve()
        line._action_fail(error_code="declined", error_message="Declined")
        self.assertEqual(line.state, "failed")
        self.assertEqual(batch.state, "failed")
        self.assertEqual(self.wallet.available_balance, 500.0)
        self.assertEqual(self.wallet.reserved_balance, 0.0)

    def test_dry_run_batch_structurally_blocked_from_processing(self):
        self._topup(500.0)
        batch = self._make_batch(amount=100.0)
        batch.dry_run = True
        batch.action_submit()
        self.assertEqual(batch.state, "ready")
        with self.assertRaises(UserError):
            batch.action_start_processing()

    def test_cancel_only_allowed_before_processing(self):
        self._topup(500.0)
        batch = self._make_batch(amount=100.0)
        batch.action_submit()
        batch.action_start_processing()
        with self.assertRaises(UserError):
            batch.action_cancel()

    def test_invalid_line_isolated_does_not_block_batch(self):
        self._topup(500.0)
        batch = self._make_batch(amount=100.0, msisdn="254700000099")
        self.env["oa.disbursement.line"].create(
            {
                "batch_id": batch.id,
                "msisdn": "not-a-number",
                "product_id": self.product.id,
                "requested_amount": 100.0,
                "request_currency_id": self.currency_kes.id,
                "fx_rate_locked": 1.0,
                "idempotency_key": "bad-row",
            }
        )
        batch.action_submit()
        self.assertEqual(batch.state, "ready")
        states = batch.line_ids.mapped("state")
        self.assertIn("invalid", states)
        self.assertIn("draft", states)
