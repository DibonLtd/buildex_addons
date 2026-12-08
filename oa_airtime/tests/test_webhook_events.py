import json
from unittest.mock import patch

from odoo.tests import tagged

from odoo.addons.oa_airtime.models.oa_telco_adapter import OaTelcoAdapter

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestWebhookEvents(OaAirtimeTestCommon):
    def setUp(self):
        super().setUp()
        aggregator = self.env["oa.telco.aggregator"].create(
            {"name": "Fake", "code": "FAKE", "adapter_model": "oa.telco.adapter"}
        )
        self.credential = self.env["oa.telco.credential"].create({"aggregator_id": aggregator.id})
        self.subscription = self.env["oa.webhook.subscription"].create(
            {"organization_id": self.organization.id, "target_url": "https://example.com/hook", "secret": "s"}
        )

    def _events(self):
        deliveries = self.env["oa.webhook.delivery"].search([("subscription_id", "=", self.subscription.id)])
        return [json.loads(d.payload) for d in deliveries.sorted("id")]

    def _send(self, outcomes):
        self._topup(200.0)
        batch = self._make_batch(amount=50.0)
        self.env["oa.disbursement.line"].create(
            {
                "batch_id": batch.id, "msisdn": "254700000098", "product_id": self.product.id,
                "requested_amount": 50.0, "request_currency_id": self.currency_kes.id, "fx_rate_locked": 1.0,
                "idempotency_key": f"test:{batch.id}:2",
            }
        )
        batch.action_submit()
        batch.action_start_processing()

        def fake_send(adapter, credential, lines, idempotency_keys):
            return {line.id: {"outcome": outcome} for line, outcome in zip(lines, outcomes)}

        with patch.object(OaTelcoAdapter, "send", fake_send):
            self.env["oa.disbursement.dispatcher"]._dispatch_group(self.credential, batch.line_ids)
        return batch

    def test_a_finished_send_tells_subscribers_about_each_number_and_the_batch(self):
        batch = self._send(["success", "failed"])
        events = self._events()
        self.assertEqual([e["type"] for e in events], ["line.succeeded", "line.failed", "batch.completed"])
        self.assertEqual(events[-1]["data"]["id"], batch.id)
        self.assertEqual(events[-1]["data"]["state"], "completed_with_errors")
        self.assertEqual(events[0]["data"]["msisdn"], "254700000099")
        self.assertTrue(all(e["id"] and e["created_at"] for e in events))

    def test_a_send_where_every_number_failed_is_batch_failed(self):
        self._send(["failed", "failed"])
        self.assertEqual(self._events()[-1]["type"], "batch.failed")

    def test_subscribers_only_get_the_events_they_asked_for(self):
        self.subscription.event_codes = "batch.completed,batch.failed"
        self._send(["success", "success"])
        self.assertEqual([e["type"] for e in self._events()], ["batch.completed"])
