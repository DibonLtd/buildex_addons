from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestNotificationTemplates(OaAirtimeTestCommon):
    """These only check that each template renders without raising — they don't assert delivery, since
    no outgoing mail server exists in a test environment."""

    def _render(self, template, res_id, fields):
        return template._generate_template([res_id], fields)[res_id]

    def test_new_member_template_renders(self):
        user = self.env["res.users"].create(
            {
                "name": "Portal Agent",
                "login": "portal-agent@example.com",
                "email": "portal-agent@example.com",
                "groups_id": [(6, 0, [self.env.ref("base.group_portal").id])],
            }
        )
        member = self.env["oa.organization.member"].create(
            {"organization_id": self.organization.id, "user_id": user.id, "role": "agent"}
        )
        template = self.env.ref("oa_airtime.mail_template_oa_new_member")
        rendered = self._render(template, member.id, ["subject", "body_html", "email_to"])
        self.assertIn(self.organization.name, rendered["subject"])
        self.assertEqual(rendered["email_to"], user.email)

    def test_batch_completed_template_renders(self):
        batch = self._make_batch(amount=10.0)
        template = self.env.ref("oa_airtime.mail_template_oa_batch_completed")
        rendered = self._render(template, batch.id, ["subject", "body_html"])
        self.assertIn(batch.name, rendered["subject"])

    def test_batch_failed_template_renders(self):
        batch = self._make_batch(amount=10.0)
        template = self.env.ref("oa_airtime.mail_template_oa_batch_failed")
        rendered = self._render(template, batch.id, ["subject", "body_html"])
        self.assertIn(batch.name, rendered["subject"])

    def test_topup_templates_render_with_no_org_admin_configured(self):
        topup = self.env["oa.wallet.topup"].create(
            {
                "organization_id": self.organization.id,
                "amount": 100.0,
                "currency_id": self.currency_kes.id,
                "payment_reference": "SJK4XY2ABC",
            }
        )
        for template_xmlid in (
            "oa_airtime.mail_template_oa_topup_requested",
            "oa_airtime.mail_template_oa_topup_succeeded",
            "oa_airtime.mail_template_oa_topup_failed",
        ):
            template = self.env.ref(template_xmlid)
            rendered = self._render(template, topup.id, ["subject", "body_html", "email_to"])
            self.assertIn("100", rendered["subject"])

    def test_approval_templates_render_with_no_approvers_configured(self):
        batch = self._make_batch(amount=10.0)
        for template_xmlid in (
            "oa_airtime.mail_template_oa_batch_awaiting_approval",
            "oa_airtime.mail_template_oa_batch_rejected",
        ):
            template = self.env.ref(template_xmlid)
            rendered = self._render(template, batch.id, ["subject", "body_html", "email_to"])
            self.assertIn(batch.name, rendered["subject"])

    def test_reconciliation_mismatch_template_renders(self):
        self._topup(500.0)
        batch = self._make_batch(amount=50.0)
        line = batch.line_ids[0]
        line._action_reserve()
        line._action_fail()
        mismatch = self.env["oa.reconciliation.mismatch"].create(
            {
                "line_id": line.id,
                "mismatch_type": "failed_statement_success",
                "resolution_state": "manual_review",
                "amount_at_risk": 50.0,
            }
        )
        template = self.env.ref("oa_airtime.mail_template_oa_reconciliation_mismatch")
        rendered = self._render(template, mismatch.id, ["subject", "body_html"])
        self.assertIn("manual review", rendered["subject"])
