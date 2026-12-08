# -*- coding: utf-8 -*-
"""Per-currency statements: layout, preview by currency, issuing, email and export parity.

The unified suites run with the company on unified mode; this suite runs it on
per-currency mode, the company default. Every customer is synthetic and mail is
never sent: emails stay in the mail.mail queue.
"""
from datetime import date
from io import BytesIO
import re
from unittest.mock import patch
import zipfile

from lxml import html as lxml_html

from odoo.exceptions import UserError
from odoo.tests import tagged

from . import test_statement_delivery as delivery_tests

PDF = delivery_tests.PDF
CURRENCY_HEADERS = [
    "Document", "Invoice Date", "Due Date", "Trip Details", "Bill of Lading", "File No.",
    "Trip Type", "Truck", "Container Number", "Consignee", "Debit", "Credit", "Balance",
]


def number(text):
    """Parse a formatted amount; the minus sign may be a hyphen or a typographic minus."""
    negative = any(char in text for char in "-−")
    value = float(re.sub(r"[^0-9.]", "", text.replace(",", "")))
    return -value if negative else value


def clean(element):
    return " ".join(element.text_content().split())


@tagged("post_install", "-at_install")
class TestCustomerStatementPerCurrency(delivery_tests.TestCustomerStatementDelivery):
    """Inherit the fixtures and helpers; the parent tests are not run a second time."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["taj.statement.settings"]._get_for_company(cls.company).statement_mode = "per_currency"
        cls.eur = cls.env.ref("base.EUR")
        cls.eur.active = True

    for _name in [name for name in dir(delivery_tests.TestCustomerStatementDelivery) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _sections(self, markup):
        """Read each one-currency statement out of rendered preview or PDF markup."""
        root = lxml_html.fromstring(f"<div>{markup}</div>")
        sections = []
        for table in root.xpath("//table[contains(@class, 'taj-statement-transactions')]"):
            cards = table.xpath("preceding-sibling::table[contains(@class, 'taj-statement-cards')][1]//td")
            rows = []
            for body in table.xpath("tbody[not(@class)]"):
                cells = body.xpath("tr[1]/td")
                if len(cells) == 13:
                    strong = cells[0].xpath(".//strong")
                    rows.append((clean(strong[0]), clean(cells[-1])))
            sections.append({
                "headers": [clean(th) for th in table.xpath("thead//th")],
                "cards": {clean(card.xpath("div[1]")[0]): clean(card.xpath("div[2]")[0]) for card in cards},
                "opening": clean(table.xpath("tbody[@class='taj-statement-opening']//td[last()]")[0]),
                "rows": rows,
                "totals": [clean(td) for td in table.xpath("tbody[@class='taj-statement-totals']/tr[1]/td")],
                "text": clean(table),
            })
        return sections

    def _xlsx_statement(self, wizard):
        """Rows and totals of the one-currency worksheet, read as the user would see them."""
        rows = self._xlsx_rows(wizard)
        opening = next(row for row in rows if row.get("A") == "Opening" and "M" in row)
        totals = next(row for row in rows if row.get("A") == "Totals")
        start = rows.index(opening) + 1
        body = [row for row in rows[start:rows.index(totals)] if "M" in row]
        return {
            "headers": next(
                [row[col] for col in "ABCDEFGHIJKLM"] for row in rows if row.get("A") == "Document"
            ),
            "opening": opening["M"],
            "rows": [(row["A"].split("\n")[0], row["M"]) for row in body],
            "totals": (totals["K"], totals["L"], totals["M"]),
        }

    def _issue_all(self, wizard):
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")):
            action = wizard.action_issue()
        issues = wizard.env["taj.customer.statement.issue"]
        if action.get("res_id"):
            return issues.browse(action["res_id"])
        return issues.search(action["domain"], order="name")

    # ------------------------------------------------------------------
    # Mode
    # ------------------------------------------------------------------

    def test_per_currency_is_the_company_default_and_the_wizard_follows_it(self):
        fresh = self.env["res.company"].create({"name": "Fresh company"})
        self.assertEqual(self.env["taj.statement.settings"]._get_for_company(fresh).statement_mode, "per_currency")
        self.assertEqual(self.customer._taj_statement_mode_for(self.company), "per_currency")
        self.assertEqual(self._currency_wizard().statement_mode, "per_currency")
        self.env["taj.statement.settings"]._get_for_company(self.company).statement_mode = "unified"
        self.assertEqual(self._currency_wizard().statement_mode, "unified")
        wizard = self._currency_wizard()
        wizard.statement_mode = "per_currency"
        self.assertEqual(wizard.statement_mode, "per_currency")
        self.env["taj.statement.settings"]._get_for_company(self.company).statement_mode = "per_currency"

    def test_unified_mode_keeps_the_all_currencies_layout(self):
        self._april_fixture()
        wizard = self._currency_wizard()
        wizard.statement_mode = "unified"
        wizard.action_generate()
        self.assertNotIn("Preview by currency", wizard.preview_html)
        self.assertIn("Summary by Currency", wizard.preview_html)
        self.assertNotIn("taj-statement-opening", wizard.preview_html)
        self.assertEqual(len(lxml_html.fromstring(f"<div>{wizard.preview_html}</div>").xpath(
            "//table[contains(@class, 'taj-statement-transactions')]")), 1)
        view = wizard._presentation_for_render()
        self.assertFalse(view.get("layout"))
        self.assertEqual(view["currency_scope"], "All Currencies")
        self.assertEqual({pos["currency"] for pos in view["currency_positions"]}, {"USD", "TZS"})

    def test_a_selected_currency_uses_the_one_currency_layout_in_either_mode(self):
        self._april_fixture()
        for mode in ("per_currency", "unified"):
            wizard = self._currency_wizard(self.usd)
            wizard.statement_mode = mode
            view = wizard._presentation_for_render()
            self.assertEqual(view["layout"], "currency")
            self.assertEqual(view["reference"], f"DRAFT-{wizard.id:06d}-USD")

    # ------------------------------------------------------------------
    # Layout and preview by currency
    # ------------------------------------------------------------------

    def test_per_currency_layout_has_13_columns_an_opening_row_cards_and_a_totals_row(self):
        self._april_fixture()
        wizard = self._currency_wizard(self.usd)
        wizard.action_generate()
        (section,) = self._sections(wizard.preview_html)
        self.assertEqual(section["headers"], CURRENCY_HEADERS)
        self.assertNotIn("Currency", section["headers"])
        self.assertEqual(
            list(section["cards"]),
            ["Opening", "Total Debit", "Total Credit", "Settlement Effect", "Total Balance Due", "Total Overdue"],
        )
        usd = section["cards"]
        self.assertEqual(
            (number(usd["Opening"]), number(usd["Total Debit"]), number(usd["Total Credit"])), (1000, 0, 0),
        )
        self.assertEqual(number(usd["Settlement Effect"]), -750)
        self.assertEqual((number(usd["Total Balance Due"]), number(usd["Total Overdue"])), (250, 0))
        self.assertEqual(number(section["opening"]), 1000)
        self.assertEqual(section["totals"][0], "Totals")
        self.assertEqual([number(text) for text in section["totals"][1:]], [0, 0, 250])
        # Opening 1000 + debit 0 - credit 0 + settlement effect -750 = balance due 250.
        self.assertEqual(number(section["rows"][-1][1]), 250)

    def test_preview_by_currency_shows_a_section_for_each_currency_and_never_sums_them(self):
        self._april_fixture()
        wizard = self._currency_wizard()
        wizard.action_generate()
        self.assertEqual(wizard.preview_html.count("Preview by currency"), 1)
        sections = self._sections(wizard.preview_html)
        self.assertEqual(len(sections), 2)
        tzs, usd = sections
        self.assertIn("DRAFT-", wizard.preview_html)
        self.assertEqual(number(usd["cards"]["Total Balance Due"]), 250)
        self.assertEqual(number(tzs["cards"]["Total Balance Due"]), 0)
        self.assertEqual(number(tzs["cards"]["Total Credit"]), 1_950_000)
        self.assertEqual(number(tzs["cards"]["Total Debit"]), 75_000)
        # Each section carries only its own currency's rows and balances.
        self.assertTrue(tzs["rows"] and usd["rows"])
        for section in sections:
            self.assertEqual(section["headers"], CURRENCY_HEADERS)
            equation = (
                number(section["cards"]["Opening"]) + number(section["cards"]["Total Debit"])
                - number(section["cards"]["Total Credit"])
                + number(section["cards"].get("Settlement Effect", "0"))
            )
            self.assertAlmostEqual(equation, number(section["cards"]["Total Balance Due"]))
            self.assertAlmostEqual(number(section["rows"][-1][1]), number(section["cards"]["Total Balance Due"]))

    def test_preview_by_currency_includes_an_opening_only_currency_and_skips_a_settled_one(self):
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))])
        self._post(date(2026, 4, 10), self.tzs, [(5_000, 5_000, date(2026, 5, 10))])
        invoice = self._post(date(2026, 2, 1), self.eur, [(2_600_000, 1000, date(2026, 3, 1))])
        payment = self._post(date(2026, 2, 15), self.eur, [(-2_600_000, -1000, date(2026, 2, 15))])
        self._partial(invoice, payment, 2_600_000, 1000, 1000)
        wizard = self._currency_wizard()
        self.assertEqual([c.name for c in wizard._statement_scopes()], ["TZS", "USD"])
        wizard.action_generate()
        tzs, usd = self._sections(wizard.preview_html)
        self.assertEqual(number(usd["opening"]), 100)
        self.assertEqual(usd["rows"], [])
        self.assertIn("No transactions in this period.", usd["text"])
        self.assertEqual([number(text) for text in usd["totals"][1:]], [0, 0, 100])
        self.assertEqual(number(usd["cards"]["Total Balance Due"]), 100)
        self.assertEqual((number(tzs["opening"]), len(tzs["rows"])), (0, 1))
        self.assertEqual(number(tzs["cards"]["Total Debit"]), 5_000)
        self.assertNotIn("EUR", wizard.preview_html)

    def test_preview_markup_keeps_its_widths_nowrap_and_scroll_after_sanitizing(self):
        self._april_fixture()
        wizard = self._currency_wizard()
        wizard.statement_mode = "unified"
        for scoped in (wizard, self._currency_wizard()):
            scoped.action_generate()
            markup = scoped.preview_html
            # The sanitized Html field drops style tags, so the layout rests on classes and
            # inline styles, which it keeps.
            self.assertNotIn("<style", markup)
            self.assertIn("min-width: 1200px", markup)
            self.assertIn("table-layout: fixed", markup)
            self.assertIn("overflow-wrap: anywhere", markup)
            root = lxml_html.fromstring(f"<div>{markup}</div>")
            table = root.xpath("//table[contains(@class, 'taj-statement-transactions')]")[0]
            widths = [float(re.search(r"([\d.]+)%", col.get("style")).group(1)) for col in table.xpath("colgroup/col")]
            self.assertAlmostEqual(sum(widths), 100.0)
            self.assertEqual(len(widths), len(table.xpath("thead//th")))
            self.assertTrue(root.xpath("//td[contains(@class, 'text-nowrap')]"))
        # The form view gives the preview a scrolling container.
        view = self.env.ref("taj_customer_statement.view_taj_customer_statement_wizard_form")
        self.assertIn("table-responsive", view.arch)

    # ------------------------------------------------------------------
    # Issuing
    # ------------------------------------------------------------------

    def test_issuing_in_per_currency_mode_creates_one_issue_per_currency(self):
        self._april_fixture()
        issues = self._issue_all(self._currency_wizard())
        self.assertEqual(len(issues), 2)
        tzs, usd = issues
        stems = {re.sub(r"-[A-Z]{3}$", "", issue.name) for issue in issues}
        self.assertEqual(len(stems), 1)
        self.assertTrue(tzs.name.endswith("-TZS") and usd.name.endswith("-USD"))
        self.assertEqual((tzs.currency_id, usd.currency_id), (self.tzs, self.usd))
        self.assertEqual((tzs.currency_scope, usd.currency_scope), ("TZS only", "USD only"))
        for issue in issues:
            presentation = issue.dataset["presentation"]
            self.assertEqual(presentation["layout"], "currency")
            self.assertEqual(presentation["reference"], issue.name)
            self.assertFalse(presentation["is_draft"])
            self.assertTrue(issue.with_context(bin_size=False).pdf_file)
            self.assertTrue(issue.with_context(bin_size=False).xlsx_file)
        self.assertEqual(number(usd.dataset["presentation"]["position"]["display"]["closing"]), 250)
        self.assertEqual(number(tzs.dataset["presentation"]["position"]["display"]["closing"]), 0)
        with self.assertRaisesRegex(UserError, "already issued"):
            self._issue_all(self._currency_wizard())

    def test_issuing_all_currencies_only_adds_the_currencies_not_yet_issued(self):
        self._april_fixture()
        usd_issue = self._issue(self._currency_wizard(self.usd))
        issues = self._issue_all(self._currency_wizard())
        self.assertEqual(issues.currency_id, self.tzs)
        self.assertNotEqual(issues, usd_issue)
        everything = self.env["taj.customer.statement.issue"].search([("company_id", "=", self.company.id)])
        self.assertEqual(everything.currency_id, self.usd | self.tzs)

    def test_correction_wizards_follow_the_original_statement_mode(self):
        self._april_fixture()
        usd_issue = self._issue(self._currency_wizard(self.usd))
        self.assertEqual(usd_issue.action_prepare_correction()["context"]["default_statement_mode"], "per_currency")
        unified = self._currency_wizard()
        unified.statement_mode = "unified"
        unified_issue = self._issue(unified)
        context = unified_issue.action_prepare_correction()["context"]
        self.assertEqual(context["default_statement_mode"], "unified")
        self.assertFalse(context["default_currency_id"])

    def test_scheduled_delivery_in_unified_mode_sends_the_unified_statement(self):
        self._april_fixture()
        self._enable_automation(statement_mode="unified")
        (delivery,) = self._run_cron()
        self.assertEqual(delivery.state, "queued")
        self.assertFalse(delivery.issue_id.currency_id)
        self.assertEqual(delivery.issue_id.currency_scope, "All Currencies")

    # ------------------------------------------------------------------
    # Manual email: one email, one attachment per currency
    # ------------------------------------------------------------------

    def test_manual_email_is_one_message_with_one_attachment_per_currency(self):
        self._april_fixture()
        wizard = self._currency_wizard(user=self.accountant)
        sender, delivery = self._send_manual(wizard)
        self.assertEqual(sender.currency_scope, "One statement per currency")
        self.assertTrue(sender.sends_archived is False)
        issues = delivery.issue_ids.sorted("name")
        self.assertEqual(issues.mapped("currency_id"), self.tzs | self.usd)
        self.assertEqual(delivery.issue_id, issues[0])
        self.assertEqual(delivery.currency_scope, "TZS only, USD only")
        self.assertEqual(issues[0].delivery_ids, delivery)
        self.assertEqual(issues[1].delivery_ids, delivery)
        mails = self.env["mail.mail"].sudo().search([("model", "=", delivery._name), ("res_id", "=", delivery.id)])
        self.assertEqual(len(mails), 1)
        self.assertEqual(sorted(mails.attachment_ids.mapped("name")), sorted(issues.mapped("pdf_filename")))
        self.assertEqual({att.res_id for att in mails.attachment_ids}, set(issues.ids))
        for issue in issues:
            self.assertIn(issue.name, mails.subject)
        self.assertIn("Each attached statement covers one currency only", mails.body_html)
        summary = {line["currency"]: line for line in delivery.currency_summary}
        self.assertEqual(set(summary), {"USD", "TZS"})
        self.assertEqual(number(summary["USD"]["closing"]), 250)
        self.assertEqual(number(summary["TZS"]["closing"]), 0)
        self.assertEqual(delivery.state, "queued")
        # A known failure and its retry keep the same attachments and the same two statements.
        self._mail_outcome(delivery, "mail_smtp", "refused")
        self.assertEqual(delivery.state, "failed")
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")):
            delivery.with_user(self.accountant).action_retry()
        self.assertEqual(len(delivery.sudo().mail_id.attachment_ids), 2)
        self.assertEqual(delivery.issue_ids, issues)

    def test_sending_again_reuses_the_archived_statements_and_can_attach_excel(self):
        self._april_fixture()
        _sender, first = self._send_manual(self._currency_wizard())
        before = self.env["taj.customer.statement.issue"].search_count([("company_id", "=", self.company.id)])
        sender, second = self._send_manual(self._currency_wizard(), attach_xlsx=True)
        self.assertEqual(
            self.env["taj.customer.statement.issue"].search_count([("company_id", "=", self.company.id)]), before,
        )
        self.assertEqual(second.issue_ids, first.issue_ids)
        self.assertEqual(len(second.sudo().mail_id.attachment_ids), 4)
        self.assertEqual(
            sorted(second.sudo().mail_id.attachment_ids.mapped("name")),
            sorted(second.issue_ids.mapped("pdf_filename") + second.issue_ids.mapped("xlsx_filename")),
        )
        self.assertEqual(first.issue_ids.delivery_ids, first | second)

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    def test_pdf_excel_and_preview_show_the_same_rows_and_totals(self):
        self._april_fixture()
        wizard = self._currency_wizard()
        wizard.action_generate()
        previews = dict(zip(("TZS", "USD"), self._sections(wizard.preview_html)))
        pdf_action = self.env.ref("taj_customer_statement.action_report_taj_customer_statement_pdf")
        for currency in (self.tzs, self.usd):
            scoped = wizard.with_context(taj_statement_currency_id=currency.id)
            view = scoped._presentation_for_render()
            position = view["position"]
            expected_rows = [(row["reference"], row["balance"]) for row in view["rows"]]
            expected_totals = [position["debits"], position["credits"], position["closing"]]
            self.assertTrue(expected_rows)
            html, _kind = scoped.env["ir.actions.report"]._render_qweb_html(pdf_action.report_name, wizard.ids)
            (pdf,) = self._sections(html.decode())
            xlsx = self._xlsx_statement(scoped)
            preview = previews[currency.name]
            for section in (preview, pdf):
                self.assertEqual(section["headers"], CURRENCY_HEADERS)
                self.assertEqual(number(section["opening"]), position["opening"])
                self.assertEqual([ref for ref, _bal in section["rows"]], [ref for ref, _bal in expected_rows])
                for (_ref, text), (_r, balance) in zip(section["rows"], expected_rows):
                    self.assertAlmostEqual(number(text), balance)
                self.assertEqual(section["totals"][0], "Totals")
                for text, total in zip(section["totals"][1:], expected_totals):
                    self.assertAlmostEqual(number(text), total)
            self.assertEqual(xlsx["headers"], CURRENCY_HEADERS)
            self.assertEqual(xlsx["opening"], position["opening"])
            self.assertEqual([ref for ref, _bal in xlsx["rows"]], [ref for ref, _bal in expected_rows])
            for (_ref, value), (_r, balance) in zip(xlsx["rows"], expected_rows):
                self.assertAlmostEqual(value, balance)
            for value, total in zip(xlsx["totals"], expected_totals):
                self.assertAlmostEqual(value, total)
            # The row figures add up to the totals row: nothing is hidden or summed across currencies.
            self.assertAlmostEqual(sum(c["debit"] for r in view["rows"] for c in r["components"]), position["debits"])
            self.assertAlmostEqual(sum(c["credit"] for r in view["rows"] for c in r["components"]), position["credits"])

    def test_exporting_all_currencies_gives_one_file_per_currency_in_a_zip(self):
        self._april_fixture()
        wizard = self._currency_wizard()
        with self.assertRaisesRegex(UserError, "several currencies"):
            wizard._presentation_for_render()
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")):
            action = wizard.action_export_pdf()
        self.assertEqual(action["type"], "ir.actions.act_url")
        self.assertIn("download_file", action["url"])
        with zipfile.ZipFile(BytesIO(__import__("base64").b64decode(wizard.download_file))) as archive:
            self.assertEqual(
                sorted(archive.namelist()),
                ["TAJ_Customer_Statement_Output_fixture_customer_TZS.pdf",
                 "TAJ_Customer_Statement_Output_fixture_customer_USD.pdf"],
            )
        action = wizard.action_export_excel()
        self.assertTrue(wizard.download_filename.endswith("by_currency_xlsx.zip"))
        with zipfile.ZipFile(BytesIO(__import__("base64").b64decode(wizard.download_file))) as archive:
            scopes = {}
            for name in archive.namelist():
                with zipfile.ZipFile(BytesIO(archive.read(name))) as workbook:
                    scopes[name[-8:-5]] = workbook.read("xl/sharedStrings.xml").decode()
        self.assertIn("USD only", scopes["USD"])
        self.assertNotIn("TZS only", scopes["USD"])
        self.assertIn("TZS only", scopes["TZS"])
        # One currency means one ordinary download.
        # (discard_logo_check skips the one-time "configure your report layout" detour for administrators.)
        single = self._currency_wizard(self.usd).with_context(discard_logo_check=True).action_export_excel()
        self.assertEqual(single["type"], "ir.actions.report")
