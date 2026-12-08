# -*- coding: utf-8 -*-
from odoo import api, models
from odoo.tools.misc import formatLang


SHIPMENT_FIELDS = (
    "trip_details",
    "bill_of_lading",
    "file_no",
    "trip_type",
    "truck",
    "container_number",
    "consignee",
)
POSITION_AMOUNTS = (
    "opening", "debits", "credits", "allocation_effect", "outstanding", "due_today", "gross_overdue",
    "genuine_unapplied_credit", "pending_fx_clearing", "closing",
)


class TajCustomerStatementPresentation(models.AbstractModel):
    """Shared customer-facing view for preview, PDF, and XLSX.

    Financial totals stay in the service. This layer only labels rows, keeps
    currency components separate, surfaces recorded allocation applications,
    and attaches shipment enrichment. book_control and warnings never appear.
    """

    _name = "taj.customer.statement.presentation"
    _description = "TAJ Customer Statement Presentation"

    @api.model
    def _present(self, statement, company_name="", customer_name="", shipment_by_move=None, currency_id=False):
        currency = self.env["res.currency"].browse(currency_id) if currency_id else None
        if currency:
            statement = self._scope_to_currency(statement, currency.id)
        documents = self._collect_documents(statement, include_shipments=shipment_by_move is None)
        rows = [
            self._present_row(txn, documents.get(txn["move_id"], {}), shipment_by_move, currency)
            for txn in statement.get("transactions", [])
        ]
        view = {
            "company_name": company_name or "",
            "customer_name": customer_name or "",
            "period_start": statement.get("period_start"),
            "period_end": statement.get("period_end"),
            **self.currency_scope_values(currency),
            "currency_positions": [
                {**position, "display": {
                    field: self._amount_text(position[field], position["currency_id"])
                    for field in POSITION_AMOUNTS
                }}
                for position in statement.get("currency_positions", [])
            ],
            "rows": rows,
        }
        if currency:
            self._add_currency_layout(view, currency)
        return view

    @api.model
    def _applicable_currencies(self, statement):
        """Currencies that need their own statement: a balance at either end of the period or any activity in it.

        Opening-only currencies qualify. A currency whose history is fully settled before
        the period, with nothing in it, does not get an empty statement.
        """
        currencies = self.env["res.currency"]
        for position in statement.get("currency_positions", []):
            currency = currencies.browse(position["currency_id"])
            if any(
                not currency.is_zero(position[field])
                for field in ("opening", "debits", "credits", "allocation_effect", "closing")
            ):
                currencies |= currency
        return currencies.sorted(lambda record: (record.name, record.id))

    @api.model
    def _add_currency_layout(self, view, currency):
        """Add what the one-currency layout shows: summary cards, a running balance on every
        row and the totals row. Every figure comes from the service's position for this
        currency, so preview, PDF and XLSX read the same numbers.
        """
        position = next(iter(view["currency_positions"]), None)
        if position is None:
            # A currency without receivable items still gets a whole, zero statement.
            zero = {field: 0.0 for field in POSITION_AMOUNTS}
            position = {
                **zero, "currency_id": currency.id, "currency": currency.name,
                "display": {field: self._amount_text(0.0, currency.id) for field in POSITION_AMOUNTS},
            }
        balance = position["opening"]
        for row in view["rows"]:
            running = next(
                (item for item in row["running_positions"] if item["currency_id"] == currency.id), None,
            )
            if running:
                balance = running["amount"]
            row["balance"] = balance
            row["balance_text"] = self._amount_text(balance, currency.id)
        view.update({
            "layout": "currency",
            "position": position,
            "has_settlement_effect": not currency.is_zero(position["allocation_effect"]),
        })

    @api.model
    def currency_scope_values(self, currency=None):
        """Label a statement's currency scope. All Currencies is the unified statement."""
        return {
            "currency_scope_id": currency.id if currency else False,
            "currency_scope_code": currency.name if currency else "",
            "currency_scope": f"{currency.name} only" if currency else "All Currencies",
            "is_currency_filtered": bool(currency),
        }

    @api.model
    def _scope_to_currency(self, statement, currency_id):
        """Narrow a complete dataset to one currency for presentation only.

        Balances were already calculated by the service on the full authorized
        dataset, so positions are kept as calculated. A posted document stays a
        single row when it carries an amount in the selected currency or an
        allocation that settles or applies the selected currency. Its amounts in
        other currencies move to ``excluded_items`` and never reach totals.
        """
        transactions = []
        for txn in statement.get("transactions", []):
            items = [item for item in txn.get("items", []) if item["currency_id"] == currency_id]
            allocations = [
                allocation for allocation in txn.get("allocations", [])
                if currency_id in (allocation["debit_currency_id"], allocation["credit_currency_id"])
            ]
            if not items and not allocations:
                continue
            transactions.append({
                **txn,
                "items": items,
                "excluded_items": [
                    item for item in txn.get("items", []) if item["currency_id"] != currency_id
                ],
                "allocations": allocations,
                "running_positions": [
                    position for position in txn.get("running_positions", [])
                    if position["currency_id"] == currency_id
                ],
            })
        return {
            **statement,
            "currency_positions": [
                position for position in statement.get("currency_positions", [])
                if position["currency_id"] == currency_id
            ],
            "transactions": transactions,
        }

    @api.model
    def transaction_label(self, txn):
        kind = txn.get("kind")
        if kind == "out_refund":
            return "Credit Note"
        if kind == "out_invoice":
            return "Invoice"
        if kind == "exchange_adjustment":
            return "Exchange Adjustment"
        if kind in ("payment", "bank_receipt"):
            return "Receipt"
        # Label from the whole posted document, including amounts a currency filter hid.
        amounts = [
            item["amount"] for item in txn.get("items", []) + txn.get("excluded_items", [])
            if item["amount"]
        ]
        if amounts and all(amount < 0 for amount in amounts):
            return "Receipt"
        return "Journal Entry"

    @api.model
    def _merge_components(self, txn):
        """One component per currency for a document row.

        Payment-term installments are separate journal items in the dataset. The
        customer sees them as one amount per currency with the earliest due date
        and a note that lists each installment. Different currencies stay apart,
        and so do debit and credit items: netting them would make the row's Debit
        and Credit disagree with the per-currency totals.
        This only changes the display; the service already calculated every total,
        running balance and aging bucket from the individual items.
        """
        by_currency = {}
        for item in txn.get("items", []):
            key = (item["currency_id"], item.get("amount", 0.0) >= 0)
            by_currency.setdefault(key, []).append(item)
        is_invoice = txn["kind"] == "out_invoice"
        components = []
        for (currency_id, _is_debit), items in by_currency.items():
            currency = self.env["res.currency"].browse(currency_id)
            amount = currency.round(sum(item.get("amount", 0.0) for item in items))
            dated = sorted(item["maturity"] for item in items if item.get("maturity")) if is_invoice else []
            note = ""
            if is_invoice and len(items) > 1:
                ordered = sorted(items, key=lambda item: (not item.get("maturity"), item.get("maturity") or ""))
                note = f"{len(items)} installments: " + "; ".join(
                    " ".join(filter(None, (
                        item.get("maturity"),
                        item.get("currency") or "",
                        self._amount_text(item["amount"], currency_id),
                    )))
                    for item in ordered
                )
            components.append({
                "currency": items[0].get("currency") or "",
                "currency_id": currency_id,
                "amount": amount,
                "amount_text": self._amount_text(amount, currency_id),
                "debit": max(amount, 0),
                "credit": max(-amount, 0),
                "absolute_amount_text": self._amount_text(abs(amount), currency_id),
                "maturity": dated[0] if dated else "",
                "installment_count": len(items),
                "installment_note": note,
            })
        return components

    @api.model
    def _present_row(self, txn, document, shipment_by_move, scope_currency=None):
        components = self._merge_components(txn)
        applications = [
            self._present_application(txn, allocation)
            for allocation in txn.get("allocations", [])
        ]
        shipments = (
            shipment_by_move.get(txn["move_id"], []) if shipment_by_move is not None
            else document.get("shipments", [])
        )
        invoice_date = (
            document.get("invoice_date") if txn["kind"] in ("out_invoice", "out_refund")
            else txn.get("date")
        )
        excluded = [
            f"{item.get('currency') or ''} "
            f"{self._amount_text(abs(item['amount']), item['currency_id'])} "
            f"{'debit' if item['amount'] > 0 else 'credit'}"
            for item in txn.get("excluded_items", [])
        ]
        excluded_note = (
            f"Posted amount not included in {scope_currency.name} totals: {', '.join(excluded)}"
            if excluded and scope_currency else ""
        )
        return {
            "date": txn.get("date") or "",
            "invoice_date": invoice_date or "",
            "excluded_note": excluded_note,
            "move_id": txn.get("move_id"),
            "reference": txn.get("reference") or "",
            "label": self.transaction_label(txn),
            "components": components,
            "installment_notes": [
                component["installment_note"] for component in components if component["installment_note"]
            ],
            "applications": applications,
            "running_positions": [
                {**position, "amount_text": self._amount_text(position["amount"], position["currency_id"])}
                for position in txn.get("running_positions", [])
            ],
            "shipments": [
                self._normalize_shipment(shipment) for shipment in shipments
            ],
        }

    @api.model
    def _present_application(self, txn, allocation):
        move_id = txn.get("move_id")
        is_credit_side = allocation.get("credit_move_id") == move_id
        is_debit_side = allocation.get("debit_move_id") == move_id
        receipt_currency = allocation.get("credit_currency") or ""
        receipt_amount = allocation.get("credit_amount") or 0.0
        invoice_currency = allocation.get("debit_currency") or ""
        invoice_amount = allocation.get("debit_amount") or 0.0
        receipt_text = self._amount_text(receipt_amount, allocation["credit_currency_id"])
        invoice_text = self._amount_text(invoice_amount, allocation["debit_currency_id"])
        counterpart = (
            allocation.get("debit_reference")
            if is_credit_side
            else allocation.get("credit_reference")
        ) or ""
        is_fx = bool(allocation.get("is_fx_clearing"))
        if is_fx:
            note = (
                f"{receipt_currency} {receipt_text} FX clearing"
                f"{f' on {counterpart}' if counterpart else ''}"
            ).strip()
        elif is_credit_side:
            note = (
                f"{receipt_currency} {receipt_text} applied to settle "
                f"{invoice_currency} {invoice_text}"
                f"{f' on {counterpart}' if counterpart else ''}"
            )
        elif is_debit_side:
            note = (
                f"{invoice_currency} {invoice_text} settled by "
                f"{receipt_currency} {receipt_text}"
                f"{f' from {counterpart}' if counterpart else ''}"
            )
        else:
            note = ""
        return {
            "receipt_currency": receipt_currency,
            "receipt_amount": receipt_amount,
            "invoice_currency": invoice_currency,
            "invoice_amount": invoice_amount,
            "counterpart_reference": counterpart,
            "is_fx_clearing": is_fx,
            "note": note,
        }

    @api.model
    def _amount_text(self, amount, currency_id):
        currency = self.env["res.currency"].browse(currency_id)
        return formatLang(self.env, amount, digits=currency.decimal_places)

    @api.model
    def _normalize_shipment(self, shipment):
        return {
            field: (shipment.get(field) or "") if isinstance(shipment, dict) else ""
            for field in SHIPMENT_FIELDS
        }

    @api.model
    def _collect_documents(self, statement, include_shipments):
        move_ids = [
            txn["move_id"]
            for txn in statement.get("transactions", [])
            if txn.get("move_id")
        ]
        if not move_ids:
            return {}
        moves = self.env["account.move"].browse(move_ids).exists()
        moves.check_access("read")
        company = self.env["res.company"].browse(statement["company_id"])
        customer = self.env["res.partner"].browse(statement["customer_id"])
        result = {}
        for move in moves:
            document = {"invoice_date": "", "shipments": []}
            result[move.id] = document
            if move.move_type not in ("out_invoice", "out_refund"):
                continue
            document["invoice_date"] = move.invoice_date.isoformat() if move.invoice_date else ""
            if not include_shipments:
                continue
            shipments = {}
            for line in move.invoice_line_ids.filtered(lambda line: line.display_type == "product"):
                for key, shipment in self._shipments_from_line(line, company, customer):
                    if any(shipment.values()):
                        shipments.setdefault(key, shipment)
            document["shipments"] = list(shipments.values())
        return result

    @api.model
    def _shipments_from_line(self, line, company, customer):
        direct_sale = getattr(line, "route_id", False)
        sale_lines = getattr(line, "sale_line_ids", False) or direct_sale or []
        if not sale_lines:
            return [(("invoice_line", line.id), self._shipment_fields(line, None))]
        shipments = []
        for sale in sale_lines:
            if not sale.has_access("read"):
                continue
            if sale.company_id != company or sale.order_partner_id.commercial_partner_id != customer:
                continue
            # An invoice line linked to multiple sale lines has no single
            # unambiguous shipment snapshot unless it has an explicit route.
            invoice_line = line if sale == direct_sale or len(sale_lines) == 1 else None
            shipments.append((("sale_line", sale.id), self._shipment_fields(invoice_line, sale)))
        return shipments

    @api.model
    def _shipment_fields(self, invoice_line, sale):
        vehicle = getattr(invoice_line, "vehicle_id", False)
        if not vehicle:
            for trip in getattr(sale, "transport_trip_ids", []) or []:
                if trip.has_access("read"):
                    vehicle = trip.initial_vehicle_id
                    break
        vehicle = vehicle or getattr(sale, "vehicle_id", False)
        trip_type = getattr(sale, "trip_type_id", False)
        files = []
        for file_line in getattr(sale, "transport_file_line_ids", []) or []:
            if file_line.has_access("read") and file_line.file_id.has_access("read"):
                files.append(file_line.file_id.display_name)
        product = getattr(invoice_line, "product_id", False) or getattr(sale, "product_id", False)
        return {
            "trip_details": product.display_name if product else getattr(sale, "name", "") or "",
            "bill_of_lading": getattr(sale, "bill_of_lading", "") or "",
            "file_no": getattr(invoice_line, "file_name", "") or ", ".join(dict.fromkeys(files))
            or getattr(sale, "file_name", "") or "",
            "trip_type": trip_type.display_name if trip_type and trip_type.has_access("read") else "",
            "truck": vehicle.license_plate or "" if vehicle and vehicle.has_access("read") else "",
            "container_number": getattr(invoice_line, "container_num", "") or getattr(sale, "container_num", "") or "",
            "consignee": getattr(invoice_line, "consignee", "") or getattr(sale, "consignee", "") or "",
        }
