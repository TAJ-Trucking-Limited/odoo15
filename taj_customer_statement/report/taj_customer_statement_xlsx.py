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
LEAD_HEADERS = ["Document", "Invoice Date", "Due Date"] + [label for _key, label in SHIPMENT_COLUMNS]
# Unified summary: one row per currency, as in the preview and PDF.
SUMMARY_COLUMNS = (
    ("Opening", "opening"), ("Total Debit", "debits"), ("Total Credit", "credits"),
    ("Settlement Effect", "allocation_effect"), ("Total Balance Due", "closing"),
    ("Total Overdue", "gross_overdue"),
)


class ReportTajCustomerStatementXlsx(models.AbstractModel):
    _name = "report.taj_customer_statement.report_customer_statement_xlsx"
    _inherit = "report.report_xlsx.abstract"
    _description = "TAJ Customer Statement XLSX"

    def generate_xlsx_report(self, workbook, data, records):
        styles = {
            "header": workbook.add_format({"bold": True}),
            "text": workbook.add_format({"num_format": "@"}),
            "document": workbook.add_format({"num_format": "@", "text_wrap": True, "valign": "top"}),
            "total": workbook.add_format({"bold": True, "top": 1}),
        }
        money = {}

        def money_format(currency_id, total=False):
            """One cached number format per currency precision, plain or for the totals row."""
            if (currency_id, total) not in money:
                decimals = self.env["res.currency"].browse(currency_id).decimal_places
                number_format = "#,##0" + ("." + "0" * decimals if decimals else "")
                money[currency_id, total] = workbook.add_format(
                    {"num_format": number_format, "bold": True, "top": 1} if total else {"num_format": number_format},
                )
            return money[currency_id, total]

        for record in records:
            view = record._presentation_for_render()
            sheet = workbook.add_worksheet("Customer Statement")
            self._write_header(sheet, view, styles)
            if view.get("layout") == "currency":
                self._write_currency_sheet(sheet, view, styles, money_format)
            else:
                self._write_unified_sheet(sheet, view, styles, money_format)

    @staticmethod
    def _write_header(sheet, view, styles):
        text = styles["text"]
        sheet.write_string(0, 0, "TAJ Customer Statement", styles["header"])
        for row, (label, value) in enumerate((
            ("Company", view["company_name"] or ""),
            ("Customer", view["customer_name"] or ""),
            ("Period", f"{view['period_start']} - {view['period_end']}"),
            ("Draft reference" if view["is_draft"] else "Statement reference", view["reference"]),
            ("Generated", view["generated_on"]),
        ), start=1):
            sheet.write_string(row, 0, label)
            sheet.write_string(row, 1, value, text)
        if view.get("currency_scope_code"):
            sheet.write_string(6, 0, "Currency", styles["header"])
            sheet.write_string(6, 1, view["currency_scope_code"], text)

    def _write_unified_sheet(self, sheet, view, styles, money_format):
        header, text = styles["header"], styles["text"]
        sheet.set_column("A:A", 24)
        sheet.set_column("B:C", 16)
        sheet.set_column("D:D", 30)
        sheet.set_column("E:N", 18)
        row = 7
        sheet.write_string(row, 0, "Summary by Currency", header)
        row += 1
        for col, label in enumerate(["Currency"] + [label for label, _key in SUMMARY_COLUMNS]):
            sheet.write_string(row, col, label, header)
        row += 1
        for position in view["currency_positions"]:
            sheet.write_string(row, 0, position["currency"] or "", text)
            for col, (_label, key) in enumerate(SUMMARY_COLUMNS, start=1):
                sheet.write_number(row, col, position[key], money_format(position["currency_id"]))
            row += 1

        row += 1
        sheet.write_string(row, 0, "Transactions", header)
        row += 1
        for col, label in enumerate(LEAD_HEADERS + ["Currency", "Debit", "Credit", "Balance"]):
            sheet.write_string(row, col, label, header)
        row += 1
        for txn in view["rows"]:
            running = ", ".join(f"{pos['currency']} {pos['amount_text']}" for pos in txn["running_positions"])
            sheet.write_string(row, 13, running, text)
            row = self._write_transaction(sheet, row, txn, styles, money_format, currency_column=True)

    def _write_currency_sheet(self, sheet, view, styles, money_format):
        """One statement for one currency: cards, Opening row, transactions, totals row.

        Reads the same view as the preview and PDF, so rows and totals are identical.
        """
        header, text = styles["header"], styles["text"]
        position = view["position"]
        money = money_format(position["currency_id"])
        total_money = money_format(position["currency_id"], total=True)
        sheet.set_column("A:A", 24)
        sheet.set_column("B:C", 14)
        sheet.set_column("D:D", 28)
        sheet.set_column("E:J", 16)
        sheet.set_column("K:M", 18)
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
        for col, label in enumerate(LEAD_HEADERS + ["Debit", "Credit", "Balance"]):
            sheet.write_string(row, col, label, header)
        row += 1
        sheet.write_string(row, 0, "Opening", header)
        sheet.write_number(row, 12, position["opening"], money)
        row += 1
        for txn in view["rows"]:
            sheet.write_number(row, 12, txn["balance"], money)
            row = self._write_transaction(sheet, row, txn, styles, money_format, currency_column=False)
        if not view["rows"]:
            sheet.write_string(row, 0, "No transactions in this period.", text)
            row += 1
        sheet.write_string(row, 0, "Totals", styles["total"])
        for col in range(1, 10):
            sheet.write_blank(row, col, None, styles["total"])
        sheet.write_number(row, 10, position["debits"], total_money)
        sheet.write_number(row, 11, position["credits"], total_money)
        sheet.write_number(row, 12, position["closing"], total_money)

    @staticmethod
    def _write_transaction(sheet, row, txn, styles, money_format, currency_column):
        """Write one document: a line per component or shipment, then its notes, as in the PDF.

        Columns A to J are shared; the Currency column (K), when present, moves Debit and
        Credit one column right. The caller writes the balance cell. Returns the next free row.
        """
        text = styles["text"]
        debit_col = 11 if currency_column else 10
        components = txn["components"]
        shipments = txn["shipments"] or [{}]
        for index in range(max(len(components), len(shipments), 1)):
            component = components[index] if index < len(components) else None
            shipment = shipments[index] if index < len(shipments) else {}
            if index == 0:
                # Reference, document type and, when it differs, the posting date.
                document = [txn["reference"] or "", txn["label"] or ""]
                if txn["date"] != txn["invoice_date"]:
                    document.append(f"Posted {txn['date']}")
                sheet.write_string(row, 0, "\n".join(document), styles["document"])
                sheet.write_string(row, 1, txn["invoice_date"] or "", text)
            if component:
                sheet.write_string(row, 2, component.get("maturity") or "", text)
                if currency_column:
                    sheet.write_string(row, 10, component.get("currency") or "", text)
                for col, field in ((debit_col, "debit"), (debit_col + 1, "credit")):
                    if component[field]:
                        sheet.write_number(row, col, component[field], money_format(component["currency_id"]))
            for col, (field, _label) in enumerate(SHIPMENT_COLUMNS, start=3):
                sheet.write_string(row, col, shipment.get(field) or "", text)
            row += 1
        notes = list(txn["installment_notes"])
        settlements = [app["note"] for app in txn["applications"] if app["note"]]
        if settlements:
            notes.append("Settlement: " + " | ".join(settlements))
        for note in notes:
            sheet.write_string(row, 0, note, text)
            row += 1
        return row


class ReportTajStatementIssueXlsx(models.AbstractModel):
    _name = "report.taj_customer_statement.report_statement_issue_xlsx"
    _inherit = "report.taj_customer_statement.report_customer_statement_xlsx"
    _description = "Issued Customer Statement XLSX"
