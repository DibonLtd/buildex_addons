import json
import re

from odoo.tests import HttpCase, new_test_user, tagged

from .common import FakeDaraja, callback_payload, setup_mpesa


@tagged("post_install", "-at_install", "oa_airtime_mpesa")
class TestMpesaPortal(HttpCase):
    def setUp(self):
        super().setUp()
        kes = self.env.ref("base.KES")
        kes.active = True
        partner = self.env["res.partner"].create({"name": "M-Pesa Org"})
        self.organization = self.env["oa.organization"].create(
            {"name": "M-Pesa Org", "code": "MPESAORG", "partner_id": partner.id, "currency_id": kes.id}
        )
        for login, role in (("mpesa.agent", "agent"), ("mpesa.finance", "finance")):
            user = new_test_user(self.env, login=login, groups="base.group_portal")
            self.env["oa.organization.member"].create(
                {"organization_id": self.organization.id, "user_id": user.id, "role": role}
            )
        new_test_user(self.env, login="mpesa.super", groups="base.group_user,oa_airtime.group_oa_super_admin")
        self.mpesa = setup_mpesa(self.env)
        self.fake = FakeDaraja()
        patcher = self.fake.patch()
        patcher.start()
        self.addCleanup(patcher.stop)

    def _wallet_form(self):
        page = self.url_open("/my/wallet").text
        return page, {
            "csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page).group(1),
            "mpesa_nonce": re.search(r'name="mpesa_nonce" value="([^"]+)"', page).group(1),
        }

    def test_pay_from_the_wallet_page_and_watch_it_land(self):
        self.authenticate("mpesa.agent", "mpesa.agent")
        page, form = self._wallet_form()
        self.assertIn("Pay with M-Pesa", page)
        self.assertIn("Request a Top-Up", page)  # the manual request stays
        response = self.url_open(
            "/my/wallet/mpesa", data={**form, "amount": "1000", "phone": "0768626689"}, allow_redirects=False
        )
        payment = self.env["oa.mpesa.payment"].search([("organization_id", "=", self.organization.id)])
        self.assertTrue(response.headers["Location"].endswith(f"/my/wallet/mpesa/{payment.id}"))
        status = self.url_open(f"/my/wallet/mpesa/{payment.id}").text
        self.assertIn("Check the phone", status)

        # Submitting the same form again (double click, back button) doesn't send a second prompt.
        again = self.url_open(
            "/my/wallet/mpesa", data={**form, "amount": "1000", "phone": "0768626689"}, allow_redirects=False
        )
        self.assertTrue(again.headers["Location"].endswith(f"/my/wallet/mpesa/{payment.id}"))
        self.assertEqual(len(self.fake.pushes), 1)

        callback = self.url_open(
            self.mpesa._callback_url().replace("https://erp.example.com", ""),
            data=json.dumps(callback_payload(payment.checkout_request_id, amount=1000)),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(callback.json(), {"ResultCode": 0, "ResultDesc": "Accepted"})
        payment.invalidate_recordset()
        self.assertEqual(payment.state, "paid")
        self.assertIn("was added to your wallet", self.url_open(f"/my/wallet/mpesa/{payment.id}").text)

    def test_a_bad_phone_is_sent_back_to_the_form(self):
        self.authenticate("mpesa.agent", "mpesa.agent")
        _page, form = self._wallet_form()
        response = self.url_open("/my/wallet/mpesa", data={**form, "amount": "100", "phone": "123"}, allow_redirects=False)
        self.assertIn("oa_mpesa_error=invalid_phone", response.headers["Location"])
        self.assertFalse(self.fake.pushes)

    def test_finance_members_cant_pay_and_the_form_is_hidden_when_off(self):
        self.authenticate("mpesa.finance", "mpesa.finance")
        self.assertNotIn("Pay with M-Pesa", self.url_open("/my/wallet").text)
        self.authenticate("mpesa.agent", "mpesa.agent")
        self.mpesa.enabled = False
        page = self.url_open("/my/wallet").text
        self.assertNotIn("Pay with M-Pesa", page)
        self.assertIn("Request a Top-Up", page)

    def test_a_callback_with_the_wrong_token_is_ignored(self):
        response = self.url_open(
            "/oa/mpesa/stk/callback/not-the-token",
            data=json.dumps(callback_payload("ws_CO_test_1", amount=1)),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.fake.queries)

    def test_only_super_admins_see_the_settings_page(self):
        self.authenticate("mpesa.agent", "mpesa.agent")
        self.assertEqual(self.url_open("/airtime/mpesa").status_code, 404)
        self.authenticate("mpesa.super", "mpesa.super")
        page = self.url_open("/airtime/mpesa").text
        self.assertIn(self.mpesa._callback_url(), page)
        self.assertNotIn('value="ck"', page)  # saved secrets are never sent back to the browser
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = self.url_open(
            "/airtime/mpesa",
            data={
                "csrf_token": csrf,
                "environment": "live",
                "shortcode_type": "paybill",
                "business_shortcode": "600999",
                "passkey": "new-passkey",
                "enabled": "1",
                "check": "1",
            },
        )
        self.assertIn("Safaricom accepted the consumer key and secret", response.text)
        self.mpesa.invalidate_recordset()
        self.assertEqual((self.mpesa.environment, self.mpesa.business_shortcode), ("live", "600999"))
        self.assertEqual(self.mpesa._secrets()["passkey"], "new-passkey")
        self.assertEqual(self.mpesa._secrets()["consumer_key"], "ck")
