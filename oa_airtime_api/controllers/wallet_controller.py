import json

from odoo import http
from odoo.exceptions import UserError
from odoo.http import request

from .base import get_json_body, handle_idempotency, json_response, require_api_key, write_audit_log
from .errors import ApiError


def _serialize_topup(topup):
    return {
        "id": topup.id,
        "amount": topup.amount,
        "currency": topup.currency_id.name,
        "reference": topup.reference,
        "payment_reference": topup.payment_reference,
        "state": topup.state,
        "rejection_reason": topup.rejection_reason or None,
    }


class WalletController(http.Controller):
    @http.route("/api/v1/wallet/balance", type="http", auth="none", methods=["GET"], csrf=False)
    @require_api_key("wallet:read")
    def wallet_balance(self, **kwargs):
        organization = request.oa_api_key.organization_id
        wallet = organization.wallet_id
        return json_response(
            {
                "organization_id": organization.id,
                "available_balance": wallet.available_balance,
                "reserved_balance": wallet.reserved_balance,
                "currency": wallet.currency_id.name,
            }
        )

    @http.route("/api/v1/wallet/topups", type="http", auth="none", methods=["POST"], csrf=False, readonly=False)
    @require_api_key("wallet:write")
    def wallet_topup_create(self, **kwargs):
        body = get_json_body()
        key_record, outcome = handle_idempotency("wallet_topups", body)
        if outcome == "conflict":
            raise ApiError("idempotency_key_conflict", "Idempotency-Key reused with a different body.", 409)
        if outcome == "in_progress":
            raise ApiError("idempotency_in_progress", "A request with this Idempotency-Key is in flight.", 409)
        if outcome == "replay":
            return json_response(json.loads(key_record.response_snapshot), 200)

        try:
            organization = request.oa_api_key.organization_id
            amount = body.get("amount")
            if not amount or amount <= 0:
                raise ApiError("invalid_request", "amount must be a positive number.", 400)
            currency_name = body.get("currency") or organization.currency_id.name
            currency = (
                request.env["res.currency"]
                .sudo()
                .with_context(active_test=False)
                .search([("name", "=", currency_name)], limit=1)
            )
            if not currency:
                raise ApiError("invalid_request", f"Unknown currency '{currency_name}'.", 400)
            if not body.get("payment_reference"):
                raise ApiError("invalid_request", "payment_reference is required.", 400)
            try:
                topup = (
                    request.env["oa.wallet.topup"]
                    .sudo()
                    ._request(
                        organization,
                        amount,
                        currency,
                        body["payment_reference"],
                        note=body.get("note"),
                        idempotency_key_id=key_record.id,
                    )
                )
            except UserError as exc:
                raise ApiError("invalid_request", str(exc), 400) from None
            snapshot = _serialize_topup(topup)
            key_record._complete(snapshot, res_model="oa.wallet.topup", res_id=topup.id)
            write_audit_log(organization, "wallet_topups", f"Top-up {topup.id} requested via API.")
            return json_response(snapshot, 201)
        except Exception:
            key_record._fail()
            raise

    @http.route("/api/v1/wallet/topups/<int:topup_id>", type="http", auth="none", methods=["GET"], csrf=False)
    @require_api_key("wallet:read")
    def wallet_topup_get(self, topup_id, **kwargs):
        topup = request.env["oa.wallet.topup"].sudo().browse(topup_id)
        if not topup.exists() or topup.organization_id != request.oa_api_key.organization_id:
            raise ApiError("not_found", "Top-up not found.", 404)
        return json_response(_serialize_topup(topup))

    @http.route("/api/v1/wallet/ledger-entries", type="http", auth="none", methods=["GET"], csrf=False)
    @require_api_key("ledger:read")
    def wallet_ledger_entries(self, **kwargs):
        entries = (
            request.env["oa.ledger.entry"]
            .sudo()
            .search(
                [("organization_id", "=", request.oa_api_key.organization_id.id)], order="id desc", limit=200
            )
        )
        return json_response(
            {
                "results": [
                    {
                        "id": entry.id,
                        "move_id": entry.move_id.id,
                        "bucket": entry.bucket,
                        "direction": entry.direction,
                        "amount": entry.amount,
                        "currency": entry.currency_id.name,
                    }
                    for entry in entries
                ]
            }
        )

    @http.route("/api/v1/wallet/ledger-moves/<int:move_id>", type="http", auth="none", methods=["GET"], csrf=False)
    @require_api_key("ledger:read")
    def wallet_ledger_move_get(self, move_id, **kwargs):
        move = request.env["oa.ledger.move"].sudo().browse(move_id)
        if not move.exists() or move.organization_id != request.oa_api_key.organization_id:
            raise ApiError("not_found", "Ledger move not found.", 404)
        return json_response(
            {
                "id": move.id,
                "move_type": move.move_type,
                "reference": move.reference,
                "entries": [
                    {
                        "bucket": entry.bucket,
                        "direction": entry.direction,
                        "amount": entry.amount,
                        "currency": entry.currency_id.name,
                    }
                    for entry in move.entry_ids
                ],
            }
        )
