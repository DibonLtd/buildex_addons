from odoo import api, fields, models
from odoo.exceptions import UserError

from .oa_notification import send_oa_notification


class OaWalletTopup(models.Model):
    """A client's request for more units. Clients pay Dibon outside the platform (M-Pesa, bank transfer)
    and quote that payment's reference here; nothing is credited until a super admin has checked the
    payment arrived and approved the request. Approval posts the same `_post_ledger_move()` as every
    other money movement."""

    _name = "oa.wallet.topup"
    _description = "Organization wallet top-up request"
    _inherit = ["mail.thread"]
    _order = "id desc"

    organization_id = fields.Many2one("oa.organization", required=True, index=True, tracking=True)
    idempotency_key_id = fields.Many2one("oa.idempotency.key")
    amount = fields.Monetary(currency_field="currency_id", required=True, tracking=True)
    currency_id = fields.Many2one("res.currency", required=True)
    reference = fields.Char(readonly=True, copy=False)
    payment_reference = fields.Char(
        tracking=True, help="The client's proof of payment, e.g. an M-Pesa code or bank transfer reference."
    )
    note = fields.Text()
    requested_by_id = fields.Many2one("res.users", default=lambda self: self.env.user, readonly=True)
    state = fields.Selection(
        [("pending", "Awaiting Approval"), ("approved", "Approved"), ("rejected", "Rejected")],
        required=True,
        default="pending",
        tracking=True,
    )
    decided_by_id = fields.Many2one("res.users", readonly=True, copy=False)
    decided_at = fields.Datetime(readonly=True, copy=False)
    rejection_reason = fields.Text(copy=False)
    ledger_move_id = fields.Many2one("oa.ledger.move", readonly=True)
    super_admin_email_to = fields.Char(
        compute="_compute_super_admin_email_to", groups="oa_airtime.group_oa_super_admin"
    )

    _sql_constraints = [
        ('reference_uniq', 'unique(reference)', 'Duplicate top-up reference.'),
        ('idempotency_key_uniq', 'unique(idempotency_key_id)', 'This idempotency key is already attached to another top-up.'),
    ]

    _PORTAL_STATUS = {
        "pending": ("Awaiting Approval", "yellow"),
        "approved": ("Added", "green"),
        "rejected": ("Rejected", "red"),
    }

    def _compute_super_admin_email_to(self):
        admins = self.env["res.users"].sudo()._oa_super_admins()
        email_to = ",".join(email for email in admins.mapped("email") if email)
        for topup in self:
            topup.super_admin_email_to = email_to

    def _oa_portal_status(self):
        self.ensure_one()
        return self._PORTAL_STATUS.get(self.state, (self.state, "gray"))

    @api.model_create_multi
    def create(self, vals_list):
        topups = super().create(vals_list)
        for topup in topups:
            topup.reference = f"oa-topup-{topup.id}"
        return topups

    @api.model
    def _request(self, organization, amount, currency, payment_reference, note=None, user=None,
                 idempotency_key_id=None):
        """Portal and API entry point. The same payment reference can't back two live requests — that's
        the one mistake (or trick) that would credit a single payment twice."""
        if currency.compare_amounts(amount, 0) <= 0:
            raise UserError("Enter an amount greater than 0.")
        payment_reference = (payment_reference or "").strip()
        if not payment_reference:
            raise UserError("Enter the payment reference (e.g. the M-Pesa code) for this top-up.")
        if self.sudo().search_count(
            [("payment_reference", "=ilike", payment_reference), ("state", "in", ("pending", "approved"))]
        ):
            raise UserError(f"Payment reference {payment_reference} has already been used for a top-up.")
        topup = self.create(
            {
                "organization_id": organization.id,
                "amount": amount,
                "currency_id": currency.id,
                "payment_reference": payment_reference,
                "note": note or False,
                "requested_by_id": (user or self.env.user).id,
                "idempotency_key_id": idempotency_key_id,
            }
        )
        send_oa_notification(self.env, "oa_airtime.mail_template_oa_topup_requested", topup)
        return topup

    def _check_can_decide(self):
        if not self.env.user.has_group("oa_airtime.group_oa_super_admin"):
            raise UserError("Only a super admin can approve or reject top-ups.")
        # Row lock + fresh read: two admins clicking Approve at once must not credit the wallet twice.
        self.env.cr.execute("SELECT id FROM oa_wallet_topup WHERE id IN %s FOR UPDATE", (tuple(self.ids),))
        self.invalidate_recordset(["state"])
        for topup in self:
            if topup.state != "pending":
                raise UserError(f"Top-up {topup.reference} has already been {topup.state}.")

    def action_approve(self):
        self._check_can_decide()
        self._credit_wallet()

    def _credit_wallet(self):
        """Credits each pending top-up's wallet and marks it approved. Callers check who may do this and
        hold the row lock: a super admin via action_approve, or a payment provider that has confirmed
        the money arrived."""
        for topup in self:
            move = topup.organization_id.wallet_id._post_ledger_move(
                "topup",
                [
                    {
                        "bucket": "platform_float",
                        "direction": "debit",
                        "amount": topup.amount,
                        "currency_id": topup.currency_id.id,
                    },
                    {
                        "bucket": "org_available",
                        "direction": "credit",
                        "amount": topup.amount,
                        "currency_id": topup.currency_id.id,
                    },
                ],
                reference=f"wallet_topup:{topup.id}:{topup.payment_reference}",
            )
            topup.write(
                {
                    "state": "approved",
                    "ledger_move_id": move.id,
                    "decided_by_id": self.env.user.id,
                    "decided_at": fields.Datetime.now(),
                }
            )
            send_oa_notification(self.env, "oa_airtime.mail_template_oa_topup_succeeded", topup)

    def action_reject(self):
        self._check_can_decide()
        for topup in self:
            if not topup.rejection_reason:
                raise UserError("Enter a rejection reason first, so the client knows why.")
            topup.write(
                {"state": "rejected", "decided_by_id": self.env.user.id, "decided_at": fields.Datetime.now()}
            )
            send_oa_notification(self.env, "oa_airtime.mail_template_oa_topup_failed", topup)


class ResUsers(models.Model):
    _inherit = "res.users"

    @api.model
    def _oa_super_admins(self):
        group = self.env.ref("oa_airtime.group_oa_super_admin")
        return self.search([("groups_id", "in", group.id), ("share", "=", False)])
