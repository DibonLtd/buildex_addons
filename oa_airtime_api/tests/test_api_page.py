import json
import os
import re
from unittest import skipUnless

from odoo.tests import HttpCase, new_test_user, tagged

from odoo.addons.oa_airtime_api.controllers.docs_controller import SPEC_PATH, _load_spec

try:
    import yaml
except ImportError:  # not every server has PyYAML; the check below only needs to run somewhere
    yaml = None


@tagged("post_install", "-at_install", "oa_airtime_api")
class TestApiPage(HttpCase):
    def setUp(self):
        super().setUp()
        currency = self.env.ref("base.KES")
        currency.active = True
        partner = self.env["res.partner"].create({"name": "API Page Org"})
        self.organization = self.env["oa.organization"].create(
            {"name": "API Page Org", "code": "APIPG", "partner_id": partner.id, "currency_id": currency.id}
        )
        self.admin = new_test_user(self.env, login="api.admin", groups="base.group_portal")
        member = self.env["oa.organization.member"].create(
            {"organization_id": self.organization.id, "user_id": self.admin.id, "role": "agent"}
        )
        # Org Admins need 2FA, which a test login can't do; skip just that check.
        self.env.cr.execute("UPDATE oa_organization_member SET role = 'org_admin' WHERE id = %s", (member.id,))
        member.invalidate_recordset(["role"])
        self.agent = new_test_user(self.env, login="api.agent", groups="base.group_portal")
        self.env["oa.organization.member"].create(
            {"organization_id": self.organization.id, "user_id": self.agent.id, "role": "agent"}
        )

    def _keys(self):
        return self.env["oa.api.key"].with_context(active_test=False).search(
            [("organization_id", "=", self.organization.id)]
        )

    def _create_key(self, **values):
        page = self.url_open("/my/api").text
        data = {
            "csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page).group(1),
            "key_nonce": re.search(r'name="key_nonce" value="([^"]+)"', page).group(1),
            "name": "Payroll system",
            "scope_disbursements:write": "1",
            "scope_wallet:read": "1",
            **values,
        }
        return self.url_open("/my/api/keys", data=data, allow_redirects=False), data

    @skipUnless(yaml, "PyYAML isn't installed")
    def test_openapi_json_matches_the_yaml(self):
        with open(os.path.join(os.path.dirname(SPEC_PATH), "openapi.yaml"), encoding="utf-8") as source:
            self.assertEqual(
                json.loads(json.dumps(yaml.safe_load(source))),
                _load_spec(),
                "openapi.json is out of date: regenerate it from openapi.yaml.",
            )

    def test_every_endpoint_says_which_permission_it_needs(self):
        scopes = set(self.env["oa.api.scope"].search([]).mapped("code"))
        for path, methods in _load_spec()["paths"].items():
            for method, operation in methods.items():
                with self.subTest(endpoint=f"{method.upper()} {path}"):
                    self.assertIn(operation.get("x-scope"), scopes)

    def test_org_admin_creates_a_key_that_works_once_and_is_shown_once(self):
        self.authenticate("api.admin", "api.admin")
        response, data = self._create_key()
        self.assertEqual(response.status_code, 200)
        raw_key = re.search(r'id="oa_api_new_key">([^<]+)<', response.text).group(1)
        key = self._keys()
        self.assertEqual(sorted(key.scope_ids.mapped("code")), ["disbursements:write", "wallet:read"])
        self.assertEqual(key.created_by_id, self.admin)
        self.assertTrue(self.env["oa.audit.log"].search([("event_type", "=", "api_key.created")]))

        balance = self.url_open("/api/v1/wallet/balance", headers={"Authorization": f"Bearer {raw_key}"})
        self.assertEqual(balance.status_code, 200)

        # A refresh resubmits the same form: no second key, and the first isn't shown again.
        again = self.url_open("/my/api/keys", data=data, allow_redirects=False)
        self.assertIn("oa_info=key_already_created", again.headers["Location"])
        self.assertEqual(len(self._keys()), 1)
        self.assertNotIn(raw_key, self.url_open("/my/api").text)

    def test_revoked_key_stops_working(self):
        self.authenticate("api.admin", "api.admin")
        response, _data = self._create_key()
        raw_key = re.search(r'id="oa_api_new_key">([^<]+)<', response.text).group(1)
        key = self._keys()
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.url_open("/my/api").text).group(1)
        revoke = self.url_open(f"/my/api/keys/{key.id}/revoke", data={"csrf_token": csrf}, allow_redirects=False)
        self.assertIn("oa_info=key_revoked", revoke.headers["Location"])
        self.assertFalse(key.active)
        self.assertEqual(key.revoked_by_id, self.admin)
        balance = self.url_open("/api/v1/wallet/balance", headers={"Authorization": f"Bearer {raw_key}"})
        self.assertEqual(balance.status_code, 401)

    def test_agents_see_the_docs_but_cannot_manage_keys(self):
        self.authenticate("api.agent", "api.agent")
        page = self.url_open("/my/api").text
        self.assertIn("Download Postman collection", page)
        self.assertIn("/disbursements/single", page)
        self.assertNotIn('action="/my/api/keys"', page)
        # The agent's API page has no forms, so take a form token from a page that has one.
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', self.url_open("/my/disbursements").text).group(1)
        response = self.url_open("/my/api/keys", data={"csrf_token": csrf, "name": "x", "key_nonce": "n"})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self._keys())

    def test_postman_collection_covers_every_endpoint(self):
        self.authenticate("api.agent", "api.agent")
        response = self.url_open("/my/api/postman.json")
        self.assertIn("attachment", response.headers["Content-Disposition"])
        collection = response.json()
        requests = [item["request"] for folder in collection["item"] for item in folder["item"]]
        operations = sum(len(methods) for methods in _load_spec()["paths"].values())
        self.assertEqual(len(requests), operations)
        self.assertEqual(collection["auth"]["bearer"][0]["value"], "{{apiKey}}")
        base = next(v for v in collection["variable"] if v["key"] == "baseUrl")["value"]
        self.assertTrue(base.endswith("/api/v1"))
        single = next(r for r in requests if r["url"]["raw"] == "{{baseUrl}}/disbursements/single")
        self.assertIn({"key": "Idempotency-Key", "value": "{{$guid}}", "description": "Unique per request."}, single["header"])
        self.assertIn("msisdn", single["body"]["raw"])
        batch_get = next(r for r in requests if r["method"] == "GET" and r["url"]["path"][-1] == ":id")
        self.assertEqual(batch_get["url"]["variable"], [{"key": "id", "value": "1"}])

    def test_openapi_json_is_public_and_points_at_this_server(self):
        spec = self.url_open("/api/v1/openapi.json").json()
        self.assertTrue(spec["servers"][0]["url"].endswith("/api/v1"))
        self.assertIn("/disbursements/single", spec["paths"])

    def test_super_admin_wizard_creates_a_key_without_storing_it(self):
        scope = self.env.ref("oa_airtime_api.scope_wallet_read")
        wizard = self.env["oa.api.key.wizard"].create(
            {"organization_id": self.organization.id, "name": "Made by Dibon", "scope_ids": [(6, 0, scope.ids)]}
        )
        action = wizard.action_generate()
        raw_key = action["params"]["message"].split("\n")[0]
        self.assertEqual(self.env["oa.api.key"]._authenticate(raw_key), self._keys())
        self.assertNotIn(raw_key, json.dumps(wizard.read()[0], default=str))

    def test_super_admins_get_the_docs_and_postman_too(self):
        new_test_user(
            self.env, login="api.super", groups="base.group_user,oa_airtime.group_oa_super_admin"
        )
        self.authenticate("api.super", "api.super")
        page = self.url_open("/api/docs")
        self.assertEqual(page.status_code, 200)
        self.assertIn("API documentation", page.text)
        self.assertIn("/disbursements/single", page.text)
        self.assertIn("action-oa_airtime_api.action_oa_api_keys", page.text)
        collection = self.url_open("/api/docs/postman.json").json()
        self.assertEqual(collection["info"]["name"], _load_spec()["info"]["title"])

    def test_only_super_admins_open_the_admin_docs(self):
        self.authenticate("api.agent", "api.agent")
        self.assertEqual(self.url_open("/api/docs").status_code, 404)
        self.assertEqual(self.url_open("/api/docs/postman.json").status_code, 404)
