import json

from psycopg2.errors import UniqueViolation

from odoo import api, fields, models
from odoo.exceptions import UserError


class OaIdempotencyKey(models.Model):
    _name = "oa.idempotency.key"
    _description = "Idempotency key for money-moving requests"

    organization_id = fields.Many2one("oa.organization", required=True, index=True)
    key = fields.Char(required=True, index=True)
    scope = fields.Char(required=True)
    request_hash = fields.Char(required=True)
    status = fields.Selection(
        [("processing", "Processing"), ("completed", "Completed"), ("failed", "Failed")],
        required=True,
        default="processing",
    )
    response_snapshot = fields.Text()
    res_model = fields.Char()
    res_id = fields.Integer()

    _sql_constraints = [
        ('org_key_uniq', 'unique(organization_id, key)', 'This idempotency key has already been used for this organization.'),
    ]

    @api.model
    def _begin(self, organization, key, scope, request_hash):
        """Returns (record, outcome) with outcome in {"new", "replay", "conflict", "in_progress"}.
        The unique constraint above is the real concurrency backstop, not this search-then-create path —
        a concurrent INSERT race is caught here and re-resolved against the same matrix."""
        existing = self.search(
            [("organization_id", "=", organization.id), ("key", "=", key)], limit=1
        )
        if not existing:
            try:
                with self.env.cr.savepoint():
                    record = self.create(
                        {
                            "organization_id": organization.id,
                            "key": key,
                            "scope": scope,
                            "request_hash": request_hash,
                            "status": "processing",
                        }
                    )
                    return record, "new"
            except UniqueViolation:
                existing = self.search(
                    [("organization_id", "=", organization.id), ("key", "=", key)], limit=1
                )
        if not existing:
            raise UserError("Could not establish an idempotency key for this request.")
        if existing.request_hash != request_hash:
            return existing, "conflict"
        if existing.status == "completed":
            return existing, "replay"
        if existing.status == "processing":
            return existing, "in_progress"
        existing.write({"status": "processing", "request_hash": request_hash})
        return existing, "new"

    def _complete(self, response_snapshot, res_model=None, res_id=None):
        self.ensure_one()
        self.write(
            {
                "status": "completed",
                "response_snapshot": json.dumps(response_snapshot, default=str),
                "res_model": res_model,
                "res_id": res_id,
            }
        )

    def _fail(self):
        self.ensure_one()
        self.write({"status": "failed"})
