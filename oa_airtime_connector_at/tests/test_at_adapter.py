import json
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet

from odoo import fields
from odoo.exceptions import UserError
from odoo.addons.oa_airtime.tests.common import OaAirtimeTestCommon
from odoo.tests import tagged
from odoo.tools import config


@tagged("post_install", "-at_install", "oa_airtime_connector_at")
class TestAtAdapter(OaAirtimeTestCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        config["oa_airtime_credential_key"] = Fernet.generate_key().decode()
        cls.aggregator = cls.env.ref("oa_airtime_connector_at.aggregator_at")
        cls.credential = cls.env["oa.telco.credential"].create(
            {"aggregator_id": cls.aggregator.id, "environment": "sandbox"}
        )
        cls.credential.set_credentials({"username": "sandbox_user", "apiKey": "sandbox_key"})

    def test_partial_malformed_response_never_drops_a_line(self):
        self._topup(1000.0)
        batch1 = self._make_batch(amount=50.0, msisdn="254700000001")
        batch2 = self._make_batch(amount=50.0, msisdn="254700000002")
        line1 = batch1.line_ids[0]
        line2 = batch2.line_ids[0]
        adapter = self.env["oa.telco.adapter.at"]
        with patch(
            "odoo.addons.oa_airtime_connector_at.models.telco_adapter_at.requests.post"
        ) as mock_post:
            mock_response = MagicMock(status_code=201)
            mock_response.raise_for_status.return_value = None
            mock_response.json.return_value = {
                "responses": [
                    {"status": "Success", "phoneNumber": "254700000001", "requestId": "req-1"}
                ]
                # deliberately missing an entry for the second line
            }
            mock_post.return_value = mock_response
            outcomes = adapter.send(
                self.credential, line1 | line2, {line1.id: "k1", line2.id: "k2"}
            )
        self.assertEqual(outcomes[line1.id]["outcome"], "success")
        self.assertEqual(outcomes[line2.id]["outcome"], "timeout_unknown")

    def test_sent_status_is_success_and_failed_status_is_failure(self):
        self._topup(1000.0)
        batch1 = self._make_batch(amount=50.0, msisdn="254700000005")
        batch2 = self._make_batch(amount=50.0, msisdn="254700000006")
        line1 = batch1.line_ids[0]
        line2 = batch2.line_ids[0]
        adapter = self.env["oa.telco.adapter.at"]
        with patch(
            "odoo.addons.oa_airtime_connector_at.models.telco_adapter_at.requests.post"
        ) as mock_post:
            mock_response = MagicMock(status_code=201)
            mock_response.raise_for_status.return_value = None
            # The shape AT actually returns for an accepted request.
            mock_response.json.return_value = {
                "errorMessage": "None",
                "numSent": 1,
                "responses": [
                    {"status": "Sent", "phoneNumber": "+254700000005", "requestId": "ATQid_1",
                     "errorMessage": "None"},
                    {"status": "Failed", "phoneNumber": "+254700000006", "requestId": "None",
                     "errorMessage": "Invalid phone number"},
                ],
            }
            mock_post.return_value = mock_response
            outcomes = adapter.send(
                self.credential, line1 | line2, {line1.id: "k1", line2.id: "k2"}
            )
        self.assertEqual(outcomes[line1.id]["outcome"], "success")
        self.assertEqual(outcomes[line1.id]["aggregator_reference"], "ATQid_1")
        self.assertEqual(outcomes[line2.id]["outcome"], "failed")

    def test_unknown_outcome_records_error_on_retrying_line(self):
        self._topup(1000.0)
        batch = self._make_batch(amount=50.0, msisdn="254700000007")
        line = batch.line_ids[0]
        batch.action_submit()
        batch.action_start_processing()
        with patch(
            "odoo.addons.oa_airtime_connector_at.models.telco_adapter_at.requests.post",
            side_effect=ConnectionError("boom"),
        ):
            self.env["oa.disbursement.dispatcher"]._dispatch_group(self.credential, line)
        self.assertEqual(line.state, "retrying")
        self.assertEqual(line.error_code, "transport_error")
        self.assertEqual(line.error_message, "boom")

    def _post_returning(self, status_code=201, payload=None, text=""):
        response = MagicMock(status_code=status_code, text=text)
        response.json.return_value = payload
        return patch(
            "odoo.addons.oa_airtime_connector_at.models.telco_adapter_at.requests.post",
            return_value=response,
        )

    def test_http_rejection_fails_line_with_reason_and_refunds(self):
        self._topup(1000.0)
        batch = self._make_batch(amount=50.0, msisdn="254700000008")
        line = batch.line_ids[0]
        batch.action_submit()
        batch.action_start_processing()
        with self._post_returning(401, text="The supplied authentication is invalid"):
            self.env["oa.disbursement.dispatcher"]._dispatch_group(self.credential, line)
        self.assertEqual(line.state, "failed")
        self.assertEqual(line.error_code, "http_401")
        self.assertIn("The supplied authentication is invalid", line.error_message)
        self.assertIn("The supplied authentication is invalid", line.attempt_ids[-1].error_message)

    def test_rate_limit_is_not_a_definite_rejection(self):
        self._topup(1000.0)
        line = self._make_batch(amount=50.0, msisdn="254700000009").line_ids[0]
        with self._post_returning(429, text="Too many requests"):
            outcomes = self.env["oa.telco.adapter.at"].send(self.credential, line, {line.id: "k1"})
        self.assertEqual(outcomes[line.id]["outcome"], "timeout_unknown")

    def test_non_object_body_is_unknown(self):
        self._topup(1000.0)
        line = self._make_batch(amount=50.0, msisdn="254700000013").line_ids[0]
        with self._post_returning(201, None, text="null"):
            outcomes = self.env["oa.telco.adapter.at"].send(self.credential, line, {line.id: "k1"})
        self.assertEqual(outcomes[line.id]["outcome"], "timeout_unknown")

    def test_nothing_sent_is_failure(self):
        self._topup(1000.0)
        line = self._make_batch(amount=50.0, msisdn="254700000010").line_ids[0]
        payload = {"errorMessage": "Insufficient Balance", "numSent": 0, "responses": []}
        with self._post_returning(201, payload):
            outcomes = self.env["oa.telco.adapter.at"].send(self.credential, line, {line.id: "k1"})
        self.assertEqual(outcomes[line.id]["outcome"], "failed")
        self.assertIn("Insufficient Balance", outcomes[line.id]["error_message"])

    def test_recipient_is_sent_in_international_format(self):
        self._topup(1000.0)
        line = self._make_batch(amount=10.0, msisdn="254700000011").line_ids[0]
        payload = {"numSent": 1, "responses": [{"status": "Sent", "requestId": "ATQid_2"}]}
        with self._post_returning(201, payload) as mock_post:
            self.env["oa.telco.adapter.at"].send(self.credential, line, {line.id: "k1"})
        recipients = json.loads(mock_post.call_args.kwargs["data"]["recipients"])
        self.assertEqual(recipients, [{"phoneNumber": "+254700000011", "amount": "KES 10.00"}])

    def test_blocked_resend_keeps_first_attempt_reason(self):
        self._topup(1000.0)
        batch = self._make_batch(amount=50.0, msisdn="254700000012")
        line = batch.line_ids[0]
        batch.action_submit()
        batch.action_start_processing()
        dispatcher = self.env["oa.disbursement.dispatcher"]
        with patch(
            "odoo.addons.oa_airtime_connector_at.models.telco_adapter_at.requests.post",
            side_effect=ConnectionError("boom"),
        ):
            dispatcher._dispatch_group(self.credential, line)
            dispatcher._dispatch_group(self.credential, line)
        self.assertEqual(line.state, "retrying")
        self.assertEqual(line.error_code, "transport_error")
        self.assertIn("Blocked re-send", line.error_message)
        self.assertIn("First attempt: boom", line.error_message)

    def test_transport_failure_maps_all_lines_to_timeout_unknown(self):
        self._topup(1000.0)
        batch = self._make_batch(amount=50.0, msisdn="254700000004")
        line = batch.line_ids[0]
        adapter = self.env["oa.telco.adapter.at"]
        with patch(
            "odoo.addons.oa_airtime_connector_at.models.telco_adapter_at.requests.post",
            side_effect=ConnectionError("boom"),
        ):
            outcomes = adapter.send(self.credential, line, {line.id: "k1"})
        self.assertEqual(outcomes[line.id]["outcome"], "timeout_unknown")

    def test_duplicate_guard_blocks_resend_within_grace_window(self):
        self._topup(1000.0)
        batch = self._make_batch(amount=50.0, msisdn="254700000003")
        line = batch.line_ids[0]
        line._action_reserve()
        self.env["oa.disbursement.line.attempt"].create(
            {
                "line_id": line.id,
                "attempt_no": 1,
                "aggregator_id": self.aggregator.id,
                "idempotency_key": "k1",
                "outcome": "timeout_unknown",
                "started_at": fields.Datetime.now(),
            }
        )
        adapter = self.env["oa.telco.adapter.at"]
        self.assertEqual(adapter._guard_against_duplicate_attempt(line), "blocked_recent_unknown")

    def test_credential_inputs_encrypt_and_blank_keeps_existing(self):
        credential = self.env["oa.telco.credential"].create(
            {
                "aggregator_id": self.aggregator.id,
                "environment": "sandbox",
                "username_input": "sandbox",
                "api_key_input": "key-1",
            }
        )
        self.assertEqual(credential.get_credentials(), {"username": "sandbox", "apiKey": "key-1"})
        self.assertNotIn("key-1", credential.credentials_encrypted)
        # Re-read as the form does after save: the typed secret is never read back.
        credential.invalidate_recordset()
        self.assertFalse(credential.api_key_input)
        credential.write({"api_key_input": "key-2"})
        self.assertEqual(credential.get_credentials(), {"username": "sandbox", "apiKey": "key-2"})

    def test_encryption_key_falls_back_to_system_parameter(self):
        saved = config.get("oa_airtime_credential_key")
        config["oa_airtime_credential_key"] = False
        try:
            self.env["ir.config_parameter"].sudo().set_param(
                "oa_airtime.credential_key", Fernet.generate_key().decode()
            )
            credential = self.env["oa.telco.credential"].create(
                {"aggregator_id": self.aggregator.id, "api_key_input": "k"}
            )
            self.assertEqual(credential.get_credentials(), {"apiKey": "k"})
        finally:
            config["oa_airtime_credential_key"] = saved

    def test_check_account_returns_balance(self):
        with patch(
            "odoo.addons.oa_airtime_connector_at.models.telco_adapter_at.requests.get"
        ) as mock_get:
            mock_get.return_value = MagicMock(
                status_code=200, json=lambda: {"UserData": {"balance": "KES 150.00"}}
            )
            action = self.credential.action_check_account()
        self.assertIn("KES 150.00", action["params"]["message"])
        self.assertIn("sandbox", mock_get.call_args.args[0])

    def test_check_account_rejected_raises(self):
        with patch(
            "odoo.addons.oa_airtime_connector_at.models.telco_adapter_at.requests.get"
        ) as mock_get:
            mock_get.return_value = MagicMock(status_code=401, text="The supplied authentication is invalid")
            with self.assertRaises(UserError):
                self.credential.action_check_account()

    def test_one_platform_credential_serves_every_organization(self):
        """Regression test: an organization with no credential of its own must use the platform one,
        not fail its sends with no_credential."""
        other_org = self.env["oa.organization"].create(
            {
                "name": "Second Org",
                "code": "SECONDORG",
                "partner_id": self.partner.id,
                "currency_id": self.currency_kes.id,
            }
        )
        line = self.env["oa.disbursement.line"].new({"organization_id": other_org.id})
        self.assertEqual(self.env["oa.disbursement.dispatcher"]._resolve_credential(line), self.credential)

    def test_send_posts_to_the_airtime_send_endpoint(self):
        """Regression test: sends went to the retired payments.africastalking.com/mobile/airtime/request
        path, which Africa's Talking answers with a 404."""
        self._topup(1000.0)
        line = self._make_batch(amount=5.0, msisdn="254700000020").line_ids[0]
        adapter = self.env["oa.telco.adapter.at"]
        live = self.env["oa.telco.credential"].create(
            {"aggregator_id": self.aggregator.id, "environment": "live"}
        )
        live.set_credentials({"username": "app", "apiKey": "live_key"})
        for credential, expected_url in (
            (self.credential, "https://api.sandbox.africastalking.com/version1/airtime/send"),
            (live, "https://api.africastalking.com/version1/airtime/send"),
        ):
            with patch(
                "odoo.addons.oa_airtime_connector_at.models.telco_adapter_at.requests.post"
            ) as mock_post:
                mock_post.return_value = MagicMock(
                    status_code=201,
                    json=MagicMock(return_value={"responses": [{"status": "Sent", "requestId": "r"}]}),
                )
                adapter.send(credential, line, {line.id: "k"})
            self.assertEqual(mock_post.call_args.args[0], expected_url)
            recipients = json.loads(mock_post.call_args.kwargs["data"]["recipients"])
            self.assertEqual(recipients, [{"phoneNumber": "+254700000020", "amount": "KES 5.00"}])
