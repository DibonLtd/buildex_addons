import base64
from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged

from odoo.addons.oa_airtime.tests.common import OaAirtimeTestCommon

from .common import FakeDaraja, callback_payload, setup_mpesa


@tagged("post_install", "-at_install", "oa_airtime_mpesa")
class TestMpesaPayment(OaAirtimeTestCommon):
    def setUp(self):
        super().setUp()
        self.mpesa = setup_mpesa(self.env)
        self.fake = FakeDaraja()
        patcher = self.fake.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        self.Payment = self.env["oa.mpesa.payment"]

    def _start(self, amount=500, phone="0768626689"):
        return self.Payment._start(self.organization, phone, amount, self.env.user)

    def _available(self):
        self.wallet.invalidate_recordset()
        return self.wallet.available_balance

    def test_prompt_goes_to_the_paybill_with_the_callback_token(self):
        payment = self._start()
        push = self.fake.pushes[0]
        body = push["body"]
        self.assertEqual(push["url"], "https://sandbox.safaricom.co.ke/mpesa/stkpush/v1/processrequest")
        self.assertEqual(push["headers"]["Authorization"], "Bearer test-token")
        self.assertEqual(body["TransactionType"], "CustomerPayBillOnline")
        self.assertEqual((body["BusinessShortCode"], body["PartyB"]), ("174379", "174379"))
        self.assertEqual((body["Amount"], body["PartyA"], body["PhoneNumber"]), (500, "254768626689", "254768626689"))
        self.assertEqual(body["AccountReference"], "TESTORG")
        self.assertEqual(base64.b64decode(body["Password"]).decode(), f"174379pk{body['Timestamp']}")
        self.assertEqual(
            body["CallBackURL"], f"https://erp.example.com/oa/mpesa/stk/callback/{self.mpesa.callback_token}"
        )
        self.assertEqual((payment.state, payment.checkout_request_id), ("pending", "ws_CO_test_1"))

    def test_a_till_prompt_is_buy_goods_to_the_till(self):
        self.mpesa.write({"shortcode_type": "till", "business_shortcode": "7001234", "till_number": "5551234"})
        self._start()
        body = self.fake.pushes[0]["body"]
        self.assertEqual(body["TransactionType"], "CustomerBuyGoodsOnline")
        self.assertEqual((body["BusinessShortCode"], body["PartyB"]), ("7001234", "5551234"))

    def test_confirmed_payment_credits_the_wallet_once(self):
        before = self._available()
        payment = self._start(amount=500)
        self.Payment._handle_callback(callback_payload(payment.checkout_request_id, amount=500))
        self.assertEqual(payment.state, "paid")
        self.assertEqual(self._available(), before + 500)
        topup = payment.topup_id
        self.assertEqual((topup.state, topup.payment_reference, topup.amount), ("approved", "SKX1234ABC", 500))
        self.assertEqual(topup.decided_by_id.id, self.env.ref("base.user_root").id)
        # Safaricom repeating the callback, the cron and the status page must not credit it again.
        self.Payment._handle_callback(callback_payload(payment.checkout_request_id, amount=500))
        payment._settle()
        self.assertEqual(self._available(), before + 500)
        self.assertEqual(self.env["oa.wallet.topup"].search_count([("mpesa_payment_id", "=", payment.id)]), 1)

    def test_a_forged_success_callback_credits_nothing(self):
        """The callback isn't signed: if Safaricom's own query says the prompt wasn't paid, nothing moves."""
        before = self._available()
        payment = self._start()
        self.fake.query = (200, {"ResponseCode": "0", "ResultCode": "1032", "ResultDesc": "Request cancelled by user"})
        self.Payment._handle_callback(callback_payload(payment.checkout_request_id, amount=500))
        self.assertEqual(payment.state, "failed")
        self.assertEqual(payment._failure_message(), "The M-Pesa prompt was cancelled on the phone.")
        self.assertFalse(payment.topup_id)
        self.assertEqual(self._available(), before)

    def test_still_processing_stays_pending_until_the_cron_settles_it(self):
        payment = self._start()
        self.fake.query = (500, {"errorCode": "500.001.1001", "errorMessage": "The transaction is being processed"})
        self.Payment._handle_callback(callback_payload(payment.checkout_request_id, amount=500))
        self.assertEqual(payment.state, "pending")

        self.fake.query = (200, {"ResponseCode": "0", "ResultCode": "0", "ResultDesc": "ok"})
        old = fields.Datetime.now() - timedelta(minutes=2)
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE oa_mpesa_payment SET create_date = %s, last_query_at = %s WHERE id = %s", (old, old, payment.id)
        )
        payment.invalidate_recordset()
        self.Payment._cron_settle_pending()
        self.assertEqual(payment.state, "paid")
        self.assertEqual(payment.topup_id.payment_reference, "SKX1234ABC")

    def test_a_missing_callback_is_settled_by_the_cron_and_the_receipt_filled_in_later(self):
        payment = self._start()
        old = fields.Datetime.now() - timedelta(minutes=2)
        self.env.flush_all()
        self.env.cr.execute("UPDATE oa_mpesa_payment SET create_date = %s WHERE id = %s", (old, payment.id))
        payment.invalidate_recordset()
        self.Payment._cron_settle_pending()
        self.assertEqual(payment.state, "paid")
        self.assertEqual(payment.topup_id.payment_reference, payment.checkout_request_id)
        self.Payment._handle_callback(callback_payload(payment.checkout_request_id, amount=500, receipt="SKXLATE001"))
        self.assertEqual(payment.topup_id.payment_reference, "SKXLATE001")

    def test_a_different_amount_in_the_callback_waits_for_review(self):
        before = self._available()
        payment = self._start(amount=500)
        self.Payment._handle_callback(callback_payload(payment.checkout_request_id, amount=5))
        self.assertEqual(payment.state, "review")
        self.assertEqual(self._available(), before)
        super_admin = new_test_user(
            self.env, login="mpesa.reviewer", groups="base.group_user,oa_airtime.group_oa_super_admin"
        )
        payment.with_user(super_admin).action_credit_after_review()
        self.assertEqual(payment.state, "paid")
        self.assertEqual(self._available(), before + 500)
        self.assertEqual(payment.topup_id.decided_by_id, super_admin)

    def test_a_refused_prompt_records_nothing(self):
        self.fake.push_response = (400, {"errorCode": "400.002.02", "errorMessage": "Bad Request - Invalid PhoneNumber"})
        with self.assertRaisesRegex(UserError, "couldn't send the payment prompt"):
            self._start()
        self.assertFalse(self.Payment.search([("organization_id", "=", self.organization.id)]))

    def test_bad_requests_never_reach_safaricom(self):
        for amount, phone, message in (
            (10.5, "0768626689", "whole amount"),
            (0, "0768626689", "whole amount"),
            (250001, "0768626689", "whole amount"),
            (100, "12345", "Safaricom number"),
        ):
            with self.assertRaisesRegex(UserError, message):
                self._start(amount=amount, phone=phone)
        self.mpesa.enabled = False
        with self.assertRaisesRegex(UserError, "isn't available"):
            self._start()
        self.assertFalse(self.fake.pushes)

    def test_a_receipt_credited_through_mpesa_cant_be_quoted_on_a_manual_request(self):
        payment = self._start()
        self.Payment._handle_callback(callback_payload(payment.checkout_request_id, amount=500, receipt="SKXDUP0001"))
        with self.assertRaisesRegex(UserError, "already"):
            self.env["oa.wallet.topup"]._request(self.organization, 500, self.currency_kes, "skxdup0001")

    def test_secrets_are_encrypted_and_a_blank_one_keeps_what_is_saved(self):
        self.assertNotIn("pk", self.mpesa.credentials_encrypted)
        self.mpesa._set_secrets(consumer_key="new-ck", consumer_secret="", passkey=None)
        self.assertEqual(self.mpesa._secrets(), {"consumer_key": "new-ck", "consumer_secret": "cs", "passkey": "pk"})
        self.mpesa.credentials_encrypted = False
        self.assertFalse(self.env["oa.mpesa.config"]._get_ready())
