import json
import secrets

from odoo import api, fields, models
from odoo.exceptions import UserError

from . import daraja

SECRET_NAMES = ("consumer_key", "consumer_secret", "passkey")


class OaMpesaConfig(models.Model):
    """The one M-Pesa shortcode every organization on this install pays into. Whoever runs the server
    owns it (Dibon on Dibon's server), so only a super admin sets it. The consumer key, consumer secret and
    passkey are encrypted with the same key as the telco credentials and can be replaced but never read
    back through the UI."""

    _name = "oa.mpesa.config"
    _description = "M-Pesa (Daraja) settings for wallet top-ups"
    _inherit = ["mail.thread"]

    name = fields.Char(default="M-Pesa (Daraja)", readonly=True)
    enabled = fields.Boolean(
        tracking=True, help="Shows 'Pay with M-Pesa' on every organization's Wallet page."
    )
    environment = fields.Selection(
        [("sandbox", "Sandbox"), ("live", "Live")], required=True, default="sandbox", tracking=True
    )
    shortcode_type = fields.Selection(
        [("paybill", "Paybill"), ("till", "Buy Goods (Till)")], required=True, default="paybill", tracking=True
    )
    business_shortcode = fields.Char(
        tracking=True,
        help="The paybill number. For a till, the store number (head office) Safaricom issued with the "
        "passkey, which is often not the till number itself.",
    )
    till_number = fields.Char(tracking=True, help="Buy Goods only: the till number customers pay.")
    callback_base_url = fields.Char(
        tracking=True,
        help="Public https address Safaricom calls back on. Leave empty to use this server's web.base.url.",
    )
    callback_token = fields.Char(readonly=True, copy=False, groups="oa_airtime.group_oa_super_admin")
    credentials_encrypted = fields.Text(copy=False, groups="oa_airtime.group_oa_super_admin")

    @api.model
    def _get(self):
        config = self.sudo().search([], limit=1)
        if not config:
            config = self.sudo().create({})
        if not config.callback_token:
            config.callback_token = secrets.token_urlsafe(24)
        return config

    @api.model
    def _get_ready(self):
        """The config, if clients can pay with it right now; otherwise an empty recordset."""
        config = self.sudo().search([("enabled", "=", True)], limit=1)
        return config if config and config._is_complete() else self.browse()

    def _fernet(self):
        return self.env["oa.telco.credential"].sudo()._get_fernet()

    def _secrets(self):
        self.ensure_one()
        if not self.sudo().credentials_encrypted:
            return {}
        return json.loads(self._fernet().decrypt(self.sudo().credentials_encrypted.encode()))

    def _set_secrets(self, **values):
        """Replaces the secrets given; a blank one keeps what's saved."""
        self.ensure_one()
        stored = self._secrets()
        changed = [name for name in SECRET_NAMES if (values.get(name) or "").strip()]
        if not changed:
            return
        for name in changed:
            stored[name] = values[name].strip()
        self.sudo().credentials_encrypted = self._fernet().encrypt(json.dumps(stored).encode()).decode()
        daraja.clear_token_cache()
        labels = {"consumer_key": "consumer key", "consumer_secret": "consumer secret", "passkey": "passkey"}
        self.message_post(body=f"Replaced the M-Pesa {', '.join(labels[name] for name in changed)}.")

    def _saved_secret_names(self):
        return set(self._secrets())

    def _missing(self):
        """What still has to be filled in before clients can pay, in words for the settings page."""
        self.ensure_one()
        missing = []
        if not self.business_shortcode:
            missing.append("the shortcode")
        if self.shortcode_type == "till" and not self.till_number:
            missing.append("the till number")
        saved = self._saved_secret_names()
        missing += [label for name, label in (
            ("consumer_key", "the consumer key"),
            ("consumer_secret", "the consumer secret"),
            ("passkey", "the passkey"),
        ) if name not in saved]
        return missing

    def _is_complete(self):
        self.ensure_one()
        return not self._missing()

    def _daraja_settings(self):
        self.ensure_one()
        missing = self._missing()
        if missing:
            raise UserError(f"M-Pesa isn't fully set up yet: enter {', '.join(missing)}.")
        values = self._secrets()
        till = self.shortcode_type == "till"
        return {
            "base_url": daraja.base_url(self.environment),
            "consumer_key": values["consumer_key"],
            "consumer_secret": values["consumer_secret"],
            "passkey": values["passkey"],
            "business_shortcode": self.business_shortcode.strip(),
            "party_b": (self.till_number if till else self.business_shortcode).strip(),
            "transaction_type": "CustomerBuyGoodsOnline" if till else "CustomerPayBillOnline",
        }

    def _callback_url(self):
        self.ensure_one()
        base = (self.callback_base_url or self.get_base_url() or "").strip().rstrip("/")
        return f"{base}/oa/mpesa/stk/callback/{self.sudo().callback_token}"

    def _check_credentials(self):
        """Raises UserError with Safaricom's reason if the consumer key/secret don't work."""
        self.ensure_one()
        settings = self._daraja_settings()
        try:
            daraja.check_credentials(settings)
        except daraja.DarajaError as exc:
            raise UserError(str(exc)) from exc
