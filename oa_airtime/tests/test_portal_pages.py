import base64
import csv
import io
import re
from datetime import timedelta

from odoo import fields
from odoo.tests import HttpCase, new_test_user, tagged


@tagged("post_install", "-at_install", "oa_airtime")
class TestPortalPages(HttpCase):
    def setUp(self):
        super().setUp()
        currency = self.env.ref("base.KES")
        currency.active = True
        partner = self.env["res.partner"].create({"name": "Portal Page Org"})
        self.organization = self.env["oa.organization"].create(
            {"name": "Portal Page Org", "code": "PORTALPG", "partner_id": partner.id, "currency_id": currency.id}
        )
        self.user = new_test_user(self.env, login="portal.agent", groups="base.group_portal")
        self.env["oa.organization.member"].create(
            {"organization_id": self.organization.id, "user_id": self.user.id, "role": "agent"}
        )

    def test_wallet_page_does_not_trigger_portal_home_counters(self):
        """Regression test: our pages used Odoo's `o_portal_my_home` class, which attaches the /my home
        counters script. That script removes a spinner our pages don't have, so every visit threw
        `Cannot read properties of null (reading 'remove')` in the browser."""
        self.authenticate("portal.agent", "portal.agent")
        response = self.url_open("/my/wallet")
        self.assertEqual(response.status_code, 200)
        self.assertIn("oa-portal-wrap", response.text)
        self.assertNotIn("o_portal_my_home", response.text)

    def test_sample_template_imports_cleanly(self):
        self.authenticate("portal.agent", "portal.agent")
        page = self.url_open("/my/disbursements")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.text.count("/my/disbursements/template.csv"), 2)  # bulk + schedule forms
        response = self.url_open("/my/disbursements/template.csv")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response.headers["Content-Type"])
        rows = list(csv.DictReader(io.StringIO(response.text)))
        self.assertTrue(rows, "the template should carry at least one sample row")

        attachment = self.env["ir.attachment"].create(
            {"name": "template.csv", "datas": base64.b64encode(response.content)}
        )
        batch = self.env["oa.disbursement.batch"].create(
            {"organization_id": self.organization.id, "csv_attachment_id": attachment.id}
        )
        batch.action_import_csv()
        self.assertEqual(len(batch.line_ids), len(rows))
        self.assertTrue(all(batch.line_ids.mapped("product_id")))

    def _post_single(self, **fields):
        page = self.url_open("/my/disbursements").text
        data = {
            "csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page).group(1),
            "single_nonce": re.search(r'name="single_nonce" value="([^"]+)"', page).group(1),
            **fields,
        }
        return self.url_open("/my/disbursements/single", data=data, allow_redirects=False)

    def _batches(self):
        return self.env["oa.disbursement.batch"].search([("organization_id", "=", self.organization.id)])

    def test_single_send_takes_up_to_three_numbers_as_one_batch(self):
        self.authenticate("portal.agent", "portal.agent")
        self._fund(30)
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        fields = {}
        for row in range(1, 5):  # a fourth row is past the limit and must be ignored
            fields.update(
                {f"msisdn_{row}": f"25471000000{row}", f"product_id_{row}": product.id, f"amount_{row}": 10}
            )
        response = self._post_single(**fields)
        self.assertEqual(response.status_code, 303)
        batch = self._batches()
        self.assertEqual(len(batch), 1)
        self.assertEqual(
            sorted(batch.line_ids.mapped("msisdn")), ["254710000001", "254710000002", "254710000003"]
        )

    def test_single_send_the_wallet_cant_cover_is_refused_up_front(self):
        self.authenticate("portal.agent", "portal.agent")
        self._fund(20)
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        response = self._post_single(msisdn_1="254710000001", product_id_1=product.id, amount_1=50)
        location = response.headers["Location"]
        self.assertIn("oa_error=insufficient_funds", location)
        self.assertIn("oa_need=50.00", location)
        self.assertIn("oa_have=20.00", location)
        self.assertFalse(self._batches())
        page = self.url_open(location)
        self.assertIn("Not enough balance", page.text)

    def test_single_send_refuses_the_same_number_twice(self):
        self.authenticate("portal.agent", "portal.agent")
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        response = self._post_single(
            msisdn_1="254710000001", product_id_1=product.id, amount_1=10,
            msisdn_2="254710000001", product_id_2=product.id, amount_2=20,
        )
        self.assertIn("oa_error=duplicate_number", response.headers["Location"])
        self.assertFalse(self._batches())

    def _fund(self, amount):
        kes = self.env.ref("base.KES")
        self.organization.wallet_id._post_ledger_move(
            "topup",
            [
                {"bucket": "platform_float", "direction": "debit", "amount": amount, "currency_id": kes.id},
                {"bucket": "org_available", "direction": "credit", "amount": amount, "currency_id": kes.id},
            ],
            reference="manual_admin_topup:test",
        )

    def _finished_send(self):
        """A processed two-number send where the second number failed."""
        self.organization.approval_required = False
        self._fund(1000.0)
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        batch = self.env["oa.disbursement.batch"].create(
            {"organization_id": self.organization.id, "requested_by_id": self.user.id}
        )
        for msisdn in ("254710000001", "254710000002"):
            self.env["oa.disbursement.line"].create(
                {
                    "batch_id": batch.id,
                    "msisdn": msisdn,
                    "product_id": product.id,
                    "requested_amount": 20.0,
                    "request_currency_id": self.env.ref("base.KES").id,
                    "idempotency_key": f"portal-test:{batch.id}:{msisdn}",
                }
            )
        batch.action_submit()
        batch.action_start_processing()
        ok_line, bad_line = batch.line_ids
        ok_line._action_reserve()
        ok_line._action_settle_success()
        bad_line._action_reserve()
        bad_line._action_fail(error_message="=HYPERLINK(evil)")
        return batch

    def test_members_land_on_the_overview(self):
        self._finished_send()
        self.authenticate("portal.agent", "portal.agent")
        response = self.url_open("/my", allow_redirects=False)
        self.assertIn("/my/overview", response.headers["Location"])
        page = self.url_open("/my/overview")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Available balance", page.text)
        self.assertIn("oa-chart-bar", page.text)

    def test_my_account_link_reaches_the_normal_portal_home(self):
        self.authenticate("portal.agent", "portal.agent")
        response = self.url_open("/my?account=1", allow_redirects=False)
        self.assertEqual(response.status_code, 200)
        self.assertIn('href="/my?account=1"', self.url_open("/my/overview").text)

    def test_employees_keep_the_normal_portal_home(self):
        if "hr.employee" not in self.env:
            self.skipTest("hr is not installed")
        self.env["hr.employee"].create({"name": "Portal Agent", "user_id": self.user.id})
        self.authenticate("portal.agent", "portal.agent")
        response = self.url_open("/my", allow_redirects=False)
        self.assertEqual(response.status_code, 200)

    def test_wallet_statement_has_running_balance(self):
        self._finished_send()
        self.authenticate("portal.agent", "portal.agent")
        response = self.url_open("/my/wallet/statement.csv")
        self.assertIn("text/csv", response.headers["Content-Type"])
        rows = list(csv.DictReader(io.StringIO(response.text)))
        self.assertEqual(rows[0]["type"], "Opening balance")
        self.assertEqual(rows[0]["balance"], "0.00")
        # Top-up 1000, two sends of 20 out, one refunded: 980 left.
        self.assertEqual(rows[-1]["type"], "Closing balance")
        self.assertEqual(rows[-1]["balance"], "980.00")
        self.assertIn("Refund (send failed)", [row["type"] for row in rows])

    def test_send_exports_quote_formula_like_cells(self):
        batch = self._finished_send()
        self.authenticate("portal.agent", "portal.agent")
        rows = list(csv.DictReader(io.StringIO(self.url_open(f"/my/disbursements/{batch.id}/results.csv").text)))
        self.assertEqual([row["status"] for row in rows], ["Sent", "Failed"])
        self.assertEqual(rows[1]["error"], "'=HYPERLINK(evil)")
        export = list(csv.DictReader(io.StringIO(self.url_open("/my/disbursements/export.csv").text)))
        self.assertEqual({row["batch"] for row in export}, {batch.name})

    def test_batch_rows_keep_their_columns_when_a_line_has_no_error(self):
        """Regression test: QWeb drops a `<td t-esc>` whose value is False, so a sent line (no error)
        lost its Error cell and the next column — the SMS status — showed under the Error header."""
        batch = self._finished_send()
        self.authenticate("portal.agent", "portal.agent")
        page = self.url_open(f"/my/disbursements/{batch.id}").text
        table = re.search(r'<table class="oa-table">(.*?)</table>', page, re.S).group(1)
        header_cells = len(re.findall(r"<th[ >]", re.search(r"<thead>(.*?)</thead>", table, re.S).group(1)))
        rows = re.findall(r"<tr[ >](.*?)</tr>", re.search(r"<tbody>(.*?)</tbody>", table, re.S).group(1), re.S)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(len(re.findall(r"<td[ >/]", row)), header_cells)

    def test_retry_failed_numbers_from_the_portal(self):
        batch = self._finished_send()
        self.authenticate("portal.agent", "portal.agent")
        page = self.url_open(f"/my/disbursements/{batch.id}").text
        self.assertIn("Retry failed numbers", page)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = self.url_open(
            f"/my/disbursements/{batch.id}/retry", data={"csrf_token": csrf}, allow_redirects=False
        )
        retry = self.env["oa.disbursement.batch"].search([("retry_of_id", "=", batch.id)])
        self.assertIn(f"/my/disbursements/{retry.id}", response.headers["Location"])
        self.assertEqual(retry.line_ids.mapped("msisdn"), ["254710000002"])

    def _csrf(self, path):
        return re.search(r'name="csrf_token" value="([^"]+)"', self.url_open(path).text).group(1)

    def test_create_a_group_from_csv_and_send_to_it(self):
        self.organization.approval_required = False
        self._fund(1000.0)
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        self.authenticate("portal.agent", "portal.agent")
        csv_file = f"name,msisdn,product_code,amount\nJane,254710000001,{product.code},20\n,254710000002,{product.code},30\n"
        response = self.url_open(
            "/my/groups",
            data={"csrf_token": self._csrf("/my/disbursements"), "name": "Field sales"},
            files={"csv_file": ("group.csv", csv_file, "text/csv")},
            allow_redirects=False,
        )
        group = self.env["oa.recipient.group"].search([("organization_id", "=", self.organization.id)])
        self.assertIn(f"/my/groups/{group.id}", response.headers["Location"])
        self.assertEqual(len(group.line_ids), 2)

        page = self.url_open(f"/my/groups/{group.id}").text
        self.assertIn("Send to 2 numbers", page)
        nonce = re.search(r'name="group_nonce" value="([^"]+)"', page).group(1)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        data = {"csrf_token": csrf, "group_nonce": nonce, "amount_override": "25"}
        response = self.url_open(f"/my/groups/{group.id}/send", data=data, allow_redirects=False)
        batch = self._batches()
        self.assertEqual(batch.source, "group")
        self.assertEqual(batch.line_ids.mapped("requested_amount"), [25.0, 25.0])
        self.assertIn(f"/my/disbursements/{batch.id}", response.headers["Location"])

        # Submitting the same form again doesn't send twice.
        self.url_open(f"/my/groups/{group.id}/send", data=data, allow_redirects=False)
        self.assertEqual(len(self._batches()), 1)

        # The saved numbers are offered on the single-send form.
        self.assertIn('id="oa_saved_numbers"', self.url_open("/my/disbursements").text)

    def test_bad_group_file_shows_the_row_and_keeps_the_group(self):
        self.authenticate("portal.agent", "portal.agent")
        group = self.env["oa.recipient.group"].create({"name": "Team", "organization_id": self.organization.id})
        response = self.url_open(
            f"/my/groups/{group.id}/csv",
            data={"csrf_token": self._csrf(f"/my/groups/{group.id}")},
            files={"csv_file": ("bad.csv", "msisdn,product_code,amount\nabc,X,1\n", "text/csv")},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Row 2", response.text)

    def test_other_organizations_group_is_not_found(self):
        partner = self.env["res.partner"].create({"name": "Other Org"})
        other = self.env["oa.organization"].create(
            {"name": "Other", "code": "OTHERORG", "partner_id": partner.id, "currency_id": self.env.ref("base.KES").id}
        )
        group = self.env["oa.recipient.group"].create({"name": "Theirs", "organization_id": other.id})
        self.authenticate("portal.agent", "portal.agent")
        self.assertEqual(self.url_open(f"/my/groups/{group.id}").status_code, 404)
        self.assertEqual(self.url_open(f"/my/groups/{group.id}/recipients.csv").status_code, 404)

    def _schedule(self, per_number=50.0):
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        return self.env["oa.disbursement.schedule"].create(
            {
                "name": "Field team weekly",
                "organization_id": self.organization.id,
                "recurrence": "weekly",
                "next_run_at": fields.Datetime.now() + timedelta(days=1),
                "template_line_ids": [
                    (0, 0, {"msisdn": msisdn, "product_id": product.id, "amount": per_number,
                            "currency_id": self.env.ref("base.KES").id})
                    for msisdn in ("254710000011", "254710000012")
                ],
            }
        )

    def test_reports_page_breaks_sends_down_by_type(self):
        batch = self._finished_send()
        batch.source = "manual_bulk_csv"
        self.authenticate("portal.agent", "portal.agent")
        page = self.url_open("/my/reports")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Bulk uploads", page.text)
        self.assertIn("Top reasons for failure", page.text)
        self.assertIn("HYPERLINK", page.text)  # the failed line's reason, escaped by QWeb
        for period in ("last_month", "last_30", "last_90", "this_year"):
            self.assertEqual(self.url_open(f"/my/reports?period={period}").status_code, 200)
        self.assertEqual(self.url_open("/my/reports?date_from=2026-01-01&date_to=2026-05-31").status_code, 200)

    def test_reports_warn_when_schedules_outrun_the_balance(self):
        self._schedule(per_number=50.0)  # 100 a run, 4-5 runs in the next 30 days, nothing in the wallet
        self.authenticate("portal.agent", "portal.agent")
        page = self.url_open("/my/reports").text
        self.assertIn("Field team weekly", page)
        self.assertIn("Every week", page)
        self.assertIn("more than your available balance", page)

        self._fund(10000.0)
        page = self.url_open("/my/reports").text
        self.assertIn("Your balance covers the next 30 days", page)

    def test_schedule_runs_upcoming_follow_the_recurrence(self):
        schedule = self._schedule()
        runs = schedule._runs_until(fields.Datetime.now() + timedelta(days=30))
        self.assertIn(len(runs), (4, 5))
        self.assertEqual(runs[1] - runs[0], timedelta(weeks=1))
        self.assertEqual(schedule._per_run_amount(), 100.0)
        schedule.active = False
        self.assertEqual(schedule._runs_until(fields.Datetime.now() + timedelta(days=30)), [])

    def test_scheduled_runs_csv(self):
        schedule = self._schedule()
        batch = self._finished_send()
        batch.write({"source": "scheduled", "schedule_id": schedule.id})
        self.authenticate("portal.agent", "portal.agent")
        response = self.url_open("/my/reports/schedules.csv")
        self.assertIn("text/csv", response.headers["Content-Type"])
        rows = list(csv.DictReader(io.StringIO(response.text)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["schedule"], "Field team weekly")
        self.assertEqual(rows[0]["delivered"], "1")
        self.assertEqual(rows[0]["amount_delivered"], "20.00")

    def test_send_page_keeps_recent_batches_in_a_popup_and_new_schedule_first(self):
        self.env["oa.disbursement.batch"].create(
            {"organization_id": self.organization.id, "state": "pending_approval"}
        )
        self.env["oa.disbursement.batch"].create({"organization_id": self.organization.id, "state": "failed"})
        self.env["oa.disbursement.schedule"].create(
            {
                "name": "Weekly field team",
                "organization_id": self.organization.id,
                "recurrence": "weekly",
                "next_run_at": fields.Datetime.now() + timedelta(days=2),
            }
        )
        self.authenticate("portal.agent", "portal.agent")
        page = self.url_open("/my/disbursements").text
        dialog = page[page.index('<dialog class="oa-dialog" id="oa_batches_dialog"'):page.index("</dialog>")]
        self.assertEqual(dialog.count("data-href="), 2)
        # Only the batch still waiting counts as in progress on the button.
        button = page[page.index("oa-btn oa-open-batches"):page.index("</button>", page.index("oa-btn oa-open-batches"))]
        self.assertRegex(button, r'class="oa-count"[^>]*>1<')
        schedules = page[page.index('data-panel="schedules"'):]
        self.assertLess(schedules.index("New schedule"), schedules.index("Your schedules"))
        self.assertIn("Every week", schedules)

    def _post_schedule(self, csv_text=None, **values):
        data = {
            "csrf_token": self._csrf("/my/disbursements"),
            "name": "Monthly staff",
            "recurrence": "monthly",
            "interval_number": "1",
            "next_run_at": "2030-01-05T09:00",
            **values,
        }
        files = {"csv_file": ("staff.csv", csv_text.encode(), "text/csv")} if csv_text is not None else None
        return self.url_open("/my/disbursements/schedules", data=data, files=files, allow_redirects=False)

    def _schedules(self):
        return self.env["oa.disbursement.schedule"].search([("organization_id", "=", self.organization.id)])

    def test_create_a_schedule_from_the_sample_csv(self):
        self.authenticate("portal.agent", "portal.agent")
        sample = self.url_open("/my/disbursements/template.csv").text
        response = self._post_schedule(sample)
        self.assertEqual(response.status_code, 303, response.text[:500])
        self.assertIn("#schedules", response.headers["Location"])
        schedule = self._schedules()
        self.assertEqual(len(schedule), 1)
        self.assertTrue(schedule.template_line_ids)

    def test_create_a_schedule_for_a_group(self):
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        group = self.env["oa.recipient.group"].create({"name": "Staff", "organization_id": self.organization.id})
        group._add_recipient("Jane", "254710000001", product, 20)
        self.authenticate("portal.agent", "portal.agent")
        response = self._post_schedule(group_id=str(group.id))
        self.assertEqual(response.status_code, 303, response.text[:500])
        self.assertEqual(self._schedules().group_id, group)

    def test_a_bad_schedule_csv_says_what_is_wrong_and_creates_nothing(self):
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        self.authenticate("portal.agent", "portal.agent")
        cases = {
            "msisdn,product_code,amount\n254710000001,NOT_A_CODE,20\n": "Row 2: NOT_A_CODE isn",
            "msisdn,amount\n254710000001,20\n": "product_code",
            f"msisdn,product_code,amount\n254710000001,{product.code},lots\n": "Row 2",
            f"msisdn,product_code,amount\nhello,{product.code},20\n": "Row 2",
            "msisdn,product_code,amount\n": "no recipients",
        }
        for csv_text, message in cases.items():
            with self.subTest(csv_text=csv_text):
                response = self._post_schedule(csv_text)
                self.assertEqual(response.status_code, 200)
                self.assertIn(message, response.text)
                self.assertIn("The schedule wasn&#39;t created", response.text)
                self.assertFalse(self._schedules())

    def test_schedule_first_run_is_read_in_the_users_time_zone(self):
        self.user.tz = "Africa/Nairobi"
        self.authenticate("portal.agent", "portal.agent")
        self._post_schedule(self.url_open("/my/disbursements/template.csv").text, next_run_at="2030-01-05T09:00")
        # 09:00 in Nairobi (UTC+3) is 06:00 UTC.
        self.assertEqual(fields.Datetime.to_string(self._schedules().next_run_at), "2030-01-05 06:00:00")

    def test_a_paused_schedule_stays_listed_with_its_runs(self):
        schedule = self.env["oa.disbursement.schedule"].create(
            {
                "name": "Weekly field team",
                "organization_id": self.organization.id,
                "recurrence": "weekly",
                "next_run_at": fields.Datetime.now() + timedelta(days=2),
            }
        )
        run = self.env["oa.disbursement.batch"].create(
            {"organization_id": self.organization.id, "source": "scheduled", "schedule_id": schedule.id}
        )
        self.authenticate("portal.agent", "portal.agent")
        response = self.url_open(
            f"/my/disbursements/schedules/{schedule.id}/toggle",
            data={"csrf_token": self._csrf("/my/disbursements")},
            allow_redirects=False,
        )
        self.assertIn("oa_info=schedule_paused#schedules", response.headers["Location"])
        self.assertFalse(schedule.active)
        self.assertTrue(run.exists())
        page = self.url_open("/my/disbursements?oa_info=schedule_paused").text
        schedules = page[page.index('data-panel="schedules"'):]
        self.assertIn("Weekly field team", schedules)
        self.assertIn("Paused", schedules)
        self.assertIn("Resume", schedules)
        self.assertIn("Schedule paused.", page)
        self.assertIn(run.name, page)

    def test_a_bad_bulk_csv_sends_nothing_and_says_which_row(self):
        self._fund(100)
        self.authenticate("portal.agent", "portal.agent")
        page = self.url_open("/my/disbursements").text
        data = {
            "csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page).group(1),
            "bulk_nonce": re.search(r'name="bulk_nonce" value="([^"]+)"', page).group(1),
        }
        files = {"csv_file": ("bulk.csv", b"msisdn,product_code,amount\n254710000001,NOT_A_CODE,20\n", "text/csv")}
        response = self.url_open("/my/disbursements/bulk", data=data, files=files, allow_redirects=False)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Nothing was sent. Row 2: NOT_A_CODE isn", response.text)
        self.assertIn('data-initial="bulk"', response.text)
        self.assertFalse(self._batches())

    def test_bulk_preview_knows_the_organizations_products(self):
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        self.authenticate("portal.agent", "portal.agent")
        page = self.url_open("/my/disbursements").text
        preview = re.search(r'id="oa_bulk_form" data-preview="([^"]+)"', page).group(1)
        self.assertIn(product.code, preview)
        self.assertIn("prefixes", preview)

    def _schedules_panel(self):
        page = self.url_open("/my/disbursements").text
        return page[page.index('data-panel="schedules"'):]

    def test_schedule_table_shows_last_run_recipients_and_actions(self):
        schedule = self._schedule()
        schedule._run_now("portal-nonce")  # wallet is empty, so this run is skipped
        paused = self._schedule()
        paused.name = "Paused team"
        paused._pause()
        paused.paused_at = fields.Datetime.to_datetime("2026-10-18 09:00:00")
        self.authenticate("portal.agent", "portal.agent")
        panel = self._schedules_panel()
        self.assertIn("Skipped · not enough funds", panel)
        self.assertIn("Not run yet", panel)
        self.assertIn("CSV · 2 number(s)", panel)
        self.assertIn("Paused 18 Oct", panel)
        for action in ("Edit", "Run now", "Duplicate", "View history", "Delete"):
            self.assertIn(action, panel)
        self.assertIn("data-confirm=", panel)

    def test_finance_members_can_only_view_schedule_history(self):
        schedule = self._schedule()
        self.env["oa.organization.member"].search([("user_id", "=", self.user.id)]).role = "finance"
        self.authenticate("portal.agent", "portal.agent")
        panel = self._schedules_panel()
        self.assertIn("View history", panel)
        self.assertNotIn("Run now", panel)
        page = self.url_open(f"/my/disbursements/schedules/{schedule.id}")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('id="edit"', page.text)
        response = self.url_open(
            f"/my/disbursements/schedules/{schedule.id}/delete",
            data={"csrf_token": self._csrf("/my/disbursements")},
            allow_redirects=False,
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(schedule.exists())

    def test_edit_a_schedule_from_its_page(self):
        schedule = self._schedule()
        self.user.tz = "Africa/Nairobi"
        self.authenticate("portal.agent", "portal.agent")
        path = f"/my/disbursements/schedules/{schedule.id}"
        data = {
            "csrf_token": self._csrf(path),
            "name": "Renamed",
            "recurrence": "monthly",
            "interval_number": "2",
            "next_run_at": "2030-02-01T08:00",
            "group_id": "",
        }
        response = self.url_open(f"{path}/edit", data=data, allow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text[:500])
        self.assertEqual(schedule.name, "Renamed")
        self.assertEqual(schedule._frequency_label(), "Every 2 months")
        self.assertEqual(fields.Datetime.to_string(schedule.next_run_at), "2030-02-01 05:00:00")
        self.assertEqual(len(schedule.template_line_ids), 2)  # no file: the list is kept

        response = self.url_open(f"{path}/edit", data={**data, "next_run_at": "2020-01-01T08:00"})
        self.assertIn("Pick a next run in the future", response.text)
        self.assertEqual(fields.Datetime.to_string(schedule.next_run_at), "2030-02-01 05:00:00")

    def test_schedule_page_lists_its_runs(self):
        self._fund(1000.0)
        schedule = self._schedule()
        batch, _skipped, _message = schedule._run_now("history-nonce")
        self.authenticate("portal.agent", "portal.agent")
        page = self.url_open(f"/my/disbursements/schedules/{schedule.id}").text
        self.assertIn("Run history", page)
        self.assertIn(f"/my/disbursements/{batch.id}", page)

    def test_run_now_duplicate_and_delete_from_the_portal(self):
        self._fund(1000.0)
        schedule = self._schedule()
        self.authenticate("portal.agent", "portal.agent")
        page = self.url_open("/my/disbursements").text
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        nonce = re.search(r'name="schedule_nonce" value="([^"]+)"', page).group(1)
        base = f"/my/disbursements/schedules/{schedule.id}"

        response = self.url_open(f"{base}/run", data={"csrf_token": csrf, "schedule_nonce": nonce}, allow_redirects=False)
        self.assertIn(f"/my/disbursements/{schedule.batch_ids.id}", response.headers["Location"])

        response = self.url_open(f"{base}/duplicate", data={"csrf_token": csrf}, allow_redirects=False)
        copy = self.env["oa.disbursement.schedule"].with_context(active_test=False).search(
            [("organization_id", "=", self.organization.id), ("name", "=", "Field team weekly (copy)")]
        )
        self.assertIn(f"/my/disbursements/schedules/{copy.id}", response.headers["Location"])

        response = self.url_open(f"{base}/delete", data={"csrf_token": csrf}, allow_redirects=False)
        self.assertIn("oa_info=schedule_deleted", response.headers["Location"])
        self.assertTrue(schedule.deleted_at)
        panel = self._schedules_panel()
        self.assertNotIn("<strong>Field team weekly</strong>", panel)
        self.assertIn("<strong>Field team weekly (copy)</strong>", panel)

    def _post_bulk(self, csv_text, **values):
        page = self.url_open("/my/disbursements").text
        data = {
            "csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page).group(1),
            "bulk_nonce": re.search(r'name="bulk_nonce" value="([^"]+)"', page).group(1),
            **values,
        }
        files = {"csv_file": ("bulk.csv", csv_text.encode(), "text/csv")}
        return self.url_open("/my/disbursements/bulk", data=data, files=files, allow_redirects=False)

    def _later(self):
        """09:30 local, a month from now: a valid send-later time."""
        return (fields.Date.today() + timedelta(days=30)).isoformat() + "T09:30"

    def _bulk_csv(self, *numbers):
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        return "msisdn,product_code,amount\n" + "".join(f"{n},{product.code},10\n" for n in numbers)

    def test_single_send_stores_numbers_in_one_format_and_catches_the_same_number_written_twice(self):
        self.organization.approval_required = False
        self._fund(100)
        self.authenticate("portal.agent", "portal.agent")
        product = self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1)
        response = self._post_single(
            msisdn_1="0710000001", product_id_1=product.id, amount_1=10,
            msisdn_2="+254 710 000001", product_id_2=product.id, amount_2=20,
        )
        self.assertIn("oa_error=duplicate_number", response.headers["Location"])
        response = self._post_single(msisdn_1="0710 000 001", product_id_1=product.id, amount_1=10)
        self.assertEqual(self._batches().line_ids.msisdn, "254710000001")
        response = self._post_single(msisdn_1="07100", product_id_1=product.id, amount_1=10)
        self.assertIn("oa_error=invalid_number", response.headers["Location"])

    def test_bulk_upload_normalizes_numbers_and_refuses_duplicates_written_differently(self):
        self.organization.approval_required = False
        self._fund(100)
        self.authenticate("portal.agent", "portal.agent")
        response = self._post_bulk(self._bulk_csv("0710000001", "+254 710 000 001"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("Row 3: 254710000001 appears twice (also on row 2)", response.text)
        self.assertFalse(self._batches())

        response = self._post_bulk(self._bulk_csv("0710000001", "+254-710-000-002"))
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertEqual(sorted(self._batches().line_ids.mapped("msisdn")), ["254710000001", "254710000002"])

    def test_bulk_send_later_waits_then_sends_by_itself(self):
        self.organization.approval_required = False
        self.user.tz = "Africa/Nairobi"
        self._fund(100)
        self.authenticate("portal.agent", "portal.agent")
        response = self._post_bulk(self._bulk_csv("0710000001"), send_when="later", send_at=self._later())
        self.assertIn("oa_info=send_later", response.headers["Location"])
        batch = self._batches()
        self.assertEqual(batch.state, "ready")
        self.assertEqual(fields.Datetime.to_string(batch.send_at)[11:16], "06:30")  # 09:30 in Nairobi
        self.assertEqual(batch.line_ids.state, "draft")
        self.assertEqual(batch._oa_portal_status(), ("Scheduled", "purple"))
        page = self.url_open(response.headers["Location"]).text
        self.assertIn("Cancel send", page)

        Batch = self.env["oa.disbursement.batch"]
        Batch._cron_start_due_batches()
        self.assertEqual(batch.state, "ready")
        batch.send_at = fields.Datetime.now() - timedelta(minutes=1)
        Batch._cron_start_due_batches()
        self.assertEqual(batch.state, "processing")
        self.assertEqual(batch.line_ids.state, "pending")

    def test_send_later_fails_cleanly_when_the_wallet_is_empty_by_then(self):
        self.organization.approval_required = False
        self._fund(10)
        self.authenticate("portal.agent", "portal.agent")
        self._post_bulk(self._bulk_csv("0710000001"), send_when="later", send_at=self._later())
        batch = self._batches()
        # Something else spends the money before it goes out.
        other = self._post_single(
            msisdn_1="0710000009",
            product_id_1=self.env["oa.telco.product"].search([("currency_id.name", "=", "KES")], limit=1).id,
            amount_1=10,
        )
        self.assertEqual(other.status_code, 303)
        batch.send_at = fields.Datetime.now() - timedelta(minutes=1)
        self.env["oa.disbursement.batch"]._cron_start_due_batches()
        self.assertEqual(batch.state, "failed")
        self.assertEqual(batch.line_ids.error_code, "insufficient_funds")

    def test_send_later_needs_a_future_time(self):
        self._fund(100)
        self.authenticate("portal.agent", "portal.agent")
        for send_at in ("", "2020-01-01T09:00"):
            with self.subTest(send_at=send_at):
                response = self._post_bulk(self._bulk_csv("0710000001"), send_when="later", send_at=send_at)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Nothing was sent", response.text)
        self.assertFalse(self._batches())

    def test_cancel_a_send_later_batch(self):
        self.organization.approval_required = False
        self._fund(100)
        self.authenticate("portal.agent", "portal.agent")
        location = self._post_bulk(
            self._bulk_csv("0710000001"), send_when="later", send_at=self._later()
        ).headers["Location"]
        batch = self._batches()
        csrf = self._csrf(location)
        response = self.url_open(f"/my/disbursements/{batch.id}/cancel", data={"csrf_token": csrf}, allow_redirects=False)
        self.assertIn("oa_info=cancelled", response.headers["Location"])
        self.assertEqual(batch.state, "cancelled")
        self.env["oa.disbursement.batch"]._cron_start_due_batches()
        self.assertEqual(batch.line_ids.state, "draft")

    def test_approving_a_send_later_batch_keeps_it_waiting(self):
        self.organization.approval_required = True
        self._fund(100)
        self.authenticate("portal.agent", "portal.agent")
        self._post_bulk(self._bulk_csv("0710000001"), send_when="later", send_at=self._later())
        batch = self._batches()
        self.assertEqual(batch.state, "pending_approval")
        approver = self.env["res.users"].create(
            {"name": "Approver", "login": "oa_sendlater_approver",
             "groups_id": [(4, self.env.ref("oa_airtime.group_oa_super_admin").id)]}
        )
        batch._approve_by(approver)
        self.assertEqual(batch.state, "ready")
        self.assertTrue(batch._is_waiting_to_send())

    def test_an_overdue_send_later_batch_starts_when_someone_opens_the_portal(self):
        """The backstop for a send-later cron that didn't run (e.g. the server restarted)."""
        self.organization.approval_required = False
        self._fund(100)
        self.authenticate("portal.agent", "portal.agent")
        location = self._post_bulk(self._bulk_csv("0710000001"), send_when="later", send_at=self._later()).headers["Location"]
        batch = self._batches()
        self.assertEqual(batch.line_ids._oa_portal_status(), ("Scheduled", "purple"))
        batch.send_at = fields.Datetime.now() - timedelta(minutes=2)
        self.assertEqual(batch._oa_portal_status(), ("Starting", "blue"))
        self.url_open(location)
        self.assertEqual(batch.state, "processing")
        self.assertEqual(batch.line_ids.state, "pending")

    def test_scheduling_a_send_wakes_the_cron_at_its_time(self):
        self.organization.approval_required = False
        self._fund(100)
        self.authenticate("portal.agent", "portal.agent")
        cron = self.env.ref("oa_airtime.cron_oa_start_scheduled_batches")
        self._post_bulk(self._bulk_csv("0710000001"), send_when="later", send_at=self._later())
        trigger = self.env["ir.cron.trigger"].search([("cron_id", "=", cron.id)])
        self.assertIn(self._batches().send_at, trigger.mapped("call_at"))
