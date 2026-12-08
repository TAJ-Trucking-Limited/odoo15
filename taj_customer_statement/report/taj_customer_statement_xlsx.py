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


class ReportTajCustomerStatementXlsx(models.AbstractModel):
    _name = "report.taj_customer_statement.report_customer_statement_xlsx"
    _inherit = "report.report_xlsx.abstract"
    _description = "TAJ Customer Statement XLSX"

    def generate_xlsx_report(self, workbook, data, wizards):
        header = workbook.add_format({"bold": True})
        text = workbook.add_format({"num_format": "@"})
        money_formats = {}
        for wizard in wizards:
            view = wizard._presentation_for_render()
            currency_ids = [position["currency_id"] for position in view["currency_positions"]]
            for currency in self.env["res.currency"].browse(currency_ids):
                if currency.id not in money_formats:
                    decimals = currency.decimal_places
                    number_format = "#,##0" + ("." + "0" * decimals if decimals else "")
                    money_formats[currency.id] = workbook.add_format({"num_format": number_format})
            sheet = workbook.add_worksheet("Customer Statement")
            sheet.set_column("A:A", 13)
            sheet.set_column("B:D", 21)
            sheet.set_column("E:E", 17)
            sheet.set_column("F:F", 52)
            sheet.set_column("G:R", 20)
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
            txn_headers = [
                "Accounting Date", "Document", "Type", "Currency", "Native Amount",
                "Applied", "Due Date", "Balance",
            ] + [label for _key, label in SHIPMENT_COLUMNS] + ["Invoice Date", "Debit", "Credit"]
            for col, label in enumerate(txn_headers):
                sheet.write_string(row, col, label, header)
            row += 1

            for txn in view["rows"]:
                components = txn["components"]
                shipments = txn["shipments"] or [self._blank_shipment()]
                applications = txn["applications"]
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
                        sheet.write_string(row, 0, txn["date"] or "", text)
                        sheet.write_string(row, 1, txn["reference"] or "", text)
                        sheet.write_string(row, 2, txn["label"] or "", text)
                        sheet.write_string(
                            row, 5, self._applications_text(applications), text,
                        )
                        sheet.write_string(row, 7, running, text)
                        sheet.write_string(row, 15, txn["invoice_date"], text)
                    if component:
                        sheet.write_string(row, 3, component.get("currency") or "", text)
                        sheet.write_number(
                            row, 4, component["amount"], money_formats[component["currency_id"]],
                        )
                        sheet.write_string(row, 6, component.get("maturity") or "", text)
                        for col, field in ((16, "debit"), (17, "credit")):
                            if component[field]:
                                sheet.write_number(
                                    row, col, component[field], money_formats[component["currency_id"]],
                                )
                    for col, (field, _label) in enumerate(SHIPMENT_COLUMNS, start=8):
                        sheet.write_string(row, col, shipment.get(field) or "", text)
                    row += 1

    @staticmethod
    def _blank_shipment():
        return {field: "" for field, _label in SHIPMENT_COLUMNS}

    @staticmethod
    def _applications_text(applications):
        return " | ".join(
            app["note"] for app in applications if app.get("note")
        )


class ReportTajStatementIssueXlsx(models.AbstractModel):
    _name = "report.taj_customer_statement.report_statement_issue_xlsx"
    _inherit = "report.taj_customer_statement.report_customer_statement_xlsx"
    _description = "Issued Customer Statement XLSX"
