import json
import logging
import os
import re

from cryptography.fernet import Fernet

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import config

from .oa_notification import send_oa_notification

_logger = logging.getLogger(__name__)


class OaTelcoAggregator(models.Model):
    _name = "oa.telco.aggregator"
    _description = "Telco/airtime aggregator (e.g. Africa's Talking, Reloadly)"

    name = fields.Char(required=True)
    code = fields.Char(required=True, index=True)
    adapter_model = fields.Char(
        required=True,
        help="Technical model name of the oa.telco.adapter implementation registered for this "
        "aggregator, e.g. 'oa.telco.adapter.at'.",
    )
    supports_idempotency_key = fields.Boolean()
    supports_async_webhook = fields.Boolean()
    supports_live_status_check = fields.Boolean()
    supports_operator_detection = fields.Boolean()
    supports_bulk_send = fields.Boolean()
    active = fields.Boolean(default=True)

    _sql_constraints = [
        ('code_uniq', 'unique(code)', 'An aggregator with this code already exists.'),
    ]


class OaTelcoCredential(models.Model):
    _name = "oa.telco.credential"
    _description = "Encrypted platform-wide credentials for a telco aggregator, used for every organization"

    aggregator_id = fields.Many2one("oa.telco.aggregator", required=True, index=True)
    environment = fields.Selection(
        [("sandbox", "Sandbox"), ("live", "Live")], required=True, default="sandbox"
    )
    credentials_encrypted = fields.Text()
    # Write-only entry fields: typed in on the form, encrypted into credentials_encrypted on save, and
    # never read back — the secret can be replaced but not viewed.
    username_input = fields.Char(
        string="Username", compute="_compute_credential_inputs", inverse="_inverse_credential_inputs"
    )
    api_key_input = fields.Char(
        string="API Key", compute="_compute_credential_inputs", inverse="_inverse_credential_inputs"
    )
    has_credentials = fields.Boolean(compute="_compute_has_credentials")
    priority = fields.Integer(default=10, help="Lower value is tried first on failover.")
    active = fields.Boolean(default=True)
    low_float_threshold = fields.Float(
        string="Low Float Alert Below",
        help="Every hour the aggregator balance is checked; super admins are emailed when it drops below "
        "this. When it runs out, every organization's sends fail. 0 turns the alert off.",
    )
    low_float_alerted = fields.Boolean(readonly=True, copy=False)
    last_balance = fields.Char(readonly=True, copy=False, help="As reported by the aggregator.")
    last_balance_checked_at = fields.Datetime(readonly=True, copy=False)
    super_admin_email_to = fields.Char(
        compute="_compute_super_admin_email_to", groups="oa_airtime.group_oa_super_admin"
    )

    def _compute_credential_inputs(self):
        self.username_input = False
        self.api_key_input = False

    def _inverse_credential_inputs(self):
        for credential in self:
            if not (credential.username_input or credential.api_key_input):
                continue
            values = credential.get_credentials()
            if credential.username_input:
                values["username"] = credential.username_input.strip()
            if credential.api_key_input:
                values["apiKey"] = credential.api_key_input.strip()
            credential.set_credentials(values)

    def _compute_has_credentials(self):
        for credential in self:
            credential.has_credentials = bool(credential.credentials_encrypted)

    @api.depends("aggregator_id.name", "environment")
    def _compute_display_name(self):
        environments = dict(self._fields["environment"].selection)
        for credential in self:
            credential.display_name = (
                f"{credential.aggregator_id.name} ({environments.get(credential.environment, '')})"
            )

    def _get_fernet(self):
        # odoo.conf first (local/docker), then an environment variable, then a system parameter — the
        # last exists for hosts like Odoo.sh where odoo.conf can't be relied on to carry custom options.
        key = (
            config.get("oa_airtime_credential_key")
            or os.environ.get("OA_AIRTIME_CREDENTIAL_KEY")
            or self.env["ir.config_parameter"].sudo().get_param("oa_airtime.credential_key")
        )
        if not key:
            raise UserError(
                "No credential encryption key is configured — set oa_airtime_credential_key in "
                "odoo.conf, the OA_AIRTIME_CREDENTIAL_KEY environment variable, or the "
                "oa_airtime.credential_key system parameter."
            )
        return Fernet(key.encode() if isinstance(key, str) else key)

    @api.model
    def _ensure_credential_key(self):
        """Run on install/update: if no key is configured anywhere, generate one into the system
        parameter. Odoo.sh development builds start from an empty database on every push, so without
        this every build needs the key re-entered by hand before any credential can be saved. An
        existing key is never touched — replacing it would make saved credentials unreadable."""
        params = self.env["ir.config_parameter"].sudo()
        if (
            config.get("oa_airtime_credential_key")
            or os.environ.get("OA_AIRTIME_CREDENTIAL_KEY")
            or params.get_param("oa_airtime.credential_key")
        ):
            return
        params.set_param("oa_airtime.credential_key", Fernet.generate_key().decode())

    def action_check_account(self):
        """Verifies the stored credentials against the aggregator without sending anything."""
        self.ensure_one()
        if not self.credentials_encrypted:
            raise UserError("Enter the username and API key, then save, before checking the account.")
        adapter = self.env[self.aggregator_id.adapter_model]
        try:
            balance = adapter.check_account(self)
        except NotImplementedError:
            raise UserError(f"{self.aggregator_id.name} does not support an account check.") from None
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Credentials OK",
                "message": f"{self.aggregator_id.name} ({self.environment}) balance: {balance}",
                "type": "success",
            },
        }

    def _compute_super_admin_email_to(self):
        admins = self.env["res.users"].sudo()._oa_super_admins()
        email_to = ",".join(email for email in admins.mapped("email") if email)
        for credential in self:
            credential.super_admin_email_to = email_to

    @staticmethod
    def _parse_balance(balance_text):
        """Africa's Talking reports e.g. "KES 1,234.5000"; returns the number, or None if there isn't one."""
        match = re.search(r"-?\d[\d,]*(?:\.\d+)?", balance_text or "")
        return float(match.group().replace(",", "")) if match else None

    def _cron_check_float(self):
        """Hourly: reads each live credential's aggregator balance and emails super admins once when it
        drops below its threshold, re-arming once it's topped back up. A failed check is logged and
        skipped — it never alerts on a balance it couldn't read."""
        credentials = self.search(
            [("environment", "=", "live"), ("low_float_threshold", ">", 0), ("credentials_encrypted", "!=", False)]
        )
        for credential in credentials:
            try:
                balance_text = str(self.env[credential.aggregator_id.adapter_model].check_account(credential))
            except Exception:  # noqa: BLE001 - one unreachable aggregator must not stop the others
                _logger.exception("Float check failed for credential %s", credential.id)
                continue
            balance = self._parse_balance(balance_text)
            credential.write({"last_balance": balance_text, "last_balance_checked_at": fields.Datetime.now()})
            if balance is None:
                continue
            below = balance < credential.low_float_threshold
            if below and not credential.low_float_alerted:
                credential.low_float_alerted = True
                send_oa_notification(self.env, "oa_airtime.mail_template_oa_low_float", credential)
            elif not below and credential.low_float_alerted:
                credential.low_float_alerted = False

    def set_credentials(self, credentials_dict):
        self.ensure_one()
        fernet = self._get_fernet()
        payload = json.dumps(credentials_dict).encode()
        self.credentials_encrypted = fernet.encrypt(payload).decode()

    def get_credentials(self):
        self.ensure_one()
        if not self.credentials_encrypted:
            return {}
        fernet = self._get_fernet()
        payload = fernet.decrypt(self.credentials_encrypted.encode())
        return json.loads(payload)


class OaTelcoOperator(models.Model):
    _name = "oa.telco.operator"
    _description = "Mobile network operator (e.g. Safaricom, Airtel, Telkom)"

    name = fields.Char(required=True)
    code = fields.Char(required=True, index=True)
    country_code = fields.Char(required=True, help="ISO 3166-1 alpha-2, e.g. KE.")
    product_ids = fields.One2many("oa.telco.product", "operator_id", string="Products")
    prefix_ids = fields.One2many("oa.msisdn.prefix.map", "operator_id", string="Prefixes")
    product_count = fields.Integer(compute="_compute_counts", string="Products")
    prefix_count = fields.Integer(compute="_compute_counts", string="Prefixes")

    _sql_constraints = [
        ('code_uniq', 'unique(code)', 'An operator with this code already exists.'),
    ]

    @api.depends("product_ids", "prefix_ids")
    def _compute_counts(self):
        for operator in self:
            operator.product_count = len(operator.product_ids)
            operator.prefix_count = len(operator.prefix_ids)


class OaMsisdnPrefixMap(models.Model):
    _name = "oa.msisdn.prefix.map"
    _description = "MSISDN prefix to operator mapping, used for operator detection"
    _order = "prefix"

    prefix = fields.Char(required=True, index=True)
    operator_id = fields.Many2one("oa.telco.operator", required=True)
    country_code = fields.Char(required=True)

    _sql_constraints = [
        ('prefix_country_uniq', 'unique(prefix, country_code)', 'This prefix is already mapped for this country.'),
    ]


class OaTelcoProduct(models.Model):
    _name = "oa.telco.product"
    _description = "Airtime/data-bundle SKU catalog"

    name = fields.Char(required=True)
    code = fields.Char(required=True, index=True)
    operator_id = fields.Many2one(
        "oa.telco.operator", help="Leave blank if the product applies across operators."
    )
    product_type = fields.Selection(
        [("airtime", "Airtime"), ("data_bundle", "Data Bundle")], required=True, default="airtime"
    )
    country_code = fields.Char(required=True)
    currency_id = fields.Many2one("res.currency", required=True)
    denomination_amount = fields.Monetary(currency_field="currency_id")
    min_amount = fields.Monetary(currency_field="currency_id")
    max_amount = fields.Monetary(currency_field="currency_id")
    active = fields.Boolean(default=True)

    _sql_constraints = [
        ('code_uniq', 'unique(code)', 'A product with this code already exists.'),
    ]
