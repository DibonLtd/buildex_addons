import base64

from dateutil.relativedelta import relativedelta

from odoo import api, fields, models
from odoo.exceptions import UserError

from .oa_notification import send_oa_notification

GRACE_PERIOD_MINUTES = 30
MAX_RECONCILIATION_ATTEMPTS = 30


class OaReconciliationRun(models.Model):
    _name = "oa.reconciliation.run"
    _description = "One reconciliation run against an aggregator"
    _order = "id desc"

    aggregator_id = fields.Many2one("oa.telco.aggregator", required=True)
    credential_id = fields.Many2one("oa.telco.credential")
    organization_id = fields.Many2one(
        "oa.organization", help="Leave blank for a platform-wide run."
    )
    period_start = fields.Datetime()
    period_end = fields.Datetime()
    source = fields.Selection(
        [
            ("check_status_poll", "Live Status Poll"),
            ("statement_upload", "Statement Upload"),
            ("scheduled_daily", "Scheduled Daily"),
        ],
        required=True,
    )
    statement_attachment_id = fields.Many2one("ir.attachment")
    state = fields.Selection(
        [("draft", "Draft"), ("running", "Running"), ("done", "Done"), ("failed", "Failed")],
        default="draft",
        required=True,
    )
    statement_line_ids = fields.One2many("oa.reconciliation.statement.line", "run_id")
    mismatch_ids = fields.One2many("oa.reconciliation.mismatch", "run_id")
    lines_checked_count = fields.Integer(compute="_compute_counts")
    mismatches_found_count = fields.Integer(compute="_compute_counts")
    auto_resolved_count = fields.Integer(compute="_compute_counts")

    @api.depends("statement_line_ids", "mismatch_ids.resolution_state")
    def _compute_counts(self):
        for run in self:
            run.lines_checked_count = len(run.statement_line_ids)
            run.mismatches_found_count = len(run.mismatch_ids)
            run.auto_resolved_count = len(
                run.mismatch_ids.filtered(lambda m: m.resolution_state == "auto_resolved")
            )

    def action_upload_statement(self):
        self.ensure_one()
        if not self.statement_attachment_id:
            raise UserError("No statement attachment set on this run.")
        self.state = "running"
        adapter = self.env[self.aggregator_id.adapter_model]
        content = base64.b64decode(self.statement_attachment_id.datas)
        rows = adapter.parse_statement(content, self.statement_attachment_id.name)
        for row in rows:
            self.env["oa.reconciliation.statement.line"].create(
                {
                    "run_id": self.id,
                    "aggregator_reference": row.get("aggregator_reference"),
                    "msisdn": row.get("msisdn"),
                    "amount": row.get("amount"),
                    "statement_status": row.get("statement_status"),
                    "raw_row": row.get("raw_row"),
                }
            )
        self._run_statement_diff()
        self.state = "done"

    def _run_statement_diff(self):
        self.ensure_one()
        Attempt = self.env["oa.disbursement.line.attempt"]
        Mismatch = self.env["oa.reconciliation.mismatch"]
        for statement_line in self.statement_line_ids:
            attempt = Attempt.search(
                [("aggregator_reference", "=", statement_line.aggregator_reference)], limit=1
            )
            if not attempt:
                Mismatch.create(
                    {
                        "run_id": self.id,
                        "mismatch_type": "unmatched_statement_row",
                        "resolution_state": "manual_review",
                        "amount_at_risk": statement_line.amount,
                    }
                )
                continue
            line = attempt.line_id
            statement_success = statement_line.statement_status == "success"
            if line.state == "success" and not statement_success:
                mismatch = Mismatch.create(
                    {
                        "run_id": self.id,
                        "line_id": line.id,
                        "attempt_id": attempt.id,
                        "mismatch_type": "success_statement_failed",
                        "resolution_state": "auto_resolved",
                        "resolution_action": "chargeback_posted",
                        "amount_at_risk": line._org_amount(),
                    }
                )
                line._action_chargeback(
                    reason_message=f"Reconciliation mismatch {mismatch.id}: statement says failed."
                )
            elif line.state in ("failed", "reversed") and statement_success:
                mismatch = Mismatch.create(
                    {
                        "run_id": self.id,
                        "line_id": line.id,
                        "attempt_id": attempt.id,
                        "mismatch_type": "failed_statement_success",
                        "resolution_state": "manual_review",
                        "amount_at_risk": line._org_amount(),
                    }
                )
                send_oa_notification(
                    self.env, "oa_airtime.mail_template_oa_reconciliation_mismatch", mismatch
                )
            elif line.state == "pending_reconciliation":
                if statement_success:
                    Mismatch.create(
                        {
                            "run_id": self.id,
                            "line_id": line.id,
                            "attempt_id": attempt.id,
                            "mismatch_type": "pending_reconciliation_resolved_success",
                            "resolution_state": "auto_resolved",
                            "amount_at_risk": line._org_amount(),
                        }
                    )
                    line._action_settle_success()
                else:
                    Mismatch.create(
                        {
                            "run_id": self.id,
                            "line_id": line.id,
                            "attempt_id": attempt.id,
                            "mismatch_type": "pending_reconciliation_resolved_failed",
                            "resolution_state": "auto_resolved",
                            "amount_at_risk": line._org_amount(),
                        }
                    )
                    line._action_fail(
                        error_code="reconciled_failed",
                        error_message="Resolved failed via reconciliation statement.",
                    )

    def _cron_daily_reconciliation(self):
        """Live-polls pending_reconciliation lines for credentials that support it; for credentials
        without a live status check (statement-driven only, e.g. Africa's Talking) posts an activity
        reminder to Ops instead of silently doing nothing."""
        grace_cutoff = fields.Datetime.now() - relativedelta(minutes=GRACE_PERIOD_MINUTES)
        Line = self.env["oa.disbursement.line"]
        stuck_lines = Line.search(
            [("state", "=", "pending_reconciliation"), ("write_date", "<=", grace_cutoff)]
        )
        for line in stuck_lines:
            line.reconciliation_attempts += 1
            if line.reconciliation_attempts > MAX_RECONCILIATION_ATTEMPTS:
                mismatch = self.env["oa.reconciliation.mismatch"].create(
                    {
                        "line_id": line.id,
                        "mismatch_type": "pending_reconciliation_resolved_success",
                        "resolution_state": "manual_review",
                        "amount_at_risk": line._org_amount(),
                        "resolution_notes": "Escalated: exceeded max reconciliation polling attempts.",
                    }
                )
                send_oa_notification(
                    self.env, "oa_airtime.mail_template_oa_reconciliation_mismatch", mismatch
                )
                continue
            last_attempt = line.attempt_ids.sorted("attempt_no", reverse=True)[:1]
            if not last_attempt:
                continue
            credential = self.env["oa.telco.credential"].search(
                [("aggregator_id", "=", last_attempt.aggregator_id.id), ("active", "=", True)], limit=1
            )
            if not credential:
                continue
            if credential.aggregator_id.supports_live_status_check:
                adapter = self.env[credential.aggregator_id.adapter_model]
                status = adapter.check_status(credential, last_attempt.aggregator_reference)
                if status == "success":
                    line._action_settle_success()
                elif status == "failed":
                    line._action_fail(error_code="reconciled_failed", error_message="Resolved via live poll.")
            else:
                line.batch_id.activity_schedule(
                    "mail.mail_activity_data_todo",
                    summary="Statement-driven reconciliation needed",
                    note=(
                        f"Line {line.id} is stuck in pending_reconciliation and its aggregator has no "
                        "live status-check endpoint — upload a reconciliation statement to resolve it."
                    ),
                )


class OaReconciliationStatementLine(models.Model):
    _name = "oa.reconciliation.statement.line"
    _description = "Raw ingested reconciliation statement row"

    run_id = fields.Many2one("oa.reconciliation.run", required=True, ondelete="cascade")
    aggregator_reference = fields.Char(index=True)
    msisdn = fields.Char()
    amount = fields.Float()
    statement_status = fields.Char()
    raw_row = fields.Text()


class OaReconciliationMismatch(models.Model):
    _name = "oa.reconciliation.mismatch"
    _description = "A discrepancy found during reconciliation"
    _order = "id desc"

    run_id = fields.Many2one("oa.reconciliation.run", ondelete="cascade")
    line_id = fields.Many2one("oa.disbursement.line")
    attempt_id = fields.Many2one("oa.disbursement.line.attempt")
    mismatch_type = fields.Selection(
        [
            ("success_statement_failed", "Success but statement says failed"),
            ("failed_statement_success", "Failed but statement says success"),
            ("pending_reconciliation_resolved_success", "Pending, resolved success"),
            ("pending_reconciliation_resolved_failed", "Pending, resolved failed"),
            ("unmatched_statement_row", "Unmatched statement row"),
        ],
        required=True,
    )
    resolution_state = fields.Selection(
        [
            ("open", "Open"),
            ("auto_resolved", "Auto Resolved"),
            ("manual_review", "Manual Review"),
            ("resolved", "Resolved"),
            ("ignored", "Ignored"),
        ],
        required=True,
        default="open",
    )
    resolution_action = fields.Selection(
        [
            ("none", "None"),
            ("chargeback_posted", "Chargeback Posted"),
            ("reversal_recharge_posted", "Reversal Recharge Posted"),
            ("flagged_for_manual_refund_reversal", "Flagged For Manual Refund Reversal"),
        ],
        default="none",
    )
    resolution_notes = fields.Text()
    amount_at_risk = fields.Float()

    def action_resolve_failed_statement_success(self):
        """The hard edge case: the org was already refunded, but the telco actually delivered. Never
        auto-resolved. If the org's available balance can't cover the recharge, this stops and flags for
        manual collections handling instead of forcing a negative balance. Reads `resolution_notes` off
        the record itself (the form auto-saves before calling an object-type button)."""
        self.ensure_one()
        resolution_notes = self.resolution_notes
        if self.mismatch_type != "failed_statement_success":
            raise UserError("This action only applies to 'failed but statement says success' mismatches.")
        if not resolution_notes:
            raise UserError("Resolution notes are mandatory before resolving this mismatch.")
        wallet = self.line_id.organization_id.wallet_id
        currency = self.line_id.organization_id.currency_id
        amount = self.amount_at_risk
        if currency.compare_amounts(wallet.available_balance, amount) < 0:
            self.write(
                {
                    "resolution_state": "manual_review",
                    "resolution_action": "flagged_for_manual_refund_reversal",
                    "resolution_notes": resolution_notes,
                }
            )
            return
        wallet._post_ledger_move(
            "reconciliation_recharge",
            [
                {"bucket": "org_available", "direction": "debit", "amount": amount, "currency_id": currency.id},
                {
                    "bucket": "platform_aggregator_clearing",
                    "direction": "credit",
                    "amount": amount,
                    "currency_id": currency.id,
                },
            ],
            reference=f"reconciliation_mismatch:{self.id}",
        )
        self.write(
            {
                "resolution_state": "resolved",
                "resolution_action": "reversal_recharge_posted",
                "resolution_notes": resolution_notes,
            }
        )
