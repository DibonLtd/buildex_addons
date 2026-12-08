from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import email_normalize

from .oa_notification import send_oa_notification


class OaOrganization(models.Model):
    _name = "oa.organization"
    _description = "Airtime Disbursement Organization (tenant)"
    _inherit = ["mail.thread", "mail.activity.mixin"]

    name = fields.Char(required=True, tracking=True)
    code = fields.Char(required=True, index=True, tracking=True)
    partner_id = fields.Many2one("res.partner", required=True, tracking=True)
    currency_id = fields.Many2one("res.currency", required=True, tracking=True)
    kyc_state = fields.Selection(
        [("pending", "Pending"), ("verified", "Verified"), ("rejected", "Rejected")],
        default="pending",
        required=True,
        tracking=True,
    )
    active = fields.Boolean(default=True)

    member_ids = fields.One2many("oa.organization.member", "organization_id")
    wallet_id = fields.One2many("oa.wallet", "organization_id")
    approval_required = fields.Boolean(
        default=True,
        tracking=True,
        help="Sends need a second person's approval before any airtime goes out: one of this "
        "organization's approvers, or a super admin.",
    )
    approval_min_amount = fields.Monetary(
        currency_field="currency_id",
        default=0.0,
        tracking=True,
        help="Only sends of at least this total need approval. 0 means every send does.",
    )
    low_balance_threshold = fields.Monetary(
        currency_field="currency_id",
        default=0.0,
        tracking=True,
        help="Email the Org Admins and Finance members when the available balance drops below this. "
        "0 turns the alert off.",
    )
    low_balance_alerted = fields.Boolean(
        readonly=True,
        copy=False,
        help="Set when the low-balance email goes out and cleared once the balance is back at or above "
        "the threshold, so each dip sends one email rather than one per send.",
    )
    low_balance_email_to = fields.Char(
        compute="_compute_low_balance_email_to", groups="oa_airtime.group_oa_super_admin"
    )

    _sql_constraints = [
        ('code_uniq', 'unique(code)', 'An organization with this code already exists.'),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        organizations = super().create(vals_list)
        organizations._ensure_wallet()
        return organizations

    def _ensure_wallet(self):
        """Every organization needs exactly one wallet — the portal, top-ups and sends all read
        organization.wallet_id and break on an empty one."""
        missing = self.filtered(lambda org: not org.wallet_id)
        if missing:
            self.env["oa.wallet"].sudo().create([{"organization_id": org.id} for org in missing])

    @api.model
    def _ensure_all_wallets(self):
        """Run on install/update: backfills a wallet for organizations created before wallets were
        made automatically."""
        self.sudo().with_context(active_test=False).search([])._ensure_wallet()

    def _needs_approval(self, amount):
        self.ensure_one()
        return self.approval_required and self.currency_id.compare_amounts(amount, self.approval_min_amount) >= 0

    def _approvers(self):
        self.ensure_one()
        return self.member_ids.filtered("is_approver").mapped("user_id")

    def _compute_low_balance_email_to(self):
        """Org Admins and Finance members — the people who can arrange a top-up. Every member when the
        organization has neither, so the alert always reaches somebody."""
        for organization in self:
            members = organization.sudo().member_ids
            users = members.filtered(lambda m: m.role in ("org_admin", "finance")).mapped("user_id")
            users = users or members.mapped("user_id")
            organization.low_balance_email_to = ",".join(email for email in users.mapped("email") if email)

    def _check_low_balance(self, available):
        """Called with the new available balance after every ledger move on this organization's wallet.
        Emails once when the balance crosses below the threshold, and re-arms once it is back up."""
        self.ensure_one()
        currency = self.currency_id
        if currency.compare_amounts(self.low_balance_threshold, 0) <= 0:
            below = False
        else:
            below = currency.compare_amounts(available, self.low_balance_threshold) < 0
        if below and not self.low_balance_alerted:
            self.sudo().low_balance_alerted = True
            # Queued, not sent inline: this runs while the wallet row is locked.
            send_oa_notification(self.env, "oa_airtime.mail_template_oa_low_balance", self, force_send=False)
        elif not below and self.low_balance_alerted:
            self.sudo().low_balance_alerted = False

    def action_open_invite_member(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Invite Member",
            "res_model": "oa.organization.member.invite.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_organization_id": self.id},
        }


class OaOrganizationMember(models.Model):
    _name = "oa.organization.member"
    _description = "Membership of a portal user in an Organization"

    organization_id = fields.Many2one("oa.organization", required=True, ondelete="cascade", index=True)
    user_id = fields.Many2one("res.users", required=True, ondelete="cascade", index=True)
    role = fields.Selection(
        [("org_admin", "Org Admin"), ("agent", "Agent"), ("finance", "Finance Auditor")],
        required=True,
    )
    is_approver = fields.Boolean(
        string="Approver", help="Can approve or reject this organization's sends (never their own)."
    )
    daily_send_limit = fields.Monetary(currency_field="currency_id")
    monthly_send_limit = fields.Monetary(currency_field="currency_id")
    per_txn_limit = fields.Monetary(currency_field="currency_id")
    currency_id = fields.Many2one(related="organization_id.currency_id", store=True)

    _sql_constraints = [
        ('org_user_uniq', 'unique(organization_id, user_id)', 'This user is already a member of this organization.'),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        members = super().create(vals_list)
        for member in members:
            send_oa_notification(self.env, "oa_airtime.mail_template_oa_new_member", member)
        return members

    @api.constrains("role", "user_id")
    def _check_org_admin_2fa(self):
        for member in self:
            if member.role == "org_admin" and not member.user_id.totp_enabled:
                raise ValidationError(
                    "Org Admin members must have two-factor authentication enabled before being granted "
                    "the role."
                )

    @api.model
    def _invite(self, organization, name, email, role):
        """Find-or-create a portal user for `email` (reusing Odoo's own `portal.wizard` — the same
        mechanism behind Contacts' "Grant Portal Access" button — so the invitee gets the real,
        secure "set your password" signup email, not a home-grown token), then add them as a member.
        Used by both the backend Invite Member wizard and the portal's self-service /my/team page."""
        email_normalized = email_normalize(email)
        if not email_normalized:
            raise UserError("Enter a valid email address.")

        partner = self.env["res.partner"].sudo().search([("email", "=", email_normalized)], limit=1)
        if not partner:
            partner = self.env["res.partner"].sudo().create(
                {"name": name or email_normalized, "email": email_normalized}
            )

        # Always go through portal.wizard so an email actually gets (re)sent — reusing an existing
        # user_ids match silently, without checking whether that account ever completed signup, was
        # the bug: a leftover/never-activated account from an earlier attempt would get attached as a
        # member with no way to log in and no new email to fix that.
        wizard = self.env["portal.wizard"].sudo().create({"partner_ids": [(6, 0, [partner.id])]})
        wizard_user = wizard.user_ids
        if wizard_user.is_internal:
            # An internal (backend) user can already log in normally — no portal invite needed.
            user = wizard_user.user_id
        elif wizard_user.is_portal:
            wizard_user.action_invite_again()
            user = wizard_user.user_id
        else:
            if wizard_user.email_state == "ko":
                raise UserError("This contact doesn't have a usable email address.")
            if wizard_user.email_state == "exist":
                raise UserError(
                    "A user with this email already exists under a different contact — add them by "
                    "their existing account instead."
                )
            wizard_user.action_grant_access()
            user = wizard_user.user_id

        if role == "org_admin" and not user.totp_enabled:
            raise UserError(
                "New members must enable two-factor authentication before being granted the Org Admin "
                "role. Invite them as Agent first, then promote them once they've logged in and turned "
                "on 2FA."
            )

        if self.sudo().search_count(
            [("organization_id", "=", organization.id), ("user_id", "=", user.id)]
        ):
            raise UserError(f"{partner.name} is already a member of this organization.")

        return self.sudo().create(
            {"organization_id": organization.id, "user_id": user.id, "role": role}
        )


class OaOrganizationMemberInviteWizard(models.TransientModel):
    _name = "oa.organization.member.invite.wizard"
    _description = "Invite a new organization member by email"

    organization_id = fields.Many2one("oa.organization", required=True)
    name = fields.Char()
    email = fields.Char(required=True)
    role = fields.Selection(
        [("org_admin", "Org Admin"), ("agent", "Agent"), ("finance", "Finance Auditor")],
        required=True,
        default="agent",
    )

    def action_confirm(self):
        self.ensure_one()
        self.env["oa.organization.member"]._invite(self.organization_id, self.name, self.email, self.role)
        return {"type": "ir.actions.act_window_close"}
