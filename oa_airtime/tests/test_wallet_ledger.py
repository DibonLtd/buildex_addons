from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestWalletLedger(OaAirtimeTestCommon):
    def test_topup_credits_available_balance(self):
        self._topup(500.0)
        self.assertEqual(self.wallet.available_balance, 500.0)
        self.assertEqual(self.wallet.reserved_balance, 0.0)

    def test_ledger_move_is_append_only(self):
        move = self._topup(100.0)
        with self.assertRaises(UserError):
            move.write({"reference": "tampered"})
        with self.assertRaises(UserError):
            move.unlink()
        with self.assertRaises(UserError):
            move.entry_ids[0].write({"amount": 999.0})
        with self.assertRaises(UserError):
            move.entry_ids[0].unlink()

    def test_unbalanced_move_is_rejected(self):
        with self.assertRaises(UserError):
            self.env["oa.ledger.move"].create(
                {
                    "organization_id": self.organization.id,
                    "move_type": "adjustment",
                    "entry_ids": [
                        (
                            0,
                            0,
                            {
                                "bucket": "org_available",
                                "direction": "credit",
                                "amount": 100.0,
                                "currency_id": self.currency_kes.id,
                            },
                        )
                    ],
                }
            )

    def test_reserve_beyond_available_balance_is_rejected(self):
        self._topup(50.0)
        with self.assertRaises(UserError):
            self.wallet._post_ledger_move(
                "reserve",
                [
                    {
                        "bucket": "org_available",
                        "direction": "debit",
                        "amount": 100.0,
                        "currency_id": self.currency_kes.id,
                    },
                    {
                        "bucket": "org_reserved",
                        "direction": "credit",
                        "amount": 100.0,
                        "currency_id": self.currency_kes.id,
                    },
                ],
            )
        self.assertEqual(self.wallet.available_balance, 50.0)

    def test_reserve_then_settle_moves_funds_through_reserved_bucket(self):
        self._topup(200.0)
        batch = self._make_batch(amount=100.0)
        line = batch.line_ids[0]
        line._action_reserve()
        self.assertEqual(self.wallet.available_balance, 100.0)
        self.assertEqual(self.wallet.reserved_balance, 100.0)
        line._action_settle_success()
        self.assertEqual(line.state, "success")
        self.assertEqual(self.wallet.reserved_balance, 0.0)
        self.assertEqual(self.wallet.available_balance, 100.0)

    def test_failed_line_refunds_reservation_immediately(self):
        self._topup(200.0)
        batch = self._make_batch(amount=100.0)
        line = batch.line_ids[0]
        line._action_reserve()
        line._action_fail(error_code="declined", error_message="Declined by aggregator")
        self.assertEqual(line.state, "failed")
        self.assertEqual(self.wallet.reserved_balance, 0.0)
        self.assertEqual(self.wallet.available_balance, 200.0)

    def test_requeue_only_allowed_from_failed(self):
        self._topup(200.0)
        batch = self._make_batch(amount=100.0)
        line = batch.line_ids[0]
        with self.assertRaises(UserError):
            line.action_requeue()
        line._action_reserve()
        line._action_fail()
        line.action_requeue()
        self.assertEqual(line.state, "pending")

    def test_manual_topup_wizard_credits_wallet(self):
        wizard = self.env["oa.wallet.manual.topup.wizard"].create(
            {"wallet_id": self.wallet.id, "amount": 300.0, "reason": "Bank transfer ref #1"}
        )
        wizard.action_confirm()
        self.assertEqual(self.wallet.available_balance, 300.0)
        move = self.env["oa.ledger.move"].search(
            [("organization_id", "=", self.organization.id)], order="id desc", limit=1
        )
        self.assertIn("manual_admin_topup", move.reference)
        self.assertIn("Bank transfer ref #1", move.reference)

    def test_manual_topup_wizard_rejects_non_positive_amount(self):
        wizard = self.env["oa.wallet.manual.topup.wizard"].create(
            {"wallet_id": self.wallet.id, "amount": 0.0}
        )
        with self.assertRaises(UserError):
            wizard.action_confirm()
