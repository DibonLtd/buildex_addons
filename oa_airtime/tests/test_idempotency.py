from odoo.tools import mute_logger
from odoo.tests import tagged

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestIdempotency(OaAirtimeTestCommon):
    def test_begin_new_then_replay_then_conflict(self):
        Key = self.env["oa.idempotency.key"]
        record, outcome = Key._begin(self.organization, "req-1", "disbursement_single", "hash-a")
        self.assertEqual(outcome, "new")
        record._complete({"ok": True}, res_model="oa.disbursement.batch", res_id=1)

        record2, outcome2 = Key._begin(self.organization, "req-1", "disbursement_single", "hash-a")
        self.assertEqual(outcome2, "replay")
        self.assertEqual(record2.id, record.id)

        record3, outcome3 = Key._begin(self.organization, "req-1", "disbursement_single", "hash-b")
        self.assertEqual(outcome3, "conflict")

    def test_begin_in_progress_blocks_concurrent_duplicate(self):
        Key = self.env["oa.idempotency.key"]
        Key._begin(self.organization, "req-2", "disbursement_single", "hash-a")
        _, outcome = Key._begin(self.organization, "req-2", "disbursement_single", "hash-a")
        self.assertEqual(outcome, "in_progress")

    def test_begin_failed_can_retry(self):
        Key = self.env["oa.idempotency.key"]
        record, _ = Key._begin(self.organization, "req-3", "disbursement_single", "hash-a")
        record._fail()
        record2, outcome = Key._begin(self.organization, "req-3", "disbursement_single", "hash-a")
        self.assertEqual(outcome, "new")
        self.assertEqual(record2.id, record.id)

    @mute_logger("odoo.sql_db")
    def test_duplicate_dedup_hash_within_batch_is_rejected(self):
        batch = self._make_batch(amount=100.0, msisdn="254700000001")
        with self.assertRaises(Exception):
            with self.env.cr.savepoint():
                self.env["oa.disbursement.line"].create(
                    {
                        "batch_id": batch.id,
                        "msisdn": "254700000001",
                        "product_id": self.product.id,
                        "requested_amount": 100.0,
                        "request_currency_id": self.currency_kes.id,
                        "fx_rate_locked": 1.0,
                        "idempotency_key": "different-key",
                    }
                )
