from collections import defaultdict
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError


class TajCustomerStatementService(models.AbstractModel):
    _name = "taj.customer.statement.service"
    _description = "TAJ Customer Statement Data Service"

    @api.model
    @api.private
    def generate(self, company_id, partner_id, period_start, period_end):
        """Return a JSON-ready dataset for internal Accounting use.

        Customer positions and allocations use the original currency of each
        receivable item.
        """
        if not (self.env.su or self.env.user.has_group("taj_customer_statement.group_customer_statement")):
            raise AccessError(_("Customer Statement access is required."))
        company = self.env["res.company"].browse(company_id)
        if company not in self.env.companies:
            raise AccessError(_("The company is outside the active accounting scope."))
        partner = self.env["res.partner"].browse(partner_id).exists()
        if not partner:
            raise AccessError(_("The customer is outside the active accounting scope."))
        partner.check_access("read")
        customer = partner.commercial_partner_id
        customer.check_access("read")
        if (partner.company_id | customer.company_id) - company:
            raise AccessError(_("The customer is outside the active accounting scope."))

        try:
            start = fields.Date.to_date(period_start)
            end = fields.Date.to_date(period_end)
            opening_date = start - timedelta(days=1) if start else None
        except (ValueError, TypeError, OverflowError) as error:
            raise ValidationError(_("Enter a valid statement date range.")) from error
        if not opening_date or not end or start > end:
            raise ValidationError(_("Enter a valid statement date range."))

        scope = [
            ("company_id", "=", company.id),
            ("partner_id.commercial_partner_id", "=", customer.id),
            ("parent_state", "=", "posted"),
            ("account_id.account_type", "=", "asset_receivable"),
        ]
        lines = self.env["account.move.line"].search(
            [*scope, ("date", "<=", end)], order="date, move_id, id",
        )
        allocations = self._allocation_state(lines, scope, opening_date, end)
        positions, transactions = self._build_statement(lines, allocations, opening_date)
        warnings = allocations["warnings"]
        return {
            "company_id": company.id,
            "customer_id": customer.id,
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "transactions": transactions,
            "currency_positions": positions,
            "warnings": warnings,
            "can_issue": not any(warning["code"] == "cross_scope_allocation" for warning in warnings),
        }

    @api.model
    def _allocation_state(self, lines, scope, opening_date, end):
        opening = defaultdict(float)
        closing = defaultdict(float)
        pending = defaultdict(float)
        activity = defaultdict(lambda: defaultdict(float))
        details = defaultdict(list)
        warnings = []
        partials = self.env["account.partial.reconcile"].search([
            "|", ("debit_move_id", "in", lines.ids), ("credit_move_id", "in", lines.ids),
        ], order="max_date, id")
        scoped = {line.id: line for line in lines}
        peers = (partials.debit_move_id | partials.credit_move_id) - lines
        if peers:
            scoped.update({
                line.id: line for line in self.env["account.move.line"].search(
                    [*scope, ("id", "in", peers.ids)],
                )
            })
        eligible_ids = set(lines.ids)
        # Odoo links each realized exchange move from the allocation that
        # generated it. Only use links whose endpoints belong to this customer.
        fx_ids = {
            partial.exchange_move_id.id
            for partial in partials
            if partial.debit_move_id.id in scoped and partial.credit_move_id.id in scoped
            and partial.exchange_move_id
        }

        for partial in partials:
            debit_id = partial.debit_move_id.id
            credit_id = partial.credit_move_id.id
            debit = scoped.get(debit_id)
            credit = scoped.get(credit_id)
            debit_amount = partial.debit_amount_currency
            credit_amount = partial.credit_amount_currency
            if partial.max_date > end:
                # A posted future FX counterpart can explain a nonzero cutoff
                # residual without making that residual an available credit.
                if debit and credit:
                    if debit_id in eligible_ids and credit.move_id.id in fx_ids and credit.date > end:
                        pending[debit_id] += debit_amount
                    if credit_id in eligible_ids and debit.move_id.id in fx_ids and debit.date > end:
                        pending[credit_id] += credit_amount
                continue

            if not (debit and credit):
                warnings.append({"code": "cross_scope_allocation", "date": partial.max_date.isoformat()})

            # An effective in-period allocation is applied once, after the
            # last of its two posting events at that accounting date.
            in_scope = [line for line in (debit, credit) if line]
            anchors = [line.move_id.id for line in in_scope if line.date == partial.max_date]
            event = (partial.max_date, max(anchors, default=0))
            for line, amount in ((debit, -debit_amount), (credit, credit_amount)):
                if not line:
                    continue
                closing[line.id] += amount
                if partial.max_date <= opening_date:
                    opening[line.id] += amount
                else:
                    activity[event][line.currency_id.id] += amount

            if debit and credit and partial.max_date > opening_date:
                details[event].append({
                    "date": partial.max_date.isoformat(),
                    "debit_item_id": debit.id,
                    "credit_item_id": credit.id,
                    "debit_move_id": debit.move_id.id,
                    "credit_move_id": credit.move_id.id,
                    "debit_reference": debit.move_id.name,
                    "credit_reference": credit.move_id.name,
                    "debit_currency_id": debit.currency_id.id,
                    "credit_currency_id": credit.currency_id.id,
                    "debit_currency": debit.currency_id.name,
                    "credit_currency": credit.currency_id.name,
                    "debit_amount": debit_amount,
                    "credit_amount": credit_amount,
                    "is_fx_clearing": debit.move_id.id in fx_ids or credit.move_id.id in fx_ids,
                })

        return {
            "opening": opening, "closing": closing, "pending": pending,
            "activity": activity, "details": details, "fx_ids": fx_ids, "warnings": warnings,
            "cutoff": end,
        }

    @api.model
    def _build_statement(self, lines, allocations, opening_date):
        currency_positions = {}
        currencies = {}
        rows = {}
        running = defaultdict(float)
        cutoff = allocations["cutoff"]
        fx_ids = allocations["fx_ids"]

        for line in lines:
            currency = line.currency_id
            currencies[currency.id] = currency
            position = currency_positions.setdefault(currency.id, {
                "currency_id": currency.id, "currency": currency.name,
                "opening": 0.0, "debits": 0.0, "credits": 0.0, "allocation_effect": 0.0,
                "closing": 0.0, "gross_overdue": 0.0,
            })
            native = line.amount_currency
            residual = currency.round(native + allocations["closing"][line.id])
            move = line.move_id
            is_fx = move.id in fx_ids or move.reversed_entry_id.id in fx_ids

            position["closing"] += residual
            # Overdue: a matured debit residual, less the part a posted FX move after
            # the cutoff will clear. An FX move's own residual is never overdue.
            if residual > 0 and not is_fx and line.date_maturity and line.date_maturity < cutoff:
                position["gross_overdue"] += residual - min(residual, allocations["pending"][line.id])

            if line.date <= opening_date:
                opening_native = native + allocations["opening"][line.id]
                position["opening"] += opening_native
                running[currency.id] += opening_native
                continue

            position["debits"] += max(0.0, native)
            position["credits"] += max(0.0, -native)
            key = (line.date, move.id)
            if key not in rows:
                rows[key] = self._transaction_row(move, is_fx, line.date)
            rows[key]["items"].append({
                "journal_item_id": line.id,
                "currency_id": currency.id,
                "currency": currency.name,
                "amount": native,
                "maturity": line.date_maturity.isoformat() if line.date_maturity else None,
            })

        for key in sorted(rows.keys() | allocations["activity"].keys()):
            row = rows.get(key)
            changed = set()
            if row:
                for item in row["items"]:
                    currency_id = item["currency_id"]
                    running[currency_id] += item["amount"]
                    changed.add(currency_id)
                row["allocations"] = allocations["details"].get(key, [])
            for currency_id, amount in allocations["activity"].get(key, {}).items():
                running[currency_id] += amount
                currency_positions[currency_id]["allocation_effect"] += amount
                changed.add(currency_id)
            if row:
                row["running_positions"] = [
                    {"currency_id": currency_id, "currency": currencies[currency_id].name,
                     "amount": currencies[currency_id].round(running[currency_id])}
                    for currency_id in sorted(changed)
                ]

        positions = []
        for currency in sorted(currencies.values(), key=lambda record: (record.name, record.id)):
            position = currency_positions[currency.id]
            for field in position.keys() - {"currency_id", "currency"}:
                position[field] = currency.round(position[field])
            positions.append(position)
        return positions, [rows[key] for key in sorted(rows)]

    @api.model
    def _transaction_row(self, move, is_fx, posting_date):
        kind = move.move_type
        if is_fx:
            kind = "exchange_adjustment"
        elif move.origin_payment_id or move.statement_line_id:
            kind = "receipt"
        return {
            "date": posting_date.isoformat(), "move_id": move.id, "reference": move.name,
            "kind": kind, "items": [],
        }
