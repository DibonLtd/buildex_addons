import hashlib
import json
import logging

from dateutil.relativedelta import relativedelta

from odoo import fields, models
from odoo.exceptions import UserError

from .oa_disbursement import OaInsufficientFunds

_logger = logging.getLogger(__name__)

class OaDisbursementSchedule(models.Model):
    _name = "oa.disbursement.schedule"
    _description = "Recurring disbursement schedule"

    name = fields.Char(required=True)
    organization_id = fields.Many2one("oa.organization", required=True, index=True)
    recurrence = fields.Selection(
        [("daily", "Daily"), ("weekly", "Weekly"), ("monthly", "Monthly")],
        required=True,
        default="monthly",
    )
    interval_number = fields.Integer(default=1)
    next_run_at = fields.Datetime(required=True)
    template_line_ids = fields.One2many("oa.disbursement.schedule.line", "schedule_id")
    group_id = fields.Many2one(
        "oa.recipient.group",
        ondelete="restrict",
        help="Send to this saved group's recipients as they are on each run. When empty, the uploaded "
        "recipient list (template lines) is used.",
    )
    active = fields.Boolean(default=True)
    paused_at = fields.Datetime(readonly=True, copy=False)
    deleted_at = fields.Datetime(
        readonly=True,
        copy=False,
        help="Deleted from the portal. A schedule that already ran is kept, hidden, so its runs still name it.",
    )
    batch_ids = fields.One2many("oa.disbursement.batch", "schedule_id", string="Runs")

    def _recipient_count(self):
        self.ensure_one()
        return len(self.group_id.line_ids) if self.group_id else len(self.template_line_ids)

    def _frequency_label(self):
        self.ensure_one()
        unit = {"daily": "day", "weekly": "week", "monthly": "month"}[self.recurrence]
        if (self.interval_number or 1) == 1:
            return f"Every {unit}"
        return f"Every {self.interval_number} {unit}s"

    def _is_due(self):
        """Its run time has passed but the scheduler hasn't sent it yet (it checks every minute)."""
        self.ensure_one()
        return self.active and self.next_run_at and self.next_run_at <= fields.Datetime.now()

    def _per_run_amount(self):
        """What one run sends at today's recipients and amounts."""
        self.ensure_one()
        if self.group_id:
            return self.group_id.total_amount
        return sum(self.template_line_ids.mapped("amount"))

    def _runs_until(self, until):
        """The run times still to come up to `until` (naive UTC), following the recurrence. A paused
        schedule has none."""
        self.ensure_one()
        if not self.active or not self.next_run_at:
            return []
        unit = {"daily": "days", "weekly": "weeks", "monthly": "months"}[self.recurrence]
        step = relativedelta(**{unit: max(self.interval_number, 1)})
        runs, run_at = [], max(self.next_run_at, fields.Datetime.now())
        if run_at != self.next_run_at:
            # An overdue run goes out on the next cron tick.
            runs.append(run_at)
            run_at = self.next_run_at + step
        while run_at <= until and len(runs) < 400:
            runs.append(run_at)
            run_at += step
        return runs

    def _tick_line_values(self, tick_key):
        """This run's batch lines: the group's current recipients, or the uploaded template."""
        self.ensure_one()
        if self.group_id:
            return self.group_id._batch_line_values(f"{tick_key}:group")
        return [
            (
                0,
                0,
                {
                    "msisdn": line.msisdn,
                    "product_id": line.product_id.id,
                    "requested_amount": line.amount,
                    "request_currency_id": line.currency_id.id,
                    "idempotency_key": f"{tick_key}:{line.id}",
                },
            )
            for line in self.template_line_ids
        ]

    def import_template_lines_from_csv(self, csv_content):
        """Replaces this schedule's recipients with the CSV's rows (msisdn, product_code, amount; a
        currency column is ignored, amounts are in the organization's currency). Rows are checked like a
        group's, all-or-nothing: one bad row raises UserError naming it and nothing changes."""
        self.ensure_one()
        checker = self.env["oa.recipient.group"].new({"organization_id": self.organization_id.id})
        rows = checker._parse_csv(csv_content)
        self.template_line_ids.unlink()
        self.write(
            {
                "template_line_ids": [
                    (
                        0,
                        0,
                        {
                            "msisdn": row["msisdn"],
                            "product_id": row["product_id"],
                            "amount": row["amount"],
                            "currency_id": self.organization_id.currency_id.id,
                        },
                    )
                    for row in rows
                ]
            }
        )

    def _step(self):
        unit = {"daily": "days", "weekly": "weeks", "monthly": "months"}[self.recurrence]
        return relativedelta(**{unit: max(self.interval_number, 1)})

    def _advance_next_run(self):
        self.ensure_one()
        self.next_run_at = self.next_run_at + self._step()

    def _next_future_run(self):
        """The first run time after now on this schedule's recurrence, skipping any that have passed."""
        self.ensure_one()
        now, run_at = fields.Datetime.now(), self.next_run_at
        while run_at <= now:
            run_at += self._step()
        return run_at

    def _pause(self):
        self.ensure_one()
        self.write({"active": False, "paused_at": fields.Datetime.now()})

    def _resume(self):
        """Resuming never sends a run that was missed while paused: a next run already in the past moves
        on to the first one still to come. Run now sends straight away."""
        self.ensure_one()
        if self.group_id and not self.group_id.active:
            raise UserError("This schedule's group was deleted, so it can't be resumed.")
        values = {"active": True, "paused_at": False}
        if self.next_run_at <= fields.Datetime.now():
            values["next_run_at"] = self._next_future_run()
        self.write(values)

    def _duplicate(self):
        """A paused copy, so it can be checked and changed before it sends anything."""
        self.ensure_one()
        return self.copy(
            {
                "name": f"{self.name} (copy)",
                "active": False,
                "paused_at": fields.Datetime.now(),
                "template_line_ids": [
                    (
                        0,
                        0,
                        {
                            "msisdn": line.msisdn,
                            "product_id": line.product_id.id,
                            "amount": line.amount,
                            "currency_id": line.currency_id.id,
                        },
                    )
                    for line in self.template_line_ids
                ],
            }
        )

    def _delete(self):
        """Removes it from the portal. One that never ran is deleted outright; one that ran is kept hidden,
        so its past sends and reports still say which schedule they came from."""
        self.ensure_one()
        if self.batch_ids or self._run_keys(limit=1):
            self.write({"active": False, "paused_at": False, "deleted_at": fields.Datetime.now()})
        else:
            self.unlink()

    def _run_keys(self, limit=None):
        """One record per run, newest first, including runs that were skipped and sent nothing."""
        self.ensure_one()
        return self.env["oa.idempotency.key"].sudo().search(
            [
                ("organization_id", "=", self.organization_id.id),
                ("scope", "=", "schedule_tick"),
                ("key", "=like", f"schedule:{self.id}:%"),
                ("status", "=", "completed"),
            ],
            order="id desc",
            limit=limit,
        )

    def _runs(self, limit=None):
        """Each run as {at, label, tone, batch, manual}: when it ran and how it went, in plain English."""
        self.ensure_one()
        keys = self._run_keys(limit)
        batch_ids = [key.res_id for key in keys if key.res_model == "oa.disbursement.batch"]
        batches = {batch.id: batch for batch in self.env["oa.disbursement.batch"].sudo().browse(batch_ids).exists()}
        runs = []
        for key in keys:
            batch = batches.get(key.res_id) if key.res_model == "oa.disbursement.batch" else None
            if batch:
                label, tone = batch._oa_schedule_outcome()
            else:
                skipped = json.loads(key.response_snapshot or "{}").get("skipped")
                label, tone = {
                    "insufficient_funds": ("Skipped · not enough funds", "red"),
                    "no_recipients": ("Skipped · nobody to send to", "gray"),
                }.get(skipped, ("Skipped", "gray"))
            runs.append(
                {
                    "at": key.create_date,
                    "label": label,
                    "tone": tone,
                    "batch": batch,
                    "manual": ":now:" in key.key,
                }
            )
        return runs

    def _last_run(self):
        self.ensure_one()
        runs = self._runs(limit=1)
        return runs[0] if runs else None

    def _send_run(self, tick_key):
        """Sends one run of this schedule as a batch, through the normal submit path. Returns
        (batch, skip_reason, message): a run is skipped, not stalled, when nobody is left to send to or
        the wallet can't cover it. A tick_key that was already used sends nothing again."""
        self.ensure_one()
        request_hash = hashlib.sha256(tick_key.encode()).hexdigest()
        key_record, outcome = self.env["oa.idempotency.key"]._begin(
            self.organization_id, tick_key, "schedule_tick", request_hash
        )
        if outcome != "new":
            return None, "already_sent", None
        line_values = self._tick_line_values(tick_key)
        if not line_values:
            _logger.warning("Schedule %s has no recipients; skipping the run %s", self.id, tick_key)
            key_record._complete({"skipped": "no_recipients"})
            return None, "no_recipients", "This schedule has nobody to send to."
        try:
            with self.env.cr.savepoint():
                batch = self.env["oa.disbursement.batch"].create(
                    {
                        "organization_id": self.organization_id.id,
                        "source": "scheduled",
                        "schedule_id": self.id,
                        "recipient_group_id": self.group_id.id,
                        "line_ids": line_values,
                    }
                )
                batch.action_submit()
                # Goes out on its own, like a send from the portal; one that needs approval waits
                # for its approver instead.
                if batch.state == "ready":
                    batch.action_start_processing()
        except OaInsufficientFunds as error:
            _logger.warning("Schedule %s skipped the run %s: %s", self.id, tick_key, error.args[0])
            key_record._complete({"skipped": "insufficient_funds", "message": error.args[0]})
            return None, "insufficient_funds", error.args[0]
        key_record._complete({"batch_id": batch.id}, res_model="oa.disbursement.batch", res_id=batch.id)
        return batch, None, None

    def _run_now(self, nonce):
        """One extra run straight away; the next scheduled run stays where it is."""
        self.ensure_one()
        if self.deleted_at:
            raise UserError("This schedule was deleted.")
        if self.group_id and not self.group_id.active:
            raise UserError("This schedule's group was deleted.")
        return self._send_run(f"schedule:{self.id}:now:{nonce}")

    def _cron_generate_due_batches(self):
        due = self.search([("active", "=", True), ("next_run_at", "<=", fields.Datetime.now())])
        for schedule in due:
            # Whatever happened to this run, move on: the next run tries again, and the other schedules
            # in this tick still go out.
            schedule._send_run(f"schedule:{schedule.id}:{schedule.next_run_at.isoformat()}")
            schedule._advance_next_run()


class OaDisbursementScheduleLine(models.Model):
    _name = "oa.disbursement.schedule.line"
    _description = "Template recipient line for a recurring schedule"

    schedule_id = fields.Many2one("oa.disbursement.schedule", required=True, ondelete="cascade")
    msisdn = fields.Char(required=True)
    product_id = fields.Many2one("oa.telco.product", required=True)
    amount = fields.Float(required=True)
    currency_id = fields.Many2one("res.currency", required=True)
