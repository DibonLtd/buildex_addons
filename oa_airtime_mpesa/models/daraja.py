"""Thin client for the three Safaricom Daraja calls the top-up flow needs: an OAuth token, an STK Push
(the PIN prompt on the client's phone) and an STK Push Query (Safaricom's own answer on whether that
prompt was paid). Kept free of Odoo models so the HTTP shapes are easy to read and to mock in tests."""

import base64
import logging
import time
from datetime import datetime

import pytz
import requests

_logger = logging.getLogger(__name__)

SANDBOX_URL = "https://sandbox.safaricom.co.ke"
LIVE_URL = "https://api.safaricom.co.ke"
TIMEOUT = 30
# Daraja answers a query for a prompt the customer hasn't finished yet with this error instead of a result.
STILL_PROCESSING_ERROR = "500.001.1001"

# (base_url, consumer_key) -> (token, expires_at). Tokens last an hour; we renew a minute early.
_token_cache = {}


class DarajaError(Exception):
    """Daraja refused the call or couldn't be reached. Nothing about the payment is known from it."""


class DarajaStillProcessing(Exception):
    """The customer hasn't finished (or Safaricom hasn't settled) the prompt yet. Ask again later."""


def base_url(environment):
    return LIVE_URL if environment == "live" else SANDBOX_URL


def clear_token_cache():
    _token_cache.clear()


def _token(settings):
    cache_key = (settings["base_url"], settings["consumer_key"])
    cached = _token_cache.get(cache_key)
    if cached and cached[1] > time.time():
        return cached[0]
    try:
        response = requests.get(
            f"{settings['base_url']}/oauth/v1/generate",
            params={"grant_type": "client_credentials"},
            auth=(settings["consumer_key"], settings["consumer_secret"]),
            timeout=TIMEOUT,
        )
    except (requests.RequestException, OSError) as exc:
        raise DarajaError(f"Couldn't reach M-Pesa: {exc}") from exc
    if response.status_code != 200:
        raise DarajaError(
            f"M-Pesa rejected the consumer key/secret (HTTP {response.status_code}): {response.text[:300]}"
        )
    try:
        data = response.json()
        token = data["access_token"]
        expires_in = int(data.get("expires_in") or 3599)
    except (ValueError, KeyError, TypeError) as exc:
        raise DarajaError(f"Unexpected M-Pesa token response: {response.text[:300]}") from exc
    _token_cache[cache_key] = (token, time.time() + max(expires_in - 60, 0))
    return token


def check_credentials(settings):
    """Fetches a fresh token, which proves the consumer key and secret are right for this environment."""
    _token_cache.pop((settings["base_url"], settings["consumer_key"]), None)
    _token(settings)


def _timestamp():
    # Daraja expects the timestamp in Kenyan time; the password embeds it, so both must match.
    return datetime.now(pytz.timezone("Africa/Nairobi")).strftime("%Y%m%d%H%M%S")


def _password(settings, timestamp):
    raw = f"{settings['business_shortcode']}{settings['passkey']}{timestamp}"
    return base64.b64encode(raw.encode()).decode()


def _post(settings, path, body):
    headers = {"Authorization": f"Bearer {_token(settings)}", "Content-Type": "application/json"}
    try:
        response = requests.post(f"{settings['base_url']}{path}", json=body, headers=headers, timeout=TIMEOUT)
    except (requests.RequestException, OSError) as exc:
        raise DarajaError(f"Couldn't reach M-Pesa: {exc}") from exc
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return response.status_code, data, response.text[:300]


def stk_push(settings, phone, amount, account_reference, description, callback_url):
    """Sends the PIN prompt. Returns Daraja's response (MerchantRequestID, CheckoutRequestID, ...)."""
    timestamp = _timestamp()
    body = {
        "BusinessShortCode": settings["business_shortcode"],
        "Password": _password(settings, timestamp),
        "Timestamp": timestamp,
        "TransactionType": settings["transaction_type"],
        "Amount": int(amount),
        "PartyA": phone,
        "PartyB": settings["party_b"],
        "PhoneNumber": phone,
        "CallBackURL": callback_url,
        "AccountReference": account_reference[:12],
        "TransactionDesc": description[:13],
    }
    status, data, text = _post(settings, "/mpesa/stkpush/v1/processrequest", body)
    if status != 200 or str(data.get("ResponseCode")) != "0" or not data.get("CheckoutRequestID"):
        message = data.get("errorMessage") or data.get("ResponseDescription") or text
        raise DarajaError(f"M-Pesa didn't send the prompt (HTTP {status}): {message}")
    return data


def stk_query(settings, checkout_request_id):
    """Asks Safaricom how a prompt ended. Returns (result_code, result_desc) once it has ended; raises
    DarajaStillProcessing while the customer still has the prompt open."""
    timestamp = _timestamp()
    body = {
        "BusinessShortCode": settings["business_shortcode"],
        "Password": _password(settings, timestamp),
        "Timestamp": timestamp,
        "CheckoutRequestID": checkout_request_id,
    }
    status, data, text = _post(settings, "/mpesa/stkpushquery/v1/query", body)
    if data.get("errorCode") == STILL_PROCESSING_ERROR:
        raise DarajaStillProcessing(data.get("errorMessage") or "The transaction is being processed")
    if status != 200 or data.get("ResultCode") in (None, ""):
        message = data.get("errorMessage") or data.get("ResponseDescription") or text
        raise DarajaError(f"M-Pesa couldn't report the payment's result (HTTP {status}): {message}")
    return str(data["ResultCode"]), data.get("ResultDesc") or ""
