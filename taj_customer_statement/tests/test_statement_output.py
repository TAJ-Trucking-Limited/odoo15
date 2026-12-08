# -*- coding: utf-8 -*-
from datetime import date
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
import zipfile
from lxml import etree, html as lxml_html
import re

from odoo import Command
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged
from odoo.tests.common import new_test_user


@tagged("post_install", "-at_install")
class TestCustomerStatementOutput(TransactionCase):
    """Deliverable 2 output mapping, shipment enrichment, and export gates."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tzs = cls.env.ref("base.TZS")
        cls.usd = cls.env.ref("base.USD")
        cls.tzs.active = True
        cls.usd.active = True
        cls.company = cls.env["res.company"].create({
            "name": "TAJ statement output fixture",
            "currency_id": cls.tzs.id,
        })
        # These tests cover the unified statement. Per-currency mode, now the
        # default, is covered in test_statement_per_currency.
        cls.env["taj.statement.settings"]._get_for_company(cls.company).statement_mode = "unified"
        cls.env = cls.env(context={**cls.env.context, "allowed_company_ids": [cls.company.id]})
        cls.receivable, cls.offset = cls.env["account.account"].create([
            {
                "name": "Output fixture receivable", "code": "121100", "reconcile": True,
                "account_type": "asset_receivable", "company_ids": [Command.set(cls.company.ids)],
            },
            {
                "name": "Output fixture offset", "code": "400100",
                "account_type": "income", "company_ids": [Command.set(cls.company.ids)],
            },
        ])
        cls.journal = cls.env["account.journal"].create({
            "name": "Output fixture journal", "code": "OUT", "type": "general",
            "company_id": cls.company.id,
        })
        cls.customer = cls.env["res.partner"].create({
            "name": "Output fixture customer", "is_company": True,
        })
        cls.service = cls.env["taj.customer.statement.service"]
        cls.presentation = cls.env["taj.customer.statement.presentation"]

    def _post(self, day, currency, amounts, partner=None):
        partner = partner or self.customer
        line_vals = [
            Command.create({
                "name": "Fixture installment", "account_id": self.receivable.id,
                "partner_id": partner.id, "currency_id": currency.id,
                "balance": balance, "amount_currency": native, "date_maturity": maturity,
            })
            for balance, native, maturity in amounts
        ]
        line_vals.append(Command.create({
            "name": "Fixture offset", "account_id": self.offset.id, "currency_id": currency.id,
            "balance": -sum(row[0] for row in amounts),
            "amount_currency": -sum(row[1] for row in amounts),
        }))
        move = self.env["account.move"].create({
            "journal_id": self.journal.id, "date": day, "line_ids": line_vals,
        })
        move.action_post()
        return move.line_ids.filtered(lambda line: line.account_id == self.receivable)

    def _partial(self, debit, credit, book_amount, debit_native, credit_native, fx=None):
        return self.env["account.partial.reconcile"].create({
            "debit_move_id": debit.id, "credit_move_id": credit.id, "amount": book_amount,
            "debit_amount_currency": debit_native, "credit_amount_currency": credit_native,
            "exchange_move_id": fx.move_id.id if fx else False,
        })

    def _april_fixture(self):
        first, second = self._post(date(2025, 9, 2), self.usd, [
            (1_875_000, 750, date(2025, 10, 2)),
            (625_000, 250, date(2026, 5, 17)),
        ])
        for day, paid, allocated, dollars in (
            (17, 1_300_000, 1_250_000, 500),
            (20, 650_000, 625_000, 250),
        ):
            receipt_date = date(2026, 4, day)
            receipt = self._post(receipt_date, self.tzs, [(-paid, -paid, receipt_date)])
            gain = paid - allocated
            fx = self._post(date(2026, 4, 30), self.tzs, [(gain, gain, False)])
            self._partial(first, receipt, allocated, dollars, allocated, fx)
            self._partial(fx, receipt, gain, gain, gain)
        return second

    def _generate(self, end=date(2026, 4, 30), customer=None, start="2026-04-01"):
        return self.service.generate(
            self.company.id, (customer or self.customer).id, start, end,
        )

    def _present(self, statement):
        return self.presentation._present(
            statement,
            company_name=self.company.name,
            customer_name=self.customer.name,
        )

    def _with_shipments(self, shipments_by_move):
        """Attach fixture shipments to documents, as invoice enrichment would."""
        collect = type(self.presentation)._collect_documents

        def collect_with_shipments(presenter, statement):
            documents = collect(presenter, statement)
            for move_id, shipments in shipments_by_move.items():
                documents[move_id]["shipments"] = shipments
            return documents

        return patch.object(type(self.presentation), "_collect_documents", collect_with_shipments)

    def _wizard(self, end=date(2026, 4, 30)):
        return self.env["taj.customer.statement.wizard"].create({
            "company_id": self.company.id,
            "partner_id": self.customer.id,
            "period_start": "2026-04-01",
            "period_end": end,
        })

    def test_april_presentation_shows_receipt_and_applied_invoice_currency(self):
        self._april_fixture()
        view = self._present(self._generate())
        self.assertNotIn("warnings", view)
        usd = next(pos for pos in view["currency_positions"] if pos["currency"] == "USD")
        self.assertEqual(usd["closing"], 250)
        self.assertEqual(usd["gross_overdue"], 0)

        receipts = [row for row in view["rows"] if row["label"] == "Receipt"]
        self.assertEqual(len(receipts), 2)
        first = next(row for row in receipts if any(
            component["currency"] == "TZS" and component["amount"] == -1_300_000
            for component in row["components"]
        ))
        self.assertEqual(len(first["components"]), 1)
        settle = next(
            app for app in first["applications"]
            if not app["is_fx_clearing"] and app["invoice_amount"] == 500
        )
        self.assertEqual(settle["receipt_currency"], "TZS")
        self.assertEqual(settle["receipt_amount"], 1_250_000)
        self.assertEqual(settle["invoice_currency"], "USD")
        self.assertEqual(settle["invoice_amount"], 500)
        self.assertIn("USD", settle["note"])
        self.assertIn("500", settle["note"])

        fx_rows = [row for row in view["rows"] if row["label"] == "Exchange Adjustment"]
        self.assertEqual(len(fx_rows), 2)

    def test_same_currency_debit_and_credit_are_not_netted(self):
        lines = self._post(date(2026, 4, 14), self.tzs, [
            (100, 100, date(2026, 5, 1)),
            (-30, -30, False),
        ])
        statement = self._generate()
        view = self._present(statement)
        row = next(row for row in view["rows"] if row["move_id"] == lines.move_id.id)
        self.assertEqual(
            sorted((component["debit"], component["credit"]) for component in row["components"]),
            [(0, 30), (100, 0)],
        )
        tzs = next(pos for pos in statement["currency_positions"] if pos["currency"] == "TZS")
        self.assertEqual((tzs["debits"], tzs["credits"]), (100, 30))

    def test_mixed_currency_components_stay_separate(self):
        self._post(date(2026, 4, 10), self.usd, [(250_000, 100, date(2026, 5, 1))])
        self._post(date(2026, 4, 10), self.tzs, [(50_000, 50_000, date(2026, 5, 1))])
        # Force both currencies onto one move by posting a multi-currency entry.
        move = self.env["account.move"].create({
            "journal_id": self.journal.id,
            "date": date(2026, 4, 12),
            "line_ids": [
                Command.create({
                    "name": "USD component", "account_id": self.receivable.id,
                    "partner_id": self.customer.id, "currency_id": self.usd.id,
                    "balance": 250_000, "amount_currency": 100,
                    "date_maturity": date(2026, 5, 1),
                }),
                Command.create({
                    "name": "TZS component", "account_id": self.receivable.id,
                    "partner_id": self.customer.id, "currency_id": self.tzs.id,
                    "balance": 50_000, "amount_currency": 50_000,
                    "date_maturity": date(2026, 5, 1),
                }),
                Command.create({
                    "name": "Offset", "account_id": self.offset.id,
                    "currency_id": self.tzs.id,
                    "balance": -300_000, "amount_currency": -300_000,
                }),
            ],
        })
        move.action_post()
        view = self._present(self._generate())
        mixed = next(row for row in view["rows"] if row["move_id"] == move.id)
        currencies = {component["currency"] for component in mixed["components"]}
        self.assertEqual(currencies, {"USD", "TZS"})
        amounts = {
            component["currency"]: component["amount"]
            for component in mixed["components"]
        }
        self.assertEqual(amounts["USD"], 100)
        self.assertEqual(amounts["TZS"], 50_000)
        # Never collapse mixed currencies into one summed native amount.
        self.assertIsNone(mixed.get("amount"))

    def _as_invoice(self, move):
        """Label a fixture move as a customer invoice when the service builds the statement."""
        generate = type(self.service).generate

        def generate_with_invoice(service, *args, **kwargs):
            statement = generate(service, *args, **kwargs)
            for txn in statement["transactions"]:
                if txn["move_id"] == move.id:
                    txn["kind"] = "out_invoice"
            return statement

        return patch.object(type(self.service), "generate", generate_with_invoice)

    def _xlsx_rows(self, wizard):
        """Return the worksheet as a list of {column letter: value} rows."""
        from xlsxwriter.workbook import Workbook
        buffer = BytesIO()
        workbook = Workbook(buffer, {"in_memory": True})
        self.env["report.taj_customer_statement.report_customer_statement_xlsx"].generate_xlsx_report(
            workbook, None, wizard,
        )
        workbook.close()
        with zipfile.ZipFile(BytesIO(buffer.getvalue())) as archive:
            shared = etree.fromstring(archive.read("xl/sharedStrings.xml"))
            sheet = etree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        main = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
        strings = ["".join(item.itertext()) for item in shared.findall(f"{main}si")]
        rows = []
        for xml_row in sheet.iter(f"{main}row"):
            cells = {}
            for cell in xml_row.findall(f"{main}c"):
                value = cell.find(f"{main}v")
                if value is None:
                    continue
                column = re.match(r"[A-Z]+", cell.get("r")).group()
                cells[column] = strings[int(value.text)] if cell.get("t") == "s" else float(value.text)
            rows.append(cells)
        return rows

    def test_same_currency_installments_merge_into_one_component_with_a_note(self):
        move = self._post(date(2026, 4, 10), self.usd, [
            (250_000, 100, date(2026, 5, 15)),
            (375_000, 150, date(2026, 4, 15)),
        ]).move_id
        note = "2 installments: 2026-04-15 USD 150.00; 2026-05-15 USD 100.00"
        with self._as_invoice(move):
            statement = self._generate()
            view = self._present(statement)
            usd_view = self.presentation._present(statement, currency_id=self.usd.id)
            wizard = self._wizard()
            wizard.action_generate()
            pdf_action = self.env.ref("taj_customer_statement.action_report_taj_customer_statement_pdf")
            pdf_html, _kind = self.env["ir.actions.report"]._render_qweb_html(pdf_action.report_name, wizard.ids)
            xlsx_rows = self._xlsx_rows(wizard)
        for shown in (view, usd_view):
            row = next(row for row in shown["rows"] if row["move_id"] == move.id)
            self.assertEqual(len(row["components"]), 1)
            component = row["components"][0]
            self.assertEqual(component["currency"], "USD")
            self.assertEqual(component["amount"], 250)
            self.assertEqual((component["debit"], component["credit"]), (250, 0))
            self.assertEqual(component["maturity"], "2026-04-15")
            self.assertEqual(row["installment_notes"], [note])
        # Totals, aging and the running balance come from the service and do not change.
        position = next(pos for pos in view["currency_positions"] if pos["currency"] == "USD")
        service_position = next(pos for pos in statement["currency_positions"] if pos["currency"] == "USD")
        for field in ("debits", "gross_overdue", "closing"):
            self.assertEqual(position[field], service_position[field])
        self.assertEqual((position["debits"], position["closing"], position["gross_overdue"]), (250, 250, 150))
        row = next(row for row in view["rows"] if row["move_id"] == move.id)
        self.assertEqual([pos["amount"] for pos in row["running_positions"]], [250])
        self.assertIn(note, wizard.preview_html)
        self.assertNotIn("Multiple installments", wizard.preview_html)
        self.assertIn(note.encode(), pdf_html)
        self.assertIn(note, [cell for xlsx_row in xlsx_rows for cell in xlsx_row.values()])

    def test_invoice_with_mixed_currencies_keeps_separate_components(self):
        move = self.env["account.move"].create({
            "journal_id": self.journal.id,
            "date": date(2026, 4, 12),
            "line_ids": [
                Command.create({
                    "name": "USD first", "account_id": self.receivable.id,
                    "partner_id": self.customer.id, "currency_id": self.usd.id,
                    "balance": 250_000, "amount_currency": 100, "date_maturity": date(2026, 5, 1),
                }),
                Command.create({
                    "name": "USD second", "account_id": self.receivable.id,
                    "partner_id": self.customer.id, "currency_id": self.usd.id,
                    "balance": 375_000, "amount_currency": 150, "date_maturity": date(2026, 6, 1),
                }),
                Command.create({
                    "name": "TZS", "account_id": self.receivable.id,
                    "partner_id": self.customer.id, "currency_id": self.tzs.id,
                    "balance": 50_000, "amount_currency": 50_000, "date_maturity": date(2026, 5, 20),
                }),
                Command.create({
                    "name": "Offset", "account_id": self.offset.id, "currency_id": self.tzs.id,
                    "balance": -675_000, "amount_currency": -675_000,
                }),
            ],
        })
        move.action_post()
        with self._as_invoice(move):
            view = self._present(self._generate())
        row = next(row for row in view["rows"] if row["move_id"] == move.id)
        by_currency = {component["currency"]: component for component in row["components"]}
        self.assertEqual(len(row["components"]), 2)
        self.assertEqual((by_currency["USD"]["amount"], by_currency["USD"]["maturity"]), (250, "2026-05-01"))
        self.assertEqual((by_currency["TZS"]["amount"], by_currency["TZS"]["maturity"]), (50_000, "2026-05-20"))
        self.assertEqual(by_currency["TZS"]["installment_note"], "")
        self.assertEqual(row["installment_notes"], [
            "2 installments: 2026-05-01 USD 100.00; 2026-06-01 USD 150.00",
        ])

    def test_xlsx_transaction_headers_follow_the_preview_table(self):
        self._april_fixture()
        wizard = self._wizard()
        wizard.action_generate()
        table = lxml_html.fromstring(wizard.preview_html).xpath(
            '//table[contains(@class, "taj-statement-transactions")]',
        )[0]
        preview_headers = [header.text_content().strip() for header in table.xpath(".//thead//th")]
        rows = self._xlsx_rows(wizard)
        title = next(index for index, cells in enumerate(rows) if cells.get("A") == "Transactions")
        self.assertEqual(list(rows[title + 1].values()), preview_headers)
        self.assertEqual(preview_headers[:3], ["Document", "Invoice Date", "Due Date"])
        self.assertEqual(preview_headers[-4:], ["Currency", "Debit", "Credit", "Balance"])

    def test_multiple_shipments_associated_with_one_document_row(self):
        lines = self._post(date(2026, 4, 8), self.usd, [
            (625_000, 250, date(2026, 5, 17)),
        ])
        move_id = lines.move_id.id
        shipments = [
            {
                "trip_details": "Dar to Nairobi",
                "bill_of_lading": "BOL-A",
                "file_no": "FILE-A",
                "trip_type": "Import",
                "truck": "T123 ABC",
                "container_number": "CONT-A",
                "consignee": "Consignee A",
            },
            {
                "trip_details": "Nairobi to Kampala",
                "bill_of_lading": "BOL-B",
                "file_no": "FILE-B",
                "trip_type": "Export",
                "truck": "T456 DEF",
                "container_number": "CONT-B",
                "consignee": "Consignee B",
            },
        ]
        with self._with_shipments({move_id: shipments}):
            view = self._present(self._generate())
        row = next(item for item in view["rows"] if item["move_id"] == move_id)
        self.assertEqual(len(row["shipments"]), 2)
        self.assertEqual(row["shipments"][0]["container_number"], "CONT-A")
        self.assertEqual(row["shipments"][1]["bill_of_lading"], "BOL-B")
        self.assertEqual(row["shipments"][1]["file_no"], "FILE-B")
        markup = self.env["ir.qweb"]._render("taj_customer_statement.statement_body", {"doc": view})
        table = lxml_html.fromstring(markup).xpath(
            "//table[thead/tr/th[normalize-space(.) = 'Document']]"
        )[0]
        self.assertEqual([cell.text_content().strip() for cell in table.xpath("./thead/tr/th")], [
            "Document", "Invoice Date", "Due Date", "Trip Details", "Bill of Lading",
            "File No.", "Trip Type", "Truck", "Container Number", "Consignee",
            "Currency", "Debit", "Credit", "Balance",
        ])
        rows = table.xpath("./tbody/tr")
        first = [cell.text_content().strip() for cell in rows[0]]
        second = [cell.text_content().strip() for cell in rows[1]]
        self.assertEqual(first[3:10], [
            "Dar to Nairobi", "BOL-A", "FILE-A", "Import", "T123 ABC", "CONT-A", "Consignee A",
        ])
        self.assertEqual(second[1:8], [
            "Nairobi to Kampala", "BOL-B", "FILE-B", "Export", "T456 DEF", "CONT-B", "Consignee B",
        ])
        self.assertEqual(first[11], "250.00")
        self.assertEqual(second[8], "")
        self.assertEqual(row["invoice_date"], "2026-04-08")

    def test_missing_shipment_fields_are_blank(self):
        lines = self._post(date(2026, 4, 9), self.tzs, [(100, 100, False)])
        move_id = lines.move_id.id
        with self._with_shipments({move_id: [{
            "trip_details": "",
            "bill_of_lading": "",
            "file_no": "ONLY-FILE",
            "trip_type": "",
            "truck": "",
            "container_number": "",
            "consignee": "",
        }]}):
            view = self._present(self._generate())
        row = next(item for item in view["rows"] if item["move_id"] == move_id)
        shipment = row["shipments"][0]
        self.assertEqual(shipment["file_no"], "ONLY-FILE")
        for field in (
            "trip_details", "bill_of_lading", "trip_type",
            "truck", "container_number", "consignee",
        ):
            self.assertEqual(shipment[field], "")

    def test_mapper_keeps_linked_sales_and_original_trucks_separate(self):
        def record(**fields):
            return SimpleNamespace(has_access=lambda operation: True, **fields)

        def sale(number, name, plate):
            vehicle = record(license_plate=plate)
            trip = record(initial_vehicle_id=vehicle)
            return record(
                id=number, company_id=self.company,
                order_partner_id=SimpleNamespace(commercial_partner_id=self.customer),
                name=name, bill_of_lading=f"BOL-{name}", consignee=f"Consignee {name}",
                container_num=f"CONT-{name}", transport_trip_ids=[trip],
                trip_type_id=record(display_name=f"Type {name}"),
                transport_file_line_ids=[record(file_id=record(display_name=f"FILE-{name}"))],
                vehicle_id=record(license_plate="replacement"),
            )

        line = record(
            name="Combined invoice line", sale_line_ids=[sale(1, "A", "A-100"), sale(2, "B", "B-200")],
            container_num="ambiguous invoice value",
        )
        shipments = [
            shipment for _key, shipment in self.presentation._shipments_from_line(
                line, self.company, self.customer,
            )
        ]
        self.assertEqual([
            (row["bill_of_lading"], row["file_no"], row["truck"], row["container_number"], row["consignee"])
            for row in shipments
        ], [
            ("BOL-A", "FILE-A", "A-100", "CONT-A", "Consignee A"),
            ("BOL-B", "FILE-B", "B-200", "CONT-B", "Consignee B"),
        ])

    def test_preview_renders_opening_without_period_transactions(self):
        self._post(date(2026, 3, 31), self.tzs, [(100, 100, date(2026, 5, 1))])
        wizard = self._wizard()
        preview_action = wizard.action_generate()
        self.assertIn("<table", wizard.preview_html)
        self.assertIn("Opening", wizard.preview_html)
        self.assertIn("100.0", wizard.preview_html)
        self.assertIn("No transactions", wizard.preview_html)
        menu_action = self.env.ref("taj_customer_statement.menu_customer_statement").action
        self.assertEqual(menu_action._name, "ir.actions.act_window")
        self.assertEqual(menu_action.target, "new")
        self.assertEqual(preview_action["target"], "new")
        self.assertEqual(preview_action["res_id"], wizard.id)

    def test_customer_layout(self):
        self._april_fixture()
        wizard = self._wizard()
        wizard.action_generate()
        self.assertIn("TAJ Customer Statement", wizard.preview_html)
        self.assertIn("Draft reference", wizard.preview_html)
        self.assertIn("Generated", wizard.preview_html)
        summary = lxml_html.fromstring(wizard.preview_html).xpath(
            "//h3[normalize-space(.) = 'Summary by Currency']/following-sibling::table[1]"
        )[0]
        self.assertEqual([cell.text_content().strip() for cell in summary.xpath("./thead/tr/th")], [
            "Currency", "Opening", "Total Debit", "Total Credit", "Settlement Effect",
            "Total Balance Due", "Total Overdue",
        ])
        usd = next(
            [cell.text_content().strip() for cell in row]
            for row in summary.xpath("./tbody/tr") if row[0].text_content().strip() == "USD"
        )
        self.assertEqual(usd, ["USD", "1,000.00", "0.00", "0.00", "-750.00", "250.00", "0.00"])
        self.assertEqual(wizard.preview_html.count("Summary by Currency"), 1)
        pdf_action = self.env.ref("taj_customer_statement.action_report_taj_customer_statement_pdf")
        self.assertEqual(pdf_action.paperformat_id.orientation, "Landscape")
        html, _kind = self.env["ir.actions.report"]._render_qweb_html(pdf_action.report_name, wizard.ids)
        self.assertIn(b'class="page"', html)
        self.assertIn(b'class="topage"', html)
        receipt = next(row for row in wizard._presentation_for_render()["rows"] if row["label"] == "Receipt")
        self.assertEqual(receipt["components"][0]["maturity"], "")
        self.assertEqual(receipt["components"][0]["credit"], 1_300_000)

    def test_pdf_header_shows_the_company_logo(self):
        self._april_fixture()
        wizard = self._wizard()
        wizard.action_generate()
        pdf_action = self.env.ref("taj_customer_statement.action_report_taj_customer_statement_pdf")
        reports = self.env["ir.actions.report"]
        # 1x1 transparent PNG standing in for the TAJ logo.
        png = (b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
               b"60e6kgAAAABJRU5ErkJggg==")
        company = wizard.company_id
        company.logo = png
        # Staging had a stale stored "uses default logo" flag; the logo must still print,
        # as it does on Odoo's invoice layout.
        self.env.flush_all()
        self.env.cr.execute("UPDATE res_company SET uses_default_logo = TRUE WHERE id = %s", [company.id])
        company.invalidate_recordset(["uses_default_logo"])
        self.assertTrue(company.uses_default_logo)
        html, _kind = reports._render_qweb_html(pdf_action.report_name, wizard.ids)
        header = lxml_html.fromstring(html).xpath("//table[hasclass('taj-statement-header')]")
        self.assertTrue(header, "the unified PDF uses the table header that wkhtmltopdf can lay out")
        logo = header[0].xpath(".//img/@src")
        self.assertEqual(len(logo), 1)
        self.assertTrue(logo[0].startswith("data:image/png;base64,"))
        # The company's report table style (borders) must not reach the header.
        self.assertIn("o_ignore_layout_styling", header[0].get("class"))
        # Without a company logo the header falls back to the company name.
        wizard.company_id.logo = False
        html, _kind = reports._render_qweb_html(pdf_action.report_name, wizard.ids)
        header = lxml_html.fromstring(html).xpath("//table[hasclass('taj-statement-header')]")[0]
        self.assertFalse(header.xpath(".//img"))
        self.assertIn(wizard.company_id.name, header.text_content())

    def test_credit_note_is_distinct_from_receipt(self):
        credit_lines = self._post(date(2026, 4, 15), self.tzs, [(-200, -200, False)])
        receipt = self._post(date(2026, 4, 16), self.tzs, [(-300, -300, False)])
        statement = self._generate()
        for row in statement["transactions"]:
            if row["move_id"] == credit_lines.move_id.id:
                row["kind"] = "out_refund"
        view = self._present(statement)
        refund_row = next(row for row in view["rows"] if row["move_id"] == credit_lines.move_id.id)
        receipt_row = next(row for row in view["rows"] if row["move_id"] == receipt.move_id.id)
        self.assertEqual(refund_row["label"], "Credit Note")
        self.assertEqual(receipt_row["label"], "Receipt")
        self.assertNotEqual(refund_row["label"], receipt_row["label"])

    def test_xlsx_literal_text_and_numeric_money(self):
        self._april_fixture()
        wizard = self._wizard()
        report = self.env["report.taj_customer_statement.report_customer_statement_xlsx"]
        workbook_buffer = BytesIO()
        from xlsxwriter.workbook import Workbook
        workbook = Workbook(workbook_buffer, {"in_memory": True})
        report.generate_xlsx_report(workbook, None, wizard)
        workbook.close()
        payload = workbook_buffer.getvalue()
        with zipfile.ZipFile(BytesIO(payload)) as archive:
            shared = archive.read("xl/sharedStrings.xml").decode("utf-8", "ignore")
            sheet = archive.read("xl/worksheets/sheet1.xml").decode("utf-8", "ignore")
        self.assertIn(self.customer.name, shared)
        self.assertIn("Receipt", shared)
        self.assertNotIn("Can issue", shared)
        self.assertNotIn("warnings", shared.lower())
        # Monetary cells must be numeric in the sheet XML, not shared-string text.
        self.assertRegex(sheet, r"<v>250(\.0+)?</v>")
        self.assertRegex(sheet, r"<v>-?1300000(\.0+)?</v>")

    def test_direct_pdf_and_xlsx_blocked_when_can_issue_false(self):
        other_customer = self.env["res.partner"].create({"name": "Different output customer"})
        invoice = self._post(date(2026, 4, 10), self.tzs, [(100, 100, False)])
        other_credit = self._post(
            date(2026, 4, 11), self.tzs, [(-100, -100, False)], other_customer,
        )
        self._partial(invoice, other_credit, 100, 100, 100)
        wizard = self._wizard()
        statement = wizard._generate_statement()
        self.assertFalse(statement["can_issue"])
        self._assert_report_access_denied(wizard, UserError)

    def test_report_renderers_reject_another_users_wizard_and_inactive_company(self):
        other_company = self.env.ref("base.main_company")
        accountant = new_test_user(
            self.env, login="taj-output-accountant",
            groups="account.group_account_readonly,taj_customer_statement.group_customer_statement",
            context={"no_reset_password": True}, company_id=self.company.id,
            company_ids=[Command.set((self.company | other_company).ids)],
        )
        admin_wizard = self._wizard()
        self._assert_report_access_denied(admin_wizard.with_user(accountant), AccessError)
        wizard = self.env["taj.customer.statement.wizard"].with_user(accountant).create({
            "company_id": self.company.id, "partner_id": self.customer.id,
            "period_start": "2026-04-01", "period_end": "2026-04-30",
        })
        inactive_wizard = wizard.with_context(allowed_company_ids=other_company.ids)
        with self.assertRaises(AccessError):
            inactive_wizard.check_access("read")
        self._assert_report_access_denied(inactive_wizard, AccessError)

        unprivileged = new_test_user(
            self.env, login="taj-output-no-accounting", groups="base.group_user",
            context={"no_reset_password": True}, company_id=self.company.id,
            company_ids=[Command.set(self.company.ids)],
        )
        self._assert_report_access_denied(wizard.with_user(unprivileged), AccessError)

    def _assert_report_access_denied(self, wizard, error):
        reports = wizard.env["ir.actions.report"]
        pdf = "taj_customer_statement.action_report_taj_customer_statement_pdf"
        xlsx = "taj_customer_statement.action_report_taj_customer_statement_xlsx"
        with self.assertRaises(error):
            reports._render_qweb_pdf(pdf, res_ids=wizard.ids)
        with self.assertRaises(error):
            reports._render_xlsx(xlsx, wizard.ids, data=None)

    def test_accountant_without_statement_role_cannot_generate(self):
        user = new_test_user(
            self.env, login="taj-output-accountant-without-statement", groups="account.group_account_readonly",
            context={"no_reset_password": True}, company_id=self.company.id,
            company_ids=[Command.set(self.company.ids)],
        )
        with self.assertRaises(AccessError):
            self.env["taj.customer.statement.wizard"].with_user(user).create({
                "company_id": self.company.id, "partner_id": self.customer.id,
                "period_start": "2026-04-01", "period_end": "2026-04-30",
            })

    def test_issue_archives_exact_files_and_a_correction_preserves_the_original(self):
        self._april_fixture()
        original_pdf = b"%PDF-1.4 fixture"
        report_class = type(self.env["ir.actions.report"])
        with patch.object(report_class, "_render_qweb_pdf", return_value=(original_pdf, "pdf")):
            issue = self._wizard()._issue_statements()
        self.assertTrue(issue.name.startswith("CS/"))
        self.assertFalse(issue.dataset["presentation"]["is_draft"])
        self.assertEqual(issue.dataset["presentation"]["reference"], issue.name)
        usd = next(row for row in issue.dataset["presentation"]["currency_positions"] if row["currency"] == "USD")
        self.assertEqual(usd["closing"], 250)
        self.assertEqual(issue.with_context(bin_size=False).pdf_file, b"JVBERi0xLjQgZml4dHVyZQ==")
        original_xlsx = issue.with_context(bin_size=False).xlsx_file
        self.assertTrue(original_xlsx)
        self._post(date(2026, 4, 30), self.usd, [(25_000, 10, date(2026, 5, 1))])
        correction_wizard = self.env["taj.customer.statement.wizard"].create({
            "company_id": self.company.id, "partner_id": self.customer.id,
            "period_start": "2026-04-01", "period_end": "2026-04-30",
            "correction_of_id": issue.id,
        })
        with patch.object(report_class, "_render_qweb_pdf", return_value=(b"%PDF-1.4 revised", "pdf")):
            correction = correction_wizard._issue_statements()
        self.assertEqual(correction.correction_of_id, issue)
        self.assertNotEqual(correction.name, issue.name)
        self.assertEqual(issue.with_context(bin_size=False).xlsx_file, original_xlsx)
        accountant = new_test_user(
            self.env, login="taj-output-archive-accountant",
            groups="account.group_account_readonly,taj_customer_statement.group_customer_statement",
            context={"no_reset_password": True}, company_id=self.company.id,
            company_ids=[Command.set(self.company.ids)],
        )
        self.assertEqual(issue.with_user(accountant).action_download_pdf()["target"], "self")
        with self.assertRaises(AccessError):
            issue.with_user(accountant).write({"name": "Altered"})
        other_company = self.env.ref("base.main_company")
        accountant.write({"company_ids": [Command.link(other_company.id)]})
        binaries = self.env["ir.binary"].with_user(accountant)
        self.assertEqual(
            binaries._find_record(res_model=issue._name, res_id=issue.id, field="pdf_file"),
            issue,
        )
        with self.assertRaises(AccessError):
            binaries.with_context(allowed_company_ids=other_company.ids)._find_record(
                res_model=issue._name, res_id=issue.id, field="pdf_file",
            )
