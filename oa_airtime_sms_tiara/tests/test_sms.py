from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet

from odoo.addons.oa_airtime.tests.common import OaAirtimeTestCommon
from odoo.tests import tagged
from odoo.tools import config

POST = "odoo.addons.oa_airtime_sms_tiara.models.oa_sms.requests.post"


@tagged("post_install", "-at_install", "oa_airtime_sms_tiara")
class TestRecipientSms(OaAirtimeTestCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        config["oa_airtime_credential_key"] = Fernet.generate_key().decode()
        cls.gateway = cls.env["oa.sms.gateway"].create({"sender_id": "DIBON", "api_key_input": "tiara-key"})

    def _settled_line(self, amount=50.0, msisdn="254700000021"):
        self._topup(1000.0)
        line = self._make_batch(amount=amount, msisdn=msisdn).line_ids[0]
        line._action_reserve()
        line._action_settle_success()
        return line

    def _response(self, status_code=200, payload=None, text=""):
        response = MagicMock(status_code=status_code, text=text)
        response.json.return_value = payload
        return response

    def test_successful_send_queues_one_sms_to_the_recipient(self):
        line = self._settled_line()
        self.assertEqual(len(line.sms_ids), 1)
        sms = line.sms_ids
        self.assertEqual(sms.to, "254700000021")
        self.assertEqual(sms.state, "queued")
        self.assertEqual(sms.body, "You have received KES 50 airtime from Test Org.")

    def test_no_sms_when_organization_turned_it_off(self):
        self.organization.sms_notify_recipients = False
        self.assertFalse(self._settled_line().sms_ids)

    def test_custom_template_and_broken_template_fallback(self):
        self.organization.sms_template = "{organization}: {currency} {amount} sent to {phone}"
        self.assertEqual(self._settled_line(amount=12.5).sms_ids.body, "Test Org: KES 12.50 sent to 254700000021")
        self.organization.sms_template = "Hi {name}"
        body = self._settled_line(msisdn="254700000022").sms_ids.body
        self.assertEqual(body, "You have received KES 50 airtime from Test Org.")

    def test_api_key_is_encrypted(self):
        self.assertNotIn("tiara-key", self.gateway.api_key_encrypted)
        self.assertEqual(self.gateway._api_key(), "tiara-key")

    def test_send_success_records_message_id(self):
        sms = self._settled_line().sms_ids
        payload = {"status": "SUCCESS", "statusCode": "0", "msgId": "abc-123", "cost": "KES 0.6"}
        with patch(POST, return_value=self._response(200, payload)) as mock_post:
            sms._send_with(self.gateway)
        self.assertEqual(sms.state, "sent")
        self.assertEqual(sms.msg_id, "abc-123")
        body = mock_post.call_args.kwargs["json"]
        self.assertEqual(body["from"], "DIBON")
        self.assertEqual(body["to"], "254700000021")
        self.assertEqual(mock_post.call_args.kwargs["headers"]["Authorization"], "Bearer tiara-key")

    def test_refused_sms_fails_without_retry(self):
        sms = self._settled_line().sms_ids
        payload = {"status": "403", "error": "Forbidden", "message": ""}
        with patch(POST, return_value=self._response(403, payload)):
            sms._send_with(self.gateway)
        self.assertEqual(sms.state, "failed")
        self.assertIn("Forbidden", sms.error_message)

    def test_unreachable_gateway_retries_then_gives_up(self):
        sms = self._settled_line().sms_ids
        with patch(POST, side_effect=ConnectionError("down")):
            sms._send_with(self.gateway)
            self.assertEqual(sms.state, "queued")
            sms._send_with(self.gateway)
            sms._send_with(self.gateway)
        self.assertEqual(sms.state, "failed")
        self.assertEqual(sms.attempts, 3)

    def test_delivery_receipt_marks_delivered(self):
        sms = self._settled_line().sms_ids
        sms.write({"state": "sent", "msg_id": "abc-123"})
        self.env["oa.sms.message"]._apply_delivery_receipt(
            {"msgId": "abc-123", "status": "DeliveredToTerminal", "deliveryTime": "2026-09-29 18:27:39"}
        )
        self.assertTrue(sms.delivered)
        self.assertEqual(sms.line_id.sms_status, "Delivered")

    def test_undelivered_receipt_is_not_delivered(self):
        sms = self._settled_line().sms_ids
        sms.write({"state": "sent", "msg_id": "abc-456"})
        self.env["oa.sms.message"]._apply_delivery_receipt({"msgId": "abc-456", "status": "UNDELIV"})
        self.assertFalse(sms.delivered)
        self.assertEqual(sms.delivery_status, "UNDELIV")
