import base64
import csv
import io
import json
import logging
from collections import defaultdict
from datetime import date, datetime, time

import pytz
from dateutil.relativedelta import relativedelta

from odoo import api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

REPORT_TZ = "Africa/Nairobi"
EMAIL_PARAM = "oa_airtime.usage_report_email"
SOURCES = ["manual_single", "manual_bulk_csv", "api", "scheduled", "group", "retry"]


class OaUsageReport(models.Model):
    """One month's airtime usage for this installation, emailed to Dibon. Only totals per organization and
    network are included, never phone numbers or names. Every report sent is kept here, so this
    installation's admins can see exactly what Dibon received."""

    _name = "oa.usage.report"
    _description = "Monthly usage report sent to Dibon"
    _order = "period_start desc"

    name = fields.Char(compute="_compute_name", store=True)
    period_start = fields.Date(required=True, readonly=True)
    period_end = fields.Date(required=True, readonly=True, help="The day after the last day of the month.")
    state = fields.Selection(
        [("draft", "Not sent"), ("sent", "Sent"), ("failed", "Failed")], default="draft", required=True, readonly=True
    )
    email_to = fields.Char(readonly=True)
    sent_at = fields.Datetime(readonly=True)
    error = fields.Text(readonly=True)
    payload = fields.Text(readonly=True, help="Exactly what was sent, as JSON.")
    organization_count = fields.Integer(readonly=True)
    numbers_sent = fields.Integer(readonly=True)
    amount_delivered = fields.Float(readonly=True)
    attachment_ids = fields.Many2many("ir.attachment", readonly=True)
    mail_id = fields.Many2one("mail.mail", readonly=True)

    _sql_constraints = [
        ('period_uniq', 'unique(period_start)', 'There is already a usage report for this month.'),
    ]

    @api.depends("period_start")
    def _compute_name(self):
        for report in self:
            report.name = report.period_start and report.period_start.strftime("%B %Y")

    # ------------------------------------------------------------------
    # Building the numbers
    # ------------------------------------------------------------------
    @api.model
    def _utc_bounds(self, start, end):
        """Local midnights at the start of `start` and `end`, as the naive UTC datetimes the database stores."""
        tz = pytz.timezone(REPORT_TZ)
        return tuple(
            tz.localize(datetime.combine(day, time.min)).astimezone(pytz.utc).replace(tzinfo=None)
            for day in (start, end)
        )

    @api.model
    def _build_payload(self, start, end):
        start_utc, end_utc = self._utc_bounds(start, end)
        Batch = self.env["oa.disbursement.batch"].sudo()
        Line = self.env["oa.disbursement.line"].sudo()
        batches = Batch.search(
            [("create_date", ">=", start_utc), ("create_date", "<", end_utc), ("dry_run", "=", False),
             ("state", "not in", ("draft", "rejected", "cancelled"))]
        )
        lines = Line.search([("batch_id", "in", batches.ids), ("state", "not in", ("invalid", "duplicate"))])
        topups = self.env["oa.wallet.topup"].sudo().search(
            [("state", "=", "approved"), ("decided_at", ">=", start_utc), ("decided_at", "<", end_utc)]
        )
        organizations = (batches.organization_id | topups.organization_id).sorted("name")

        lines_by_org = defaultdict(lambda: Line.browse())
        for line in lines:
            lines_by_org[line.organization_id.id] |= line
        rows = []
        for organization in organizations:
            org_lines = lines_by_org[organization.id]
            org_batches = batches.filtered(lambda b, org=organization: b.organization_id == org)
            delivered = org_lines.filtered(lambda l: l.state == "success")
            failed = org_lines.filtered(lambda l: l.state in ("failed", "reversed"))
            networks = defaultdict(lambda: {"numbers_sent": 0, "numbers_failed": 0, "amount_delivered": 0.0})
            for line in org_lines:
                network = networks[line.product_id.operator_id.name or line.product_id.name or "Unknown"]
                if line.state == "success":
                    network["numbers_sent"] += 1
                    network["amount_delivered"] += line._org_amount()
                elif line.state in ("failed", "reversed"):
                    network["numbers_failed"] += 1
            failure_reasons = defaultdict(int)
            for line in failed:
                failure_reasons[line.error_code or "unknown"] += 1
            rows.append(
                {
                    "organization": organization.name,
                    "code": organization.code,
                    "currency": organization.currency_id.name,
                    "sends": len(org_batches),
                    "sends_by_type": {
                        source: len(org_batches.filtered(lambda b, s=source: b.source == s)) for source in SOURCES
                    },
                    "numbers_sent": len(delivered),
                    "numbers_failed": len(failed),
                    "numbers_in_progress": len(org_lines) - len(delivered) - len(failed),
                    "amount_delivered": round(sum(line._org_amount() for line in delivered), 2),
                    "by_network": {name: {**v, "amount_delivered": round(v["amount_delivered"], 2)}
                                   for name, v in sorted(networks.items())},
                    "failure_reasons": dict(sorted(failure_reasons.items(), key=lambda item: -item[1])),
                    "topups_approved": round(
                        sum(topups.filtered(lambda t, org=organization: t.organization_id == org).mapped("amount")), 2
                    ),
                    "active_schedules": self.env["oa.disbursement.schedule"].sudo().search_count(
                        [("organization_id", "=", organization.id), ("active", "=", True)]
                    ),
                }
            )
        params = self.env["ir.config_parameter"].sudo()
        versions = {
            module.name: module.latest_version
            for module in self.env["ir.module.module"].sudo().search(
                [("name", "=like", "oa_airtime%"), ("state", "=", "installed")]
            )
        }
        return {
            "report": "airtime_usage",
            "format_version": 1,
            "period": {"from": start.isoformat(), "to": (end - relativedelta(days=1)).isoformat(), "timezone": REPORT_TZ},
            "installation": {
                "company": self.env.company.name,
                "url": params.get_param("web.base.url"),
                "database_uuid": params.get_param("database.uuid"),
                "modules": versions,
            },
            "generated_at": fields.Datetime.now().isoformat(),
            "organizations": rows,
        }

    @api.model
    def _csv(self, payload):
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["month", "organization", "code", "network", "numbers_sent", "numbers_failed",
                         "amount_delivered", "currency"])
        for row in payload["organizations"]:
            for network, totals in row["by_network"].items() or [("", {})]:
                writer.writerow([payload["period"]["from"][:7], row["organization"], row["code"], network,
                                 totals.get("numbers_sent", 0), totals.get("numbers_failed", 0),
                                 f"{totals.get('amount_delivered', 0):.2f}", row["currency"]])
        return output.getvalue()

    # ------------------------------------------------------------------
    # Creating and sending
    # ------------------------------------------------------------------
    @api.model
    def _for_month(self, month_start):
        """This month's report, built now if it doesn't exist yet. A report already sent is never rebuilt,
        so what Dibon received stays on record."""
        report = self.search([("period_start", "=", month_start)], limit=1)
        if report and report.state == "sent":
            return report
        end = month_start + relativedelta(months=1)
        payload = self._build_payload(month_start, end)
        values = {
            "period_start": month_start,
            "period_end": end,
            "payload": json.dumps(payload, indent=2),
            "organization_count": len(payload["organizations"]),
            "numbers_sent": sum(row["numbers_sent"] for row in payload["organizations"]),
            "amount_delivered": round(sum(row["amount_delivered"] for row in payload["organizations"]), 2),
        }
        if report:
            report.write(values)
        else:
            report = self.create(values)
        return report

    def _send(self):
        email_to = (self.env["ir.config_parameter"].sudo().get_param(EMAIL_PARAM) or "").strip()
        for report in self:
            if not email_to:
                report.write({"state": "failed", "error": "No Dibon address is set: Settings > Airtime > Usage report."})
                continue
            payload = json.loads(report.payload)
            stem = f"airtime_usage_{report.period_start.strftime('%Y-%m')}_{(payload['installation']['company'] or 'odoo').replace(' ', '_')}"
            attachments = self.env["ir.attachment"].sudo().create(
                [
                    {"name": f"{stem}.json", "raw": report.payload.encode(), "mimetype": "application/json",
                     "res_model": self._name, "res_id": report.id},
                    {"name": f"{stem}.csv", "raw": self._csv(payload).encode(), "mimetype": "text/csv",
                     "res_model": self._name, "res_id": report.id},
                ]
            )
            body = self.env["ir.qweb"]._render("oa_airtime.usage_report_email_body", {"report": report, "payload": payload})
            mail = self.env["mail.mail"].sudo().create(
                {
                    "subject": f"Airtime usage {report.name}: {payload['installation']['company']}",
                    "email_to": email_to,
                    "email_from": self.env.company.email_formatted or self.env.user.email_formatted,
                    "body_html": body,
                    "attachment_ids": [(6, 0, attachments.ids)],
                    "auto_delete": False,
                }
            )
            report.write(
                {"state": "sent", "email_to": email_to, "sent_at": fields.Datetime.now(), "error": False,
                 "attachment_ids": [(6, 0, attachments.ids)], "mail_id": mail.id}
            )

    def action_send(self):
        for report in self:
            if report.state == "sent":
                raise UserError(f"The {report.name} report was already sent. Use Send again to resend it.")
        self._send()

    def action_resend(self):
        self._send()

    def action_send_last_month(self):
        """The list's "Send last month's report now" button. A list header button passes the selected
        records (usually none), so this can't be an @api.model method; whatever is selected is ignored."""
        report = self._for_month(date.today().replace(day=1) - relativedelta(months=1))
        if report.state != "sent":
            report._send()
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": report.id, "view_mode": "form"}

    @api.model
    def _cron_send_monthly(self):
        """Runs daily: sends last month's report once, in the first days of the month, and keeps retrying a
        failed one, so a server that was down on the 1st still reports."""
        if not (self.env["ir.config_parameter"].sudo().get_param(EMAIL_PARAM) or "").strip():
            return  # reporting is off here (e.g. on Dibon's own platform)
        month_start = fields.Date.context_today(self).replace(day=1) - relativedelta(months=1)
        report = self._for_month(month_start)
        if report.state != "sent":
            try:
                with self.env.cr.savepoint():
                    report._send()
            except Exception as error:  # noqa: BLE001 - a broken mail setup must not stop the cron for good
                _logger.exception("Could not send the %s usage report", report.name)
                report.write({"state": "failed", "error": str(error)})
