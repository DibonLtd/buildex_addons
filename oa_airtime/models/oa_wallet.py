import logging
import random
import time

from psycopg2.errors import LockNotAvailable

from odoo import fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

LOCK_RETRY_ATTEMPTS = 5
LOCK_RETRY_BASE_DELAY = 0.05


class OaWallet(models.Model):
    _name = "oa.wallet"
    _description = "Organization Wallet — cached balances, the ledger is authoritative"

    organization_id = fields.Many2one("oa.organization", required=True, index=True)
    currency_id = fields.Many2one(related="organization_id.currency_id", store=True)
    available_balance = fields.Monetary(currency_field="currency_id", readonly=True, default=0.0)
    reserved_balance = fields.Monetary(currency_field="currency_id", readonly=True, default=0.0)
    balance_drift_flagged = fields.Boolean(readonly=True, default=False)

    _sql_constraints = [
        ('org_uniq', 'unique(organization_id)', 'An organization can only have one wallet.'),
    ]

    def _lock_and_get_balances(self):
        """Row-locks this wallet (mirrors stock.quant's high-contention reservation pattern) and returns
        its current (available, reserved) balances via a raw read. Any pending ORM writes made earlier in
        this same transaction (e.g. an in-progress topup()) must be flushed to the DB first, or this raw
        SQL read observes stale pre-write values."""
        self.ensure_one()
        self.env.flush_all()
        for attempt in range(LOCK_RETRY_ATTEMPTS):
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        "SELECT available_balance, reserved_balance FROM oa_wallet "
                        "WHERE id = %s FOR UPDATE NOWAIT",
                        (self.id,),
                    )
                    row = self.env.cr.fetchone()
                    return row[0], row[1]
            except LockNotAvailable:
                if attempt == LOCK_RETRY_ATTEMPTS - 1:
                    raise UserError("Wallet is busy processing another transaction, please retry.")
                time.sleep(LOCK_RETRY_BASE_DELAY * (2**attempt) * (1 + random.random() * 0.2))
        raise UserError("Wallet is busy processing another transaction, please retry.")

    def _post_ledger_move(self, move_type, entries, reference=None):
        """entries: list of dicts {bucket, direction, amount, currency_id}. Convention: a credit to a
        bucket increases it, a debit decreases it — applied uniformly whether the bucket is an org bucket
        or a platform bucket; only org_available/org_reserved legs affect this wallet's own cache. Locks,
        validates against overdraft, creates the balanced ledger move, and updates the cache — all in the
        caller's existing transaction. The aggregator HTTP call, if any, must happen only after this
        commits, never inside it."""
        self.ensure_one()
        available, reserved = self._lock_and_get_balances()
        for entry in entries:
            if entry["bucket"] not in ("org_available", "org_reserved"):
                continue
            delta = entry["amount"] if entry["direction"] == "credit" else -entry["amount"]
            if entry["bucket"] == "org_available":
                available += delta
            else:
                reserved += delta
        currency = self.currency_id
        if currency.compare_amounts(available, 0) < 0:
            raise UserError("Insufficient available balance for this operation.")
        if currency.compare_amounts(reserved, 0) < 0:
            raise UserError("Insufficient reserved balance for this operation.")
        move = self.env["oa.ledger.move"].create(
            {
                "organization_id": self.organization_id.id,
                "move_type": move_type,
                "reference": reference,
                "entry_ids": [(0, 0, entry) for entry in entries],
            }
        )
        self.write({"available_balance": available, "reserved_balance": reserved})
        self.organization_id._check_low_balance(available)
        return move

    def action_open_manual_topup(self):
        """Opens the admin Top Up wizard — the backend equivalent of the portal's self-service top-up,
        for a staff member crediting a wallet directly (e.g. an offline bank transfer, a manual
        adjustment). Goes through the exact same `_post_ledger_move()` as every other top-up path;
        there's no separate "just set the balance" shortcut."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Top Up Wallet",
            "res_model": "oa.wallet.manual.topup.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_wallet_id": self.id},
        }

    def _cron_recompute_balances(self):
        """Nightly: recompute cached balances from the ledger (the authoritative source) and flag any
        drift to the audit log — the cache should always equal this sum; a mismatch signals a bug
        elsewhere, not a real balance change."""
        wallets = self.search([])
        audit_log = self.env["oa.audit.log"]
        for wallet in wallets:
            self.env.cr.execute(
                """
                SELECT le.bucket, le.direction, SUM(le.amount)
                FROM oa_ledger_entry le
                JOIN oa_ledger_move lm ON lm.id = le.move_id
                WHERE lm.organization_id = %s AND le.bucket IN ('org_available', 'org_reserved')
                GROUP BY le.bucket, le.direction
                """,
                (wallet.organization_id.id,),
            )
            totals = {"org_available": 0.0, "org_reserved": 0.0}
            for bucket, direction, total in self.env.cr.fetchall():
                sign = 1 if direction == "credit" else -1
                totals[bucket] += sign * (total or 0.0)
            currency = wallet.currency_id
            drift = currency.compare_amounts(
                totals["org_available"], wallet.available_balance
            ) != 0 or currency.compare_amounts(totals["org_reserved"], wallet.reserved_balance) != 0
            if drift:
                audit_log.create(
                    {
                        "organization_id": wallet.organization_id.id,
                        "event_type": "wallet_balance_drift",
                        "description": (
                            f"Wallet cache drift: available cached={wallet.available_balance} "
                            f"computed={totals['org_available']}, reserved cached={wallet.reserved_balance} "
                            f"computed={totals['org_reserved']}."
                        ),
                    }
                )
                wallet.write(
                    {
                        "available_balance": totals["org_available"],
                        "reserved_balance": totals["org_reserved"],
                        "balance_drift_flagged": True,
                    }
                )


class OaWalletManualTopupWizard(models.TransientModel):
    _name = "oa.wallet.manual.topup.wizard"
    _description = "Admin: manually credit an organization's wallet"

    wallet_id = fields.Many2one("oa.wallet", required=True)
    organization_id = fields.Many2one(related="wallet_id.organization_id")
    currency_id = fields.Many2one(related="wallet_id.currency_id")
    amount = fields.Monetary(currency_field="currency_id", required=True)
    reason = fields.Char(help="Optional note, e.g. 'Bank transfer ref #1234'.")

    def action_confirm(self):
        self.ensure_one()
        if self.currency_id.compare_amounts(self.amount, 0) <= 0:
            raise UserError("Enter an amount greater than 0.")
        reference = f"manual_admin_topup:{self.env.user.login}"
        if self.reason:
            reference = f"{reference}:{self.reason}"
        self.wallet_id._post_ledger_move(
            "topup",
            [
                {
                    "bucket": "platform_float",
                    "direction": "debit",
                    "amount": self.amount,
                    "currency_id": self.currency_id.id,
                },
                {
                    "bucket": "org_available",
                    "direction": "credit",
                    "amount": self.amount,
                    "currency_id": self.currency_id.id,
                },
            ],
            reference=reference,
        )
        return {"type": "ir.actions.act_window_close"}
