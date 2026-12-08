import json
from datetime import date

from dateutil.relativedelta import relativedelta

from odoo import fields
from odoo.api import call_kw
from odoo.tests import tagged

from odoo.addons.oa_airtime.models.oa_usage_report import EMAIL_PARAM

from .common import OaAirtimeTestCommon


@tagged("post_install", "-at_install", "oa_airtime")
class TestUsageReport(OaAirtimeTestCommon):
    def setUp(self):
        super().setUp()
        self.last_month = date.today().replace(day=1) - relativedelta(months=1)
        self.Report = self.env["oa.usage.report"]

    def _sent_last_month(self, outcomes, msisdn_start=10):
        """A send created mid last month, with one line per outcome."""
        batch = self.env["oa.disbursement.batch"].create(
            {"organization_id": self.organization.id, "source": "manual_bulk_csv", "state": "processing"}
        )
        for index, state in enumerate(outcomes):
            self.env["oa.disbursement.line"].create(
                {
                    "batch_id": batch.id, "msisdn": f"2547000000{msisdn_start + index}", "product_id": self.product.id,
                    "requested_amount": 50.0, "request_currency_id": self.currency_kes.id, "fx_rate_locked": 1.0,
                    "idempotency_key": f"usage:{batch.id}:{index}", "state": state,
                    "error_code": "provider_rejected" if state == "failed" else False,
                }
            )
        mid_month = fields.Datetime.to_datetime(self.last_month.replace(day=15))
        self.env.flush_all()
        self.env.cr.execute("UPDATE oa_disbursement_batch SET create_date = %s WHERE id = %s", (mid_month, batch.id))
        batch.invalidate_recordset(["create_date"])
        return batch

    def test_report_has_totals_per_organization_and_network_but_no_numbers(self):
        self._sent_last_month(["success", "success", "failed"])
        self._sent_last_month(["success"], msisdn_start=20)
        # A send from this month isn't in last month's report.
        self.env["oa.disbursement.batch"].create(
            {"organization_id": self.organization.id, "source": "api", "state": "processing"}
        )
        report = self.Report._for_month(self.last_month)
        payload = json.loads(report.payload)
        (row,) = payload["organizations"]
        self.assertEqual(row["code"], "TESTORG")
        self.assertEqual(row["sends"], 2)
        self.assertEqual(row["sends_by_type"]["manual_bulk_csv"], 2)
        self.assertEqual(row["numbers_sent"], 3)
        self.assertEqual(row["numbers_failed"], 1)
        self.assertEqual(row["amount_delivered"], 150.0)
        self.assertEqual(row["by_network"]["Test Operator"], {"numbers_sent": 3, "numbers_failed": 1, "amount_delivered": 150.0})
        self.assertEqual(row["failure_reasons"], {"provider_rejected": 1})
        self.assertEqual(report.numbers_sent, 3)
        self.assertNotIn("254700000010", report.payload)
        self.assertEqual(payload["period"]["from"], self.last_month.isoformat())

    def test_monthly_cron_emails_dibon_once(self):
        self.env["ir.config_parameter"].sudo().set_param(EMAIL_PARAM, "reports@example.com")
        self._sent_last_month(["success"])
        self.Report._cron_send_monthly()
        report = self.Report.search([("period_start", "=", self.last_month)])
        self.assertEqual(report.state, "sent")
        self.assertEqual(report.mail_id.email_to, "reports@example.com")
        self.assertEqual(sorted(report.attachment_ids.mapped("mimetype")), ["application/json", "text/csv"])
        csv_text = report.attachment_ids.filtered(lambda a: a.mimetype == "text/csv").raw.decode()
        self.assertIn("Test Org,TESTORG,Test Operator,1,0,50.00,KES", csv_text)
        # The next days' runs don't send it again, or change what was sent.
        sent_payload = report.payload
        self._sent_last_month(["success"], msisdn_start=30)
        self.Report._cron_send_monthly()
        self.assertEqual(len(self.env["mail.mail"].search([("email_to", "=", "reports@example.com")])), 1)
        self.assertEqual(report.payload, sent_payload)

    def test_nothing_is_sent_when_no_address_is_set(self):
        self.env["ir.config_parameter"].sudo().set_param(EMAIL_PARAM, "")
        self._sent_last_month(["success"])
        self.Report._cron_send_monthly()
        self.assertFalse(self.Report.search([]))

    def test_sending_without_an_address_says_how_to_fix_it(self):
        self.env["ir.config_parameter"].sudo().set_param(EMAIL_PARAM, "")
        report = self.Report._for_month(self.last_month)
        report.action_send()
        self.assertEqual(report.state, "failed")
        self.assertIn("Settings > Airtime", report.error)

    def test_list_button_sends_last_months_report(self):
        """The list header button calls the method with the selected ids (none), like the web client does."""
        self.env["ir.config_parameter"].sudo().set_param(EMAIL_PARAM, "reports@example.com")
        action = call_kw(self.Report, "action_send_last_month", [[]], {})
        report = self.Report.browse(action["res_id"])
        self.assertEqual(report.period_start, self.last_month)
        self.assertEqual(report.state, "sent")
