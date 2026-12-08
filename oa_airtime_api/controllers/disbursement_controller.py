import json

from odoo import http
from odoo.http import request

from odoo.addons.oa_airtime.models.oa_disbursement import OaInsufficientFunds
from odoo.addons.oa_airtime.models.oa_msisdn import normalize_msisdn

from .base import get_json_body, handle_idempotency, json_response, require_api_key, write_audit_log
from .errors import ApiError


def _serialize_batch(batch):
    return batch._oa_api_dict()


def _serialize_line(line):
    return line._oa_api_dict()


def _resolve_product(body):
    if body.get("product_id"):
        product = request.env["oa.telco.product"].sudo().browse(body["product_id"])
    elif body.get("product_code"):
        product = request.env["oa.telco.product"].sudo().search([("code", "=", body["product_code"])], limit=1)
    else:
        raise ApiError("invalid_request", "product_id or product_code is required.", 400)
    if not product.exists():
        raise ApiError("invalid_request", "Unknown product.", 400)
    return product


def _resolve_currency(name, fallback):
    currency = (
        request.env["res.currency"]
        .sudo()
        .with_context(active_test=False)
        .search([("name", "=", name or fallback)], limit=1)
    )
    if not currency:
        raise ApiError("invalid_request", f"Unknown currency '{name}'.", 400)
    return currency


class DisbursementController(http.Controller):
    @http.route(
        "/api/v1/disbursements/single", type="http", auth="none", methods=["POST"], csrf=False, readonly=False
    )
    @require_api_key("disbursements:write")
    def disbursements_single(self, **kwargs):
        body = get_json_body()
        key_record, outcome = handle_idempotency("disbursements_single", body)
        if outcome == "conflict":
            raise ApiError(
                "idempotency_key_conflict", "Idempotency-Key reused with a different request body.", 409
            )
        if outcome == "in_progress":
            raise ApiError(
                "idempotency_in_progress", "A request with this Idempotency-Key is already in progress.", 409
            )
        if outcome == "replay":
            write_audit_log(
                request.oa_api_key.organization_id, "disbursements_single", "Idempotency replay.", replayed=True
            )
            return json_response(json.loads(key_record.response_snapshot), 200)

        try:
            organization = request.oa_api_key.organization_id
            product = _resolve_product(body)
            currency = _resolve_currency(body.get("request_currency"), organization.currency_id.name)
            if not body.get("msisdn") or not body.get("requested_amount"):
                raise ApiError("invalid_request", "msisdn and requested_amount are required.", 400)
            with request.env.cr.savepoint():
                batch = (
                    request.env["oa.disbursement.batch"]
                    .sudo()
                    .create(
                        {
                            "organization_id": organization.id,
                            "source": "api",
                            "idempotency_key_id": key_record.id,
                            "dry_run": bool(body.get("dry_run")),
                            "line_ids": [
                                (
                                    0,
                                    0,
                                    {
                                        "msisdn": body["msisdn"],
                                        "product_id": product.id,
                                        "requested_amount": body["requested_amount"],
                                        "request_currency_id": currency.id,
                                        "fx_rate_locked": 1.0,
                                        "idempotency_key": f"api-single:{key_record.id}:0",
                                    },
                                )
                            ],
                        }
                    )
                )
                batch.action_submit()
                if batch.state == "ready" and not batch.dry_run:
                    batch.action_start_processing()
            snapshot = _serialize_batch(batch)
            key_record._complete(snapshot, res_model="oa.disbursement.batch", res_id=batch.id)
            write_audit_log(organization, "disbursements_single", f"Batch {batch.name} created via API.")
            return json_response(snapshot, 201)
        except OaInsufficientFunds as error:
            key_record._fail()
            raise ApiError("insufficient_funds", error.args[0], 402) from None
        except Exception:
            key_record._fail()
            raise

    @http.route(
        "/api/v1/disbursements/batches", type="http", auth="none", methods=["POST"], csrf=False, readonly=False
    )
    @require_api_key("disbursements:write")
    def disbursements_batches_create(self, dry_run=None, **kwargs):
        body = get_json_body()
        key_record, outcome = handle_idempotency("disbursements_batches", body)
        if outcome == "conflict":
            raise ApiError("idempotency_key_conflict", "Idempotency-Key reused with a different body.", 409)
        if outcome == "in_progress":
            raise ApiError("idempotency_in_progress", "A request with this Idempotency-Key is in flight.", 409)
        if outcome == "replay":
            return json_response(json.loads(key_record.response_snapshot), 200)

        try:
            organization = request.oa_api_key.organization_id
            rows = body.get("lines", [])
            line_vals, seen = [], {}
            for index, row in enumerate(rows):
                msisdn = normalize_msisdn(str(row.get("msisdn") or ""))
                if msisdn in seen:
                    raise ApiError(
                        "duplicate_msisdn",
                        f"lines[{index}]: {msisdn} is the same number as lines[{seen[msisdn]}].",
                        400,
                    )
                seen[msisdn] = index
                product = _resolve_product(row)
                currency = _resolve_currency(row.get("request_currency"), organization.currency_id.name)
                line_vals.append(
                    (
                        0,
                        0,
                        {
                            "msisdn": row["msisdn"],
                            "product_id": product.id,
                            "requested_amount": row["requested_amount"],
                            "request_currency_id": currency.id,
                            "fx_rate_locked": 1.0,
                            "idempotency_key": f"api-batch:{key_record.id}:{index}",
                        },
                    )
                )
            is_dry_run = str(dry_run).lower() == "true" or bool(body.get("dry_run"))
            with request.env.cr.savepoint():
                batch = (
                    request.env["oa.disbursement.batch"]
                    .sudo()
                    .create(
                        {
                            "organization_id": organization.id,
                            "source": "api",
                            "idempotency_key_id": key_record.id,
                            "dry_run": is_dry_run,
                            "line_ids": line_vals,
                        }
                    )
                )
                batch.action_submit()
                if batch.state == "ready" and not batch.dry_run:
                    batch.action_start_processing()
            snapshot = _serialize_batch(batch)
            key_record._complete(snapshot, res_model="oa.disbursement.batch", res_id=batch.id)
            write_audit_log(organization, "disbursements_batches", f"Batch {batch.name} created via API.")
            return json_response(snapshot, 202)
        except OaInsufficientFunds as error:
            key_record._fail()
            raise ApiError("insufficient_funds", error.args[0], 402) from None
        except Exception:
            key_record._fail()
            raise

    @http.route("/api/v1/disbursements/batches", type="http", auth="none", methods=["GET"], csrf=False)
    @require_api_key("disbursements:read")
    def disbursements_batches_list(self, **kwargs):
        batches = (
            request.env["oa.disbursement.batch"]
            .sudo()
            .search([("organization_id", "=", request.oa_api_key.organization_id.id)], order="id desc", limit=100)
        )
        return json_response({"results": [_serialize_batch(b) for b in batches]})

    @http.route("/api/v1/disbursements/batches/<int:batch_id>", type="http", auth="none", methods=["GET"], csrf=False)
    @require_api_key("disbursements:read")
    def disbursements_batch_get(self, batch_id, **kwargs):
        batch = request.env["oa.disbursement.batch"].sudo().browse(batch_id)
        if not batch.exists() or batch.organization_id != request.oa_api_key.organization_id:
            raise ApiError("not_found", "Batch not found.", 404)
        return json_response(_serialize_batch(batch))

    @http.route(
        "/api/v1/disbursements/batches/<int:batch_id>/cancel",
        type="http",
        auth="none",
        methods=["POST"],
        csrf=False,
        readonly=False,
    )
    @require_api_key("disbursements:write")
    def disbursements_batch_cancel(self, batch_id, **kwargs):
        batch = request.env["oa.disbursement.batch"].sudo().browse(batch_id)
        if not batch.exists() or batch.organization_id != request.oa_api_key.organization_id:
            raise ApiError("not_found", "Batch not found.", 404)
        batch.action_cancel()
        write_audit_log(batch.organization_id, "disbursements_batch_cancel", f"Batch {batch.name} cancelled via API.")
        return json_response(_serialize_batch(batch))

    @http.route(
        "/api/v1/disbursements/batches/<int:batch_id>/lines", type="http", auth="none", methods=["GET"], csrf=False
    )
    @require_api_key("disbursements:read")
    def disbursements_batch_lines(self, batch_id, **kwargs):
        batch = request.env["oa.disbursement.batch"].sudo().browse(batch_id)
        if not batch.exists() or batch.organization_id != request.oa_api_key.organization_id:
            raise ApiError("not_found", "Batch not found.", 404)
        return json_response({"results": [_serialize_line(line) for line in batch.line_ids]})

    @http.route("/api/v1/disbursements/lines/<int:line_id>", type="http", auth="none", methods=["GET"], csrf=False)
    @require_api_key("disbursements:read")
    def disbursements_line_get(self, line_id, **kwargs):
        line = request.env["oa.disbursement.line"].sudo().browse(line_id)
        if not line.exists() or line.organization_id != request.oa_api_key.organization_id:
            raise ApiError("not_found", "Line not found.", 404)
        return json_response(_serialize_line(line))

    @http.route(
        "/api/v1/disbursements/lines/<int:line_id>/retry",
        type="http",
        auth="none",
        methods=["POST"],
        csrf=False,
        readonly=False,
    )
    @require_api_key("disbursements:write")
    def disbursements_line_retry(self, line_id, **kwargs):
        line = request.env["oa.disbursement.line"].sudo().browse(line_id)
        if not line.exists() or line.organization_id != request.oa_api_key.organization_id:
            raise ApiError("not_found", "Line not found.", 404)
        if line.state == "failed":
            line.action_requeue()
        line.action_retry_now()
        write_audit_log(line.organization_id, "disbursements_line_retry", f"Line {line.id} retried via API.")
        return json_response(_serialize_line(line))
