from unittest.mock import patch

from odoo.tests import tagged

from odoo.addons.oa_airtime.models.oa_disbursement import OaInsufficientFunds
from odoo.addons.oa_airtime.models.oa_telco_adapter import OaTelcoAdapter

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestInsufficientFunds(OaAirtimeTestCommon):
    def test_submit_refuses_a_send_the_wallet_cant_cover(self):
        self._topup(50.0)
        batch = self._make_batch(amount=100.0)
        with self.assertRaises(OaInsufficientFunds) as caught:
            batch.action_submit()
        self.assertEqual(caught.exception.needed, 100.0)
        self.assertEqual(caught.exception.available, 50.0)
        self.assertIn("needs 100.00 KES", caught.exception.args[0])

    def test_sends_already_queued_count_against_the_balance(self):
        """Money is only reserved at dispatch, so a queued send must still hold its share."""
        self._topup(150.0)
        first = self._make_batch(amount=100.0)
        first.action_submit()
        first.action_start_processing()
        second = self._make_batch(amount=100.0, msisdn="254700000098")
        with self.assertRaises(OaInsufficientFunds) as caught:
            second.action_submit()
        self.assertEqual(caught.exception.available, 50.0)

    def test_dry_run_is_never_blocked(self):
        batch = self._make_batch(amount=100.0)
        batch.dry_run = True
        batch.action_submit()
        self.assertEqual(batch.state, "ready")

    def test_approval_is_refused_when_the_balance_dropped(self):
        self.organization.approval_required = True
        self._topup(100.0)
        requester = self.env["res.users"].create({"name": "Requester", "login": "oa_requester"})
        approver = self.env["res.users"].create(
            {
                "name": "Approver",
                "login": "oa_approver",
                "groups_id": [(4, self.env.ref("oa_airtime.group_oa_super_admin").id)],
            }
        )
        batch = self._make_batch(amount=100.0)
        batch.requested_by_id = requester
        batch.action_submit()
        self.assertEqual(batch.state, "pending_approval")
        # Another send goes out while this one waits for its approver.
        self.organization.approval_required = False
        other = self._make_batch(amount=60.0, msisdn="254700000097")
        other.action_submit()
        other.action_start_processing()
        with self.assertRaises(OaInsufficientFunds):
            batch._approve_by(approver)
        self.assertEqual(batch.state, "pending_approval")
        self.assertFalse(batch.approved_by_id)

    def test_dispatch_fails_only_the_line_it_cant_cover(self):
        """The last line of defence: an unaffordable line fails on its own instead of breaking the run
        (which would retry, and block, every other send each minute)."""
        self._topup(100.0)
        aggregator = self.env["oa.telco.aggregator"].create(
            {"name": "Fake", "code": "FAKE", "adapter_model": "oa.telco.adapter"}
        )
        credential = self.env["oa.telco.credential"].create({"aggregator_id": aggregator.id})
        affordable = self._make_batch(amount=100.0)
        affordable.action_submit()
        affordable.action_start_processing()
        # Queued without the up-front check, as if the balance changed after it was accepted.
        unaffordable = self._make_batch(amount=100.0, msisdn="254700000098")
        unaffordable.line_ids.write({"state": "pending"})
        unaffordable.state = "processing"

        sent = []

        def fake_send(adapter, credential, lines, idempotency_keys):
            sent.extend(lines.ids)
            return {line.id: {"outcome": "success"} for line in lines}

        lines = affordable.line_ids | unaffordable.line_ids
        with patch.object(OaTelcoAdapter, "send", fake_send):
            self.env["oa.disbursement.dispatcher"]._dispatch_group(credential, lines)

        self.assertEqual(sent, affordable.line_ids.ids)
        self.assertEqual(affordable.line_ids.state, "success")
        self.assertEqual(unaffordable.line_ids.state, "failed")
        self.assertEqual(unaffordable.line_ids.error_code, "insufficient_funds")
        self.assertEqual(self.wallet.available_balance, 0.0)
