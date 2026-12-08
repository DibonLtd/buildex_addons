import base64
import csv
import hashlib
import io

from odoo import api, fields, models
from odoo.exceptions import UserError

from .oa_msisdn import is_valid_msisdn, normalize_msisdn
from .oa_notification import send_oa_notification


class OaInsufficientFunds(UserError):
    """The wallet can't cover a send. Carries the amounts so callers can show them."""

    def __init__(self, needed, available, currency):
        self.needed = needed
        self.available = available
        self.currency = currency
        super().__init__(
            f"Not enough balance: this send needs {needed:,.2f} {currency.name}, but your wallet has "
            f"{available:,.2f} {currency.name} available. Top up your wallet or send less."
        )

BATCH_STATES = [
    ("draft", "Draft"),
    ("pending_approval", "Pending Approval"),
    ("validating", "Validating"),
    ("ready", "Ready"),
    ("processing", "Processing"),
    ("completed", "Completed"),
    ("completed_with_errors", "Completed With Errors"),
    ("failed", "Failed"),
    ("rejected", "Rejected"),
    ("cancelled", "Cancelled"),
]

LINE_STATES = [
    ("draft", "Draft"),
    ("invalid", "Invalid"),
    ("duplicate", "Duplicate"),
    ("pending", "Pending"),
    ("processing", "Processing"),
    ("retrying", "Retrying"),
    ("pending_reconciliation", "Pending Reconciliation"),
    ("success", "Success"),
    ("failed", "Failed"),
    ("reversed", "Reversed"),
]

PENDING_LIKE_STATES = {"pending", "processing", "retrying", "pending_reconciliation"}


class OaDisbursementBatch(models.Model):
    _name = "oa.disbursement.batch"
    _description = "Disbursement batch — single send is a batch of one line"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "id desc"

    name = fields.Char(readonly=True, copy=False, default="/")
    organization_id = fields.Many2one("oa.organization", required=True, index=True, tracking=True)
    currency_id = fields.Many2one(related="organization_id.currency_id", store=True)
    source = fields.Selection(
        [
            ("manual_single", "Manual Single"),
            ("manual_bulk_csv", "Manual Bulk CSV"),
            ("api", "API"),
            ("scheduled", "Scheduled"),
            ("retry", "Retry of Failed Lines"),
            ("group", "Saved Group"),
        ],
        required=True,
        default="manual_single",
    )
    state = fields.Selection(BATCH_STATES, required=True, default="draft", tracking=True)
    dry_run = fields.Boolean()
    send_at = fields.Datetime(
        copy=False,
        tracking=True,
        help="Send later: the batch waits, ready, until this time and then sends by itself. Empty sends now.",
    )
    idempotency_key_id = fields.Many2one("oa.idempotency.key")
    csv_attachment_id = fields.Many2one("ir.attachment")
    schedule_id = fields.Many2one("oa.disbursement.schedule")
    recipient_group_id = fields.Many2one("oa.recipient.group", readonly=True, copy=False)
    retry_of_id = fields.Many2one(
        "oa.disbursement.batch", readonly=True, copy=False, index=True,
        help="The send whose failed numbers this batch resends.",
    )
    requested_by_id = fields.Many2one("res.users", default=lambda self: self.env.user)
    approved_by_id = fields.Many2one("res.users", readonly=True, copy=False)
    rejected_by_id = fields.Many2one("res.users", readonly=True, copy=False)
    rejection_reason = fields.Text(copy=False)
    decided_at = fields.Datetime(readonly=True, copy=False)
    # Recipients for the "awaiting approval" email; restricted so clients can't read internal addresses.
    approval_email_to = fields.Char(compute="_compute_approval_email_to", groups="oa_airtime.group_oa_super_admin")

    line_ids = fields.One2many("oa.disbursement.line", "batch_id")
    total_lines = fields.Integer(compute="_compute_stats", store=True)
    success_count = fields.Integer(compute="_compute_stats", store=True)
    failed_count = fields.Integer(compute="_compute_stats", store=True)
    total_amount = fields.Monetary(currency_field="currency_id", compute="_compute_stats", store=True)

    _sql_constraints = [
        ('idempotency_key_uniq', 'unique(idempotency_key_id)', 'This idempotency key is already attached to another batch.'),
    ]

    _PORTAL_STATUS = {
        "draft": ("Draft", "gray"),
        "pending_approval": ("Awaiting Approval", "yellow"),
        "validating": ("Checking", "yellow"),
        "ready": ("Ready to Send", "blue"),
        "processing": ("Sending", "blue"),
        "completed": ("Done", "green"),
        "completed_with_errors": ("Done, Some Failed", "yellow"),
        "failed": ("Failed", "red"),
        "rejected": ("Rejected", "red"),
        "cancelled": ("Cancelled", "gray"),
    }

    def _is_waiting_to_send(self):
        """Ready, with a send-later time still to come."""
        self.ensure_one()
        return self.state == "ready" and bool(self.send_at) and self.send_at > fields.Datetime.now()

    def _start_when_due(self):
        """Starts sending now, unless the batch was set to send later; then the cron starts it on time."""
        for batch in self:
            if batch.state == "ready" and not batch.dry_run and not batch._is_waiting_to_send():
                batch.action_start_processing()

    def _cron_start_due_batches(self):
        self._start_due_batches()

    def _start_due_batches(self, organization=None):
        """Starts every send-later batch whose time has come. Run by the cron each minute, and also when
        someone in the organization opens the portal, so an overdue send never waits on the cron alone.
        Rows are taken FOR UPDATE SKIP LOCKED, so the cron and a page load can't both start one."""
        org_filter = "AND organization_id = %s" if organization else ""
        self.flush_model(["state", "dry_run", "send_at", "organization_id"])
        self.env.cr.execute(
            f"""
            SELECT id FROM oa_disbursement_batch
            WHERE state = 'ready' AND dry_run IS NOT TRUE AND send_at <= %s {org_filter}
            ORDER BY send_at
            FOR UPDATE SKIP LOCKED
            """,
            (fields.Datetime.now(),) + ((organization.id,) if organization else ()),
        )
        due = self.browse([row[0] for row in self.env.cr.fetchall()])
        due.invalidate_recordset(["state"])
        for batch in due.filtered(lambda b: b.state == "ready"):
            try:
                with self.env.cr.savepoint():
                    batch.action_start_processing()
            except OaInsufficientFunds as error:
                # The wallet is checked again at send time; nothing was reserved, so fail it with the reason.
                unsent = batch.line_ids.filtered(lambda l: l.state == "draft")
                unsent.write({"state": "failed", "error_code": "insufficient_funds", "error_message": error.args[0]})
                for line in unsent:
                    line._emit_result()
                batch.state = "processing"
                batch._recompute_completion()

    def _wake_send_later_cron(self):
        """Asks Odoo to run the send-later cron at this batch's time, not just on its next minute tick."""
        cron = self.env.ref("oa_airtime.cron_oa_start_scheduled_batches", raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger(at=[batch.send_at for batch in self if batch.send_at])

    def _oa_schedule_outcome(self):
        """How this run of a schedule went, short enough for a table cell, e.g. "3/3 sent"."""
        self.ensure_one()
        sent, total, failed = self.success_count, self.total_lines, self.failed_count
        if self.state == "completed":
            return f"{sent}/{total} sent", "green"
        if self.state in ("completed_with_errors", "failed"):
            return f"{sent}/{total}, {failed} failed", "red" if self.state == "failed" else "yellow"
        if self.state in ("validating", "ready", "processing"):
            return f"Sending · {sent}/{total}", "blue"
        return self._oa_portal_status()

    def _oa_portal_status(self):
        """Plain-English label + badge color for the self-service portal, kept separate from the
        technical `state` selection labels used in the backend."""
        self.ensure_one()
        if self._is_waiting_to_send():
            return ("Scheduled", "purple")
        if self.state == "ready" and self.send_at and not self.dry_run:
            return ("Starting", "blue")
        return self._PORTAL_STATUS.get(self.state, (self.state, "gray"))

    @api.depends("line_ids.state", "line_ids.requested_amount", "line_ids.fx_rate_locked")
    def _compute_stats(self):
        for batch in self:
            lines = batch.line_ids
            batch.total_lines = len(lines)
            batch.success_count = len(lines.filtered(lambda l: l.state == "success"))
            batch.failed_count = len(lines.filtered(lambda l: l.state in ("failed", "reversed")))
            batch.total_amount = sum(line.requested_amount * (line.fx_rate_locked or 1.0) for line in lines)

    @api.model_create_multi
    def create(self, vals_list):
        sequence = self.env["ir.sequence"].sudo().search(
            [("code", "=", "oa.disbursement.batch")], limit=1
        )
        for vals in vals_list:
            if not vals.get("name") or vals["name"] == "/":
                vals["name"] = sequence._next() if sequence else "/"
        return super().create(vals_list)

    # ------------------------------------------------------------------
    # State machine
    # ------------------------------------------------------------------
    def _check_funds(self):
        """Refuse a send the wallet can't cover, before any of it goes out. Money is only reserved
        line by line at dispatch, so sends already queued but not yet reserved count against the
        balance too."""
        self.ensure_one()
        if self.dry_run:
            return
        organization = self.organization_id
        currency = organization.currency_id
        needed = sum(line._org_amount() for line in self.line_ids if line.state == "draft")
        queued = self.env["oa.disbursement.line"].sudo().search(
            [("organization_id", "=", organization.id), ("state", "=", "pending"), ("batch_id", "!=", self.id)]
        )
        available = organization.wallet_id.available_balance - sum(line._org_amount() for line in queued)
        if currency.compare_amounts(needed, available) > 0:
            raise OaInsufficientFunds(needed, max(available, 0.0), currency)

    def action_submit(self):
        for batch in self:
            if batch.state != "draft":
                raise UserError("Only a draft batch can be submitted.")
            if not batch.line_ids:
                raise UserError("Cannot submit a batch with no lines.")
            # Tell the requester now, not after an approver has signed off on a send that can't go out.
            batch._check_funds()
            # A dry run moves no money, so there's nothing to approve.
            if not batch.dry_run and batch.organization_id._needs_approval(batch.total_amount):
                batch.state = "pending_approval"
                send_oa_notification(self.env, "oa_airtime.mail_template_oa_batch_awaiting_approval", batch)
            else:
                batch._action_start_validation()

    def _action_start_validation(self):
        self.ensure_one()
        self.state = "validating"
        self._validate_lines()
        self.state = "ready"

    def _compute_approval_email_to(self):
        """The organization's own approvers; the super admins only when nobody in the organization can
        approve this send — otherwise every org's sends would land in the super admins' inbox."""
        for batch in self:
            approvers = batch.organization_id.sudo()._approvers() - batch.requested_by_id
            if not approvers:
                approvers = self.env["res.users"].sudo()._oa_super_admins()
            batch.approval_email_to = ",".join(email for email in approvers.mapped("email") if email)

    def _can_be_decided_by(self, user):
        """Maker-checker: whoever requested a send never decides it. Otherwise a super admin can decide
        any organization's sends, and an organization's approvers can decide their own organization's."""
        self.ensure_one()
        if not user or user == self.requested_by_id:
            return False
        if user.has_group("oa_airtime.group_oa_super_admin"):
            return True
        return user in self.organization_id._approvers()

    def _check_can_decide(self, user):
        self.ensure_one()
        # Row lock + fresh read, so two approvers deciding at once can't both act on the same send.
        self.env.cr.execute("SELECT id FROM oa_disbursement_batch WHERE id = %s FOR UPDATE", (self.id,))
        self.invalidate_recordset(["state"])
        if self.state != "pending_approval":
            raise UserError("This send is no longer waiting for approval.")
        if user == self.requested_by_id:
            raise UserError("You can't approve or reject a send you requested — someone else has to.")
        if not self._can_be_decided_by(user):
            raise UserError("You're not an approver for this organization.")

    def _approve_by(self, user):
        """Approving also starts sending: the approver's decision is the last human step."""
        self.ensure_one()
        self._check_can_decide(user)
        # The balance may have dropped since the send was requested; check before recording the decision.
        self._check_funds()
        self.write({"approved_by_id": user.id, "decided_at": fields.Datetime.now()})
        self._action_start_validation()
        self._start_when_due()

    def _reject_by(self, user, reason=None):
        self.ensure_one()
        self._check_can_decide(user)
        self.write(
            {
                "state": "rejected",
                "rejected_by_id": user.id,
                "rejection_reason": reason or False,
                "decided_at": fields.Datetime.now(),
            }
        )
        send_oa_notification(self.env, "oa_airtime.mail_template_oa_batch_rejected", self)

    def action_approve(self):
        for batch in self:
            batch._approve_by(self.env.user)

    def action_reject(self):
        for batch in self:
            if not batch.rejection_reason:
                raise UserError("Enter a rejection reason first, so the requester knows why.")
            batch._reject_by(self.env.user, batch.rejection_reason)

    def action_cancel(self):
        for batch in self:
            if batch.state not in ("draft", "pending_approval", "validating", "ready"):
                raise UserError("A batch can only be cancelled before it starts processing.")
            batch.state = "cancelled"

    def action_start_processing(self):
        for batch in self:
            if batch.dry_run:
                raise UserError("A dry-run batch is a preview only and can never be processed.")
            if batch.state != "ready":
                raise UserError("Only a batch in the 'ready' state can start processing.")
            batch._check_funds()
            batch.line_ids.filtered(lambda l: l.state == "draft").write({"state": "pending"})
            batch.state = "processing"
        # Send right away: the first chunk goes out in this process as soon as this transaction commits,
        # and the dispatcher cron is woken for the rest instead of waiting for its next scheduled run.
        self.env["oa.disbursement.dispatcher"].sudo()._dispatch_batches_after_commit(self.ids)
        cron = self.env.ref("oa_airtime.cron_oa_dispatch_due_lines", raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    def _live_retry(self):
        """The retry already made from this send, if any — a rejected or cancelled one doesn't count, so
        the failed numbers can be retried again after it."""
        self.ensure_one()
        return self.search(
            [("retry_of_id", "=", self.id), ("state", "not in", ("rejected", "cancelled"))], limit=1
        )

    def _can_retry_failed(self):
        self.ensure_one()
        return (
            not self.dry_run
            and self.state in ("completed_with_errors", "failed")
            and any(line.state == "failed" for line in self.line_ids)
            and not self._live_retry()
        )

    def _create_retry_batch(self, user):
        """Resends this send's failed numbers as a new batch, through the normal submit path — so it
        needs approval exactly like any other send. Their refunds already happened when they failed, so
        the new batch reserves fresh funds. Repeating the call returns the retry already made rather than
        sending those numbers twice."""
        self.ensure_one()
        self.env.cr.execute("SELECT id FROM oa_disbursement_batch WHERE id = %s FOR UPDATE", (self.id,))
        existing = self._live_retry()
        if existing:
            return existing
        self.invalidate_recordset(["state"])
        if not self._can_retry_failed():
            raise UserError("Only a finished send with failed numbers can be retried.")
        failed_lines = self.line_ids.filtered(lambda l: l.state == "failed")
        retry = self.create(
            {
                "organization_id": self.organization_id.id,
                "source": "retry",
                "retry_of_id": self.id,
                "requested_by_id": user.id,
            }
        )
        retry.write(
            {
                "line_ids": [
                    (
                        0,
                        0,
                        {
                            "msisdn": line.msisdn,
                            "product_id": line.product_id.id,
                            "requested_amount": line.requested_amount,
                            "request_currency_id": line.request_currency_id.id,
                            "fx_rate_locked": line.fx_rate_locked,
                            "idempotency_key": f"retry:{retry.id}:{line.id}",
                        },
                    )
                    for line in failed_lines
                ]
            }
        )
        retry.action_submit()
        if retry.state == "ready":
            retry.action_start_processing()
        return retry

    def _oa_api_dict(self):
        """This send as the public API and webhooks show it."""
        self.ensure_one()
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "dry_run": self.dry_run,
            "source": self.source,
            "total_lines": self.total_lines,
            "success_count": self.success_count,
            "failed_count": self.failed_count,
            "total_amount": self.total_amount,
            "currency": self.currency_id.name,
        }

    def _recompute_completion(self):
        for batch in self:
            if batch.state != "processing":
                continue
            lines = batch.line_ids.filtered(lambda l: l.state not in ("invalid", "duplicate"))
            if not lines or any(line.state in PENDING_LIKE_STATES for line in lines):
                continue
            if all(line.state == "success" for line in lines):
                batch.state = "completed"
                send_oa_notification(self.env, "oa_airtime.mail_template_oa_batch_completed", batch)
            elif all(line.state in ("failed", "reversed") for line in lines):
                batch.state = "failed"
                send_oa_notification(self.env, "oa_airtime.mail_template_oa_batch_failed", batch)
            else:
                batch.state = "completed_with_errors"
                send_oa_notification(self.env, "oa_airtime.mail_template_oa_batch_completed", batch)
            event = "batch.failed" if batch.state == "failed" else "batch.completed"
            self.env["oa.webhook.delivery"]._emit(batch.organization_id, event, batch._oa_api_dict())

    # ------------------------------------------------------------------
    # Validation / dedup / CSV import
    # ------------------------------------------------------------------
    def _validate_lines(self):
        self.ensure_one()
        Operator = self.env["oa.telco.operator"]
        PrefixMap = self.env["oa.msisdn.prefix.map"]
        for line in self.line_ids:
            errors = []
            if not is_valid_msisdn(line.msisdn):
                errors.append("Invalid MSISDN format.")
            if not line.product_id:
                errors.append("No product selected.")
            elif line.product_id.min_amount and line.requested_amount < line.product_id.min_amount:
                errors.append(f"Amount below product minimum ({line.product_id.min_amount}).")
            elif line.product_id.max_amount and line.requested_amount > line.product_id.max_amount:
                errors.append(f"Amount above product maximum ({line.product_id.max_amount}).")
            if not line.detected_operator_id and line.msisdn:
                prefix_map = PrefixMap.search(
                    [("prefix", "=", line.msisdn[:5])], limit=1
                ) or PrefixMap.search([("prefix", "=", line.msisdn[:4])], limit=1)
                if prefix_map:
                    line.detected_operator_id = prefix_map.operator_id
            duplicate = self.line_ids.filtered(
                lambda l: l.id != line.id and l.dedup_hash == line.dedup_hash
            )
            if duplicate and any(d.id < line.id for d in duplicate):
                line.write({"state": "duplicate", "row_errors": "Duplicate row within this batch."})
                continue
            if errors:
                line.write({"state": "invalid", "row_errors": "; ".join(errors)})
            else:
                line.state = "draft"

    def action_import_csv(self):
        """Parses `csv_attachment_id` (columns: msisdn, product_code, amount, currency) into lines.
        Expected to be called on a draft batch before action_submit()."""
        self.ensure_one()
        if self.state != "draft":
            raise UserError("CSV rows can only be imported into a draft batch.")
        if not self.csv_attachment_id:
            raise UserError("No CSV attachment set on this batch.")
        content = base64.b64decode(self.csv_attachment_id.datas).decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(content))
        Product = self.env["oa.telco.product"]
        Line = self.env["oa.disbursement.line"]
        for sequence, row in enumerate(reader, start=1):
            product = Product.search([("code", "=", row["product_code"])], limit=1)
            currency = self.env["res.currency"].with_context(active_test=False).search(
                [("name", "=", row.get("currency") or self.organization_id.currency_id.name)], limit=1
            )
            Line.create(
                {
                    "batch_id": self.id,
                    "msisdn": row["msisdn"].strip(),
                    "product_id": product.id,
                    "requested_amount": float(row["amount"]),
                    "request_currency_id": currency.id or self.organization_id.currency_id.id,
                    "fx_rate_locked": 1.0,
                    "idempotency_key": f"{self.name}:{sequence}",
                }
            )


class OaDisbursementLine(models.Model):
    _name = "oa.disbursement.line"
    _description = "One recipient line within a disbursement batch"
    _order = "id"

    batch_id = fields.Many2one("oa.disbursement.batch", required=True, ondelete="cascade", index=True)
    organization_id = fields.Many2one(related="batch_id.organization_id", store=True)
    msisdn = fields.Char(required=True)
    recipient_partner_id = fields.Many2one("res.partner")
    detected_operator_id = fields.Many2one("oa.telco.operator")
    product_id = fields.Many2one("oa.telco.product", required=True)
    product_type = fields.Selection(related="product_id.product_type", store=True)
    requested_amount = fields.Monetary(currency_field="request_currency_id", required=True)
    request_currency_id = fields.Many2one("res.currency", required=True)
    fx_rate_locked = fields.Float(default=1.0)
    state = fields.Selection(LINE_STATES, required=True, default="draft", index=True)
    dedup_hash = fields.Char(compute="_compute_dedup_hash", store=True)
    idempotency_key = fields.Char()
    reserve_move_id = fields.Many2one("oa.ledger.move", readonly=True)
    settle_move_id = fields.Many2one("oa.ledger.move", readonly=True)
    retry_count = fields.Integer(default=0)
    max_retries = fields.Integer(default=3)
    next_retry_at = fields.Datetime()
    error_code = fields.Char()
    error_message = fields.Text()
    row_errors = fields.Text()
    reconciliation_attempts = fields.Integer(default=0)
    attempt_ids = fields.One2many("oa.disbursement.line.attempt", "line_id")

    _PORTAL_STATUS = {
        "draft": ("Draft", "gray"),
        "invalid": ("Invalid", "red"),
        "duplicate": ("Duplicate", "gray"),
        "pending": ("Pending", "yellow"),
        "processing": ("Sending", "blue"),
        "retrying": ("Retrying", "yellow"),
        "pending_reconciliation": ("Checking", "yellow"),
        "success": ("Sent", "green"),
        "failed": ("Failed", "red"),
        "reversed": ("Reversed", "gray"),
    }

    def _oa_portal_status(self):
        self.ensure_one()
        if self.state == "draft" and self.batch_id.state == "ready" and self.batch_id.send_at:
            return ("Scheduled", "purple")
        return self._PORTAL_STATUS.get(self.state, (self.state, "gray"))

    _sql_constraints = [
        ('batch_dedup_uniq', 'unique(batch_id, dedup_hash)', 'A line with this recipient/amount/product already exists in this batch.'),
        ('idempotency_key_uniq', 'unique(idempotency_key)', 'This idempotency key is already used by another line.'),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("msisdn"):
                vals["msisdn"] = normalize_msisdn(vals["msisdn"])
        return super().create(vals_list)

    def write(self, vals):
        if vals.get("msisdn"):
            vals = {**vals, "msisdn": normalize_msisdn(vals["msisdn"])}
        return super().write(vals)

    @api.depends("batch_id", "msisdn", "product_id", "requested_amount")
    def _compute_dedup_hash(self):
        for line in self:
            raw = f"{line.batch_id.id}:{line.msisdn}:{line.product_id.id}:{line.requested_amount}"
            line.dedup_hash = hashlib.sha256(raw.encode()).hexdigest()

    def _org_amount(self):
        self.ensure_one()
        return self.requested_amount * (self.fx_rate_locked or 1.0)

    def _oa_api_dict(self):
        """This number's result as the public API and webhooks show it."""
        self.ensure_one()
        return {
            "id": self.id,
            "batch_id": self.batch_id.id,
            "msisdn": self.msisdn,
            "product_id": self.product_id.id,
            "requested_amount": self.requested_amount,
            "currency": self.request_currency_id.name,
            "state": self.state,
            "retry_count": self.retry_count,
            "error_code": self.error_code,
            "error_message": self.error_message,
        }

    def _emit_result(self):
        event = "line.succeeded" if self.state == "success" else "line.failed"
        self.env["oa.webhook.delivery"]._emit(self.organization_id, event, self._oa_api_dict())

    def _action_reserve(self):
        self.ensure_one()
        wallet = self.organization_id.wallet_id
        amount = self._org_amount()
        currency = self.organization_id.currency_id
        move = wallet._post_ledger_move(
            "reserve",
            [
                {"bucket": "org_available", "direction": "debit", "amount": amount, "currency_id": currency.id},
                {"bucket": "org_reserved", "direction": "credit", "amount": amount, "currency_id": currency.id},
            ],
            reference=f"disbursement_line:{self.id}",
        )
        self.write({"reserve_move_id": move.id, "state": "processing"})

    def _action_settle_success(self, fee_amount=0.0):
        self.ensure_one()
        wallet = self.organization_id.wallet_id
        amount = self._org_amount()
        currency = self.organization_id.currency_id
        entries = [
            {"bucket": "org_reserved", "direction": "debit", "amount": amount, "currency_id": currency.id},
            {
                "bucket": "platform_aggregator_clearing",
                "direction": "credit",
                "amount": amount,
                "currency_id": currency.id,
            },
        ]
        if fee_amount:
            entries += [
                {"bucket": "org_available", "direction": "debit", "amount": fee_amount, "currency_id": currency.id},
                {"bucket": "platform_revenue", "direction": "credit", "amount": fee_amount, "currency_id": currency.id},
            ]
        wallet._post_ledger_move("spend", entries, reference=f"disbursement_line:{self.id}")
        self.write({"state": "success"})
        self._emit_result()
        self.batch_id._recompute_completion()

    def _action_fail(self, error_code=None, error_message=None):
        """Confirmed failure: posts the refund immediately (a failed line must never hold a reservation,
        since 'failed -> pending' manual requeue must be able to re-reserve fresh funds)."""
        self.ensure_one()
        wallet = self.organization_id.wallet_id
        amount = self._org_amount()
        currency = self.organization_id.currency_id
        wallet._post_ledger_move(
            "refund",
            [
                {"bucket": "org_reserved", "direction": "debit", "amount": amount, "currency_id": currency.id},
                {"bucket": "org_available", "direction": "credit", "amount": amount, "currency_id": currency.id},
            ],
            reference=f"disbursement_line:{self.id}",
        )
        self.write({"state": "failed", "error_code": error_code, "error_message": error_message})
        self._emit_result()
        self.batch_id._recompute_completion()

    def _action_fail_no_reservation(self, error_code=None, error_message=None):
        """For a line that fails before ever being reserved (e.g. no telco credential configured) — no
        refund move, since nothing was ever debited from org_available in the first place."""
        self.ensure_one()
        self.write({"state": "failed", "error_code": error_code, "error_message": error_message})
        self._emit_result()
        self.batch_id._recompute_completion()

    def action_retry_now(self):
        for line in self:
            if line.state not in ("pending", "retrying"):
                raise UserError("Only a pending or retrying line can be retried now.")
            self.env["oa.disbursement.dispatcher"].dispatch_line_now(line)

    def _action_reverse_after_failed(self):
        """Purely a terminal audit label — no ledger effect, the refund already happened in _action_fail().
        Applied by a cron to old, un-retried failed lines so they stop showing as actionable."""
        self.ensure_one()
        if self.state != "failed":
            raise UserError("Only a failed line can be marked reversed.")
        self.state = "reversed"

    def _action_chargeback(self, reason_message=None):
        """Manual finance action reversing a settled success (post-settlement reversal)."""
        self.ensure_one()
        if self.state != "success":
            raise UserError("Only a successfully settled line can be charged back.")
        wallet = self.organization_id.wallet_id
        amount = self._org_amount()
        currency = self.organization_id.currency_id
        wallet._post_ledger_move(
            "chargeback",
            [
                {
                    "bucket": "platform_aggregator_clearing",
                    "direction": "debit",
                    "amount": amount,
                    "currency_id": currency.id,
                },
                {"bucket": "org_available", "direction": "credit", "amount": amount, "currency_id": currency.id},
            ],
            reference=f"disbursement_line:{self.id}",
        )
        self.write({"state": "reversed", "error_message": reason_message})

    def action_requeue(self):
        """Manual retry of a failed (and already-refunded) line: 'failed -> pending'."""
        for line in self:
            if line.state != "failed":
                raise UserError("Only a failed line can be requeued.")
            if line.batch_id._live_retry():
                raise UserError(
                    f"{line.msisdn} was already resent in {line.batch_id._live_retry().name} — requeueing "
                    "it here would send it twice."
                )
            line.write(
                {
                    "state": "pending",
                    "retry_count": 0,
                    "error_code": False,
                    "error_message": False,
                    "next_retry_at": False,
                }
            )


class OaDisbursementLineAttempt(models.Model):
    _name = "oa.disbursement.line.attempt"
    _description = "One outbound aggregator call attempt for a disbursement line"
    _order = "id"

    line_id = fields.Many2one("oa.disbursement.line", required=True, ondelete="cascade", index=True)
    attempt_no = fields.Integer(required=True)
    aggregator_id = fields.Many2one("oa.telco.aggregator", required=True)
    idempotency_key = fields.Char(required=True)
    request_payload = fields.Text()
    response_payload = fields.Text()
    aggregator_reference = fields.Char()
    error_code = fields.Char()
    error_message = fields.Text()
    outcome = fields.Selection(
        [("success", "Success"), ("failed", "Failed"), ("timeout_unknown", "Timeout/Unknown")],
        required=True,
    )
    started_at = fields.Datetime(required=True)
    finished_at = fields.Datetime()

    _sql_constraints = [
        ('line_attempt_uniq', 'unique(line_id, attempt_no)', 'Duplicate attempt number for this line.'),
    ]
