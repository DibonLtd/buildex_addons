from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestTopupRequests(OaAirtimeTestCommon):
    """Clients request units quoting a payment reference; only a super admin's approval credits them."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.super_admin = cls.env["res.users"].create(
            {
                "name": "Top-up Admin",
                "login": "topup-admin@example.com",
                "email": "topup-admin@example.com",
                "groups_id": [(6, 0, [cls.env.ref("oa_airtime.group_oa_super_admin").id])],
            }
        )
        cls.agent = cls.env["res.users"].create(
            {
                "name": "Top-up Agent",
                "login": "topup-agent@example.com",
                "email": "topup-agent@example.com",
                "groups_id": [(6, 0, [cls.env.ref("oa_airtime.group_oa_portal_operator").id])],
            }
        )

    def _request(self, amount=1000.0, payment_reference="SJK4XY2ABC"):
        return self.env["oa.wallet.topup"]._request(
            self.organization, amount, self.currency_kes, payment_reference, user=self.agent
        )

    def test_request_adds_nothing_until_approved(self):
        topup = self._request()
        self.assertEqual(topup.state, "pending")
        self.assertEqual(topup.requested_by_id, self.agent)
        self.assertEqual(self.wallet.available_balance, 0.0)

    def test_super_admin_approval_credits_wallet_once(self):
        topup = self._request()
        topup.with_user(self.super_admin).action_approve()
        self.assertEqual(topup.state, "approved")
        self.assertEqual(topup.decided_by_id, self.super_admin)
        self.assertEqual(self.wallet.available_balance, 1000.0)
        with self.assertRaises(UserError):
            topup.with_user(self.super_admin).action_approve()
        self.assertEqual(self.wallet.available_balance, 1000.0)

    def test_non_super_admin_cannot_approve(self):
        topup = self._request()
        with self.assertRaises(UserError):
            topup.with_user(self.agent).action_approve()
        self.assertEqual(self.wallet.available_balance, 0.0)

    def test_reject_needs_reason_and_adds_nothing(self):
        topup = self._request()
        with self.assertRaises(UserError):
            topup.with_user(self.super_admin).action_reject()
        topup.rejection_reason = "Payment not received"
        topup.with_user(self.super_admin).action_reject()
        self.assertEqual(topup.state, "rejected")
        self.assertEqual(self.wallet.available_balance, 0.0)

    def test_payment_reference_is_required(self):
        with self.assertRaises(UserError):
            self._request(payment_reference="  ")

    def test_same_payment_reference_cannot_back_two_requests(self):
        self._request(payment_reference="SJK4XY2ABC")
        with self.assertRaises(UserError):
            self._request(payment_reference="sjk4xy2abc")

    def test_rejected_reference_can_be_resubmitted(self):
        topup = self._request(payment_reference="SJK4XY2ABC")
        topup.rejection_reason = "Wrong amount"
        topup.with_user(self.super_admin).action_reject()
        self.assertTrue(self._request(payment_reference="SJK4XY2ABC"))
