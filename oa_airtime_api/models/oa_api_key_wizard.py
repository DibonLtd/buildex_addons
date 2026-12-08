from odoo import fields, models

from ..controllers.docs_controller import DEFAULT_SCOPES


class OaApiKeyWizard(models.TransientModel):
    """Lets a super admin create a key for an organization. The raw key is shown once in a sticky
    notification and never saved on this wizard, so it doesn't sit in the database until the vacuum."""

    _name = "oa.api.key.wizard"
    _description = "Create an API key for an organization"

    organization_id = fields.Many2one("oa.organization", required=True)
    name = fields.Char(required=True, help="What will use the key, e.g. the client's payroll system.")
    scope_ids = fields.Many2many(
        "oa.api.scope",
        string="Permissions",
        default=lambda self: self.env["oa.api.scope"].search([("code", "in", list(DEFAULT_SCOPES))]),
    )

    def action_generate(self):
        self.ensure_one()
        _api_key, raw_key = self.env["oa.api.key"].generate_key(
            self.organization_id, self.name, scope_codes=self.scope_ids.mapped("code")
        )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": f"API key for {self.organization_id.name}",
                "message": f"{raw_key}\n\nCopy it now and give it to the client securely: it won't be shown again.",
                "type": "warning",
                "sticky": True,
                "next": {"type": "ir.actions.act_window_close"},
            },
        }
