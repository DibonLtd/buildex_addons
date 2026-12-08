import json

from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install", "oa_airtime_api")
class TestIdempotencyApi(HttpCase):
    def setUp(self):
        super().setUp()
        self.currency = self.env.ref("base.KES")
        self.currency.active = True
        partner = self.env["res.partner"].create({"name": "API Test Org Partner"})
        self.organization = self.env["oa.organization"].create(
            {
                "name": "API Test Org",
                "code": "APITEST",
                "partner_id": partner.id,
                "currency_id": self.currency.id,
                "approval_required": False,
            }
        )
        operator = self.env["oa.telco.operator"].create(
            {"name": "API Operator", "code": "APIOP", "country_code": "KE"}
        )
        self.product = self.env["oa.telco.product"].create(
            {
                "name": "API Airtime",
                "code": "API_AIRTIME",
                "operator_id": operator.id,
                "product_type": "airtime",
                "country_code": "KE",
                "currency_id": self.currency.id,
                "min_amount": 5,
                "max_amount": 10000,
            }
        )
        _key_record, self.raw_key = self.env["oa.api.key"].generate_key(
            self.organization,
            "test key",
            scope_codes=[
                "disbursements:write",
                "disbursements:read",
                "wallet:write",
                "wallet:read",
                "ledger:read",
            ],
        )

    def _post(self, path, body, idempotency_key=None):
        headers = {"Authorization": f"Bearer {self.raw_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return self.url_open(path, data=json.dumps(body).encode(), headers=headers)

    def test_replay_same_key_returns_same_snapshot(self):
        body = {
            "msisdn": "254700000099",
            "product_id": self.product.id,
            "requested_amount": 50,
            "dry_run": True,
        }
        response1 = self._post("/api/v1/disbursements/single", body, idempotency_key="idem-1")
        self.assertEqual(response1.status_code, 201)
        snapshot1 = json.loads(response1.content)

        response2 = self._post("/api/v1/disbursements/single", body, idempotency_key="idem-1")
        self.assertEqual(response2.status_code, 200)
        self.assertEqual(json.loads(response2.content)["id"], snapshot1["id"])

    def test_send_the_wallet_cant_cover_is_refused_with_402(self):
        body = {"msisdn": "254700000099", "product_id": self.product.id, "requested_amount": 50}
        response = self._post("/api/v1/disbursements/single", body, idempotency_key="idem-funds")
        self.assertEqual(response.status_code, 402)
        self.assertEqual(json.loads(response.content)["error"], "insufficient_funds")
        self.assertFalse(
            self.env["oa.disbursement.batch"].search([("organization_id", "=", self.organization.id)])
        )

    def test_same_key_different_body_conflicts(self):
        body1 = {
            "msisdn": "254700000099",
            "product_id": self.product.id,
            "requested_amount": 50,
            "dry_run": True,
        }
        body2 = dict(body1, msisdn="254700000098")
        self._post("/api/v1/disbursements/single", body1, idempotency_key="idem-2")
        response = self._post("/api/v1/disbursements/single", body2, idempotency_key="idem-2")
        self.assertEqual(response.status_code, 409)

    def test_missing_idempotency_key_is_rejected(self):
        body = {
            "msisdn": "254700000099",
            "product_id": self.product.id,
            "requested_amount": 50,
            "dry_run": True,
        }
        response = self._post("/api/v1/disbursements/single", body)
        self.assertEqual(response.status_code, 400)

    def test_missing_bearer_token_is_unauthorized(self):
        response = self.url_open("/api/v1/wallet/balance")
        self.assertEqual(response.status_code, 401)

    def test_rate_limit_enforced_before_business_logic(self):
        api_key = self.env["oa.api.key"].sudo().search(
            [("organization_id", "=", self.organization.id)], limit=1
        )
        usage_model = self.env["oa.api.key.usage"].sudo()
        allowed = True
        for _ in range(5):
            allowed = usage_model._increment_and_check(api_key, limit_per_minute=3)
        self.assertFalse(allowed)

    def test_same_number_written_two_ways_in_one_batch_is_rejected(self):
        body = {
            "dry_run": True,
            "lines": [
                {"msisdn": "0712345678", "product_id": self.product.id, "requested_amount": 50},
                {"msisdn": "+254 712 345 678", "product_id": self.product.id, "requested_amount": 50},
            ],
        }
        response = self._post("/api/v1/disbursements/batches", body, idempotency_key="idem-dupe")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["error"], "duplicate_msisdn")

    def test_numbers_are_stored_in_one_format(self):
        body = {"msisdn": "0712 345 678", "product_id": self.product.id, "requested_amount": 50, "dry_run": True}
        response = self._post("/api/v1/disbursements/single", body, idempotency_key="idem-format")
        batch = self.env["oa.disbursement.batch"].browse(json.loads(response.content)["id"])
        self.assertEqual(batch.line_ids.msisdn, "254712345678")
