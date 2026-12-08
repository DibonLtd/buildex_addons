import json
import logging
from datetime import timedelta

from odoo import SUPERUSER_ID, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.oa_airtime.models.oa_msisdn import DIAL_CODE, is_valid_msisdn, normalize_msisdn

from . import daraja

_logger = logging.getLogger(__name__)

MIN_AMOUNT = 1
# Safaricom's per-transaction ceiling for Lipa na M-Pesa.
MAX_AMOUNT = 250000
# How long the cron keeps asking Safaricom about a prompt before leaving it for a person to look at.
QUERY_WINDOW = timedelta(days=2)

FAILURE_MESSAGES = {
    "1032": "The M-Pesa prompt was cancelled on the phone.",
    "1037": "The M-Pesa prompt timed out: the phone couldn't be reached or no PIN was entered.",
    "1": "The M-Pesa account didn't have enough money.",
    "2001": "The M-Pesa PIN was wrong.",
    "1019": "The M-Pesa prompt expired before it was paid.",
    "1001": "Another M-Pesa payment was in progress on that phone. Wait a minute and try again.",
}


class OaMpesaPayment(models.Model):
    """One STK Push prompt sent to a client's phone to top up their wallet.

    Daraja callbacks aren't signed, so a callback is only ever a hint: whatever it says, the wallet is
    credited only after Safaricom's own STK Push Query reports the prompt as paid. A cron asks the same
    question for any prompt whose callback never arrived, so a missed or blocked callback delays the
    credit by about a minute instead of losing it."""

    _name = "oa.mpesa.payment"
    _description = "M-Pesa STK Push wallet top-up"
    _inherit = ["mail.thread"]
    _order = "id desc"
    _rec_name = "checkout_request_id"

    organization_id = fields.Many2one("oa.organization", required=True, index=True, readonly=True)
    requested_by_id = fields.Many2one("res.users", readonly=True)
    phone = fields.Char(required=True, readonly=True)
    amount = fields.Monetary(currency_field="currency_id", required=True, readonly=True)
    currency_id = fields.Many2one("res.currency", required=True, readonly=True)
    environment = fields.Selection([("sandbox", "Sandbox"), ("live", "Live")], readonly=True)
    state = fields.Selection(
        [
            ("pending", "Waiting for Payment"),
            ("paid", "Paid"),
            ("failed", "Failed"),
            ("review", "Needs Review"),
        ],
        required=True,
        default="pending",
        tracking=True,
        index=True,
    )
    merchant_request_id = fields.Char(readonly=True)
    checkout_request_id = fields.Char(readonly=True, index=True, copy=False)
    mpesa_receipt = fields.Char(string="M-Pesa Receipt", readonly=True, index=True, copy=False, tracking=True)
    result_code = fields.Char(readonly=True)
    result_desc = fields.Char(string="Result", readonly=True)
    callback_amount = fields.Float(readonly=True, help="The amount Safaricom's callback reported, if any.")
    callback_received_at = fields.Datetime(readonly=True)
    callback_payload = fields.Text(readonly=True)
    last_query_at = fields.Datetime(readonly=True)
    topup_id = fields.Many2one("oa.wallet.topup", readonly=True)

    _sql_constraints = [
        ('checkout_request_uniq', 'unique(checkout_request_id)', 'This M-Pesa prompt is already recorded.'),
    ]

    _PORTAL_STATUS = {
        "pending": ("Waiting for payment", "yellow"),
        "paid": ("Added", "green"),
        "failed": ("Not paid", "red"),
        "review": ("Being checked", "yellow"),
    }

    def _oa_portal_status(self):
        self.ensure_one()
        return self._PORTAL_STATUS.get(self.state, (self.state, "gray"))

    def _failure_message(self):
        self.ensure_one()
        return FAILURE_MESSAGES.get(self.result_code or "") or self.result_desc or "The payment didn't go through."

    @api.model
    def _start(self, organization, phone, amount, user):
        """Sends the PIN prompt to `phone` for a whole-shilling `amount` and records it. Raises UserError
        with a message fit for the client if anything about the request is wrong or M-Pesa refuses it."""
        config = self.env["oa.mpesa.config"]._get_ready()
        if not config:
            raise UserError("Paying with M-Pesa isn't available right now.")
        currency = organization.currency_id
        if currency.name != "KES":
            raise UserError("M-Pesa top-ups are only available for wallets in KES.")
        if amount != int(amount) or not MIN_AMOUNT <= amount <= MAX_AMOUNT:
            raise UserError(f"Enter a whole amount between {MIN_AMOUNT} and {MAX_AMOUNT:,} KES.")
        msisdn = normalize_msisdn(phone)
        if not (is_valid_msisdn(msisdn) and msisdn.startswith(DIAL_CODE)):
            raise UserError("Enter a Safaricom number, e.g. 0712345678.")
        try:
            response = daraja.stk_push(
                config._daraja_settings(),
                msisdn,
                int(amount),
                organization.code or str(organization.id),
                "Wallet topup",
                config._callback_url(),
            )
        except daraja.DarajaError as exc:
            _logger.warning("M-Pesa STK push for organization %s failed: %s", organization.id, exc)
            raise UserError("M-Pesa couldn't send the payment prompt. Check the number and try again.") from exc
        return self.sudo().create(
            {
                "organization_id": organization.id,
                "requested_by_id": user.id,
                "phone": msisdn,
                "amount": int(amount),
                "currency_id": currency.id,
                "environment": config.environment,
                "merchant_request_id": response.get("MerchantRequestID"),
                "checkout_request_id": response["CheckoutRequestID"],
            }
        )

    @api.model
    def _handle_callback(self, payload):
        """Records what Safaricom's callback says, then asks Safaricom directly before acting on it."""
        callback = (payload or {}).get("Body", {}).get("stkCallback") or {}
        checkout_id = callback.get("CheckoutRequestID")
        payment = self.sudo().search([("checkout_request_id", "=", checkout_id)], limit=1) if checkout_id else None
        if not payment:
            _logger.warning("M-Pesa callback for an unknown prompt: %s", str(checkout_id)[:80])
            return
        items = {
            item.get("Name"): item.get("Value")
            for item in (callback.get("CallbackMetadata") or {}).get("Item") or []
            if isinstance(item, dict)
        }
        values = {"callback_received_at": fields.Datetime.now(), "callback_payload": json.dumps(payload)[:5000]}
        receipt = str(items.get("MpesaReceiptNumber") or "").strip()
        if receipt and not payment.mpesa_receipt:
            values["mpesa_receipt"] = receipt
            # Credited earlier by the cron, before the receipt was known: show the client the real code.
            if payment.topup_id and payment.topup_id.payment_reference == payment.checkout_request_id:
                payment.topup_id.sudo().payment_reference = receipt
        try:
            values["callback_amount"] = float(items["Amount"])
        except (KeyError, TypeError, ValueError):
            pass
        payment.write(values)
        payment._settle()

    def _settle(self):
        """Asks Safaricom how each pending prompt ended and acts on the answer."""
        for payment in self.sudo():
            if payment.state != "pending":
                continue
            payment.last_query_at = fields.Datetime.now()
            config = self.env["oa.mpesa.config"]._get()
            try:
                result_code, result_desc = daraja.stk_query(config._daraja_settings(), payment.checkout_request_id)
            except daraja.DarajaStillProcessing:
                continue
            except (daraja.DarajaError, UserError) as exc:
                _logger.warning("M-Pesa query for %s failed: %s", payment.checkout_request_id, exc)
                continue
            payment._apply_result(result_code, result_desc)

    def _lock(self):
        # Callback, cron and the client's status page can all settle the same prompt at once: only the
        # first one through this lock may credit the wallet.
        self.env.cr.execute("SELECT id FROM oa_mpesa_payment WHERE id = %s FOR UPDATE", (self.id,))
        self.invalidate_recordset()

    def _apply_result(self, result_code, result_desc):
        self.ensure_one()
        self._lock()
        if self.state != "pending":
            return
        self.write({"result_code": result_code, "result_desc": (result_desc or "")[:250]})
        if result_code != "0":
            self.state = "failed"
            return
        if self.callback_amount and self.currency_id.compare_amounts(self.callback_amount, self.amount) != 0:
            self.state = "review"
            self.message_post(
                body=f"Safaricom confirmed the payment, but its callback reported {self.callback_amount:,.2f} "
                f"instead of {self.amount:,.2f}. Check the M-Pesa statement, then credit the wallet or not."
            )
            return
        self._credit_wallet()

    def _credit_wallet(self, approver=None):
        """Credits the wallet through the same top-up approval as a manual request. `approver` is the
        super admin who cleared a review; otherwise the system approved it on Safaricom's confirmation."""
        self.ensure_one()
        Topup = self.env["oa.wallet.topup"].with_user(approver or SUPERUSER_ID).sudo()
        topup = Topup.create(
            {
                "organization_id": self.organization_id.id,
                "amount": self.amount,
                "currency_id": self.currency_id.id,
                "payment_reference": self.mpesa_receipt or self.checkout_request_id,
                "note": f"M-Pesa payment from {self.phone}",
                "requested_by_id": self.requested_by_id.id,
                "mpesa_payment_id": self.id,
            }
        )
        topup._credit_wallet()
        self.write({"state": "paid", "topup_id": topup.id})

    def action_check_now(self):
        self._settle()

    def action_credit_after_review(self):
        if not self.env.user.has_group("oa_airtime.group_oa_super_admin"):
            raise UserError("Only a super admin can credit a payment under review.")
        for payment in self:
            payment._lock()
            if payment.state != "review":
                raise UserError("Only a payment under review can be credited this way.")
            payment._credit_wallet(approver=self.env.user)

    def action_reject_after_review(self):
        if not self.env.user.has_group("oa_airtime.group_oa_super_admin"):
            raise UserError("Only a super admin can reject a payment under review.")
        for payment in self:
            payment._lock()
            if payment.state != "review":
                raise UserError("Only a payment under review can be rejected this way.")
            payment.state = "failed"

    @api.model
    def _cron_settle_pending(self):
        now = fields.Datetime.now()
        payments = self.sudo().search(
            [
                ("state", "=", "pending"),
                ("create_date", "<=", now - timedelta(seconds=20)),
                ("create_date", ">=", now - QUERY_WINDOW),
                "|",
                ("last_query_at", "=", False),
                ("last_query_at", "<=", now - timedelta(seconds=45)),
            ],
            limit=50,
            order="id",
        )
        for payment in payments:
            try:
                with self.env.cr.savepoint():
                    payment._settle()
            except Exception:  # noqa: BLE001 - one bad prompt must not stop the rest
                _logger.exception("Settling M-Pesa payment %s failed", payment.id)


class OaWalletTopup(models.Model):
    _inherit = "oa.wallet.topup"

    mpesa_payment_id = fields.Many2one("oa.mpesa.payment", string="M-Pesa Payment", readonly=True)

    @api.model
    def _request(self, organization, amount, currency, payment_reference, *args, **kwargs):
        """A receipt M-Pesa already credited automatically can't be quoted again on a manual request."""
        reference = (payment_reference or "").strip()
        if reference and self.env["oa.mpesa.payment"].sudo().search_count(
            [("mpesa_receipt", "=ilike", reference), ("state", "in", ("paid", "review"))]
        ):
            raise UserError(f"Payment reference {reference} was already added to a wallet through M-Pesa.")
        return super()._request(organization, amount, currency, payment_reference, *args, **kwargs)
