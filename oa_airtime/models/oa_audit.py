from odoo import fields, models
from odoo.exceptions import UserError


class OaAuditLog(models.Model):
    _name = "oa.audit.log"
    _description = "Immutable security/compliance audit log"
    _order = "id desc"

    organization_id = fields.Many2one("oa.organization", index=True)
    event_type = fields.Char(required=True, index=True)
    description = fields.Text()
    actor_user_id = fields.Many2one("res.users")
    actor_api_key_id = fields.Many2one("oa.api.key")
    before_snapshot = fields.Text()
    after_snapshot = fields.Text()
    source_ip = fields.Char()
    create_date = fields.Datetime(readonly=True)

    def write(self, vals):
        raise UserError("Audit log entries are immutable and cannot be modified.")

    def unlink(self):
        raise UserError("Audit log entries are immutable and cannot be deleted.")
