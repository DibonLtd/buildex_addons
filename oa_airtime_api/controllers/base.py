import functools
import hashlib
import json

from odoo.http import request

from .errors import ApiError

RATE_LIMIT_PER_MINUTE = 120


def json_response(payload, status=200):
    body = json.dumps(payload, default=str)
    return request.make_response(body, status=status, headers=[("Content-Type", "application/json")])


def get_json_body():
    try:
        return json.loads(request.httprequest.data or b"{}")
    except ValueError as exc:
        raise ApiError("invalid_json", "Request body is not valid JSON.", 400) from exc


def canonical_hash(body_dict):
    return hashlib.sha256(json.dumps(body_dict, sort_keys=True, default=str).encode()).hexdigest()


def get_source_ip():
    """Only trusts X-Forwarded-For when the immediate peer is a configured trusted proxy — otherwise a
    client could spoof the header and forge its own audit-log source IP."""
    remote_addr = request.httprequest.remote_addr
    trusted_proxies = (
        request.env["ir.config_parameter"].sudo().get_param("oa_airtime.trusted_proxies", "")
    )
    trusted = [ip.strip() for ip in trusted_proxies.split(",") if ip.strip()]
    if remote_addr in trusted:
        forwarded = request.httprequest.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return remote_addr


def write_audit_log(organization, event_type, description, replayed=False):
    request.env["oa.audit.log"].sudo().create(
        {
            "organization_id": organization.id if organization else False,
            "event_type": f"{event_type}.replayed" if replayed else event_type,
            "description": description,
            "actor_api_key_id": request.oa_api_key.id if getattr(request, "oa_api_key", None) else False,
            "source_ip": get_source_ip(),
        }
    )


def handle_idempotency(scope, body_dict):
    key = request.httprequest.headers.get("Idempotency-Key")
    if not key:
        raise ApiError("idempotency_key_required", "Idempotency-Key header is required.", 400)
    request_hash = canonical_hash(body_dict)
    return request.env["oa.idempotency.key"].sudo()._begin(
        request.oa_api_key.organization_id, key, scope, request_hash
    )


def require_api_key(scope=None):
    def decorator(func):
        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            auth_header = request.httprequest.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                return json_response(
                    {"error": "unauthorized", "message": "Missing bearer token."}, 401
                )
            raw_key = auth_header[len("Bearer "):]
            api_key = request.env["oa.api.key"].sudo()._authenticate(raw_key)
            if not api_key:
                return json_response({"error": "unauthorized", "message": "Invalid API key."}, 401)
            if scope and not api_key.has_scope(scope):
                return json_response(
                    {"error": "forbidden", "message": f"API key is missing required scope '{scope}'."}, 403
                )
            request.oa_api_key = api_key
            if not request.env["oa.api.key.usage"].sudo()._increment_and_check(
                api_key, RATE_LIMIT_PER_MINUTE
            ):
                return json_response(
                    {"error": "rate_limited", "message": "Rate limit exceeded."}, 429
                )
            try:
                return func(self, *args, **kwargs)
            except ApiError as exc:
                return json_response({"error": exc.code, "message": exc.message}, exc.status)

        return wrapper

    return decorator
