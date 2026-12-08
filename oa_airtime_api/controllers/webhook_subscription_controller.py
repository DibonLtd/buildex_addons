import secrets

from odoo import http
from odoo.http import request

from .base import get_json_body, json_response, require_api_key, write_audit_log
from .errors import ApiError


def _serialize_subscription(subscription):
    return {
        "id": subscription.id,
        "target_url": subscription.target_url,
        "event_codes": subscription.event_codes,
        "active": subscription.active,
    }


class WebhookSubscriptionController(http.Controller):
    @http.route("/api/v1/webhooks/subscriptions", type="http", auth="none", methods=["POST"], csrf=False, readonly=False)
    @require_api_key("webhooks:manage")
    def webhook_subscription_create(self, **kwargs):
        body = get_json_body()
        if not body.get("target_url"):
            raise ApiError("invalid_request", "target_url is required.", 400)
        subscription = (
            request.env["oa.webhook.subscription"]
            .sudo()
            .create(
                {
                    "organization_id": request.oa_api_key.organization_id.id,
                    "target_url": body["target_url"],
                    "secret": secrets.token_urlsafe(32),
                    "event_codes": body.get("event_codes", "*"),
                }
            )
        )
        write_audit_log(
            request.oa_api_key.organization_id,
            "webhooks_subscriptions",
            f"Webhook subscription {subscription.id} created via API.",
        )
        payload = _serialize_subscription(subscription)
        payload["secret"] = subscription.secret  # only ever returned once, on creation
        return json_response(payload, 201)

    @http.route("/api/v1/webhooks/subscriptions", type="http", auth="none", methods=["GET"], csrf=False)
    @require_api_key("webhooks:manage")
    def webhook_subscription_list(self, **kwargs):
        subscriptions = (
            request.env["oa.webhook.subscription"]
            .sudo()
            .search([("organization_id", "=", request.oa_api_key.organization_id.id)])
        )
        return json_response({"results": [_serialize_subscription(s) for s in subscriptions]})

    @http.route(
        "/api/v1/webhooks/subscriptions/<int:subscription_id>",
        type="http",
        auth="none",
        methods=["DELETE"],
        csrf=False,
        readonly=False,
    )
    @require_api_key("webhooks:manage")
    def webhook_subscription_delete(self, subscription_id, **kwargs):
        subscription = request.env["oa.webhook.subscription"].sudo().browse(subscription_id)
        if not subscription.exists() or subscription.organization_id != request.oa_api_key.organization_id:
            raise ApiError("not_found", "Subscription not found.", 404)
        subscription.unlink()
        write_audit_log(
            request.oa_api_key.organization_id,
            "webhooks_subscriptions",
            f"Webhook subscription {subscription_id} deleted via API.",
        )
        return json_response({"ok": True})
