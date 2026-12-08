# -*- coding: utf-8 -*-
from odoo import models

SHIPMENT_COLUMNS = (
    ("trip_details", "Trip Details"),
    ("bill_of_lading", "Bill of Lading"),
    ("file_no", "File No."),
    ("trip_type", "Trip Type"),
    ("truck", "Truck"),
    ("container_number", "Container Number"),
    ("consignee", "Consignee"),
)
# Transaction table headers, in the order and with the labels of the preview and PDF table.
TRANSACTION_HEADERS = (
    ["Document", "Invoice Date", "Due Date"]
    + [label for _key, label in SHIPMENT_COLUMNS]
    + ["Currency", "Debit", "Credit", "Balance"]
)
# One-currency layout: the same columns without Currency.
CURRENCY_TRANSACTION_HEADERS = (
    ["Document", "Invoice Date", "Due Date"]
    + [label for _key, label in SHIPMENT_COLUMNS]
    + ["Debit", "Credit", "Balance"]
)


class ReportTajCustomerStatementXlsx(models.AbstractModel):
    _name = "report.taj_customer_statement.report_customer_statement_xlsx"
    _inherit = "report.report_xlsx.abstract"
    _description = "TAJ Customer Statement XLSX"

    def generate_xlsx_report(self, workbook, data, wizards):
        header = workbook.add_format({"bold": True})
        text = workbook.add_format({"num_format": "@"})
        document_text = workbook.add_format({"num_format": "@", "text_wrap": True, "valign": "top"})
        money_formats = {}
        for wizard in wizards:
            view = wizard._presentation_for_render()
            if view.get("layout") == "currency":
                self._write_currency_sheet(workbook, view, header, text, document_text)
                continue
            currency_ids = [position["currency_id"] for position in view["currency_positions"]]
            for currency in self.env["res.currency"].browse(currency_ids):
                if currency.id not in money_formats:
                    decimals = currency.decimal_places
                    number_format = "#,##0" + ("." + "0" * decimals if decimals else "")
                    money_formats[currency.id] = workbook.add_format({"num_format": number_format})
            sheet = workbook.add_worksheet("Customer Statement")
            sheet.set_column("A:A", 24)
            sheet.set_column("B:C", 16)
            sheet.set_column("D:D", 30)
            sheet.set_column("E:K", 18)
            sheet.set_column("L:N", 18)
            sheet.write_string(0, 0, "TAJ Customer Statement", header)
            sheet.write_string(1, 0, "Company")
            sheet.write_string(1, 1, view["company_name"] or "", text)
            sheet.write_string(2, 0, "Customer")
            sheet.write_string(2, 1, view["customer_name"] or "", text)
            sheet.write_string(3, 0, "Period")
            sheet.write_string(
                3, 1, f"{view['period_start']} - {view['period_end']}", text,
            )

            sheet.write_string(4, 0, "Draft reference" if view["is_draft"] else "Statement reference")
            sheet.write_string(4, 1, view["reference"], text)
            sheet.write_string(5, 0, "Generated")
            sheet.write_string(5, 1, view["generated_on"], text)
            if view.get("is_currency_filtered"):
                sheet.write_string(6, 0, "Currency scope", header)
                sheet.write_string(
                    6, 1,
                    f"{view['currency_scope']}. Other currencies are excluded from balances and totals.",
                    text,
                )

            row = 7
            sheet.write_string(row, 0, "Currency Positions", header)
            row += 1
            position_headers = [
                "Currency", "Opening", "Debits", "Credits", "Allocation Effect",
                "Outstanding", "Due Today", "Gross Overdue",
                "Genuine Unapplied Credit", "Pending FX Clearing", "Net Balance Due",
            ]
            for col, label in enumerate(position_headers):
                sheet.write_string(row, col, label, header)
            row += 1
            for position in view["currency_positions"]:
                sheet.write_string(row, 0, position["currency"] or "", text)
                for col, key in enumerate((
                    "opening", "debits", "credits", "allocation_effect",
                    "outstanding", "due_today", "gross_overdue",
                    "genuine_unapplied_credit", "pending_fx_clearing", "closing",
                ), start=1):
                    sheet.write_number(
                        row, col, position[key], money_formats[position["currency_id"]],
                    )
                row += 1

            row += 1
            sheet.write_string(row, 0, "Transactions", header)
            row += 1
            for col, label in enumerate(TRANSACTION_HEADERS):
                sheet.write_string(row, col, label, header)
            row += 1

            for txn in view["rows"]:
                components = txn["components"]
                shipments = txn["shipments"] or [self._blank_shipment()]
                running = ", ".join(
                    f"{pos['currency']} {pos['amount_text']}"
                    for pos in txn.get("running_positions", [])
                )
                span = max(len(components), len(shipments), 1)
                for index in range(span):
                    component = components[index] if index < len(components) else None
                    shipment = (
                        shipments[index]
                        if index < len(shipments)
                        else self._blank_shipment()
                    )
                    if index == 0:
                        # Same as the PDF: reference, document type and, when it differs, the posting date.
                        document = [txn["reference"] or "", txn["label"] or ""]
                        if txn["date"] != txn["invoice_date"]:
                            document.append(f"Posted {txn['date']}")
                        sheet.write_string(row, 0, "\n".join(document), document_text)
                        sheet.write_string(row, 1, txn["invoice_date"] or "", text)
                        sheet.write_string(row, 13, running, text)
                    if component:
                        sheet.write_string(row, 2, component.get("maturity") or "", text)
                        sheet.write_string(row, 10, component.get("currency") or "", text)
                        for col, field in ((11, "debit"), (12, "credit")):
                            if component[field]:
                                sheet.write_number(
                                    row, col, component[field], money_formats[component["currency_id"]],
                                )
                    for col, (field, _label) in enumerate(SHIPMENT_COLUMNS, start=3):
                        sheet.write_string(row, col, shipment.get(field) or "", text)
                    row += 1
                # Installment, settlement and excluded-amount notes sit under the document, as in the PDF.
                for note in self._notes(txn):
                    sheet.write_string(row, 0, note, text)
                    row += 1

    def _write_currency_sheet(self, workbook, view, header, text, document_text):
        """One statement for one currency: cards, Opening row, transactions, totals row.

        Reads the same view as the preview and PDF, so rows and totals are identical.
        """
        position = view["position"]
        decimals = self.env["res.currency"].browse(position["currency_id"]).decimal_places
        number_format = "#,##0" + ("." + "0" * decimals if decimals else "")
        money = workbook.add_format({"num_format": number_format})
        total_label = workbook.add_format({"bold": True, "top": 1})
        total_money = workbook.add_format({"num_format": number_format, "bold": True, "top": 1})
        sheet = workbook.add_worksheet("Customer Statement")
        sheet.set_column("A:A", 24)
        sheet.set_column("B:C", 14)
        sheet.set_column("D:D", 28)
        sheet.set_column("E:J", 16)
        sheet.set_column("K:M", 18)
        sheet.write_string(0, 0, "TAJ Customer Statement", header)
        sheet.write_string(1, 0, "Company")
        sheet.write_string(1, 1, view["company_name"] or "", text)
        sheet.write_string(2, 0, "Customer")
        sheet.write_string(2, 1, view["customer_name"] or "", text)
        sheet.write_string(3, 0, "Period")
        sheet.write_string(3, 1, f"{view['period_start']} - {view['period_end']}", text)
        sheet.write_string(4, 0, "Draft reference" if view["is_draft"] else "Statement reference")
        sheet.write_string(4, 1, view["reference"], text)
        sheet.write_string(5, 0, "Generated")
        sheet.write_string(5, 1, view["generated_on"], text)
        sheet.write_string(6, 0, "Currency scope", header)
        sheet.write_string(
            6, 1, f"{view['currency_scope']}. Other currencies are excluded from balances and totals.", text,
        )
        cards = [("Opening", "opening"), ("Total Debit", "debits"), ("Total Credit", "credits")]
        if view.get("has_settlement_effect"):
            cards.append(("Settlement Effect", "allocation_effect"))
        cards += [("Total Balance Due", "closing"), ("Total Overdue", "gross_overdue")]
        for col, (label, key) in enumerate(cards):
            sheet.write_string(8, col, label, header)
            sheet.write_number(9, col, position[key], money)

        row = 11
        sheet.write_string(row, 0, "Transactions", header)
        row += 1
        for col, label in enumerate(CURRENCY_TRANSACTION_HEADERS):
            sheet.write_string(row, col, label, header)
        row += 1
        sheet.write_string(row, 0, "Opening", header)
        sheet.write_number(row, 12, position["opening"], money)
        row += 1
        for txn in view["rows"]:
            components = txn["components"]
            shipments = txn["shipments"] or [self._blank_shipment()]
            for index in range(max(len(components), len(shipments), 1)):
                component = components[index] if index < len(components) else None
                shipment = shipments[index] if index < len(shipments) else self._blank_shipment()
                if index == 0:
                    document = [txn["reference"] or "", txn["label"] or ""]
                    if txn["date"] != txn["invoice_date"]:
                        document.append(f"Posted {txn['date']}")
                    sheet.write_string(row, 0, "\n".join(document), document_text)
                    sheet.write_string(row, 1, txn["invoice_date"] or "", text)
                    sheet.write_number(row, 12, txn["balance"], money)
                if component:
                    sheet.write_string(row, 2, component.get("maturity") or "", text)
                    for col, field in ((10, "debit"), (11, "credit")):
                        if component[field]:
                            sheet.write_number(row, col, component[field], money)
                for col, (field, _label) in enumerate(SHIPMENT_COLUMNS, start=3):
                    sheet.write_string(row, col, shipment.get(field) or "", text)
                row += 1
            for note in self._notes(txn):
                sheet.write_string(row, 0, note, text)
                row += 1
        if not view["rows"]:
            sheet.write_string(row, 0, "No transactions in this period.", text)
            row += 1
        sheet.write_string(row, 0, "Totals", total_label)
        for col in range(1, 10):
            sheet.write_blank(row, col, None, total_label)
        sheet.write_number(row, 10, position["debits"], total_money)
        sheet.write_number(row, 11, position["credits"], total_money)
        sheet.write_number(row, 12, position["closing"], total_money)

    @staticmethod
    def _blank_shipment():
        return {field: "" for field, _label in SHIPMENT_COLUMNS}

    @staticmethod
    def _notes(txn):
        notes = list(txn.get("installment_notes") or [])
        settlements = [app["note"] for app in txn.get("applications") or [] if app.get("note")]
        if settlements:
            notes.append("Settlement: " + " | ".join(settlements))
        if txn.get("excluded_note"):
            notes.append(txn["excluded_note"])
        return notes


class ReportTajStatementIssueXlsx(models.AbstractModel):
    _name = "report.taj_customer_statement.report_statement_issue_xlsx"
    _inherit = "report.taj_customer_statement.report_customer_statement_xlsx"
    _description = "Issued Customer Statement XLSX"
