from odoo.tests.common import TransactionCase


class OaAirtimeTestCommon(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.currency_kes = cls.env.ref("base.KES")
        cls.currency_kes.active = True
        cls.partner = cls.env["res.partner"].create({"name": "Test Org Partner"})
        cls.organization = cls.env["oa.organization"].create(
            {
                "name": "Test Org",
                "code": "TESTORG",
                "partner_id": cls.partner.id,
                "currency_id": cls.currency_kes.id,
                # Approval has its own tests (test_approvals); elsewhere sends go straight through.
                "approval_required": False,
            }
        )
        cls.wallet = cls.organization.wallet_id
        cls.operator = cls.env["oa.telco.operator"].create(
            {"name": "Test Operator", "code": "TESTOP", "country_code": "KE"}
        )
        cls.product = cls.env["oa.telco.product"].create(
            {
                "name": "Test Airtime",
                "code": "TEST_AIRTIME",
                "operator_id": cls.operator.id,
                "product_type": "airtime",
                "country_code": "KE",
                "currency_id": cls.currency_kes.id,
                "min_amount": 5,
                "max_amount": 10000,
            }
        )

    def _topup(self, amount):
        return self.wallet._post_ledger_move(
            "topup",
            [
                {
                    "bucket": "platform_float",
                    "direction": "debit",
                    "amount": amount,
                    "currency_id": self.currency_kes.id,
                },
                {
                    "bucket": "org_available",
                    "direction": "credit",
                    "amount": amount,
                    "currency_id": self.currency_kes.id,
                },
            ],
            reference="test_topup",
        )

    def _make_batch(self, amount=100.0, msisdn="254700000099"):
        batch = self.env["oa.disbursement.batch"].create(
            {"organization_id": self.organization.id, "source": "manual_single"}
        )
        self.env["oa.disbursement.line"].create(
            {
                "batch_id": batch.id,
                "msisdn": msisdn,
                "product_id": self.product.id,
                "requested_amount": amount,
                "request_currency_id": self.currency_kes.id,
                "fx_rate_locked": 1.0,
                "idempotency_key": f"test:{batch.id}:{msisdn}",
            }
        )
        return batch
