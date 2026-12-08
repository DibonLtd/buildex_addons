import json
import logging
import random
from datetime import timedelta

from odoo import SUPERUSER_ID, api, fields, models
from odoo.exceptions import UserError

MAX_BATCHES_PER_TICK = 20
BATCH_SIZE = 100
BASE_DELAY_SECONDS = 30
MAX_DELAY_SECONDS = 1800

_logger = logging.getLogger(__name__)


class OaDisbursementDispatcher(models.AbstractModel):
    """A batch that starts processing sends its first chunk right after it commits; the cron sends the rest
    and every retry. Ad-hoc single-line retries (a human clicking 'retry') dispatch synchronously inline.
    All of them go through the same `_dispatch_group()` path."""

    _name = "oa.disbursement.dispatcher"
    _description = "Disbursement line dispatch/retry job"

    def _resolve_credential(self, line):
        # Credentials are platform-wide: one set of aggregator keys serves every organization.
        return self.env["oa.telco.credential"].search([("active", "=", True)], order="priority asc", limit=1)

    def _resolve_failover_credential(self, current_credential):
        return self.env["oa.telco.credential"].search(
            [("active", "=", True), ("priority", ">", current_credential.priority)],
            order="priority asc",
            limit=1,
        )

    def _cron_dispatch_due_lines(self):
        self._dispatch_due_lines()

    def _dispatch_due_lines(self, batch_ids=None, max_chunks=MAX_BATCHES_PER_TICK):
        """Sends due lines in chunks, committing after each. `batch_ids` limits it to those batches' lines.
        Rows are taken FOR UPDATE SKIP LOCKED, so the cron and an immediate dispatch can run at the same time
        without sending a line twice."""
        batch_filter = "AND batch_id IN %s" if batch_ids else ""
        for _ in range(max_chunks):
            self.env.cr.execute(
                f"""
                SELECT id FROM oa_disbursement_line
                WHERE state IN ('pending', 'retrying')
                  AND (next_retry_at IS NULL OR next_retry_at <= now())
                  {batch_filter}
                ORDER BY id
                FOR UPDATE SKIP LOCKED
                LIMIT %s
                """,
                ((tuple(batch_ids),) if batch_ids else ()) + (BATCH_SIZE,),
            )
            ids = [row[0] for row in self.env.cr.fetchall()]
            if not ids:
                break
            lines = self.env["oa.disbursement.line"].browse(ids)
            groups = {}
            for line in lines:
                credential = self._resolve_credential(line)
                if not credential:
                    line._action_fail_no_reservation(
                        "no_credential", "No active telco credential is configured."
                    )
                    continue
                groups.setdefault(credential.id, []).append(line.id)
            for credential_id, line_ids in groups.items():
                credential = self.env["oa.telco.credential"].browse(credential_id)
                self._dispatch_group(credential, self.env["oa.disbursement.line"].browse(line_ids))
            self.env.cr.commit()

    def _dispatch_batches_after_commit(self, batch_ids):
        """Right after the transaction that queued these batches commits, sends their first chunk of lines
        in this same process, instead of waiting for a cron worker to pick up the trigger. The triggered
        cron sends the rest, and anything this misses (an error, a worker restart)."""
        registry = self.env.registry

        def dispatch():
            try:
                with registry.cursor() as cr:
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    env["oa.disbursement.dispatcher"]._dispatch_due_lines(batch_ids, max_chunks=1)
            except Exception:
                _logger.exception("Immediate dispatch of batches %s failed; the cron will send them", batch_ids)

        self.env.cr.postcommit.add(dispatch)

    def dispatch_line_now(self, line):
        credential = self._resolve_credential(line)
        if not credential:
            line._action_fail_no_reservation(
                "no_credential", "No active telco credential is configured."
            )
            return
        self._dispatch_group(credential, line)

    def _dispatch_group(self, credential, lines):
        """Reserve move + state='processing' commits before the HTTP call (same wallet-lock discipline as
        everywhere else); a later group's failure never rolls back an earlier group's successes since each
        call of this method is committed as its own unit by the caller."""
        if not lines:
            return
        aggregator = credential.aggregator_id
        adapter = self.env[aggregator.adapter_model]

        for line in lines.filtered(lambda l: l.state == "pending"):
            # Sends are checked against the balance before they're queued; this catches whatever still
            # slips through (e.g. a balance correction in between). Fail just that line, never the
            # whole run, or it would block every other organization's sends on each retry.
            try:
                with self.env.cr.savepoint():
                    line._action_reserve()
            except UserError as error:
                line._action_fail_no_reservation("insufficient_funds", str(error.args[0]))
        lines = lines.filtered(lambda l: l.state != "failed")
        if not lines:
            return

        idempotency_keys = {
            line.id: f"{line.idempotency_key}:{line.retry_count + 1}" for line in lines
        }
        started_at = fields.Datetime.now()
        outcomes = adapter.send(credential, lines, idempotency_keys)

        if lines and all(
            (outcomes.get(line.id) or {}).get("outcome") == "timeout_unknown" for line in lines
        ):
            fallback_credential = self._resolve_failover_credential(credential)
            if fallback_credential:
                fallback_adapter = self.env[fallback_credential.aggregator_id.adapter_model]
                idempotency_keys = {
                    line.id: f"{line.idempotency_key}:{line.retry_count + 1}:failover" for line in lines
                }
                outcomes = fallback_adapter.send(fallback_credential, lines, idempotency_keys)
                credential = fallback_credential
                aggregator = credential.aggregator_id

        finished_at = fields.Datetime.now()
        for line in lines:
            outcome = outcomes.get(line.id) or {
                "outcome": "timeout_unknown",
                "aggregator_reference": None,
                "raw_response": None,
                "error_code": "no_outcome_returned",
                "error_message": "Adapter returned no outcome for this line.",
            }
            attempt_no = line.retry_count + 1
            self.env["oa.disbursement.line.attempt"].create(
                {
                    "line_id": line.id,
                    "attempt_no": attempt_no,
                    "aggregator_id": aggregator.id,
                    "idempotency_key": idempotency_keys.get(line.id, ""),
                    "request_payload": json.dumps(
                        {"msisdn": line.msisdn, "amount": line._org_amount()}, default=str
                    ),
                    "response_payload": json.dumps(outcome.get("raw_response"), default=str),
                    "aggregator_reference": outcome.get("aggregator_reference"),
                    "outcome": outcome["outcome"],
                    "error_code": outcome.get("error_code"),
                    "error_message": outcome.get("error_message"),
                    "started_at": started_at,
                    "finished_at": finished_at,
                }
            )
            line.retry_count = attempt_no
            if outcome["outcome"] == "success":
                line._action_settle_success()
            elif outcome["outcome"] == "failed":
                line._action_fail(outcome.get("error_code"), outcome.get("error_message"))
            else:
                error = {"error_code": outcome.get("error_code"), "error_message": outcome.get("error_message")}
                if line.retry_count < line.max_retries:
                    delay = min(BASE_DELAY_SECONDS * (2 ** (line.retry_count - 1)), MAX_DELAY_SECONDS)
                    jitter = delay * 0.2 * (random.random() * 2 - 1)
                    line.write(
                        {
                            **error,
                            "state": "retrying",
                            "next_retry_at": fields.Datetime.now() + timedelta(seconds=delay + jitter),
                        }
                    )
                else:
                    line.write({**error, "state": "pending_reconciliation"})
