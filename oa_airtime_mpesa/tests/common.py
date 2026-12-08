from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet

from odoo.tools import config

from ..models import daraja

DARAJA = "odoo.addons.oa_airtime_mpesa.models.daraja.requests"


def _response(status, body):
    response = MagicMock(status_code=status, text=str(body))
    response.json.return_value = body
    return response


class FakeDaraja:
    """Stands in for Safaricom: hands out tokens, accepts STK pushes and answers queries with whatever
    the test sets in `query`."""

    def __init__(self):
        self.pushes = []
        self.queries = []
        self.push_response = None
        self.query = (200, {"ResponseCode": "0", "ResultCode": "0", "ResultDesc": "The service request is processed successfully."})

    def get(self, url, **kwargs):
        return _response(200, {"access_token": "test-token", "expires_in": "3599"})

    def post(self, url, json=None, headers=None, timeout=None):
        if url.endswith("/mpesa/stkpush/v1/processrequest"):
            self.pushes.append({"url": url, "body": json, "headers": headers})
            if self.push_response:
                return _response(*self.push_response)
            return _response(
                200,
                {
                    "MerchantRequestID": f"mr-{len(self.pushes)}",
                    "CheckoutRequestID": f"ws_CO_test_{len(self.pushes)}",
                    "ResponseCode": "0",
                    "ResponseDescription": "Success. Request accepted for processing",
                    "CustomerMessage": "Success. Request accepted for processing",
                },
            )
        if url.endswith("/mpesa/stkpushquery/v1/query"):
            self.queries.append(json)
            return _response(*self.query)
        raise AssertionError(f"unexpected Daraja call {url}")

    def patch(self):
        return patch.multiple(DARAJA, get=self.get, post=self.post)


def setup_mpesa(env, **values):
    config["oa_airtime_credential_key"] = Fernet.generate_key().decode()
    daraja.clear_token_cache()
    mpesa = env["oa.mpesa.config"]._get()
    mpesa.write(
        {
            "enabled": True,
            "environment": "sandbox",
            "shortcode_type": "paybill",
            "business_shortcode": "174379",
            "callback_base_url": "https://erp.example.com",
            **values,
        }
    )
    mpesa._set_secrets(consumer_key="ck", consumer_secret="cs", passkey="pk")
    return mpesa


def callback_payload(checkout_id, result_code=0, amount=None, receipt="SKX1234ABC"):
    callback = {
        "MerchantRequestID": "mr-1",
        "CheckoutRequestID": checkout_id,
        "ResultCode": result_code,
        "ResultDesc": "The service request is processed successfully." if result_code == 0 else "Request cancelled by user",
    }
    if result_code == 0:
        callback["CallbackMetadata"] = {
            "Item": [
                {"Name": "Amount", "Value": amount},
                {"Name": "MpesaReceiptNumber", "Value": receipt},
                {"Name": "TransactionDate", "Value": 20261102195100},
                {"Name": "PhoneNumber", "Value": 254768626689},
            ]
        }
    return {"Body": {"stkCallback": callback}}
