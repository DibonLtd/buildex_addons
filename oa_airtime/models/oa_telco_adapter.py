from odoo import models


class OaTelcoAdapter(models.AbstractModel):
    """Abstract interface every aggregator connector (oa_airtime_connector_*) must implement, registered
    against an `oa.telco.aggregator.adapter_model`. Core dispatch/reconciliation code never special-cases
    an aggregator by name — it only branches on the aggregator's capability flags — so adding a new
    connector requires zero changes here or in the dispatcher/reconciliation code.

    `SendOutcome` shape (a plain dict, one per line, returned for *every* line passed in even on total
    transport failure — never silently drop a line):
        {
            "outcome": "success" | "failed" | "timeout_unknown",
            "aggregator_reference": str | None,
            "raw_response": dict | None,
            "error_code": str | None,
            "error_message": str | None,
        }
    """

    _name = "oa.telco.adapter"
    _description = "Telco/aggregator adapter interface"

    def send(self, credential, lines, idempotency_keys):
        """lines: recordset of oa.disbursement.line. idempotency_keys: {line.id: str}, only meaningful
        when the aggregator's supports_idempotency_key flag is set. Returns {line.id: SendOutcome} with an
        entry for every line in `lines`."""
        raise NotImplementedError

    def check_status(self, credential, aggregator_reference):
        """Used by reconciliation polling for aggregators with supports_live_status_check=True. Returns
        one of "success" / "failed" / "still_pending"."""
        raise NotImplementedError

    def detect_operator(self, msisdn):
        """Optional — only called when supports_operator_detection=True; otherwise the dispatcher falls
        back to oa.msisdn.prefix.map. Returns an oa.telco.operator recordset (possibly empty)."""
        raise NotImplementedError

    def parse_statement(self, file_content, filename):
        """Vendor-specific reconciliation statement parsing lives only here, never in core reconciliation
        code. Returns a list of dicts shaped for oa.reconciliation.statement.line creation."""
        raise NotImplementedError

    def check_account(self, credential):
        """Optional — verifies `credential` against the aggregator without sending airtime. Returns a
        human-readable account balance string, or raises UserError when the aggregator rejects it."""
        raise NotImplementedError
