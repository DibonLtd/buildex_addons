import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import timedelta

import requests

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

BACKOFF_MINUTES = [1, 5, 30, 120, 720]
MAX_ATTEMPTS = len(BACKOFF_MINUTES) + 1


class OaWebhookSubscription(models.Model):
    _name = "oa.webhook.subscription"
    _description = "Outbound webhook subscription"

    organization_id = fields.Many2one("oa.organization", required=True, index=True)
    target_url = fields.Char(required=True)
    secret = fields.Char(required=True)
    event_codes = fields.Char(
        default="*", help="Comma-separated event type codes to receive, or '*' for all."
    )
    active = fields.Boolean(default=True)


class OaWebhookDelivery(models.Model):
    _name = "oa.webhook.delivery"
    _description = "One outbound webhook delivery attempt record"
    _order = "id desc"

    subscription_id = fields.Many2one("oa.webhook.subscription", required=True, ondelete="cascade")
    event_uuid = fields.Char(required=True, index=True)
    event_type = fields.Char(required=True)
    payload = fields.Text(required=True)
    delivery_status = fields.Selection(
        [
            ("pending", "Pending"),
            ("delivered", "Delivered"),
            ("failed", "Failed"),
            ("dead_letter", "Dead Letter"),
        ],
        required=True,
        default="pending",
    )
    attempt_count = fields.Integer(default=0)
    next_attempt_at = fields.Datetime()
    last_response_code = fields.Integer()
    last_error = fields.Text()

    _sql_constraints = [
        ('event_uuid_uniq', 'unique(event_uuid)', 'Duplicate webhook event UUID.'),
    ]

    @api.model
    def _enqueue(self, organization, event_type, payload_dict):
        subscriptions = self.env["oa.webhook.subscription"].search(
            [("organization_id", "=", organization.id), ("active", "=", True)]
        )
        deliveries = self.browse()
        for subscription in subscriptions:
            codes = (subscription.event_codes or "").split(",")
            if event_type not in codes and "*" not in codes:
                continue
            deliveries |= self.create(
                {
                    "subscription_id": subscription.id,
                    "event_uuid": str(uuid.uuid4()),
                    "event_type": event_type,
                    "payload": json.dumps(payload_dict, default=str),
                    "delivery_status": "pending",
                    "next_attempt_at": fields.Datetime.now(),
                }
            )
        return deliveries

    @api.model
    def _emit(self, organization, event_type, data):
        """Queues `event_type` for the organization's subscribers as {id, type, created_at, data}, and wakes
        the delivery cron so it goes out within seconds. Never raises: a webhook problem must not break the
        send that triggered it."""
        try:
            with self.env.cr.savepoint():
                event_id = str(uuid.uuid4())
                deliveries = self.sudo()._enqueue(
                    organization,
                    event_type,
                    {"id": event_id, "type": event_type, "created_at": fields.Datetime.now(), "data": data},
                )
            if deliveries:
                cron = self.env.ref("oa_airtime_api.cron_oa_dispatch_due_webhooks", raise_if_not_found=False)
                if cron:
                    cron.sudo()._trigger()
        except Exception:
            _logger.exception("Could not queue webhook %s for organization %s", event_type, organization.id)

    def _cron_dispatch_due(self):
        self.env.cr.execute(
            """
            SELECT id FROM oa_webhook_delivery
            WHERE delivery_status = 'pending' AND next_attempt_at <= now()
            ORDER BY id
            FOR UPDATE SKIP LOCKED
            LIMIT 200
            """
        )
        ids = [row[0] for row in self.env.cr.fetchall()]
        for delivery in self.browse(ids):
            delivery._deliver_once()

    def _deliver_once(self):
        self.ensure_one()
        body = self.payload
        secret = self.subscription_id.secret
        timestamp = str(int(time.time()))
        signed_payload = f"{timestamp}.{body}"
        signature = hmac.new(secret.encode(), signed_payload.encode(), hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-OA-Signature": f"t={timestamp},v1={signature}",
        }
        try:
            response = requests.post(
                self.subscription_id.target_url, data=body, headers=headers, timeout=10
            )
            self.attempt_count += 1
            self.last_response_code = response.status_code
            if 200 <= response.status_code < 300:
                self.delivery_status = "delivered"
                return
            self.last_error = response.text[:2000]
        except requests.RequestException as exc:
            self.attempt_count += 1
            self.last_error = str(exc)
        if self.attempt_count >= MAX_ATTEMPTS:
            self.delivery_status = "dead_letter"
        else:
            delay_minutes = BACKOFF_MINUTES[self.attempt_count - 1]
            self.next_attempt_at = fields.Datetime.now() + timedelta(minutes=delay_minutes)
