from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

MOVE_TYPES = [
    ("topup", "Top-up"),
    ("reserve", "Reserve"),
    ("spend", "Spend"),
    ("refund", "Refund"),
    ("chargeback", "Chargeback"),
    ("adjustment", "Adjustment"),
    ("reconciliation_recharge", "Reconciliation Recharge"),
]

BUCKETS = [
    ("org_available", "Org Available"),
    ("org_reserved", "Org Reserved"),
    ("platform_float", "Platform Float"),
    ("platform_aggregator_clearing", "Platform Aggregator Clearing"),
    ("platform_revenue", "Platform Revenue"),
]

DIRECTIONS = [("debit", "Debit"), ("credit", "Credit")]


class OaLedgerMove(models.Model):
    _name = "oa.ledger.move"
    _description = "Balanced double-entry ledger move"
    _order = "id desc"

    organization_id = fields.Many2one("oa.organization", required=True, index=True)
    move_type = fields.Selection(MOVE_TYPES, required=True)
    reference = fields.Char()
    entry_ids = fields.One2many("oa.ledger.entry", "move_id")
    create_date = fields.Datetime(readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        moves = super().create(vals_list)
        for move in moves:
            move._check_balanced()
        return moves

    def _check_balanced(self):
        totals = {}
        for entry in self.entry_ids:
            key = entry.currency_id.id
            sign = 1 if entry.direction == "debit" else -1
            totals[key] = totals.get(key, 0.0) + sign * entry.amount
        for currency_id, total in totals.items():
            currency = self.env["res.currency"].browse(currency_id)
            if not currency.is_zero(total):
                raise UserError(
                    f"Ledger move {self.id} ({self.move_type}) is not balanced for currency "
                    f"{currency.name}: debits and credits differ by {total}."
                )

    def write(self, vals):
        raise UserError("Ledger moves are immutable and cannot be modified once created.")

    def unlink(self):
        raise UserError("Ledger moves are immutable and cannot be deleted.")


class OaLedgerEntry(models.Model):
    _name = "oa.ledger.entry"
    _description = "One leg of a balanced ledger move"
    _order = "id"

    move_id = fields.Many2one("oa.ledger.move", required=True, ondelete="cascade", index=True)
    organization_id = fields.Many2one(related="move_id.organization_id", store=True)
    move_type = fields.Selection(related="move_id.move_type", store=True)
    bucket = fields.Selection(BUCKETS, required=True)
    direction = fields.Selection(DIRECTIONS, required=True)
    amount = fields.Monetary(currency_field="currency_id", required=True)
    currency_id = fields.Many2one("res.currency", required=True)

    @api.constrains("amount")
    def _check_amount_positive(self):
        for entry in self:
            if entry.amount <= 0:
                raise ValidationError("A ledger entry amount must be strictly positive.")

    def write(self, vals):
        raise UserError("Ledger entries are append-only and cannot be modified.")

    def unlink(self):
        raise UserError("Ledger entries are append-only and cannot be deleted.")
