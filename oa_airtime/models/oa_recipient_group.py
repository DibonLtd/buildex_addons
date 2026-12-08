import csv
import io

from odoo import api, fields, models
from odoo.exceptions import UserError

from .oa_msisdn import INVALID_MSISDN_HINT, is_valid_msisdn, normalize_msisdn

GROUP_CSV_COLUMNS = ["name", "msisdn", "product_code", "amount"]


class OaRecipientGroup(models.Model):
    _name = "oa.recipient.group"
    _description = "Saved list of recipients an organization sends to again and again"
    _order = "name"

    name = fields.Char(required=True)
    organization_id = fields.Many2one("oa.organization", required=True, index=True, ondelete="cascade")
    currency_id = fields.Many2one(related="organization_id.currency_id")
    line_ids = fields.One2many("oa.recipient.group.line", "group_id")
    recipient_count = fields.Integer(compute="_compute_totals")
    total_amount = fields.Monetary(currency_field="currency_id", compute="_compute_totals")
    last_sent_at = fields.Datetime(readonly=True, copy=False)
    active = fields.Boolean(default=True)

    _sql_constraints = [
        ('org_name_uniq', 'unique(organization_id, name)', 'Your organization already has a group with this name.'),
    ]

    @api.depends("line_ids.amount")
    def _compute_totals(self):
        for group in self:
            group.recipient_count = len(group.line_ids)
            group.total_amount = sum(group.line_ids.mapped("amount"))

    def _products(self):
        """What members of this organization's groups may be sent: active products in its currency."""
        return self.env["oa.telco.product"].search(
            [("active", "=", True), ("currency_id", "=", self.organization_id.currency_id.id)]
        )

    def _line_values(self, name, msisdn, product, amount):
        """Checks one recipient and returns its line values, or raises UserError saying what's wrong."""
        typed = (msisdn or "").strip()
        msisdn = normalize_msisdn(typed)
        if not is_valid_msisdn(msisdn):
            raise UserError(f"{typed or 'A blank number'} isn't a valid phone number. {INVALID_MSISDN_HINT}")
        if not product or product not in self._products():
            raise UserError(f"{msisdn}: pick one of your networks.")
        if amount is None or amount <= 0:
            raise UserError(f"{msisdn}: the amount must be more than 0.")
        if product.min_amount and amount < product.min_amount:
            raise UserError(f"{msisdn}: {product.name} needs at least {product.min_amount:g}.")
        if product.max_amount and amount > product.max_amount:
            raise UserError(f"{msisdn}: {product.name} allows at most {product.max_amount:g}.")
        return {"name": (name or "").strip(), "msisdn": msisdn, "product_id": product.id, "amount": amount}

    def _add_recipient(self, name, msisdn, product, amount):
        self.ensure_one()
        values = self._line_values(name, msisdn, product, amount)
        if values["msisdn"] in self.line_ids.mapped("msisdn"):
            raise UserError(f"{values['msisdn']} is already in this group.")
        return self.env["oa.recipient.group.line"].create({"group_id": self.id, **values})

    def _replace_from_csv(self, content):
        """Replaces every recipient with the CSV's rows (name, msisdn, product_code, amount — name is
        optional). All-or-nothing: one bad row and the group is left exactly as it was."""
        self.ensure_one()
        rows = self._parse_csv(content)
        self.line_ids.unlink()
        self.write({"line_ids": [(0, 0, values) for values in rows]})

    def _parse_csv(self, content):
        """Checks every row of a recipients CSV and returns their line values, or raises UserError
        naming the first bad row. Works on an unsaved group too, so schedules can use it."""
        text = content.decode("utf-8-sig") if isinstance(content, bytes) else content
        reader = csv.DictReader(io.StringIO(text))
        missing = {"msisdn", "product_code", "amount"} - set(reader.fieldnames or [])
        if missing:
            raise UserError(f"The file is missing the column(s): {', '.join(sorted(missing))}.")
        products = {product.code: product for product in self._products()}
        rows, seen = [], {}
        for row_number, row in enumerate(reader, start=2):
            try:
                amount = float(row.get("amount") or 0)
            except ValueError:
                amount = None
            code = (row.get("product_code") or "").strip()
            if code not in products:
                raise UserError(
                    f"Row {row_number}: {code or 'a blank product_code'} isn't one of your product codes "
                    f"(use {', '.join(sorted(products)) or 'none available'})."
                )
            try:
                values = self._line_values(row.get("name"), row.get("msisdn"), products[code], amount)
            except UserError as error:
                raise UserError(f"Row {row_number}: {error.args[0]}") from None
            if values["msisdn"] in seen:
                raise UserError(
                    f"Row {row_number}: {values['msisdn']} appears twice (also on row {seen[values['msisdn']]})."
                )
            seen[values["msisdn"]] = row_number
            rows.append(values)
        if not rows:
            raise UserError("The file has no recipients.")
        return rows

    def _to_csv(self):
        self.ensure_one()
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(GROUP_CSV_COLUMNS)
        for line in self.line_ids:
            writer.writerow([line.name or "", line.msisdn, line.product_id.code, f"{line.amount:g}"])
        return output.getvalue()

    @api.model
    def _create_from_batch(self, batch, name):
        """"Save these numbers as a group" on a finished send: one recipient per number that was valid,
        keeping the network and amount it was sent with."""
        lines = batch.line_ids.filtered(lambda l: l.state not in ("invalid", "duplicate"))
        if not lines:
            raise UserError("That send has no valid numbers to save.")
        values, seen = [], set()
        for line in lines:
            if line.msisdn in seen:
                continue
            seen.add(line.msisdn)
            values.append(
                {"msisdn": line.msisdn, "product_id": line.product_id.id, "amount": line.requested_amount}
            )
        return self.create(
            {"name": name, "organization_id": batch.organization_id.id, "line_ids": [(0, 0, v) for v in values]}
        )

    def _batch_line_values(self, key_prefix, amount_override=None):
        self.ensure_one()
        currency = self.organization_id.currency_id
        return [
            (
                0,
                0,
                {
                    "msisdn": line.msisdn,
                    "product_id": line.product_id.id,
                    "requested_amount": amount_override or line.amount,
                    "request_currency_id": currency.id,
                    "fx_rate_locked": 1.0,
                    "idempotency_key": f"{key_prefix}:{line.id}",
                },
            )
            for line in self.line_ids
        ]

    def _active_schedules(self):
        return self.env["oa.disbursement.schedule"].search([("group_id", "in", self.ids), ("active", "=", True)])

    def _archive_if_unused(self):
        self.ensure_one()
        schedules = self._active_schedules()
        if schedules:
            raise UserError(
                f"{', '.join(schedules.mapped('name'))} still send(s) to this group. Pause those schedules first."
            )
        # Renamed on the way out so the name is free for a new group.
        self.write({"active": False, "name": f"{self.name} (deleted {self.id})"})
        self.flush_recordset(["name"])


class OaRecipientGroupLine(models.Model):
    _name = "oa.recipient.group.line"
    _description = "One saved recipient in a recipient group"
    _order = "id"

    group_id = fields.Many2one("oa.recipient.group", required=True, ondelete="cascade", index=True)
    name = fields.Char(help="Who this number belongs to, e.g. 'Jane — Nakuru route'. Optional.")
    msisdn = fields.Char(required=True)
    product_id = fields.Many2one("oa.telco.product", required=True)
    amount = fields.Float(required=True)

    _sql_constraints = [
        ('group_msisdn_uniq', 'unique(group_id, msisdn)', 'This number is already in the group.'),
    ]
