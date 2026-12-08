from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestApprovals(OaAirtimeTestCommon):
    """Each organization approves its own sends in the portal; super admins can approve any; nobody
    approves their own."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.organization.approval_required = True
        portal_group = cls.env.ref("oa_airtime.group_oa_portal_operator")
        cls.requester = cls._make_user("Requester", "requester@example.com", portal_group)
        cls.approver = cls._make_user("Approver", "approver@example.com", portal_group)
        cls.plain_agent = cls._make_user("Plain Agent", "plain-agent@example.com", portal_group)
        cls.super_admin = cls._make_user(
            "Super Admin", "super-admin@example.com", cls.env.ref("oa_airtime.group_oa_super_admin")
        )
        for user, is_approver in ((cls.requester, True), (cls.approver, True), (cls.plain_agent, False)):
            cls.env["oa.organization.member"].create(
                {
                    "organization_id": cls.organization.id,
                    "user_id": user.id,
                    "role": "agent",
                    "is_approver": is_approver,
                }
            )
        partner = cls.env["res.partner"].create({"name": "Other Org Partner"})
        cls.other_org = cls.env["oa.organization"].create(
            {"name": "Other Org", "code": "OTHERORG", "partner_id": partner.id, "currency_id": cls.currency_kes.id}
        )
        cls.other_approver = cls._make_user("Other Approver", "other-approver@example.com", portal_group)
        cls.env["oa.organization.member"].create(
            {
                "organization_id": cls.other_org.id,
                "user_id": cls.other_approver.id,
                "role": "agent",
                "is_approver": True,
            }
        )

    @classmethod
    def _make_user(cls, name, login, group):
        return cls.env["res.users"].create(
            {"name": name, "login": login, "email": login, "groups_id": [(6, 0, [group.id])]}
        )

    def _submitted_batch(self, amount=100.0):
        self._topup(1000.0)
        batch = self._make_batch(amount=amount)
        batch.requested_by_id = self.requester
        batch.action_submit()
        return batch

    def test_send_waits_for_approval_and_moves_no_money(self):
        batch = self._submitted_batch()
        self.assertEqual(batch.state, "pending_approval")
        self.assertEqual(self.wallet.available_balance, 1000.0)
        self.assertEqual(batch.line_ids.state, "draft")

    def test_org_approver_approves_and_sending_starts(self):
        batch = self._submitted_batch()
        batch._approve_by(self.approver)
        self.assertEqual(batch.state, "processing")
        self.assertEqual(batch.approved_by_id, self.approver)
        self.assertEqual(batch.line_ids.state, "pending")

    def test_requester_cannot_approve_own_send_even_as_approver(self):
        batch = self._submitted_batch()
        with self.assertRaises(UserError):
            batch._approve_by(self.requester)
        self.assertEqual(batch.state, "pending_approval")

    def test_member_who_is_not_an_approver_cannot_approve(self):
        batch = self._submitted_batch()
        with self.assertRaises(UserError):
            batch._approve_by(self.plain_agent)

    def test_another_orgs_approver_cannot_approve(self):
        batch = self._submitted_batch()
        with self.assertRaises(UserError):
            batch._approve_by(self.other_approver)

    def test_super_admin_can_approve_any_org(self):
        batch = self._submitted_batch()
        batch._approve_by(self.super_admin)
        self.assertEqual(batch.state, "processing")

    def test_reject_records_reason_and_leaves_wallet_untouched(self):
        batch = self._submitted_batch()
        batch._reject_by(self.approver, "Wrong number")
        self.assertEqual(batch.state, "rejected")
        self.assertEqual(batch.rejected_by_id, self.approver)
        self.assertEqual(batch.rejection_reason, "Wrong number")
        self.assertEqual(self.wallet.available_balance, 1000.0)

    def test_decided_send_cannot_be_decided_again(self):
        batch = self._submitted_batch()
        batch._reject_by(self.approver, "No")
        with self.assertRaises(UserError):
            batch._approve_by(self.super_admin)

    def test_send_below_threshold_skips_approval(self):
        self.organization.approval_min_amount = 500.0
        batch = self._submitted_batch(amount=100.0)
        self.assertEqual(batch.state, "ready")

    def test_dry_run_skips_approval(self):
        self._topup(1000.0)
        batch = self._make_batch(amount=100.0)
        batch.dry_run = True
        batch.action_submit()
        self.assertEqual(batch.state, "ready")

    def test_approval_email_goes_to_other_approvers_not_the_requester(self):
        batch = self._submitted_batch()
        self.assertEqual(batch.approval_email_to, "approver@example.com")

    def test_approval_email_falls_back_to_super_admins_when_org_has_no_other_approver(self):
        self.organization.member_ids.filtered(lambda m: m.user_id == self.approver).is_approver = False
        batch = self._submitted_batch()
        self.assertIn("super-admin@example.com", batch.approval_email_to)
