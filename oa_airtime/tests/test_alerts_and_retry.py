from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestLowBalanceAlert(OaAirtimeTestCommon):
    def _alert_mails(self):
        return self.env["mail.mail"].search([("subject", "=", f"{self.organization.name}: wallet balance is low")])

    def _spend(self, amount, msisdn):
        batch = self._make_batch(amount=amount, msisdn=msisdn)
        batch.line_ids._action_reserve()
        return batch

    def test_alerts_once_per_dip_and_rearms_after_top_up(self):
        self.organization.low_balance_threshold = 100.0
        self._topup(500.0)
        self.assertFalse(self.organization.low_balance_alerted)

        self._spend(450.0, "254700000001")
        self.assertTrue(self.organization.low_balance_alerted)
        self.assertEqual(len(self._alert_mails()), 1)

        self._spend(10.0, "254700000002")
        self.assertEqual(len(self._alert_mails()), 1, "still below — no second email")

        self._topup(1000.0)
        self.assertFalse(self.organization.low_balance_alerted)
        self._spend(1000.0, "254700000003")
        self.assertEqual(len(self._alert_mails()), 2, "a new dip after a top-up alerts again")

    def test_no_alert_when_threshold_is_off(self):
        self._topup(10.0)
        self._spend(10.0, "254700000001")
        self.assertFalse(self.organization.low_balance_alerted)
        self.assertFalse(self._alert_mails())

    def test_parse_aggregator_balance(self):
        parse = self.env["oa.telco.credential"]._parse_balance
        self.assertEqual(parse("KES 1,234.5000"), 1234.5)
        self.assertEqual(parse("KES 0.0000"), 0.0)
        self.assertIsNone(parse("unavailable"))


@tagged("post_install", "-at_install", "oa_airtime")
class TestRetryFailedLines(OaAirtimeTestCommon):
    def _finished_batch_with_one_failure(self):
        self._topup(1000.0)
        batch = self.env["oa.disbursement.batch"].create(
            {"organization_id": self.organization.id, "source": "manual_bulk_csv"}
        )
        for msisdn in ("254700000001", "254700000002"):
            self.env["oa.disbursement.line"].create(
                {
                    "batch_id": batch.id,
                    "msisdn": msisdn,
                    "product_id": self.product.id,
                    "requested_amount": 50.0,
                    "request_currency_id": self.currency_kes.id,
                    "idempotency_key": f"retry-test:{batch.id}:{msisdn}",
                }
            )
        batch.action_submit()
        batch.action_start_processing()
        ok_line, bad_line = batch.line_ids
        ok_line._action_reserve()
        ok_line._action_settle_success()
        bad_line._action_reserve()
        bad_line._action_fail(error_code="X", error_message="Number not reachable")
        self.assertEqual(batch.state, "completed_with_errors")
        return batch, bad_line

    def test_retry_resends_only_the_failed_numbers_once(self):
        batch, bad_line = self._finished_batch_with_one_failure()
        self.assertTrue(batch._can_retry_failed())

        retry = batch._create_retry_batch(self.env.user)
        self.assertEqual(retry.source, "retry")
        self.assertEqual(retry.retry_of_id, batch)
        self.assertEqual(retry.line_ids.mapped("msisdn"), ["254700000002"])
        self.assertEqual(retry.state, "processing")

        self.assertEqual(batch._create_retry_batch(self.env.user), retry, "a second click returns the same retry")
        self.assertFalse(batch._can_retry_failed())
        with self.assertRaises(UserError):
            bad_line.action_requeue()

    def test_retry_follows_approval(self):
        batch, _bad_line = self._finished_batch_with_one_failure()
        self.organization.approval_required = True
        retry = batch._create_retry_batch(self.env.user)
        self.assertEqual(retry.state, "pending_approval")

    def test_nothing_to_retry_on_a_clean_batch(self):
        self._topup(100.0)
        batch = self._make_batch(amount=50.0)
        batch.action_submit()
        batch.action_start_processing()
        batch.line_ids._action_reserve()
        batch.line_ids._action_settle_success()
        self.assertFalse(batch._can_retry_failed())
        with self.assertRaises(UserError):
            batch._create_retry_batch(self.env.user)
