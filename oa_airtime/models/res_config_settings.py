from odoo import fields, models

from .oa_usage_report import EMAIL_PARAM


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    oa_usage_report_email = fields.Char(
        string="Send usage reports to",
        config_parameter=EMAIL_PARAM,
        help="Dibon's address for the monthly usage report. Leave empty to stop sending it.",
    )
