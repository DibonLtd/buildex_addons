import hmac
import json

from odoo import http
from odoo.http import request


class TiaraDeliveryReportController(http.Controller):
    """Tiara posts delivery receipts here. The URL carries the gateway's secret token (shown on the SMS
    Gateway form, to paste into Tiara's callback setting); a receipt only ever updates a message's
    delivery status, never money."""

    @http.route(
        "/oa_sms/tiara/dlr/<string:token>", type="http", auth="none", methods=["POST"], csrf=False,
        readonly=False,
    )
    def delivery_report(self, token, **kwargs):
        gateways = request.env["oa.sms.gateway"].sudo().search([("dlr_token", "!=", False)])
        if not any(hmac.compare_digest(token, gateway.dlr_token) for gateway in gateways):
            return request.make_response("Not found", status=404)
        try:
            payload = json.loads(request.httprequest.data or b"{}")
        except ValueError:
            return request.make_response("Invalid JSON", status=400)
        if isinstance(payload, dict):
            payload = [payload]
        for receipt in payload if isinstance(payload, list) else []:
            if isinstance(receipt, dict):
                request.env["oa.sms.message"].sudo()._apply_delivery_receipt(receipt)
        return request.make_response("OK", status=200)
