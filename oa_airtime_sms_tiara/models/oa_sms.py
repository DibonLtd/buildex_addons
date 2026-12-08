import logging
import secrets

import requests

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

DEFAULT_SEND_URL = "https://api2.tiaraconnect.io/api/messaging/sendsms"
DEFAULT_BALANCE_URL = "https://api2.tiaraconnect.io/api/messaging/checkbalance"
DEFAULT_TEMPLATE = "You have received {currency} {amount} airtime from {organization}."
MAX_SEND_ATTEMPTS = 3
SEND_BATCH_SIZE = 200
# Tiara DLR statuses that mean the handset got it; anything else is a final non-delivery.
DELIVERED_STATUSES = {"deliveredtoterminal", "delivrd"}


class OaSmsGateway(models.Model):
    """Tiara Connect account used to text airtime recipients. One active gateway is used; the API key is
    encrypted with the same key as telco credentials and can be replaced but never read back."""

    _name = "oa.sms.gateway"
    _description = "Tiara Connect SMS gateway"

    name = fields.Char(required=True, default="Tiara Connect")
    active = fields.Boolean(default=True)
    send_url = fields.Char(required=True, default=DEFAULT_SEND_URL)
    balance_url = fields.Char(default=DEFAULT_BALANCE_URL)
    sender_id = fields.Char(
        required=True, help="Sender ID or short code registered with Tiara, shown as the SMS sender."
    )
    api_key_encrypted = fields.Text()
    api_key_input = fields.Char(string="API Key", compute="_compute_api_key_input", inverse="_inverse_api_key_input")
    has_api_key = fields.Boolean(compute="_compute_has_api_key", string="Key Set")
    dlr_token = fields.Char(
        readonly=True, copy=False, default=lambda self: secrets.token_urlsafe(24),
        help="Secret part of the delivery-report URL, so only Tiara can post receipts.",
    )
    dlr_url = fields.Char(compute="_compute_dlr_url", string="Delivery Report URL")
    test_msisdn = fields.Char(string="Test Phone Number", help="e.g. 2547XXXXXXXX")

    def _compute_api_key_input(self):
        self.api_key_input = False

    def _inverse_api_key_input(self):
        fernet = self.env["oa.telco.credential"]._get_fernet()
        for gateway in self.filtered("api_key_input"):
            gateway.api_key_encrypted = fernet.encrypt(gateway.api_key_input.strip().encode()).decode()

    def _compute_has_api_key(self):
        for gateway in self:
            gateway.has_api_key = bool(gateway.api_key_encrypted)

    def _compute_dlr_url(self):
        base_url = self.env["ir.config_parameter"].sudo().get_param("web.base.url", "")
        for gateway in self:
            gateway.dlr_url = f"{base_url}/oa_sms/tiara/dlr/{gateway.dlr_token}" if gateway.dlr_token else False

    def _api_key(self):
        self.ensure_one()
        if not self.api_key_encrypted:
            raise UserError("Enter the Tiara API key, then save.")
        fernet = self.env["oa.telco.credential"]._get_fernet()
        return fernet.decrypt(self.api_key_encrypted.encode()).decode()

    @api.model
    def _get_active(self):
        return self.sudo().search([("active", "=", True), ("api_key_encrypted", "!=", False)], limit=1)

    def _send(self, to, message, ref_id):
        """One Tiara sendsms call. Returns (state, values) where state is 'sent', 'failed' (Tiara refused
        it — don't retry) or 'retry' (couldn't reach Tiara or got an unreadable answer)."""
        self.ensure_one()
        headers = {"Authorization": f"Bearer {self._api_key()}", "Content-Type": "application/json"}
        body = {"from": self.sender_id, "to": to, "message": message, "refId": ref_id}
        try:
            response = requests.post(self.send_url, json=body, headers=headers, timeout=20)
        except (requests.RequestException, OSError) as exc:
            return "retry", {"error_message": f"Could not reach Tiara: {exc}"}
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            state = "retry" if response.status_code >= 500 else "failed"
            return state, {"error_message": f"HTTP {response.status_code}: {response.text[:300]}"}
        if response.status_code == 200 and str(payload.get("statusCode")) == "0":
            return "sent", {"msg_id": payload.get("msgId"), "cost": payload.get("cost"), "error_message": False}
        if response.status_code >= 500:
            return "retry", {"error_message": f"HTTP {response.status_code}: {response.text[:300]}"}
        reason = payload.get("desc") or payload.get("error") or payload.get("message") or response.text[:300]
        return "failed", {"error_message": f"Tiara refused the SMS (HTTP {response.status_code}): {reason}"}

    def action_check_balance(self):
        self.ensure_one()
        try:
            response = requests.get(
                self.balance_url, headers={"Authorization": f"Bearer {self._api_key()}"}, timeout=15
            )
            payload = response.json()
        except (requests.RequestException, OSError, ValueError) as exc:
            raise UserError(f"Could not check the Tiara balance: {exc}") from None
        if str(payload.get("statusCode")) != "0":
            raise UserError(f"Tiara rejected the request: {payload.get('desc') or payload}")
        return self._notify("Tiara balance", f"{payload.get('currency', '')} {payload.get('balance')}", "success")

    def action_send_test(self):
        self.ensure_one()
        if not self.test_msisdn:
            raise UserError("Enter a test phone number first.")
        state, values = self._send(self.test_msisdn.strip(), "Test SMS from the airtime platform.", "oa-test")
        if state != "sent":
            raise UserError(values.get("error_message") or "The test SMS was not sent.")
        return self._notify("Test SMS sent", f"Tiara message ID {values.get('msg_id')}", "success")

    @staticmethod
    def _notify(title, message, kind):
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": title, "message": message, "type": kind},
        }


class OaSmsMessage(models.Model):
    """One recipient SMS. Queued inside the airtime transaction, sent by cron afterwards — so a slow or
    failing SMS gateway never delays or breaks an airtime send."""

    _name = "oa.sms.message"
    _description = "SMS to an airtime recipient"
    _order = "id desc"

    line_id = fields.Many2one("oa.disbursement.line", index=True, ondelete="set null")
    batch_id = fields.Many2one(related="line_id.batch_id", store=True)
    organization_id = fields.Many2one("oa.organization", index=True)
    to = fields.Char(required=True)
    body = fields.Text(required=True)
    state = fields.Selection(
        [("queued", "Queued"), ("sent", "Sent"), ("failed", "Failed")],
        default="queued",
        required=True,
        index=True,
    )
    attempts = fields.Integer(default=0)
    msg_id = fields.Char(string="Tiara Message ID", index=True, readonly=True)
    cost = fields.Char(readonly=True)
    error_message = fields.Text(readonly=True)
    delivery_status = fields.Char(readonly=True)
    delivered = fields.Boolean(readonly=True)
    delivery_time = fields.Char(readonly=True)

    @api.model
    def _cron_send_queued(self):
        gateway = self.env["oa.sms.gateway"]._get_active()
        if not gateway:
            return
        messages = self.search([("state", "=", "queued")], order="id", limit=SEND_BATCH_SIZE)
        for message in messages:
            message._send_with(gateway)
            self.env.cr.commit()

    def _send_with(self, gateway):
        self.ensure_one()
        state, values = gateway._send(self.to, self.body, f"oa-sms-{self.id}")
        attempts = self.attempts + 1
        if state == "retry":
            state = "failed" if attempts >= MAX_SEND_ATTEMPTS else "queued"
        self.write({**values, "state": state, "attempts": attempts})

    def action_retry(self):
        self.filtered(lambda m: m.state == "failed").write({"state": "queued", "attempts": 0})

    @api.model
    def _apply_delivery_receipt(self, payload):
        message = self.sudo().search([("msg_id", "=", payload.get("msgId"))], limit=1) if payload.get("msgId") else None
        if not message:
            return False
        status = payload.get("status") or ""
        message.write(
            {
                "delivery_status": payload.get("statusReason") or status,
                "delivered": status.lower() in DELIVERED_STATUSES,
                "delivery_time": payload.get("deliveryTime"),
            }
        )
        return True


class OaOrganization(models.Model):
    _inherit = "oa.organization"

    sms_notify_recipients = fields.Boolean(
        string="Text Recipients", default=True,
        help="Send each recipient an SMS once their airtime has gone through.",
    )
    sms_template = fields.Char(
        string="SMS Text",
        default=DEFAULT_TEMPLATE,
        help="Placeholders: {amount}, {currency}, {organization}, {phone}. Keep it under 160 characters "
        "so it goes as a single SMS.",
    )

    def _render_recipient_sms(self, line):
        self.ensure_one()
        amount = line.requested_amount
        values = {
            "amount": f"{amount:,.0f}" if float(amount).is_integer() else f"{amount:,.2f}",
            "currency": line.request_currency_id.name or "",
            "organization": self.name,
            "phone": line.msisdn,
        }
        try:
            return (self.sms_template or DEFAULT_TEMPLATE).format_map(values)
        except (KeyError, ValueError, IndexError):
            # A typo in a custom template must not stop the SMS going out.
            return DEFAULT_TEMPLATE.format_map(values)


class OaDisbursementLine(models.Model):
    _inherit = "oa.disbursement.line"

    sms_ids = fields.One2many("oa.sms.message", "line_id", string="SMS Messages")
    sms_status = fields.Char(string="SMS", compute="_compute_sms_status")

    @api.depends("sms_ids.state", "sms_ids.delivered")
    def _compute_sms_status(self):
        labels = dict(self.env["oa.sms.message"]._fields["state"].selection)
        for line in self:
            sms = line.sms_ids[:1]
            if not sms:
                line.sms_status = False
            elif sms.delivered:
                line.sms_status = "Delivered"
            else:
                line.sms_status = labels.get(sms.state)

    def _action_settle_success(self, *args, **kwargs):
        result = super()._action_settle_success(*args, **kwargs)
        for line in self:
            line._queue_recipient_sms()
        return result

    def _queue_recipient_sms(self):
        self.ensure_one()
        organization = self.organization_id
        if not organization.sms_notify_recipients or self.sms_ids:
            return
        self.env["oa.sms.message"].sudo().create(
            {
                "line_id": self.id,
                "organization_id": organization.id,
                "to": self.msisdn,
                "body": organization._render_recipient_sms(self),
            }
        )
