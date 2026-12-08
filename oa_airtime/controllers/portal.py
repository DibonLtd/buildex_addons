import base64
import csv
import hashlib
import io
import json
import secrets
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode

import pytz

from odoo import fields, http
from odoo.addons.portal.controllers.portal import CustomerPortal
from odoo.exceptions import UserError
from odoo.http import request

from ..models.oa_disbursement import OaInsufficientFunds
from ..models.oa_msisdn import is_valid_msisdn, normalize_msisdn

MAX_SINGLE_RECIPIENTS = 3
# How far ahead a bulk send can be set to go out.
MAX_SEND_LATER_DAYS = 365
CHART_DAYS = 14
# Portal users rarely set a timezone, and the platform's clients are in Kenya.
DEFAULT_TZ = "Africa/Nairobi"

STATEMENT_LABELS = {
    "topup": "Top-up",
    "reserve": "Airtime send",
    "refund": "Refund (send failed)",
    "spend": "Fee",
    "chargeback": "Reversal credit",
    "adjustment": "Adjustment",
    "reconciliation_recharge": "Reconciliation",
}


def _oa_funds_url(path, error):
    """Where to send someone whose send the wallet can't cover; the page shows the amounts."""
    query = urlencode(
        {
            "oa_error": "insufficient_funds",
            "oa_need": f"{error.needed:,.2f}",
            "oa_have": f"{error.available:,.2f}",
            "oa_currency": error.currency.name,
        }
    )
    return f"{path}?{query}"


def _oa_nav_values(member, page_name):
    """What every portal page's nav needs: which tabs this member sees, and how many sends wait on them."""
    pending = 0
    if member.is_approver:
        pending = (
            request.env["oa.disbursement.batch"]
            .sudo()
            .search_count(
                [
                    ("organization_id", "=", member.organization_id.id),
                    ("state", "=", "pending_approval"),
                    ("requested_by_id", "!=", member.user_id.id),
                ]
            )
        )
    return {
        "is_org_admin": member.role == "org_admin",
        "is_finance": member.role == "finance",
        "is_approver": member.is_approver,
        "approvals_pending": pending,
        "page_name": page_name,
    }


def _oa_start_overdue_sends(member):
    """Backstop for the send-later cron: if it hasn't run (e.g. the server restarted), a send-later batch
    past its time starts as soon as someone in its organization opens the portal."""
    request.env["oa.disbursement.batch"].sudo()._start_due_batches(member.organization_id)


def _oa_tz():
    return pytz.timezone(request.env.context.get("tz") or request.env.user.tz or DEFAULT_TZ)


def _oa_local(value):
    """A stored (naive UTC) datetime as local wall-clock time, for display and CSV."""
    if not value:
        return ""
    return pytz.utc.localize(value).astimezone(_oa_tz()).strftime("%Y-%m-%d %H:%M")


def _oa_friendly(value):
    """A stored datetime as e.g. "Sat 17 Oct, 17:23" in local time."""
    return pytz.utc.localize(value).astimezone(_oa_tz()).strftime("%a %d %b, %H:%M") if value else ""


def _oa_utc(local_day):
    """Local midnight at the start of `local_day`, as the naive UTC datetime the database stores."""
    return _oa_tz().localize(datetime.combine(local_day, time.min)).astimezone(pytz.utc).replace(tzinfo=None)


def _oa_today():
    return datetime.now(_oa_tz()).date()


def _oa_date_range(date_from, date_to):
    """Parses the ?date_from=&date_to= (YYYY-MM-DD, both inclusive) on export links; defaults to this
    month so far. Returns the two local days plus the [start, end) UTC bounds to filter create_date on."""
    today = _oa_today()
    try:
        start = date.fromisoformat(date_from) if date_from else today.replace(day=1)
        end = date.fromisoformat(date_to) if date_to else today
    except ValueError:
        start, end = today.replace(day=1), today
    if end < start:
        start, end = end, start
    return start, end, _oa_utc(start), _oa_utc(end + timedelta(days=1))


SEND_TYPES = [
    ("manual_single", "Single sends", "single"),
    ("manual_bulk_csv", "Bulk uploads", "bulk"),
    ("group", "Saved groups", "group"),
    ("scheduled", "Scheduled", "scheduled"),
    ("api", "API", "api"),
    ("retry", "Retries", "retry"),
]
REPORT_PERIODS = [
    ("this_month", "This month"),
    ("last_month", "Last month"),
    ("last_30", "Last 30 days"),
    ("last_90", "Last 90 days"),
    ("this_year", "This year"),
]
SCHEDULE_HORIZON_DAYS = 30


def _oa_report_period(period, date_from, date_to):
    """The report's (period key, first day, last day). Dates typed in win over a preset."""
    today = _oa_today()
    if date_from or date_to:
        start, end, _start_utc, _end_utc = _oa_date_range(date_from, date_to)
        return "custom", start, end
    if period == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        return period, end.replace(day=1), end
    if period == "last_30":
        return period, today - timedelta(days=29), today
    if period == "last_90":
        return period, today - timedelta(days=89), today
    if period == "this_year":
        return period, today.replace(month=1, day=1), today
    return "this_month", today.replace(day=1), today


def _oa_period_label(start, end):
    if start == end:
        return start.strftime("%d %b %Y")
    if start.year == end.year:
        return f"{start.strftime('%d %b')} – {end.strftime('%d %b %Y')}"
    return f"{start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}"


def _oa_csv_cell(value):
    """Spreadsheet apps run a cell starting with = + - @ as a formula; quote those (error messages and
    references come from outside). A plain number such as a negative balance is left alone."""
    text = "" if value is None or value is False else str(value)
    if text[:1] not in ("=", "+", "-", "@", "\t", "\r"):
        return text
    try:
        float(text)
        return text
    except ValueError:
        return f"'{text}"


def _oa_csv_response(header, rows, filename):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(header)
    for row in rows:
        writer.writerow([_oa_csv_cell(value) for value in row])
    return request.make_response(
        output.getvalue(),
        headers=[
            ("Content-Type", "text/csv; charset=utf-8"),
            ("Content-Disposition", f'attachment; filename="{filename}"'),
        ],
    )


def _oa_line_rows(lines, with_batch):
    for line in lines:
        status = line._oa_portal_status()[0]
        row = [
            _oa_local(line.create_date),
            line.msisdn,
            line.product_id.name,
            f"{line.requested_amount:.2f}",
            line.request_currency_id.name,
            status,
            line.error_message or line.row_errors or "",
        ]
        yield [line.batch_id.name, *row] if with_batch else row


LINE_HEADER = ["date", "phone_number", "product", "amount", "currency", "status", "error"]


class OaPortalWallet(CustomerPortal):
    """Self-service top-up requests for Org Admin/Agent portal users. The client pays Dibon outside the
    platform and quotes the payment reference; this controller only ever records the request — a super
    admin's approval in the backend is the only thing that credits the wallet."""

    def _get_oa_member(self):
        return (
            request.env["oa.organization.member"]
            .sudo()
            .search([("user_id", "=", request.env.user.id)], limit=1)
        )

    @http.route(["/my/wallet"], type="http", auth="user", website=True)
    def portal_wallet_home(self, **kwargs):
        member = self._get_oa_member()
        if not member:
            return request.render("oa_airtime.portal_no_organization", {})
        organization = member.organization_id
        wallet = organization.wallet_id
        topups = (
            request.env["oa.wallet.topup"]
            .sudo()
            .search([("organization_id", "=", organization.id)], order="id desc", limit=20)
        )
        # A fresh one-time nonce per page render, consumed atomically as an idempotency key on submit —
        # protects against double form-submit / back-button resubmission without needing a client-side key.
        topup_nonce = secrets.token_urlsafe(24)
        return request.render(
            "oa_airtime.portal_wallet_topup_page",
            {
                "wallet": wallet,
                "organization": organization,
                "topups": topups,
                "topup_nonce": topup_nonce,
                "statement_from": _oa_today().replace(day=1).isoformat(),
                "statement_to": _oa_today().isoformat(),
                **_oa_nav_values(member, "wallet"),
            },
        )

    @http.route(["/my/wallet/topup"], type="http", auth="user", methods=["POST"], website=True, csrf=True)
    def portal_wallet_topup_submit(self, amount=None, payment_reference=None, note=None, topup_nonce=None,
                                   **kwargs):
        member = self._get_oa_member()
        if not member or member.role == "finance":
            raise request.not_found()
        organization = member.organization_id
        try:
            amount_value = float(amount)
        except (TypeError, ValueError):
            amount_value = 0.0
        if amount_value <= 0 or not topup_nonce:
            return request.redirect("/my/wallet?oa_error=invalid_amount")
        if not (payment_reference or "").strip():
            return request.redirect("/my/wallet?oa_error=missing_reference")

        request_hash = hashlib.sha256(f"{amount_value}:{payment_reference.strip()}".encode()).hexdigest()
        key_record, outcome = request.env["oa.idempotency.key"].sudo()._begin(
            organization, topup_nonce, "wallet_topup_portal", request_hash
        )
        if outcome == "conflict":
            return request.redirect("/my/wallet?oa_error=conflict")
        if outcome in ("in_progress", "replay"):
            return request.redirect("/my/wallet?oa_info=already_submitted")

        try:
            topup = (
                request.env["oa.wallet.topup"]
                .sudo()
                ._request(
                    organization,
                    amount_value,
                    organization.currency_id,
                    payment_reference,
                    note=note,
                    user=request.env.user,
                    idempotency_key_id=key_record.id,
                )
            )
        except UserError:
            key_record._fail()
            return request.redirect("/my/wallet?oa_error=reference_used")
        key_record._complete({"topup_id": topup.id}, res_model="oa.wallet.topup", res_id=topup.id)
        return request.redirect("/my/wallet?oa_info=topup_requested")


class OaPortalDisbursement(CustomerPortal):
    """Self-service single send / bulk CSV send / recurring schedules for Org Admin/Agent portal users.
    Every batch created here goes through the exact same oa.disbursement.batch state machine as the
    backend UI and the public API — approval routing, dry-run, validation and dispatch are identical,
    never a parallel/simplified path."""

    def _get_oa_member(self):
        return (
            request.env["oa.organization.member"]
            .sudo()
            .search([("user_id", "=", request.env.user.id)], limit=1)
        )

    def _submit_and_maybe_process(self, batch):
        batch.action_submit()
        batch._start_when_due()
        return batch

    @http.route(["/my/disbursements"], type="http", auth="user", website=True)
    def portal_disbursement_home(self, **kwargs):
        member = self._get_oa_member()
        if not member:
            return request.render("oa_airtime.portal_no_organization", {})
        _oa_start_overdue_sends(member)
        return self._render_disbursement_page(member)

    def _render_disbursement_page(self, member, schedule_error=None, bulk_error=None):
        organization = member.organization_id
        batches = (
            request.env["oa.disbursement.batch"]
            .sudo()
            .search([("organization_id", "=", organization.id)], order="id desc", limit=20)
        )
        schedules = (
            request.env["oa.disbursement.schedule"]
            .sudo()
            .with_context(active_test=False)  # paused schedules stay listed, so they can be resumed
            .search(
                [("organization_id", "=", organization.id), ("deleted_at", "=", False)], order="active desc, id desc"
            )
        )
        products = self._organization_products(organization)
        prefixes = request.env["oa.msisdn.prefix.map"].sudo().search(
            [("operator_id", "in", products.operator_id.ids)]
        )
        groups = (
            request.env["oa.recipient.group"]
            .sudo()
            .search([("organization_id", "=", organization.id)])
        )
        # Every saved number, so the single-send form can suggest them and fill in network and amount.
        saved_recipients = {
            line.msisdn: {
                "label": " · ".join(filter(None, [line.name, line.group_id.name])),
                "product_id": line.product_id.id,
                "amount": line.amount,
            }
            for line in groups.line_ids
        }
        return request.render(
            "oa_airtime.portal_disbursement_page",
            {
                "organization": organization,
                "batches": batches,
                "batches_in_progress": len(
                    batches.filtered(
                        lambda b: b.state in ("pending_approval", "validating", "ready", "processing")
                    )
                ),
                "schedules": schedules,
                "schedule_info": {schedule.id: self._schedule_info(schedule) for schedule in schedules},
                "schedule_nonce": secrets.token_urlsafe(24),
                "groups": groups,
                "saved_recipients": saved_recipients,
                "saved_recipients_json": json.dumps(
                    {msisdn: {k: v[k] for k in ("product_id", "amount")} for msisdn, v in saved_recipients.items()}
                ),
                "can_edit": member.role != "finance",
                "products": products,
                "max_single_recipients": MAX_SINGLE_RECIPIENTS,
                "single_nonce": secrets.token_urlsafe(24),
                "bulk_nonce": secrets.token_urlsafe(24),
                "schedule_error": schedule_error,
                "bulk_error": bulk_error,
                "initial_tab": "schedules" if schedule_error else "bulk" if bulk_error else None,
                # What the bulk upload preview checks a file against in the browser.
                "bulk_preview_json": json.dumps(
                    {
                        "currency": organization.currency_id.name,
                        "available": organization.wallet_id.available_balance,
                        "products": {
                            product.code: {
                                "name": product.name,
                                "operator": product.operator_id.name or "",
                                "min": product.min_amount,
                                "max": product.max_amount,
                            }
                            for product in products
                        },
                        "prefixes": [[prefix.prefix, prefix.operator_id.name] for prefix in prefixes],
                    }
                ),
                "oa_tz_name": _oa_tz().zone,
                **_oa_nav_values(member, "disbursements"),
            },
        )

    def _organization_products(self, organization):
        return (
            request.env["oa.telco.product"]
            .sudo()
            .search([("active", "=", True), ("currency_id", "=", organization.currency_id.id)])
        )

    @http.route(["/my/disbursements/template.csv"], type="http", auth="user", website=True)
    def portal_disbursement_csv_template(self, **kwargs):
        """A ready-to-fill bulk/schedule CSV whose sample rows use this organization's real product
        codes, so nobody has to guess what goes in product_code."""
        member = self._get_oa_member()
        if not member:
            return request.render("oa_airtime.portal_no_organization", {})
        organization = member.organization_id
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["msisdn", "product_code", "amount", "currency"])
        for index, product in enumerate(self._organization_products(organization)[:3]):
            amount = max(product.min_amount or 0, 10)
            writer.writerow([f"25471234567{index}", product.code, f"{amount:g}", organization.currency_id.name])
        return request.make_response(
            output.getvalue(),
            headers=[
                ("Content-Type", "text/csv; charset=utf-8"),
                ("Content-Disposition", 'attachment; filename="airtime_bulk_template.csv"'),
            ],
        )

    @http.route(["/my/disbursements/<int:batch_id>"], type="http", auth="user", website=True)
    def portal_disbursement_batch(self, batch_id, **kwargs):
        member = self._get_oa_member()
        if not member:
            return request.render("oa_airtime.portal_no_organization", {})
        _oa_start_overdue_sends(member)
        batch = request.env["oa.disbursement.batch"].sudo().browse(batch_id)
        if not batch.exists() or batch.organization_id != member.organization_id:
            raise request.not_found()
        return request.render(
            "oa_airtime.portal_disbursement_batch_page",
            {
                "batch": batch,
                "can_decide": batch.state == "pending_approval" and batch._can_be_decided_by(request.env.user),
                "can_retry": member.role != "finance" and batch._can_retry_failed(),
                "can_save_group": member.role != "finance"
                and batch.state not in ("draft", "pending_approval", "validating")
                and bool(batch.line_ids.filtered(lambda l: l.state not in ("invalid", "duplicate"))),
                "live_retry": batch._live_retry(),
                "can_cancel": member.role != "finance" and batch._is_waiting_to_send(),
                "oa_tz_name": _oa_tz().zone,
                **_oa_nav_values(member, "disbursements"),
            },
        )

    @http.route(
        ["/my/disbursements/single"], type="http", auth="user", methods=["POST"], website=True, csrf=True
    )
    def portal_disbursement_single_submit(self, dry_run=None, single_nonce=None, **kwargs):
        """Up to MAX_SINGLE_RECIPIENTS recipients (msisdn_N / product_id_N / amount_N), sent as one batch
        so approval and the wallet reservation cover them together."""
        member = self._get_oa_member()
        if not member:
            raise request.not_found()
        organization = member.organization_id
        recipients = []
        for index in range(1, MAX_SINGLE_RECIPIENTS + 1):
            msisdn = (kwargs.get(f"msisdn_{index}") or "").strip()
            if not msisdn:
                continue
            try:
                amount_value = float(kwargs.get(f"amount_{index}"))
                product_id = int(kwargs.get(f"product_id_{index}"))
            except (TypeError, ValueError):
                return request.redirect("/my/disbursements?oa_error=invalid_input")
            if amount_value <= 0:
                return request.redirect("/my/disbursements?oa_error=invalid_input")
            msisdn = normalize_msisdn(msisdn)
            if not is_valid_msisdn(msisdn):
                return request.redirect("/my/disbursements?oa_error=invalid_number")
            recipients.append((msisdn, product_id, amount_value))
        if not recipients or not single_nonce:
            return request.redirect("/my/disbursements?oa_error=invalid_input")
        if len({msisdn for msisdn, _product, _amount in recipients}) < len(recipients):
            return request.redirect("/my/disbursements?oa_error=duplicate_number")

        request_hash = hashlib.sha256(repr(recipients).encode()).hexdigest()
        key_record, outcome = request.env["oa.idempotency.key"].sudo()._begin(
            organization, single_nonce, "disbursement_single_portal", request_hash
        )
        if outcome == "conflict":
            return request.redirect("/my/disbursements?oa_error=conflict")
        if outcome in ("in_progress", "replay"):
            return request.redirect("/my/disbursements?oa_info=already_submitted")

        try:
            with request.env.cr.savepoint():
                batch = (
                    request.env["oa.disbursement.batch"]
                    .sudo()
                    .create(
                        {
                            "organization_id": organization.id,
                            "source": "manual_single",
                            "requested_by_id": request.env.user.id,
                            "idempotency_key_id": key_record.id,
                            "dry_run": bool(dry_run),
                            "line_ids": [
                                (
                                    0,
                                    0,
                                    {
                                        "msisdn": msisdn,
                                        "product_id": product_id,
                                        "requested_amount": amount_value,
                                        "request_currency_id": organization.currency_id.id,
                                        "fx_rate_locked": 1.0,
                                        "idempotency_key": f"portal-single:{key_record.id}:{index}",
                                    },
                                )
                                for index, (msisdn, product_id, amount_value) in enumerate(recipients)
                            ],
                        }
                    )
                )
                self._submit_and_maybe_process(batch)
        except OaInsufficientFunds as error:
            key_record._fail()
            return request.redirect(_oa_funds_url("/my/disbursements", error))
        except Exception:
            key_record._fail()
            raise
        key_record._complete({"batch_id": batch.id}, res_model="oa.disbursement.batch", res_id=batch.id)
        return request.redirect(f"/my/disbursements/{batch.id}")

    @http.route(
        ["/my/disbursements/bulk"], type="http", auth="user", methods=["POST"], website=True, csrf=True
    )
    def portal_disbursement_bulk_submit(
        self, csv_file=None, dry_run=None, bulk_nonce=None, send_when=None, send_at=None, **kwargs
    ):
        member = self._get_oa_member()
        if not member:
            raise request.not_found()
        organization = member.organization_id
        if not csv_file or not bulk_nonce:
            return request.redirect("/my/disbursements?oa_error=invalid_input#bulk")
        send_at_utc = False
        if send_when == "later" and not dry_run:
            try:
                local_send_at = datetime.strptime((send_at or "").replace("T", " ")[:16], "%Y-%m-%d %H:%M")
            except ValueError:
                return self._render_disbursement_page(member, bulk_error="Nothing was sent. Pick a date and time to send it.")
            send_at_utc = _oa_tz().localize(local_send_at).astimezone(pytz.utc).replace(tzinfo=None)
            now = fields.Datetime.now()
            if send_at_utc <= now + timedelta(minutes=1):
                return self._render_disbursement_page(
                    member, bulk_error="Nothing was sent. Pick a time in the future, or choose Send now."
                )
            if send_at_utc > now + timedelta(days=MAX_SEND_LATER_DAYS):
                return self._render_disbursement_page(
                    member, bulk_error=f"Nothing was sent. Pick a time within the next {MAX_SEND_LATER_DAYS} days."
                )

        content = csv_file.read()
        try:
            # The same checks as a group's upload, before anything is created or charged.
            request.env["oa.recipient.group"].sudo().new({"organization_id": organization.id})._parse_csv(content)
        except UserError as error:
            return self._render_disbursement_page(member, bulk_error=f"Nothing was sent. {error.args[0]}")
        request_hash = hashlib.sha256(content).hexdigest()
        key_record, outcome = request.env["oa.idempotency.key"].sudo()._begin(
            organization, bulk_nonce, "disbursement_bulk_portal", request_hash
        )
        if outcome == "conflict":
            return request.redirect("/my/disbursements?oa_error=conflict")
        if outcome in ("in_progress", "replay"):
            return request.redirect("/my/disbursements?oa_info=already_submitted")

        try:
            with request.env.cr.savepoint():
                attachment = (
                    request.env["ir.attachment"]
                    .sudo()
                    .create(
                        {
                            "name": csv_file.filename or "bulk_disbursement.csv",
                            "datas": base64.b64encode(content),
                        }
                    )
                )
                batch = (
                    request.env["oa.disbursement.batch"]
                    .sudo()
                    .create(
                        {
                            "organization_id": organization.id,
                            "source": "manual_bulk_csv",
                            "requested_by_id": request.env.user.id,
                            "idempotency_key_id": key_record.id,
                            "dry_run": bool(dry_run),
                            "send_at": send_at_utc,
                            "csv_attachment_id": attachment.id,
                        }
                    )
                )
                batch.action_import_csv()
                self._submit_and_maybe_process(batch)
        except OaInsufficientFunds as error:
            key_record._fail()
            return request.redirect(_oa_funds_url("/my/disbursements", error))
        except Exception:
            key_record._fail()
            raise
        key_record._complete({"batch_id": batch.id}, res_model="oa.disbursement.batch", res_id=batch.id)
        if batch.send_at:
            batch._wake_send_later_cron()
            return request.redirect(f"/my/disbursements/{batch.id}?oa_info=send_later")
        return request.redirect(f"/my/disbursements/{batch.id}")

    @http.route(
        ["/my/disbursements/<int:batch_id>/cancel"], type="http", auth="user", methods=["POST"], website=True, csrf=True
    )
    def portal_disbursement_batch_cancel(self, batch_id, **kwargs):
        """Cancels a send-later batch before it goes out. Nothing was reserved, so nothing is refunded."""
        member = self._get_oa_member()
        if not member or member.role == "finance":
            raise request.not_found()
        batch = request.env["oa.disbursement.batch"].sudo().browse(batch_id)
        if not batch.exists() or batch.organization_id != member.organization_id:
            raise request.not_found()
        # Row lock + fresh read, so a cancel can't race the cron starting it.
        request.env.cr.execute("SELECT id FROM oa_disbursement_batch WHERE id = %s FOR UPDATE", (batch.id,))
        batch.invalidate_recordset(["state"])
        if not batch._is_waiting_to_send():
            return request.redirect(f"/my/disbursements/{batch.id}?oa_error=cannot_cancel")
        batch.action_cancel()
        return request.redirect(f"/my/disbursements/{batch.id}?oa_info=cancelled")

    def _schedule_info(self, schedule):
        """What the schedule table and page show about a schedule beyond its own fields."""
        resume_note = ""
        if not schedule.active:
            if schedule.next_run_at <= fields.Datetime.now():
                resume_note = (
                    f"Its next run, {_oa_friendly(schedule.next_run_at)}, has already passed. Resuming skips the "
                    f"runs missed while it was paused and sends nothing now: the next send is "
                    f"{_oa_friendly(schedule._next_future_run())}. Use Run now to send straight away."
                )
            else:
                resume_note = f"Nothing is sent now. The next send is {_oa_friendly(schedule.next_run_at)}."
        return {
            "last_run": schedule._last_run(),
            "paused_on": schedule.paused_at and _oa_friendly(schedule.paused_at)[4:10],
            "resume_note": resume_note,
        }

    def _schedule_for(self, schedule_id, edit=True):
        """This member's schedule, or 404. `edit`: Finance members can look but not change anything."""
        member = self._get_oa_member()
        if not member:
            raise request.not_found()
        schedule = (
            request.env["oa.disbursement.schedule"].sudo().with_context(active_test=False).browse(schedule_id).exists()
        )
        if not schedule or schedule.organization_id != member.organization_id:
            raise request.not_found()
        if edit and (member.role == "finance" or schedule.deleted_at):
            raise request.not_found()
        return member, schedule

    def _schedule_form_values(self, organization, name, recurrence, interval_number, next_run_at, group_id):
        """The create/edit form's fields as schedule values, or None when something is missing or invalid."""
        group = request.env["oa.recipient.group"]
        if group_id:
            group = group.sudo().browse(int(group_id)).exists()
            if group.organization_id != organization:
                raise request.not_found()
        if not name or not next_run_at:
            return None
        try:
            # HTML5 datetime-local submits "YYYY-MM-DDTHH:MM" in the user's own time; store it as UTC.
            local_run_at = datetime.strptime(next_run_at.replace("T", " ")[:16], "%Y-%m-%d %H:%M")
            interval = int(interval_number or 1)
        except ValueError:
            return None
        if interval < 1 or recurrence not in (None, "", "daily", "weekly", "monthly"):
            return None
        return {
            "name": name,
            "recurrence": recurrence or "monthly",
            "interval_number": interval,
            "next_run_at": _oa_tz().localize(local_run_at).astimezone(pytz.utc).replace(tzinfo=None),
            "group_id": group.id,
        }

    @http.route(
        ["/my/disbursements/schedules"], type="http", auth="user", methods=["POST"], website=True, csrf=True
    )
    def portal_disbursement_schedule_create(
        self, name=None, recurrence=None, interval_number=None, next_run_at=None, csv_file=None, group_id=None,
        **kwargs
    ):
        member = self._get_oa_member()
        if not member:
            raise request.not_found()
        organization = member.organization_id
        values = self._schedule_form_values(organization, name, recurrence, interval_number, next_run_at, group_id)
        if not values or not (values["group_id"] or csv_file):
            return request.redirect("/my/disbursements?oa_error=invalid_input#schedules")
        try:
            with request.env.cr.savepoint():
                schedule = (
                    request.env["oa.disbursement.schedule"]
                    .sudo()
                    .create({**values, "organization_id": organization.id})
                )
                if not schedule.group_id:
                    schedule.import_template_lines_from_csv(csv_file.read())
        except UserError as error:
            return self._render_disbursement_page(
                member, schedule_error=f"The schedule wasn't created. {error.args[0]}"
            )
        return request.redirect("/my/disbursements?oa_info=schedule_created#schedules")

    @http.route(["/my/disbursements/schedules/<int:schedule_id>"], type="http", auth="user", website=True)
    def portal_disbursement_schedule_page(self, schedule_id, **kwargs):
        member, schedule = self._schedule_for(schedule_id, edit=False)
        return self._render_schedule(member, schedule)

    def _render_schedule(self, member, schedule, error=None):
        organization = member.organization_id
        groups = request.env["oa.recipient.group"].sudo().search([("organization_id", "=", organization.id)])
        return request.render(
            "oa_airtime.portal_schedule_page",
            {
                "organization": organization,
                "schedule": schedule,
                "info": self._schedule_info(schedule),
                "runs": schedule._runs(limit=200),
                "groups": groups.filtered("line_ids") | schedule.group_id.filtered("active"),
                "products": self._organization_products(organization),
                "can_edit": member.role != "finance" and not schedule.deleted_at,
                "schedule_nonce": secrets.token_urlsafe(24),
                "next_run_local": pytz.utc.localize(schedule.next_run_at).astimezone(_oa_tz()).strftime("%Y-%m-%dT%H:%M"),
                "error": error,
                "oa_tz_name": _oa_tz().zone,
                **_oa_nav_values(member, "disbursements"),
            },
        )

    @http.route(
        ["/my/disbursements/schedules/<int:schedule_id>/edit"],
        type="http",
        auth="user",
        methods=["POST"],
        website=True,
        csrf=True,
    )
    def portal_disbursement_schedule_edit(
        self, schedule_id, name=None, recurrence=None, interval_number=None, next_run_at=None, csv_file=None,
        group_id=None, **kwargs
    ):
        member, schedule = self._schedule_for(schedule_id)
        values = self._schedule_form_values(
            member.organization_id, name, recurrence, interval_number, next_run_at, group_id
        )
        if not values:
            return self._render_schedule(member, schedule, error="Please fill in all required fields.")
        has_file = csv_file and csv_file.filename
        if not values["group_id"] and not has_file and not schedule.template_line_ids:
            return self._render_schedule(member, schedule, error="Choose a group or upload a recipients file.")
        if values["next_run_at"] != schedule.next_run_at and values["next_run_at"] <= fields.Datetime.now():
            # A time in the past would send within a minute of saving. Run now is the way to do that.
            return self._render_schedule(member, schedule, error="Pick a next run in the future, or use Run now.")
        try:
            with request.env.cr.savepoint():
                schedule.write(values)
                if schedule.group_id:
                    schedule.template_line_ids.unlink()
                elif has_file:
                    schedule.import_template_lines_from_csv(csv_file.read())
        except UserError as error:
            return self._render_schedule(member, schedule, error=f"Nothing was saved. {error.args[0]}")
        return request.redirect(f"/my/disbursements/schedules/{schedule.id}?oa_info=schedule_saved")

    @http.route(
        ["/my/disbursements/schedules/<int:schedule_id>/run"],
        type="http",
        auth="user",
        methods=["POST"],
        website=True,
        csrf=True,
    )
    def portal_disbursement_schedule_run(self, schedule_id, schedule_nonce=None, **kwargs):
        member, schedule = self._schedule_for(schedule_id)
        if not schedule_nonce:
            return request.redirect("/my/disbursements?oa_error=invalid_input#schedules")
        try:
            batch, skipped, _message = schedule._run_now(schedule_nonce)
        except UserError:
            return request.redirect("/my/disbursements?oa_error=group_deleted#schedules")
        if batch:
            return request.redirect(f"/my/disbursements/{batch.id}")
        if skipped == "already_sent":
            return request.redirect("/my/disbursements?oa_info=already_submitted#schedules")
        return request.redirect(f"/my/disbursements?oa_error=schedule_{skipped}#schedules")

    @http.route(
        ["/my/disbursements/schedules/<int:schedule_id>/duplicate"],
        type="http",
        auth="user",
        methods=["POST"],
        website=True,
        csrf=True,
    )
    def portal_disbursement_schedule_duplicate(self, schedule_id, **kwargs):
        _member, schedule = self._schedule_for(schedule_id)
        copy = schedule._duplicate()
        return request.redirect(f"/my/disbursements/schedules/{copy.id}?oa_info=schedule_duplicated#edit")

    @http.route(
        ["/my/disbursements/schedules/<int:schedule_id>/delete"],
        type="http",
        auth="user",
        methods=["POST"],
        website=True,
        csrf=True,
    )
    def portal_disbursement_schedule_delete(self, schedule_id, **kwargs):
        _member, schedule = self._schedule_for(schedule_id)
        schedule._delete()
        return request.redirect("/my/disbursements?oa_info=schedule_deleted#schedules")

    @http.route(
        ["/my/disbursements/schedules/<int:schedule_id>/toggle"],
        type="http",
        auth="user",
        methods=["POST"],
        website=True,
        csrf=True,
    )
    def portal_disbursement_schedule_toggle(self, schedule_id, **kwargs):
        _member, schedule = self._schedule_for(schedule_id)
        if schedule.active:
            schedule._pause()
            return request.redirect("/my/disbursements?oa_info=schedule_paused#schedules")
        try:
            schedule._resume()
        except UserError:
            return request.redirect("/my/disbursements?oa_error=group_deleted#schedules")
        return request.redirect("/my/disbursements?oa_info=schedule_resumed#schedules")


class OaPortalTeam(CustomerPortal):
    """Self-service teammate invites for Org Admin portal users — reuses
    `oa.organization.member._invite()`, the exact same path as the backend's Invite Member wizard, so a
    portal-invited teammate gets the same real signup email as a backend-invited one."""

    def _get_oa_member(self):
        return (
            request.env["oa.organization.member"]
            .sudo()
            .search([("user_id", "=", request.env.user.id)], limit=1)
        )

    @http.route(["/my/team"], type="http", auth="user", website=True)
    def portal_team_home(self, **kwargs):
        member = self._get_oa_member()
        if not member:
            return request.render("oa_airtime.portal_no_organization", {})
        organization = member.organization_id
        members = (
            request.env["oa.organization.member"]
            .sudo()
            .search([("organization_id", "=", organization.id)], order="id desc")
        )
        return request.render(
            "oa_airtime.portal_team_page",
            {
                "organization": organization,
                "members": members,
                "invite_nonce": secrets.token_urlsafe(24),
                **_oa_nav_values(member, "team"),
            },
        )

    @http.route(["/my/team/invite"], type="http", auth="user", methods=["POST"], website=True, csrf=True)
    def portal_team_invite(self, name=None, email=None, role=None, invite_nonce=None, **kwargs):
        member = self._get_oa_member()
        if not member or member.role != "org_admin":
            raise request.not_found()
        # Portal self-service invites are capped at Agent/Finance — granting another Org Admin goes
        # through the backend, where the inviter isn't also the one deciding their own peers' access.
        if not email or role not in ("agent", "finance") or not invite_nonce:
            return request.redirect("/my/team?oa_error=invalid_input")
        try:
            request.env["oa.organization.member"].sudo()._invite(
                member.organization_id, name, email, role
            )
        except UserError:
            return request.redirect("/my/team?oa_error=invite_failed")
        return request.redirect("/my/team?oa_info=invited")


    @http.route(
        ["/my/team/<int:member_id>/approver"], type="http", auth="user", methods=["POST"], website=True, csrf=True
    )
    def portal_team_toggle_approver(self, member_id, **kwargs):
        member = self._get_oa_member()
        if not member or member.role != "org_admin":
            raise request.not_found()
        target = request.env["oa.organization.member"].sudo().browse(member_id)
        if not target.exists() or target.organization_id != member.organization_id:
            raise request.not_found()
        target.is_approver = not target.is_approver
        return request.redirect("/my/team?oa_info=approver_updated")


class OaPortalApprovals(CustomerPortal):
    """An organization's approvers decide its sends here. Same `_approve_by`/`_reject_by` as the
    backend buttons, so the maker-checker rule (never your own send) holds on every path."""

    def _get_approver_member(self):
        member = (
            request.env["oa.organization.member"]
            .sudo()
            .search([("user_id", "=", request.env.user.id)], limit=1)
        )
        if not member or not member.is_approver:
            return None
        return member

    def _get_pending_batch(self, member, batch_id):
        batch = request.env["oa.disbursement.batch"].sudo().browse(batch_id)
        if not batch.exists() or batch.organization_id != member.organization_id:
            raise request.not_found()
        return batch

    @http.route(["/my/approvals"], type="http", auth="user", website=True)
    def portal_approvals_home(self, **kwargs):
        member = self._get_approver_member()
        if not member:
            return request.redirect("/my/disbursements")
        batches = (
            request.env["oa.disbursement.batch"]
            .sudo()
            .search(
                [("organization_id", "=", member.organization_id.id), ("state", "=", "pending_approval")],
                order="id",
            )
        )
        decided = (
            request.env["oa.disbursement.batch"]
            .sudo()
            .search(
                [
                    ("organization_id", "=", member.organization_id.id),
                    ("decided_at", "!=", False),
                ],
                order="decided_at desc",
                limit=20,
            )
        )
        return request.render(
            "oa_airtime.portal_approvals_page",
            {
                "organization": member.organization_id,
                "batches": batches,
                "decided": decided,
                "current_user": request.env.user,
                **_oa_nav_values(member, "approvals"),
            },
        )

    @http.route(
        ["/my/approvals/<int:batch_id>/approve"], type="http", auth="user", methods=["POST"], website=True,
        csrf=True,
    )
    def portal_approvals_approve(self, batch_id, **kwargs):
        member = self._get_approver_member()
        if not member:
            raise request.not_found()
        batch = self._get_pending_batch(member, batch_id)
        try:
            batch._approve_by(request.env.user)
        except OaInsufficientFunds as error:
            return request.redirect(_oa_funds_url("/my/approvals", error))
        except UserError:
            return request.redirect("/my/approvals?oa_error=cannot_decide")
        return request.redirect(f"/my/disbursements/{batch.id}?oa_info=approved")

    @http.route(
        ["/my/approvals/<int:batch_id>/reject"], type="http", auth="user", methods=["POST"], website=True,
        csrf=True,
    )
    def portal_approvals_reject(self, batch_id, reason=None, **kwargs):
        member = self._get_approver_member()
        if not member:
            raise request.not_found()
        batch = self._get_pending_batch(member, batch_id)
        if not (reason or "").strip():
            return request.redirect("/my/approvals?oa_error=missing_reason")
        try:
            batch._reject_by(request.env.user, reason.strip())
        except UserError:
            return request.redirect("/my/approvals?oa_error=cannot_decide")
        return request.redirect("/my/approvals?oa_info=rejected")


class OaPortalOverview(CustomerPortal):
    """The organization's landing page — balance, this month's sends and recent activity — plus the
    statement/sends CSV exports, the low-balance alert setting and "retry failed numbers"."""

    def _get_oa_member(self):
        return (
            request.env["oa.organization.member"]
            .sudo()
            .search([("user_id", "=", request.env.user.id)], limit=1)
        )

    def _is_employee(self):
        # hr is not a dependency, so only check when it's installed.
        if "hr.employee" not in request.env:
            return False
        return bool(
            request.env["hr.employee"].sudo().search_count([("user_id", "=", request.env.user.id)], limit=1)
        )

    @http.route()
    def home(self, **kw):
        # Organization members land on their dashboard; anyone else gets Odoo's normal /my page.
        # Employees keep the normal /my page too: it carries their other portal services (leaves,
        # payslips...), which the redirect would hide. `?account=1` (the nav's "My Account" link)
        # lets any member reach the normal page.
        if not kw.get("account") and not self._is_employee() and self._get_oa_member():
            return request.redirect("/my/overview")
        return super().home(**kw)

    @http.route(["/my/overview"], type="http", auth="user", website=True)
    def portal_overview(self, **kwargs):
        member = self._get_oa_member()
        if not member:
            return request.render("oa_airtime.portal_no_organization", {})
        _oa_start_overdue_sends(member)
        organization = member.organization_id
        return request.render(
            "oa_airtime.portal_overview_page",
            {
                "organization": organization,
                "wallet": organization.wallet_id,
                **self._overview_stats(organization),
                **_oa_nav_values(member, "overview"),
            },
        )

    def _overview_stats(self, organization):
        cr = request.env.cr
        today = _oa_today()
        month_start = _oa_utc(today.replace(day=1))
        chart_first_day = today - timedelta(days=CHART_DAYS - 1)
        tz_name = _oa_tz().zone

        # Spend = the "spend" ledger moves' debits from the organization (airtime delivered, plus fees),
        # bucketed by local day. Raw SQL so the day boundaries follow the client's timezone.
        cr.execute(
            """
            SELECT (create_date AT TIME ZONE 'UTC' AT TIME ZONE %s)::date, SUM(amount)::float
            FROM oa_ledger_entry
            WHERE organization_id = %s AND move_type = 'spend' AND direction = 'debit'
              AND bucket IN ('org_available', 'org_reserved') AND create_date >= %s
            GROUP BY 1
            """,
            (tz_name, organization.id, min(month_start, _oa_utc(chart_first_day))),
        )
        spend_by_day = dict(cr.fetchall())
        month_spend = sum(amount for day, amount in spend_by_day.items() if day >= today.replace(day=1))

        chart = []
        for offset in range(CHART_DAYS):
            day = chart_first_day + timedelta(days=offset)
            chart.append({"day": day, "amount": spend_by_day.get(day, 0.0)})
        chart_max = max((bar["amount"] for bar in chart), default=0.0)
        for bar in chart:
            bar["pct"] = round(bar["amount"] / chart_max * 100, 1) if chart_max else 0
            bar["label"] = bar["day"].strftime("%a %d %b")

        cr.execute(
            """
            SELECT l.state, COUNT(*)
            FROM oa_disbursement_line l JOIN oa_disbursement_batch b ON b.id = l.batch_id
            WHERE l.organization_id = %s AND NOT COALESCE(b.dry_run, FALSE) AND l.create_date >= %s
            GROUP BY l.state
            """,
            (organization.id, month_start),
        )
        counts = dict(cr.fetchall())
        sent = counts.get("success", 0)
        failed = counts.get("failed", 0) + counts.get("reversed", 0)
        finished = sent + failed

        Line = request.env["oa.disbursement.line"].sudo()
        by_product = Line._read_group(
            [
                ("organization_id", "=", organization.id),
                ("state", "=", "success"),
                ("create_date", ">=", month_start),
            ],
            ["product_id"],
            ["requested_amount:sum", "__count"],
        )
        by_product.sort(key=lambda group: group[1], reverse=True)
        product_max = max((total for _product, total, _count in by_product), default=0.0)

        Batch = request.env["oa.disbursement.batch"].sudo()
        return {
            "month_label": today.strftime("%B"),
            "month_spend": month_spend,
            "sent_count": sent,
            "failed_count": failed,
            "success_rate": round(sent / finished * 100) if finished else None,
            "chart": chart,
            "chart_max": chart_max,
            "by_product": [
                {
                    "name": product.name,
                    "amount": total,
                    "count": count,
                    "pct": round(total / product_max * 100, 1) if product_max else 0,
                }
                for product, total, count in by_product
            ],
            "awaiting_approval": Batch.search_count(
                [("organization_id", "=", organization.id), ("state", "=", "pending_approval")]
            ),
            "recent_batches": Batch.search([("organization_id", "=", organization.id)], order="id desc", limit=5),
        }

    @http.route(["/my/reports"], type="http", auth="user", website=True)
    def portal_reports(self, period=None, date_from=None, date_to=None, **kwargs):
        member = self._get_oa_member()
        if not member:
            return request.render("oa_airtime.portal_no_organization", {})
        organization = member.organization_id
        period, start, end = _oa_report_period(period, date_from, date_to)
        return request.render(
            "oa_airtime.portal_reports_page",
            {
                "organization": organization,
                "wallet": organization.wallet_id,
                "currency": organization.currency_id,
                "period": period,
                "periods": REPORT_PERIODS,
                "date_from": start.isoformat(),
                "date_to": end.isoformat(),
                "period_label": _oa_period_label(start, end),
                **self._report_stats(organization, start, end),
                **_oa_nav_values(member, "reports"),
            },
        )

    def _report_stats(self, organization, start, end):
        cr = request.env.cr
        start_utc, end_utc = _oa_utc(start), _oa_utc(end + timedelta(days=1))
        amount_sql = "l.requested_amount * COALESCE(NULLIF(l.fx_rate_locked, 0), 1)"
        scope_sql = """
            FROM oa_disbursement_line l JOIN oa_disbursement_batch b ON b.id = l.batch_id
            WHERE l.organization_id = %s AND NOT COALESCE(b.dry_run, FALSE)
              AND l.create_date >= %s AND l.create_date < %s
        """
        scope = (organization.id, start_utc, end_utc)

        # Numbers and amounts per send type and outcome.
        cr.execute(
            f"SELECT b.source, l.state, COUNT(*), COALESCE(SUM({amount_sql}), 0)::float {scope_sql} GROUP BY 1, 2",
            scope,
        )
        by_source = {}
        for source, state, count, amount in cr.fetchall():
            row = by_source.setdefault(source, {"sent": 0, "failed": 0, "pending": 0, "amount": 0.0})
            if state == "success":
                row["sent"] += count
                row["amount"] += amount
            elif state in ("failed", "reversed"):
                row["failed"] += count
            elif state not in ("cancelled", "rejected", "draft"):
                row["pending"] += count
        cr.execute(
            """
            SELECT source, COUNT(*) FROM oa_disbursement_batch
            WHERE organization_id = %s AND NOT COALESCE(dry_run, FALSE) AND create_date >= %s AND create_date < %s
            GROUP BY 1
            """,
            scope,
        )
        batch_counts = dict(cr.fetchall())

        sources = []
        type_max = max((row["amount"] for row in by_source.values()), default=0.0)
        for key, label, icon in SEND_TYPES:
            row = by_source.get(key, {"sent": 0, "failed": 0, "pending": 0, "amount": 0.0})
            finished = row["sent"] + row["failed"]
            sources.append(
                {
                    "key": key,
                    "label": label,
                    "icon": icon,
                    "batches": batch_counts.get(key, 0),
                    **row,
                    "rate": round(row["sent"] / finished * 100) if finished else None,
                    "pct": round(row["amount"] / type_max * 100, 1) if type_max else 0,
                }
            )
        sent = sum(row["sent"] for row in sources)
        failed = sum(row["failed"] for row in sources)
        delivered = sum(row["amount"] for row in sources)

        cr.execute(f"SELECT COUNT(DISTINCT l.msisdn) {scope_sql} AND l.state = 'success'", scope)
        unique_numbers = cr.fetchone()[0]

        # Airtime delivered over time: by day for up to two months, by week beyond that.
        days = (end - start).days + 1
        weekly = days > 62
        bucket_sql = (
            "date_trunc('week', l.create_date AT TIME ZONE 'UTC' AT TIME ZONE %s)::date"
            if weekly
            else "(l.create_date AT TIME ZONE 'UTC' AT TIME ZONE %s)::date"
        )
        cr.execute(
            f"SELECT {bucket_sql}, SUM({amount_sql})::float {scope_sql} AND l.state = 'success' GROUP BY 1",
            (_oa_tz().zone, *scope),
        )
        by_bucket = dict(cr.fetchall())
        trend = []
        bucket = start - timedelta(days=start.weekday()) if weekly else start
        while bucket <= end:
            label = f"Week of {bucket.strftime('%d %b')}" if weekly else bucket.strftime("%a %d %b")
            trend.append({"label": label, "amount": by_bucket.get(bucket, 0.0)})
            bucket += timedelta(days=7 if weekly else 1)
        trend_max = max((bar["amount"] for bar in trend), default=0.0)
        for bar in trend:
            bar["pct"] = round(bar["amount"] / trend_max * 100, 1) if trend_max else 0

        cr.execute(
            f"""SELECT l.product_id, COUNT(*), SUM({amount_sql})::float {scope_sql} AND l.state = 'success'
                GROUP BY 1 ORDER BY 3 DESC""",
            scope,
        )
        product_rows = cr.fetchall()
        products = request.env["oa.telco.product"].sudo().browse([row[0] for row in product_rows])
        product_names = {product.id: product.name for product in products}
        product_max = max((row[2] for row in product_rows), default=0.0)
        by_product = [
            {
                "name": product_names.get(product_id, ""),
                "count": count,
                "amount": amount,
                "share": round(amount / delivered * 100) if delivered else 0,
                "pct": round(amount / product_max * 100, 1) if product_max else 0,
            }
            for product_id, count, amount in product_rows
        ]

        cr.execute(
            f"""SELECT COALESCE(NULLIF(l.error_message, ''), NULLIF(l.row_errors, ''), 'No reason given'), COUNT(*)
                {scope_sql} AND l.state IN ('failed', 'reversed') GROUP BY 1 ORDER BY 2 DESC LIMIT 5""",
            scope,
        )
        failures = [{"reason": reason, "count": count} for reason, count in cr.fetchall()]

        return {
            "kpi_delivered": delivered,
            "kpi_sent": sent,
            "kpi_failed": failed,
            "kpi_rate": round(sent / (sent + failed) * 100) if sent + failed else None,
            "kpi_batches": sum(batch_counts.values()),
            "kpi_unique": unique_numbers,
            "kpi_average": delivered / sent if sent else 0.0,
            "sources": sources,
            "trend": trend,
            "trend_max": trend_max,
            "trend_weekly": weekly,
            "by_product": by_product,
            "failures": failures,
            **self._schedule_report(organization, start_utc, end_utc),
        }

    def _schedule_report(self, organization, start_utc, end_utc):
        """Each schedule's runs in the period and how they went, plus what the active ones will need from
        the wallet over the next 30 days."""
        schedules = (
            request.env["oa.disbursement.schedule"]
            .sudo()
            .with_context(active_test=False)
            .search([("organization_id", "=", organization.id)], order="active desc, next_run_at")
        )
        Batch = request.env["oa.disbursement.batch"].sudo()
        horizon = fields.Datetime.now() + timedelta(days=SCHEDULE_HORIZON_DAYS)
        rows, upcoming = [], []
        for schedule in schedules:
            runs = Batch.search(
                [
                    ("schedule_id", "=", schedule.id),
                    ("create_date", ">=", start_utc),
                    ("create_date", "<", end_utc),
                ]
            )
            if schedule.deleted_at and not runs:
                continue
            delivered = runs.line_ids.filtered(lambda line: line.state == "success")
            sent = len(delivered)
            failed = len(runs.line_ids.filtered(lambda line: line.state in ("failed", "reversed")))
            last_run = Batch.search([("schedule_id", "=", schedule.id)], order="id desc", limit=1)
            per_run = schedule._per_run_amount()
            next_runs = schedule._runs_until(horizon)
            rows.append(
                {
                    "schedule": schedule,
                    "frequency": schedule._frequency_label(),
                    "recipients": schedule._recipient_count(),
                    "per_run": per_run,
                    "next_run": _oa_friendly(schedule.next_run_at) if schedule.active else "",
                    "runs": len(runs),
                    "delivered": sum(line._org_amount() for line in delivered),
                    "rate": round(sent / (sent + failed) * 100) if sent + failed else None,
                    "last_run": last_run,
                    "upcoming_count": len(next_runs),
                    "upcoming_amount": per_run * len(next_runs),
                }
            )
            for run_at in next_runs:
                local = pytz.utc.localize(run_at).astimezone(_oa_tz())
                upcoming.append(
                    {
                        "at": run_at,
                        "day": local.strftime("%d"),
                        "month": local.strftime("%b"),
                        "time": local.strftime("%a %H:%M"),
                        "schedule": schedule,
                        "amount": per_run,
                    }
                )
        upcoming.sort(key=lambda run: run["at"])
        commitment = sum(run["amount"] for run in upcoming)
        available = organization.wallet_id.available_balance
        return {
            "schedules": rows,
            "schedules_active": len(schedules.filtered("active")),
            "upcoming_runs": upcoming[:8],
            "upcoming_total": len(upcoming),
            "schedule_horizon": SCHEDULE_HORIZON_DAYS,
            "schedule_commitment": commitment,
            "schedule_shortfall": max(commitment - available, 0.0),
        }

    @http.route(["/my/reports/schedules.csv"], type="http", auth="user", website=True)
    def portal_schedule_runs_export(self, date_from=None, date_to=None, **kwargs):
        """Every scheduled run in the range: which schedule, how many numbers went through, and the amount."""
        member = self._get_oa_member()
        if not member:
            raise request.not_found()
        organization = member.organization_id
        start, end, start_utc, end_utc = _oa_date_range(date_from, date_to)
        runs = (
            request.env["oa.disbursement.batch"]
            .sudo()
            .search(
                [
                    ("organization_id", "=", organization.id),
                    ("schedule_id", "!=", False),
                    ("create_date", ">=", start_utc),
                    ("create_date", "<", end_utc),
                ],
                order="id",
            )
        )
        rows = []
        for run in runs:
            delivered = run.line_ids.filtered(lambda line: line.state == "success")
            rows.append(
                [
                    _oa_local(run.create_date),
                    run.schedule_id.with_context(active_test=False).name,
                    run.name,
                    run._oa_portal_status()[0],
                    run.total_lines,
                    run.success_count,
                    run.failed_count,
                    f"{sum(line._org_amount() for line in delivered):.2f}",
                    run.currency_id.name,
                ]
            )
        return _oa_csv_response(
            ["date", "schedule", "send", "status", "numbers", "delivered", "failed", "amount_delivered", "currency"],
            rows,
            f"scheduled_runs_{organization.code}_{start}_{end}.csv",
        )

    @http.route(["/my/wallet/alert"], type="http", auth="user", methods=["POST"], website=True, csrf=True)
    def portal_wallet_alert(self, low_balance_threshold=None, **kwargs):
        member = self._get_oa_member()
        if not member or member.role != "org_admin":
            raise request.not_found()
        try:
            threshold = float(low_balance_threshold or 0)
        except ValueError:
            threshold = -1
        if threshold < 0:
            return request.redirect("/my/wallet?oa_error=invalid_threshold")
        organization = member.organization_id.sudo()
        organization.low_balance_threshold = threshold
        # Re-evaluate now, so lowering/raising the level takes effect without waiting for the next send.
        organization._check_low_balance(organization.wallet_id.available_balance)
        return request.redirect("/my/wallet?oa_info=alert_saved")

    @http.route(["/my/wallet/statement.csv"], type="http", auth="user", website=True)
    def portal_wallet_statement(self, date_from=None, date_to=None, **kwargs):
        """Every movement of the available balance in the range, with the opening and running balance —
        what finance reconciles against their own books."""
        member = self._get_oa_member()
        if not member:
            raise request.not_found()
        organization = member.organization_id
        start, end, start_utc, end_utc = _oa_date_range(date_from, date_to)

        request.env.cr.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END), 0)::float
            FROM oa_ledger_entry
            WHERE organization_id = %s AND bucket = 'org_available' AND create_date < %s
            """,
            (organization.id, start_utc),
        )
        balance = request.env.cr.fetchone()[0]
        entries = (
            request.env["oa.ledger.entry"]
            .sudo()
            .search(
                [
                    ("organization_id", "=", organization.id),
                    ("bucket", "=", "org_available"),
                    ("create_date", ">=", start_utc),
                    ("create_date", "<", end_utc),
                ],
                order="id",
            )
        )
        line_ids = [
            int(ref.split(":")[1])
            for ref in entries.mapped("move_id.reference")
            if ref and ref.startswith("disbursement_line:") and ref.split(":")[1].isdigit()
        ]
        lines = {
            line.id: line
            for line in request.env["oa.disbursement.line"].sudo().browse(line_ids).exists()
            if line.organization_id == organization
        }

        rows = [[start.isoformat(), "Opening balance", "", "", "", f"{balance:.2f}"]]
        for entry in entries:
            amount = entry.amount if entry.direction == "credit" else -entry.amount
            balance += amount
            rows.append(
                [
                    _oa_local(entry.move_id.create_date),
                    STATEMENT_LABELS.get(entry.move_type, entry.move_type),
                    self._statement_description(entry.move_id.reference, lines),
                    f"{amount:.2f}" if amount > 0 else "",
                    f"{-amount:.2f}" if amount < 0 else "",
                    f"{balance:.2f}",
                ]
            )
        rows.append([end.isoformat(), "Closing balance", "", "", "", f"{balance:.2f}"])
        return _oa_csv_response(
            ["date", "type", "description", "money_in", "money_out", "balance"],
            rows,
            f"statement_{organization.code}_{start}_{end}.csv",
        )

    @staticmethod
    def _statement_description(reference, lines):
        parts = (reference or "").split(":")
        if parts[0] == "disbursement_line" and len(parts) > 1 and parts[1].isdigit():
            line = lines.get(int(parts[1]))
            return f"{line.batch_id.name} to {line.msisdn}" if line else ""
        if parts[0] == "wallet_topup":
            return f"Payment ref {':'.join(parts[2:])}"
        if parts[0] == "manual_admin_topup":
            return "Credited by Dibon"
        return ""

    @http.route(["/my/disbursements/export.csv"], type="http", auth="user", website=True)
    def portal_disbursement_export(self, date_from=None, date_to=None, **kwargs):
        member = self._get_oa_member()
        if not member:
            raise request.not_found()
        organization = member.organization_id
        start, end, start_utc, end_utc = _oa_date_range(date_from, date_to)
        lines = (
            request.env["oa.disbursement.line"]
            .sudo()
            .search(
                [
                    ("organization_id", "=", organization.id),
                    ("batch_id.dry_run", "=", False),
                    ("create_date", ">=", start_utc),
                    ("create_date", "<", end_utc),
                ],
                order="id",
            )
        )
        return _oa_csv_response(
            ["batch", *LINE_HEADER],
            _oa_line_rows(lines, with_batch=True),
            f"sends_{organization.code}_{start}_{end}.csv",
        )

    def _get_org_batch(self, member, batch_id):
        batch = request.env["oa.disbursement.batch"].sudo().browse(batch_id)
        if not batch.exists() or batch.organization_id != member.organization_id:
            raise request.not_found()
        return batch

    @http.route(["/my/disbursements/<int:batch_id>/results.csv"], type="http", auth="user", website=True)
    def portal_disbursement_results(self, batch_id, **kwargs):
        member = self._get_oa_member()
        if not member:
            raise request.not_found()
        batch = self._get_org_batch(member, batch_id)
        return _oa_csv_response(LINE_HEADER, _oa_line_rows(batch.line_ids, with_batch=False), f"{batch.name}.csv")

    @http.route(
        ["/my/disbursements/<int:batch_id>/retry"], type="http", auth="user", methods=["POST"], website=True,
        csrf=True,
    )
    def portal_disbursement_retry(self, batch_id, **kwargs):
        member = self._get_oa_member()
        if not member or member.role == "finance":
            raise request.not_found()
        batch = self._get_org_batch(member, batch_id)
        try:
            with request.env.cr.savepoint():
                retry = batch._create_retry_batch(request.env.user)
        except OaInsufficientFunds as error:
            return request.redirect(_oa_funds_url(f"/my/disbursements/{batch.id}", error))
        except UserError:
            return request.redirect(f"/my/disbursements/{batch.id}?oa_error=cannot_retry")
        return request.redirect(f"/my/disbursements/{retry.id}?oa_info=retried")


class OaPortalGroups(CustomerPortal):
    """Saved recipient groups: build a list once (by CSV, by hand, or from a past send), then send to it
    or schedule it. Sending goes through the same oa.disbursement.batch path as every other send."""

    def _get_oa_member(self):
        return (
            request.env["oa.organization.member"]
            .sudo()
            .search([("user_id", "=", request.env.user.id)], limit=1)
        )

    def _get_group(self, group_id, edit=True):
        """The member's own organization's group; `edit` also refuses Finance Auditors (read-only)."""
        member = self._get_oa_member()
        if not member or (edit and member.role == "finance"):
            raise request.not_found()
        group = request.env["oa.recipient.group"].sudo().browse(group_id)
        if not group.exists() or group.organization_id != member.organization_id:
            raise request.not_found()
        return member, group

    def _render_group(self, member, group, error=None, info=None):
        organization = group.organization_id
        return request.render(
            "oa_airtime.portal_group_page",
            {
                "organization": organization,
                "group": group,
                "wallet": organization.wallet_id,
                "products": group._products(),
                "schedules": group._active_schedules(),
                "group_nonce": secrets.token_urlsafe(24),
                "can_edit": member.role != "finance",
                "error": error,
                "info": info or request.params.get("oa_info"),
                **_oa_nav_values(member, "disbursements"),
            },
        )

    @http.route(["/my/groups/template.csv"], type="http", auth="user", website=True)
    def portal_group_template(self, **kwargs):
        member = self._get_oa_member()
        if not member:
            raise request.not_found()
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["name", "msisdn", "product_code", "amount"])
        products = request.env["oa.telco.product"].sudo().search(
            [("active", "=", True), ("currency_id", "=", member.organization_id.currency_id.id)], limit=3
        )
        for index, product in enumerate(products):
            writer.writerow([f"Person {index + 1}", f"25471234567{index}", product.code, f"{max(product.min_amount or 0, 100):g}"])
        return request.make_response(
            output.getvalue(),
            headers=[
                ("Content-Type", "text/csv; charset=utf-8"),
                ("Content-Disposition", 'attachment; filename="airtime_group_template.csv"'),
            ],
        )

    @http.route(["/my/groups/<int:group_id>"], type="http", auth="user", website=True)
    def portal_group(self, group_id, **kwargs):
        member, group = self._get_group(group_id, edit=False)
        return self._render_group(member, group)

    @http.route(["/my/groups"], type="http", auth="user", methods=["POST"], website=True, csrf=True)
    def portal_group_create(self, name=None, csv_file=None, **kwargs):
        member = self._get_oa_member()
        if not member or member.role == "finance":
            raise request.not_found()
        name = (name or "").strip()
        if not name:
            return request.redirect("/my/disbursements?oa_error=invalid_input#groups")
        Group = request.env["oa.recipient.group"].sudo()
        if Group.with_context(active_test=False).search_count(
            [("organization_id", "=", member.organization_id.id), ("name", "=", name)]
        ):
            return request.redirect("/my/disbursements?oa_error=group_exists#groups")
        group = Group.create({"name": name, "organization_id": member.organization_id.id})
        content = csv_file.read() if csv_file else b""
        if content:
            try:
                group._replace_from_csv(content)
            except UserError as error:
                return self._render_group(member, group, error=f"Group created, but the file wasn't loaded. {error.args[0]}")
        return request.redirect(f"/my/groups/{group.id}?oa_info=created")

    @http.route(["/my/groups/<int:group_id>/rename"], type="http", auth="user", methods=["POST"], website=True,
                csrf=True)
    def portal_group_rename(self, group_id, name=None, **kwargs):
        member, group = self._get_group(group_id)
        name = (name or "").strip()
        clash = request.env["oa.recipient.group"].sudo().with_context(active_test=False).search_count(
            [("organization_id", "=", group.organization_id.id), ("name", "=", name), ("id", "!=", group.id)]
        )
        if not name or clash:
            return self._render_group(member, group, error="Pick a name that isn't empty or already used.")
        group.name = name
        return request.redirect(f"/my/groups/{group.id}?oa_info=saved")

    @http.route(["/my/groups/<int:group_id>/add"], type="http", auth="user", methods=["POST"], website=True,
                csrf=True)
    def portal_group_add(self, group_id, name=None, msisdn=None, product_id=None, amount=None, **kwargs):
        member, group = self._get_group(group_id)
        try:
            product = request.env["oa.telco.product"].sudo().browse(int(product_id or 0)).exists()
            group._add_recipient(name, msisdn, product, float(amount or 0))
        except (UserError, ValueError) as error:
            message = error.args[0] if isinstance(error, UserError) else "Enter a number and an amount."
            return self._render_group(member, group, error=message)
        return request.redirect(f"/my/groups/{group.id}?oa_info=added#recipients")

    @http.route(["/my/groups/<int:group_id>/lines/<int:line_id>/remove"], type="http", auth="user",
                methods=["POST"], website=True, csrf=True)
    def portal_group_remove(self, group_id, line_id, **kwargs):
        _member, group = self._get_group(group_id)
        group.line_ids.filtered(lambda line: line.id == line_id).unlink()
        return request.redirect(f"/my/groups/{group.id}?oa_info=removed#recipients")

    @http.route(["/my/groups/<int:group_id>/amount"], type="http", auth="user", methods=["POST"], website=True,
                csrf=True)
    def portal_group_set_amount(self, group_id, amount=None, **kwargs):
        member, group = self._get_group(group_id)
        try:
            value = float(amount or 0)
            for line in group.line_ids:
                group._line_values(line.name, line.msisdn, line.product_id, value)
        except (UserError, ValueError) as error:
            message = error.args[0] if isinstance(error, UserError) else "Enter an amount."
            return self._render_group(member, group, error=message)
        group.line_ids.write({"amount": value})
        return request.redirect(f"/my/groups/{group.id}?oa_info=saved#recipients")

    @http.route(["/my/groups/<int:group_id>/csv"], type="http", auth="user", methods=["POST"], website=True,
                csrf=True)
    def portal_group_replace_csv(self, group_id, csv_file=None, **kwargs):
        member, group = self._get_group(group_id)
        try:
            group._replace_from_csv(csv_file.read() if csv_file else b"")
        except UserError as error:
            return self._render_group(member, group, error=f"Nothing changed. {error.args[0]}")
        return request.redirect(f"/my/groups/{group.id}?oa_info=replaced#recipients")

    @http.route(["/my/groups/<int:group_id>/recipients.csv"], type="http", auth="user", website=True)
    def portal_group_download(self, group_id, **kwargs):
        _member, group = self._get_group(group_id, edit=False)
        return request.make_response(
            group._to_csv(),
            headers=[
                ("Content-Type", "text/csv; charset=utf-8"),
                ("Content-Disposition", f'attachment; filename="group_{group.id}.csv"'),
            ],
        )

    @http.route(["/my/groups/<int:group_id>/delete"], type="http", auth="user", methods=["POST"], website=True,
                csrf=True)
    def portal_group_delete(self, group_id, **kwargs):
        member, group = self._get_group(group_id)
        try:
            group._archive_if_unused()
        except UserError as error:
            return self._render_group(member, group, error=error.args[0])
        return request.redirect("/my/disbursements?oa_info=group_deleted#groups")

    @http.route(["/my/groups/<int:group_id>/send"], type="http", auth="user", methods=["POST"], website=True,
                csrf=True)
    def portal_group_send(self, group_id, group_nonce=None, amount_override=None, dry_run=None, **kwargs):
        member, group = self._get_group(group_id)
        if not group.active or not group.line_ids or not group_nonce:
            return self._render_group(member, group, error="Add at least one recipient before sending.")
        try:
            override = float(amount_override) if amount_override else None
            if override is not None:
                for line in group.line_ids:
                    group._line_values(line.name, line.msisdn, line.product_id, override)
        except (UserError, ValueError) as error:
            message = error.args[0] if isinstance(error, UserError) else "Enter a valid amount."
            return self._render_group(member, group, error=message)

        organization = group.organization_id
        snapshot = [(line.msisdn, line.product_id.id, override or line.amount) for line in group.line_ids]
        request_hash = hashlib.sha256(repr((group.id, snapshot, bool(dry_run))).encode()).hexdigest()
        key_record, outcome = request.env["oa.idempotency.key"].sudo()._begin(
            organization, group_nonce, "disbursement_group_portal", request_hash
        )
        if outcome == "conflict":
            return self._render_group(member, group, error="That send couldn't be processed. Please try again.")
        if outcome in ("in_progress", "replay"):
            return request.redirect("/my/disbursements?oa_info=already_submitted")
        try:
            with request.env.cr.savepoint():
                batch = request.env["oa.disbursement.batch"].sudo().create(
                    {
                        "organization_id": organization.id,
                        "source": "group",
                        "recipient_group_id": group.id,
                        "requested_by_id": request.env.user.id,
                        "idempotency_key_id": key_record.id,
                        "dry_run": bool(dry_run),
                    }
                )
                batch.write({"line_ids": group._batch_line_values(f"portal-group:{batch.id}", override)})
                batch.action_submit()
                if batch.state == "ready" and not batch.dry_run:
                    batch.action_start_processing()
                if not batch.dry_run:
                    group.last_sent_at = fields.Datetime.now()
        except OaInsufficientFunds as error:
            key_record._fail()
            return self._render_group(member, group, error=error.args[0])
        except Exception:
            key_record._fail()
            raise
        key_record._complete({"batch_id": batch.id}, res_model="oa.disbursement.batch", res_id=batch.id)
        return request.redirect(f"/my/disbursements/{batch.id}")

    @http.route(["/my/disbursements/<int:batch_id>/save-group"], type="http", auth="user", methods=["POST"],
                website=True, csrf=True)
    def portal_batch_save_group(self, batch_id, name=None, **kwargs):
        member = self._get_oa_member()
        if not member or member.role == "finance":
            raise request.not_found()
        batch = request.env["oa.disbursement.batch"].sudo().browse(batch_id)
        if not batch.exists() or batch.organization_id != member.organization_id:
            raise request.not_found()
        name = (name or "").strip()
        Group = request.env["oa.recipient.group"].sudo()
        if not name or Group.with_context(active_test=False).search_count(
            [("organization_id", "=", member.organization_id.id), ("name", "=", name)]
        ):
            return request.redirect(f"/my/disbursements/{batch.id}?oa_error=group_name")
        try:
            group = Group._create_from_batch(batch, name)
        except UserError:
            return request.redirect(f"/my/disbursements/{batch.id}?oa_error=group_name")
        return request.redirect(f"/my/groups/{group.id}?oa_info=created")
