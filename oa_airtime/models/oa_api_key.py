import hashlib
import hmac
import secrets

from odoo import api, fields, models

PREFIX_LENGTH = 12


class OaApiScope(models.Model):
    _name = "oa.api.scope"
    _description = "API key permission scope"

    code = fields.Char(required=True, index=True)
    name = fields.Char(required=True)

    _sql_constraints = [
        ('code_uniq', 'unique(code)', 'A scope with this code already exists.'),
    ]


class OaApiKey(models.Model):
    _name = "oa.api.key"
    _description = "Public API key (Bearer auth)"

    organization_id = fields.Many2one("oa.organization", required=True, index=True)
    name = fields.Char(required=True)
    prefix = fields.Char(required=True, index=True)
    key_hash = fields.Char(required=True)
    scope_ids = fields.Many2many("oa.api.scope")
    active = fields.Boolean(default=True, string="Active", help="Unticked once the key is revoked.")
    last_used_at = fields.Datetime(readonly=True)
    created_by_id = fields.Many2one("res.users", default=lambda self: self.env.user, readonly=True)
    revoked_at = fields.Datetime(readonly=True, copy=False)
    revoked_by_id = fields.Many2one("res.users", readonly=True, copy=False)

    _sql_constraints = [
        ('prefix_uniq', 'unique(prefix)', 'Prefix collision generating API key.'),
    ]

    @api.model
    def generate_key(self, organization, name, scope_codes=None):
        """Returns (record, raw_key). The prefix is a fixed-length positional slice of the raw key, not a
        delimiter split — secrets.token_urlsafe() output can itself contain the delimiter character, which
        would otherwise split in the wrong place."""
        raw_key = secrets.token_urlsafe(32)
        prefix = raw_key[:PREFIX_LENGTH]
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        scopes = self.env["oa.api.scope"].search([("code", "in", scope_codes or [])])
        record = self.create(
            {
                "organization_id": organization.id,
                "name": name,
                "prefix": prefix,
                "key_hash": key_hash,
                "scope_ids": [(6, 0, scopes.ids)],
            }
        )
        self.env["oa.audit.log"].sudo().create(
            {
                "organization_id": organization.id,
                "event_type": "api_key.created",
                "description": f"API key {name} ({prefix}...) created with {', '.join(scopes.mapped('code')) or 'no'} permissions.",
                "actor_user_id": self.env.user.id,
            }
        )
        return record, raw_key

    @api.model
    def _authenticate(self, raw_key):
        if not raw_key or len(raw_key) <= PREFIX_LENGTH:
            return self.browse()
        prefix = raw_key[:PREFIX_LENGTH]
        provided_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        for candidate in self.sudo().search([("prefix", "=", prefix), ("active", "=", True)]):
            if hmac.compare_digest(candidate.key_hash, provided_hash):
                candidate.sudo().last_used_at = fields.Datetime.now()
                return candidate
        return self.browse()

    def _revoke(self, user=None):
        """Stops the key working straight away. Kept, inactive, so its use stays in the audit log."""
        for key in self.filtered("active"):
            key.write({"active": False, "revoked_at": fields.Datetime.now(), "revoked_by_id": (user or self.env.user).id})
            self.env["oa.audit.log"].sudo().create(
                {
                    "organization_id": key.organization_id.id,
                    "event_type": "api_key.revoked",
                    "description": f"API key {key.name} ({key.prefix}...) revoked.",
                    "actor_user_id": (user or self.env.user).id,
                }
            )

    def action_revoke(self):
        self._revoke()

    def has_scope(self, code):
        self.ensure_one()
        return code in self.scope_ids.mapped("code")


class OaApiKeyUsage(models.Model):
    _name = "oa.api.key.usage"
    _description = "DB-backed fixed-window rate-limit counter"

    api_key_id = fields.Many2one("oa.api.key", required=True, index=True)
    window_start = fields.Datetime(required=True)
    request_count = fields.Integer(default=0)

    _sql_constraints = [
        ('api_key_window_uniq', 'unique(api_key_id, window_start)', 'Duplicate rate-limit window for this API key.'),
    ]

    @api.model
    def _increment_and_check(self, api_key, limit_per_minute):
        """Atomic Postgres upsert — safe across Odoo's prefork/multi-worker deployment, where an
        in-process counter would be wrong by a factor of N workers."""
        window_start = fields.Datetime.now().replace(second=0, microsecond=0)
        self.env.cr.execute(
            """
            INSERT INTO oa_api_key_usage
                (api_key_id, window_start, request_count, create_date, write_date, create_uid, write_uid)
            VALUES (%s, %s, 1, now(), now(), %s, %s)
            ON CONFLICT (api_key_id, window_start)
            DO UPDATE SET request_count = oa_api_key_usage.request_count + 1
            RETURNING request_count
            """,
            (api_key.id, window_start, self.env.uid, self.env.uid),
        )
        count = self.env.cr.fetchone()[0]
        return count <= limit_per_minute
