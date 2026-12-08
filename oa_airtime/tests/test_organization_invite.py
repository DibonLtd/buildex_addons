from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestOrganizationInvite(OaAirtimeTestCommon):
    """`_invite()` is the shared path behind both the backend "Invite Member" wizard and the portal's
    self-service /my/team page — it must find-or-create a portal user via Odoo's own `portal.wizard`
    (the same mechanism as Contacts' "Grant Portal Access" button) and only then add the member row."""

    def test_invite_creates_portal_user_and_member(self):
        member = self.env["oa.organization.member"]._invite(
            self.organization, "Jane Doe", "jane.doe@example.com", "agent"
        )
        self.assertEqual(member.organization_id, self.organization)
        self.assertEqual(member.role, "agent")
        self.assertEqual(member.user_id.partner_id.email, "jane.doe@example.com")
        self.assertIn(self.env.ref("base.group_portal"), member.user_id.groups_id)

    def test_invite_reuses_existing_internal_user_instead_of_creating_one(self):
        existing_user = self.env["res.users"].create(
            {
                "name": "Existing User",
                "login": "existing@example.com",
                "email": "existing@example.com",
                "groups_id": [(6, 0, [self.env.ref("base.group_user").id])],
            }
        )
        member = self.env["oa.organization.member"]._invite(
            self.organization, None, "existing@example.com", "finance"
        )
        self.assertEqual(member.user_id, existing_user)

    def test_invite_again_resends_to_unactivated_portal_user_without_duplicating(self):
        """Regression test: inviting the same not-yet-activated portal user a second time (e.g. to a
        second organization) must resend the signup email via action_invite_again(), not just silently
        reuse the account with no way for them to ever set a password."""
        other_org = self.env["oa.organization"].create(
            {
                "name": "Other Org",
                "code": "OTHERORG",
                "partner_id": self.partner.id,
                "currency_id": self.currency_kes.id,
            }
        )
        member1 = self.env["oa.organization.member"]._invite(
            other_org, "Repeat User", "repeat@example.com", "agent"
        )
        user_count_before = self.env["res.users"].search_count([("login", "=", "repeat@example.com")])

        member2 = self.env["oa.organization.member"]._invite(
            self.organization, "Repeat User", "repeat@example.com", "agent"
        )

        self.assertEqual(member1.user_id, member2.user_id)
        self.assertEqual(
            self.env["res.users"].search_count([("login", "=", "repeat@example.com")]),
            user_count_before,
        )

    def test_invite_rejects_duplicate_membership(self):
        self.env["oa.organization.member"]._invite(
            self.organization, "Jane Doe", "jane2@example.com", "agent"
        )
        with self.assertRaises(UserError):
            self.env["oa.organization.member"]._invite(
                self.organization, "Jane Doe", "jane2@example.com", "finance"
            )

    def test_invite_org_admin_without_2fa_is_rejected(self):
        with self.assertRaises(UserError):
            self.env["oa.organization.member"]._invite(
                self.organization, "Jane Admin", "jane.admin@example.com", "org_admin"
            )

    def test_invite_invalid_email_is_rejected(self):
        with self.assertRaises(UserError):
            self.env["oa.organization.member"]._invite(
                self.organization, "Bad Email", "not-an-email", "agent"
            )


@tagged("post_install", "-at_install", "oa_airtime")
class TestOrganizationWallet(OaAirtimeTestCommon):
    def test_new_organization_gets_a_wallet(self):
        """Regression test: an organization made from the backend form had no wallet, so its portal
        /my/wallet page crashed (`Expected singleton: res.currency()`)."""
        org = self.env["oa.organization"].create(
            {
                "name": "Walletless Org",
                "code": "NOWALLET",
                "partner_id": self.partner.id,
                "currency_id": self.currency_kes.id,
            }
        )
        self.assertEqual(len(org.wallet_id), 1)
        self.assertEqual(org.wallet_id.currency_id, self.currency_kes)

    def test_ensure_all_wallets_backfills_without_duplicating(self):
        org = self.env["oa.organization"].create(
            {
                "name": "Backfill Org",
                "code": "BACKFILL",
                "partner_id": self.partner.id,
                "currency_id": self.currency_kes.id,
            }
        )
        org.wallet_id.unlink()
        self.env["oa.organization"]._ensure_all_wallets()
        self.assertEqual(len(org.wallet_id), 1)
        self.assertEqual(len(self.organization.wallet_id), 1)
