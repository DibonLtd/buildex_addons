import hashlib
import hmac
import json
import logging
import secrets
from datetime import timedelta

from odoo import fields, http
from odoo.exceptions import UserError
from odoo.http import request

from odoo.addons.oa_airtime.controllers.portal import OaPortalWallet, _oa_nav_values
from odoo.addons.oa_airtime.models.oa_msisdn import normalize_msisdn

_logger = logging.getLogger(__name__)

# How often the client's status page may ask Safaricom directly, on top of the callback and the cron.
STATUS_QUERY_INTERVAL = timedelta(seconds=10)


class OaMpesaWalletPortal(OaPortalWallet):
    """'Pay with M-Pesa' on the Wallet page. The manual 'Request a Top-Up' form stays as it is, for bank
    transfers and payments made outside the prompt."""

    @http.route()
    def portal_wallet_home(self, **kwargs):
        response = super().portal_wallet_home(**kwargs)
        qcontext = getattr(response, "qcontext", None)
        if qcontext is not None and "organization" in qcontext:
            organization = qcontext["organization"]
            config = request.env["oa.mpesa.config"].sudo()._get_ready()
            user = request.env.user
            qcontext.update(
                {
                    "mpesa_available": bool(config) and organization.currency_id.name == "KES",
                    "mpesa_nonce": secrets.token_urlsafe(24),
                    "mpesa_phone": normalize_msisdn(user.partner_id.phone or ""),
                    "mpesa_payments": request.env["oa.mpesa.payment"].sudo().search(
                        [("organization_id", "=", organization.id)], limit=5
                    ),
                }
            )
        return response

    @http.route(["/my/wallet/mpesa"], type="http", auth="user", methods=["POST"], website=True, csrf=True)
    def portal_wallet_mpesa_pay(self, amount=None, phone=None, mpesa_nonce=None, **kwargs):
        member = self._get_oa_member()
        if not member or member.role == "finance":
            raise request.not_found()
        organization = member.organization_id
        try:
            amount_value = float(amount)
        except (TypeError, ValueError):
            amount_value = 0.0
        if amount_value <= 0 or not mpesa_nonce:
            return request.redirect("/my/wallet?oa_mpesa_error=invalid_amount#mpesa")

        request_hash = hashlib.sha256(f"{amount_value}:{normalize_msisdn(phone or '')}".encode()).hexdigest()
        key_record, outcome = request.env["oa.idempotency.key"].sudo()._begin(
            organization, mpesa_nonce, "wallet_mpesa_portal", request_hash
        )
        if outcome == "replay" and key_record.res_id:
            return request.redirect(f"/my/wallet/mpesa/{key_record.res_id}")
        if outcome != "new":
            return request.redirect("/my/wallet?oa_mpesa_error=already_submitted#mpesa")
        try:
            payment = request.env["oa.mpesa.payment"].sudo()._start(
                organization, phone or "", amount_value, request.env.user
            )
        except UserError as exc:
            key_record._fail()
            return request.redirect(f"/my/wallet?oa_mpesa_error={self._error_code(str(exc))}#mpesa")
        key_record._complete({"mpesa_payment_id": payment.id}, res_model="oa.mpesa.payment", res_id=payment.id)
        return request.redirect(f"/my/wallet/mpesa/{payment.id}")

    @staticmethod
    def _error_code(message):
        # Only codes travel in the URL; the page maps them to its own wording.
        for code, needle in (
            ("invalid_amount", "whole amount"),
            ("invalid_phone", "Safaricom number"),
            ("wrong_currency", "only available for wallets in KES"),
            ("unavailable", "isn't available"),
        ):
            if needle in message:
                return code
        return "not_sent"

    @http.route(["/my/wallet/mpesa/<int:payment_id>"], type="http", auth="user", website=True)
    def portal_wallet_mpesa_status(self, payment_id, **kwargs):
        member = self._get_oa_member()
        payment = request.env["oa.mpesa.payment"].sudo().browse(payment_id).exists()
        if not member or not payment or payment.organization_id != member.organization_id:
            raise request.not_found()
        now = fields.Datetime.now()
        if (
            payment.state == "pending"
            and payment.create_date <= now - STATUS_QUERY_INTERVAL
            and (not payment.last_query_at or payment.last_query_at <= now - STATUS_QUERY_INTERVAL)
        ):
            payment._settle()
        return request.render(
            "oa_airtime_mpesa.portal_mpesa_status_page",
            {
                "payment": payment,
                "organization": member.organization_id,
                "wallet": member.organization_id.wallet_id,
                **_oa_nav_values(member, "wallet"),
            },
        )


class OaMpesaCallback(http.Controller):
    @http.route(
        ["/oa/mpesa/stk/callback/<string:token>"], type="http", auth="public", methods=["POST"], csrf=False,
        save_session=False,
    )
    def mpesa_stk_callback(self, token, **kwargs):
        """Safaricom's STK Push result. The secret token in the path keeps strangers out; even with it, the
        callback is only a hint and the wallet is credited only once an STK Query confirms the payment."""
        config = request.env["oa.mpesa.config"].sudo().search([], limit=1)
        if not config or not config.callback_token or not hmac.compare_digest(token, config.callback_token):
            raise request.not_found()
        try:
            payload = json.loads(request.httprequest.get_data() or b"{}")
        except ValueError:
            payload = {}
        if isinstance(payload, dict):
            request.env["oa.mpesa.payment"].sudo()._handle_callback(payload)
        return request.make_json_response({"ResultCode": 0, "ResultDesc": "Accepted"})


class OaMpesaSettings(http.Controller):
    """The super admin's page for the install's one M-Pesa shortcode."""

    def _check_super_admin(self):
        if not request.env.user.has_group("oa_airtime.group_oa_super_admin"):
            raise request.not_found()

    def _render(self, **values):
        config = request.env["oa.mpesa.config"]._get()
        return request.render(
            "oa_airtime_mpesa.mpesa_settings_page",
            {
                "config": config,
                "saved_secrets": config._saved_secret_names(),
                "missing": config._missing(),
                "callback_url": config._callback_url(),
                "payments_url": "/odoo/action-oa_airtime_mpesa.action_oa_mpesa_payment",
                **values,
            },
        )

    @http.route("/airtime/mpesa", type="http", auth="user", methods=["GET"], website=True)
    def mpesa_settings(self, **kwargs):
        self._check_super_admin()
        return self._render()

    @http.route("/airtime/mpesa", type="http", auth="user", methods=["POST"], website=True, csrf=True)
    def mpesa_settings_save(self, **post):
        self._check_super_admin()
        config = request.env["oa.mpesa.config"]._get()
        config.write(
            {
                "environment": "live" if post.get("environment") == "live" else "sandbox",
                "shortcode_type": "till" if post.get("shortcode_type") == "till" else "paybill",
                "business_shortcode": (post.get("business_shortcode") or "").strip() or False,
                "till_number": (post.get("till_number") or "").strip() or False,
                "callback_base_url": (post.get("callback_base_url") or "").strip() or False,
            }
        )
        config._set_secrets(
            consumer_key=post.get("consumer_key"),
            consumer_secret=post.get("consumer_secret"),
            passkey=post.get("passkey"),
        )
        enable = bool(post.get("enabled"))
        if enable and not config._is_complete():
            config.enabled = False
            return self._render(error=f"Saved, but not switched on: enter {', '.join(config._missing())} first.")
        config.enabled = enable
        if post.get("check"):
            try:
                config._check_credentials()
            except UserError as exc:
                return self._render(error=f"Saved, but the connection check failed: {exc}")
            return self._render(info="Saved. Safaricom accepted the consumer key and secret.")
        return self._render(info="Saved.")
