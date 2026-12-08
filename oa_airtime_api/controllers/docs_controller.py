import copy
import functools
import hashlib
import json
import os
import secrets
import uuid

from odoo import http
from odoo.http import request

from odoo.addons.oa_airtime.controllers.portal import _oa_nav_values

SPEC_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "openapi.json")

# What each permission lets a key do, in the words the API page shows next to its checkbox.
SCOPE_HELP = {
    "disbursements:write": "Send airtime, and retry or cancel sends",
    "disbursements:read": "Read sends and each number's result",
    "wallet:read": "Read the balance and top-up requests",
    "wallet:write": "Request top-ups",
    "ledger:read": "Read the ledger behind the balance",
    "webhooks:manage": "Add and remove webhooks",
}
DEFAULT_SCOPES = ("disbursements:write", "disbursements:read", "wallet:read")


@functools.lru_cache(maxsize=1)
def _load_spec():
    with open(SPEC_PATH, encoding="utf-8") as spec_file:
        return json.load(spec_file)


def _base_url():
    return request.httprequest.host_url.rstrip("/") + "/api/v1"


def _spec_with_server():
    spec = copy.deepcopy(_load_spec())
    spec["servers"] = [{"url": _base_url()}]
    return spec


def _operations(spec):
    """Every endpoint, in the file's order: (path, method, operation)."""
    for path, methods in spec["paths"].items():
        for method, operation in methods.items():
            yield path, method, operation


def _example_body(operation):
    content = (operation.get("requestBody") or {}).get("content", {}).get("application/json", {})
    return content.get("example")


def _needs_idempotency_key(operation):
    return any(p.get("name") == "Idempotency-Key" for p in operation.get("parameters", []))


def _endpoint_groups(spec):
    """The endpoints grouped by tag, ready for the API page."""
    groups = [{"name": tag["name"], "description": tag.get("description", ""), "endpoints": []} for tag in spec["tags"]]
    by_name = {group["name"]: group for group in groups}
    base = _base_url()
    for path, method, operation in _operations(spec):
        example = _example_body(operation)
        curl = [f"curl -X {method.upper()} '{base}{path.replace('{id}', '1')}'", "  -H \"Authorization: Bearer $API_KEY\""]
        if _needs_idempotency_key(operation):
            curl.append("  -H \"Idempotency-Key: $(uuidgen)\"")
        if example is not None:
            curl.append("  -H 'Content-Type: application/json'")
            curl.append(f"  -d '{json.dumps(example)}'")
        tag = (operation.get("tags") or [groups[0]["name"]])[0]
        by_name[tag]["endpoints"].append(
            {
                "method": method.upper(),
                "path": path,
                "summary": operation.get("summary", ""),
                "description": operation.get("description", ""),
                "scope": operation.get("x-scope", ""),
                "idempotent": _needs_idempotency_key(operation),
                "example": json.dumps(example, indent=2) if example is not None else "",
                "curl": " \\\n".join(curl),
                "responses": [
                    (code, response.get("description", "")) for code, response in operation.get("responses", {}).items()
                ],
            }
        )
    return groups


def _postman_collection(spec, organization=None):
    """A Postman v2.1 collection of every endpoint: base URL and Bearer auth set as collection variables, and
    a fresh Idempotency-Key ({{$guid}}) on each money-moving request."""
    folders = []
    by_tag = {}
    for tag in spec["tags"]:
        by_tag[tag["name"]] = {"name": tag["name"], "description": tag.get("description", ""), "item": []}
        folders.append(by_tag[tag["name"]])
    for path, method, operation in _operations(spec):
        segments = [f":{part[1:-1]}" if part.startswith("{") else part for part in path.strip("/").split("/")]
        headers = []
        if _needs_idempotency_key(operation):
            headers.append({"key": "Idempotency-Key", "value": "{{$guid}}", "description": "Unique per request."})
        req = {
            "method": method.upper(),
            "header": headers,
            "description": operation.get("description", ""),
            "url": {
                "raw": "{{baseUrl}}/" + "/".join(segments),
                "host": ["{{baseUrl}}"],
                "path": segments,
                "variable": [{"key": s[1:], "value": "1"} for s in segments if s.startswith(":")],
            },
        }
        example = _example_body(operation)
        if example is not None:
            headers.append({"key": "Content-Type", "value": "application/json"})
            req["body"] = {"mode": "raw", "raw": json.dumps(example, indent=2), "options": {"raw": {"language": "json"}}}
        tag = (operation.get("tags") or [spec["tags"][0]["name"]])[0]
        by_tag[tag]["item"].append({"name": operation.get("summary", path), "request": req})
    return {
        "info": {
            "_postman_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{_base_url()}#{organization.id if organization else 0}")),
            "name": f"{spec['info']['title']} ({organization.name})" if organization else spec["info"]["title"],
            "description": spec["info"].get("description", ""),
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
        },
        "auth": {"type": "bearer", "bearer": [{"key": "token", "value": "{{apiKey}}", "type": "string"}]},
        "variable": [
            {"key": "baseUrl", "value": _base_url()},
            {"key": "apiKey", "value": "", "description": "Paste an API key from the API page."},
        ],
        "item": folders,
    }


class OaPortalApi(http.Controller):
    def _member(self):
        return request.env["oa.organization.member"].sudo().search([("user_id", "=", request.env.user.id)], limit=1)

    @http.route("/api/v1/openapi.json", type="http", auth="public", methods=["GET"], csrf=False)
    def openapi_json(self, **kwargs):
        return request.make_response(
            json.dumps(_spec_with_server(), indent=2),
            headers=[("Content-Type", "application/json"), ("Access-Control-Allow-Origin", "*")],
        )

    @http.route("/my/api", type="http", auth="user", website=True)
    def portal_api_page(self, **kwargs):
        member = self._member()
        if not member:
            return request.render("oa_airtime.portal_no_organization", {})
        return self._render(member)

    def _render(self, member, new_key=None, new_key_record=None, error=None, info=None):
        organization = member.organization_id
        keys = (
            request.env["oa.api.key"]
            .sudo()
            .with_context(active_test=False)
            .search([("organization_id", "=", organization.id)], order="active desc, id desc")
        )
        scopes = request.env["oa.api.scope"].sudo().search([("code", "in", list(SCOPE_HELP))])
        return request.render(
            "oa_airtime_api.portal_api_page",
            {
                "organization": organization,
                "keys": keys,
                "scopes": sorted(scopes, key=lambda scope: list(SCOPE_HELP).index(scope.code)),
                "scope_help": SCOPE_HELP,
                "default_scopes": DEFAULT_SCOPES,
                "can_manage": member.role == "org_admin",
                "key_nonce": secrets.token_urlsafe(24),
                "new_key": new_key,
                "new_key_record": new_key_record,
                "error": error,
                "info": info or request.params.get("oa_info"),
                "base_url": _base_url(),
                "groups": _endpoint_groups(_load_spec()),
                "postman_url": "/my/api/postman.json",
                "key_step": "An Org Admin creates one below and picks what it may do.",
                **_oa_nav_values(member, "api"),
            },
        )

    def _check_super_admin(self):
        if not request.env.user.has_group("oa_airtime.group_oa_super_admin"):
            raise request.not_found()

    @http.route("/api/docs", type="http", auth="user", website=True)
    def api_docs_admin(self, **kwargs):
        """The client API page's docs and Postman download, for super admins (who aren't members of any
        organization). Keys for every organization are managed in the backend's API menu."""
        self._check_super_admin()
        return request.render(
            "oa_airtime_api.api_docs_admin_page",
            {
                "base_url": _base_url(),
                "groups": _endpoint_groups(_load_spec()),
                "postman_url": "/api/docs/postman.json",
                "key_step": "Make one under API > New API Key, or the client's Org Admin makes one on their API page.",
                "keys_url": "/odoo/action-oa_airtime_api.action_oa_api_keys",
                "new_key_url": "/odoo/action-oa_airtime_api.action_oa_api_key_wizard",
            },
        )

    @http.route("/api/docs/postman.json", type="http", auth="user", website=True)
    def api_docs_admin_postman(self, **kwargs):
        self._check_super_admin()
        return self._postman_response(_postman_collection(_load_spec()), "airtime_api.postman_collection.json")

    def _postman_response(self, collection, filename):
        return request.make_response(
            json.dumps(collection, indent=2),
            headers=[
                ("Content-Type", "application/json"),
                ("Content-Disposition", f'attachment; filename="{filename}"'),
            ],
        )

    @http.route("/my/api/postman.json", type="http", auth="user", website=True)
    def portal_api_postman(self, **kwargs):
        member = self._member()
        if not member:
            raise request.not_found()
        collection = _postman_collection(_load_spec(), member.organization_id)
        filename = f"airtime_api_{member.organization_id.code or member.organization_id.id}.postman_collection.json"
        return self._postman_response(collection, filename)

    @http.route("/my/api/keys", type="http", auth="user", methods=["POST"], website=True, csrf=True)
    def portal_api_key_create(self, name=None, key_nonce=None, **kwargs):
        member = self._member()
        if not member or member.role != "org_admin":
            raise request.not_found()
        name = (name or "").strip()
        scope_codes = sorted(code for code in SCOPE_HELP if kwargs.get(f"scope_{code}"))
        if not name or not key_nonce:
            return self._render(member, error="Give the key a name, e.g. the system that will use it.")
        if not scope_codes:
            return self._render(member, error="Pick at least one permission for the key.")
        request_hash = hashlib.sha256(json.dumps([name, scope_codes]).encode()).hexdigest()
        key_record, outcome = request.env["oa.idempotency.key"].sudo()._begin(
            member.organization_id, key_nonce, "api_key_portal", request_hash
        )
        if outcome != "new":
            # A refresh resubmitting the form: the key was made the first time and can't be shown again.
            return request.redirect("/my/api?oa_info=key_already_created#keys")
        # sudo keeps request.env.user, so the key and its audit entry record who made it.
        api_key, raw_key = request.env["oa.api.key"].sudo().generate_key(
            member.organization_id, name, scope_codes=scope_codes
        )
        key_record._complete({"api_key_id": api_key.id}, res_model="oa.api.key", res_id=api_key.id)
        return self._render(member, new_key=raw_key, new_key_record=api_key)

    @http.route(
        "/my/api/keys/<int:key_id>/revoke", type="http", auth="user", methods=["POST"], website=True, csrf=True
    )
    def portal_api_key_revoke(self, key_id, **kwargs):
        member = self._member()
        if not member or member.role != "org_admin":
            raise request.not_found()
        api_key = request.env["oa.api.key"].sudo().with_context(active_test=False).browse(key_id).exists()
        if not api_key or api_key.organization_id != member.organization_id:
            raise request.not_found()
        api_key._revoke(request.env.user)
        return request.redirect("/my/api?oa_info=key_revoked#keys")
