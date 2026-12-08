import csv
import io
import json
import logging

import requests
from dateutil.relativedelta import relativedelta

from odoo import fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Same endpoints the official africastalking SDK posts airtime to.
SANDBOX_URL = "https://api.sandbox.africastalking.com/version1/airtime/send"
LIVE_URL = "https://api.africastalking.com/version1/airtime/send"
SANDBOX_USER_URL = "https://api.sandbox.africastalking.com/version1/user"
LIVE_USER_URL = "https://api.africastalking.com/version1/user"

DUPLICATE_GUARD_GRACE_MINUTES = 15

# AT answers an accepted airtime request with "Sent"; final delivery is only reported via its status
# callback, which we don't consume. Treating "Sent" as unknown sent every accepted line through the
# retry loop (each resend blocked by the duplicate guard) into pending_reconciliation. A "Sent" that
# later fails delivery is caught by statement reconciliation instead.
AT_SUCCESS_STATUSES = {"success", "sent"}

AT_FAILURE_STATUSES = {
    "failed",
    "insufficientbalance",
    "invalidphonenumber",
    "invalidrequest",
    "invalidvalue",
    "usernotfound",
    "notsupported",
    "invalidapikey",
}


class OaTelcoAdapterAt(models.AbstractModel):
    """Africa's Talking has no idempotency key, no delivery webhook, and no live status-check endpoint
    for its airtime API — capability flags on the aggregator record reflect this
    (supports_bulk_send=True, everything else False), which forces the AT-specific compensations below."""

    _name = "oa.telco.adapter.at"
    _inherit = "oa.telco.adapter"
    _description = "Africa's Talking Airtime Adapter"

    def _guard_against_duplicate_attempt(self, line):
        """Never contacts AT — inspects our own attempt history only. A prior success attempt blocks
        re-send outright (defense in depth); a recent timeout_unknown attempt (within the grace window)
        also blocks re-send and routes the line to pending_reconciliation instead, since AT can't tell us
        whether the first attempt actually landed and resending blind risks a double credit."""
        prior_success = line.attempt_ids.filtered(lambda a: a.outcome == "success")
        if prior_success:
            return "blocked_success"
        cutoff = fields.Datetime.now() - relativedelta(minutes=DUPLICATE_GUARD_GRACE_MINUTES)
        recent_unknown = line.attempt_ids.filtered(
            lambda a: a.outcome == "timeout_unknown" and a.started_at and a.started_at >= cutoff
        )
        if recent_unknown:
            return "blocked_recent_unknown"
        return None

    def send(self, credential, lines, idempotency_keys):
        outcomes = {}
        lines_to_send = lines.browse()
        for line in lines:
            guard = self._guard_against_duplicate_attempt(line)
            if guard == "blocked_success":
                outcomes[line.id] = {
                    "outcome": "success",
                    "aggregator_reference": None,
                    "raw_response": None,
                    "error_code": None,
                    "error_message": "Blocked duplicate send: a prior attempt already succeeded.",
                }
            elif guard == "blocked_recent_unknown":
                # Keep the first attempt's reason visible on the line; this block message alone hides
                # why the line is stuck.
                message = "Blocked re-send: a recent attempt's outcome is still unknown."
                if line.error_message and line.error_code != "duplicate_guard":
                    message += f" First attempt: {line.error_message}"
                outcomes[line.id] = {
                    "outcome": "timeout_unknown",
                    "aggregator_reference": None,
                    "raw_response": None,
                    "error_code": line.error_code or "duplicate_guard",
                    "error_message": message,
                }
            else:
                lines_to_send |= line

        if not lines_to_send:
            return outcomes

        credentials = credential.get_credentials()
        url = LIVE_URL if credential.environment == "live" else SANDBOX_URL
        recipients = [
            {
                "phoneNumber": self._international_msisdn(line.msisdn),
                "amount": f"{line.request_currency_id.name} {line._org_amount():.2f}",
            }
            for line in lines_to_send
        ]
        headers = {
            "apiKey": credentials.get("apiKey", ""),
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        data = {"username": credentials.get("username", ""), "recipients": json.dumps(recipients)}

        try:
            response = requests.post(url, data=data, headers=headers, timeout=30)
        except (requests.RequestException, OSError) as exc:
            # OSError covers a raw socket/connection failure that surfaces without being wrapped in a
            # requests.RequestException — any transport-level failure must map to timeout_unknown, never
            # be guessed as success or failure, and never be allowed to propagate uncaught.
            _logger.warning("Africa's Talking send failed at the transport level: %s", exc)
            return self._same_outcome(outcomes, lines_to_send, "timeout_unknown", "transport_error", str(exc))

        if self._is_definite_rejection(response.status_code):
            # AT refused the request outright (bad key/username, sandbox-vs-live mismatch, malformed
            # request): nothing was sent, so it's a real failure — refund, don't retry blind.
            message = f"Africa's Talking rejected the request (HTTP {response.status_code}): {response.text[:300]}"
            _logger.warning(message)
            raw = {"http_status": response.status_code, "body": response.text[:2000]}
            return self._same_outcome(
                outcomes, lines_to_send, "failed", f"http_{response.status_code}", message, raw
            )

        try:
            if response.status_code >= 400:
                raise ValueError(response.text[:300])
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError(f"unexpected response body: {response.text[:300]}")
        except ValueError as exc:
            # 408/429/5xx or an unparseable body: AT may still have processed it.
            message = f"HTTP {response.status_code}: {exc}"
            _logger.warning("Africa's Talking send outcome unknown: %s", message)
            raw = {"http_status": response.status_code, "body": response.text[:2000]}
            return self._same_outcome(
                outcomes, lines_to_send, "timeout_unknown", "transport_error", message, raw
            )

        responses = payload.get("responses", [])
        if not responses and str(payload.get("numSent", "")) == "0":
            # Whole request refused (e.g. insufficient AT balance, duplicate request): AT sends back no
            # per-recipient entries, just a top-level errorMessage, and numSent confirms nothing went out.
            message = f"Africa's Talking sent nothing: {payload.get('errorMessage') or 'no reason given'}"
            _logger.warning(message)
            return self._same_outcome(outcomes, lines_to_send, "failed", "not_sent", message, payload)

        for index, line in enumerate(lines_to_send):
            if index >= len(responses):
                outcomes[line.id] = {
                    "outcome": "timeout_unknown",
                    "aggregator_reference": None,
                    "raw_response": payload,
                    "error_code": "unmatched_response",
                    "error_message": "No corresponding entry in Africa's Talking responses[] array.",
                }
                continue
            entry = responses[index]
            status = (entry.get("status") or "").lower()
            if status in AT_SUCCESS_STATUSES:
                outcome = "success"
            elif status in AT_FAILURE_STATUSES:
                outcome = "failed"
            else:
                outcome = "timeout_unknown"
            outcomes[line.id] = {
                "outcome": outcome,
                "aggregator_reference": entry.get("requestId") or entry.get("transactionId"),
                "raw_response": entry,
                "error_code": None if outcome == "success" else status,
                "error_message": None if outcome == "success" else entry.get("errorMessage"),
            }
        return outcomes

    @staticmethod
    def _same_outcome(outcomes, lines, outcome, error_code, error_message, raw_response=None):
        for line in lines:
            outcomes[line.id] = {
                "outcome": outcome,
                "aggregator_reference": None,
                "raw_response": raw_response,
                "error_code": error_code,
                "error_message": error_message,
            }
        return outcomes

    @staticmethod
    def _international_msisdn(msisdn):
        return msisdn if msisdn.startswith("+") else f"+{msisdn}"

    @staticmethod
    def _is_definite_rejection(status_code):
        # 408/429 mean "try again later", not "refused"; 5xx may have been processed.
        return 400 <= status_code < 500 and status_code not in (408, 429)

    def check_account(self, credential):
        credentials = credential.get_credentials()
        url = LIVE_USER_URL if credential.environment == "live" else SANDBOX_USER_URL
        try:
            response = requests.get(
                url,
                params={"username": credentials.get("username", "")},
                headers={"apiKey": credentials.get("apiKey", ""), "Accept": "application/json"},
                timeout=15,
            )
        except (requests.RequestException, OSError) as exc:
            raise UserError(f"Could not reach Africa's Talking: {exc}") from None
        if response.status_code != 200:
            raise UserError(
                f"Africa's Talking rejected the credentials (HTTP {response.status_code}): "
                f"{response.text[:200]}"
            )
        try:
            return response.json()["UserData"]["balance"]
        except (ValueError, KeyError, TypeError):
            raise UserError(f"Unexpected Africa's Talking response: {response.text[:200]}") from None

    def check_status(self, credential, aggregator_reference):
        """No live status-check endpoint exists for AT airtime — always still_pending. Reconciliation for
        AT is statement-driven only via parse_statement(); documented here prominently so no one later
        adds a busy-poll cron against a nonexistent endpoint."""
        return "still_pending"

    def detect_operator(self, msisdn):
        return self.env["oa.telco.operator"].browse()

    def parse_statement(self, file_content, filename):
        """Expects an AT reconciliation CSV export with columns: requestId, phoneNumber, amount, status."""
        text = file_content.decode("utf-8-sig") if isinstance(file_content, bytes) else file_content
        reader = csv.DictReader(io.StringIO(text))
        rows = []
        for row in reader:
            rows.append(
                {
                    "aggregator_reference": row.get("requestId"),
                    "msisdn": row.get("phoneNumber"),
                    "amount": float(row["amount"]) if row.get("amount") else 0.0,
                    "statement_status": "success" if (row.get("status") or "").lower() == "success" else "failed",
                    "raw_row": json.dumps(row),
                }
            )
        return rows
