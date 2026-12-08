# -*- coding: utf-8 -*-
"""Currency selector and email delivery for the TAJ Customer Statement.

Every customer here is synthetic. Emails stay in the mail.mail queue: Odoo does
not send mail during tests, and outcomes are simulated through the queue's own
post-processing hook.
"""
from datetime import date, datetime
from io import BytesIO
from unittest.mock import patch
import zipfile

import psycopg2

from odoo import Command, SUPERUSER_ID, fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from . import test_statement_output as output_tests

DELIVERY_LOGGER = "odoo.addons.taj_customer_statement.models.taj_customer_statement_delivery"

PDF = b"%PDF-1.4 delivery fixture"
# 08:30 on 1 May 2026 in Africa/Dar_es_Salaam (UTC+3): the default monthly slot.
DUE_NOW = datetime(2026, 5, 1, 5, 30)


@tagged("post_install", "-at_install")
class TestCustomerStatementDelivery(output_tests.TestCustomerStatementOutput):
    """Inherit the output fixtures; the parent tests are not run a second time."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["taj.statement.settings"]._get_for_company(cls.company).write({
            "email_from": "statements@taj.example",
            "enabled": False,
        })
        cls.billing = cls.env["res.partner"].create({
            "name": "Fixture Billing", "parent_id": cls.customer.id, "type": "invoice",
            "email": "billing@customer.example",
        })
        cls.cc_contact = cls.env["res.partner"].create({
            "name": "Fixture Finance", "parent_id": cls.customer.id, "type": "contact",
            "email": "finance@customer.example",
        })
        cls.customer.taj_statement_cc_ids = cls.cc_contact
        cls.report_class = type(cls.env["ir.actions.report"])
        cls.accountant = new_test_user(
            cls.env, login="taj-delivery-accountant",
            groups="account.group_account_readonly,taj_customer_statement.group_customer_statement",
            context={"no_reset_password": True}, company_id=cls.company.id,
            company_ids=[Command.set(cls.company.ids)],
        )
        cls.outsider = new_test_user(
            cls.env, login="taj-delivery-outsider", groups="account.group_account_readonly",
            context={"no_reset_password": True}, company_id=cls.company.id,
            company_ids=[Command.set(cls.company.ids)],
        )

    # Keep the inherited output tests from running twice.
    for _name in [name for name in dir(output_tests.TestCustomerStatementOutput) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _currency_wizard(self, currency=None, customer=None, user=None):
        env = self.env(user=user) if user else self.env
        return env["taj.customer.statement.wizard"].create({
            "company_id": self.company.id,
            "partner_id": (customer or self.customer).id,
            "period_start": "2026-04-01",
            "period_end": "2026-04-30",
            "currency_id": currency.id if currency else False,
        })

    def _xlsx_strings(self, wizard):
        from xlsxwriter.workbook import Workbook
        buffer = BytesIO()
        workbook = Workbook(buffer, {"in_memory": True})
        self.env["report.taj_customer_statement.report_customer_statement_xlsx"].generate_xlsx_report(
            workbook, None, wizard,
        )
        workbook.close()
        with zipfile.ZipFile(BytesIO(buffer.getvalue())) as archive:
            return archive.read("xl/sharedStrings.xml").decode("utf-8", "ignore")

    def _send_manual(self, wizard, attach_xlsx=False):
        action = wizard.action_open_send()
        sender = wizard.env["taj.customer.statement.send"].browse(action["res_id"])
        sender.attach_xlsx = attach_xlsx
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")):
            result = sender.action_send()
        return sender, wizard.env["taj.customer.statement.delivery"].browse(result["res_id"])

    def _issue(self, wizard=None):
        """Issue and archive through the wizard with a stand-in PDF; return the issue."""
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")):
            action = (wizard or self._currency_wizard()).action_issue()
        return self.env["taj.customer.statement.issue"].browse(action["res_id"])

    def _mail_outcome(self, delivery, failure_type=None, reason=False):
        delivered = [] if failure_type else ["billing@customer.example"]
        delivery.sudo().mail_id._postprocess_sent_message(
            success_pids=[], success_emails=delivered, failure_reason=reason, failure_type=failure_type,
        )

    def _settings(self):
        return self.env["taj.statement.settings"]._get_for_company(self.company)

    def _opt_in_customer(self):
        """Limit the system default to the fixture customer (the old per-customer opt-in)."""
        self._settings().write({
            "customer_scope": "included", "included_partner_ids": [Command.set(self.customer.ids)],
        })

    def _enable_automation(self, **values):
        self._settings().write({"enabled": True, **values})
        self._opt_in_customer()

    def _run_cron(self, now=DUE_NOW):
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")):
            self.env["taj.customer.statement.delivery"]._cron_dispatch(now=now)
        return self.env["taj.customer.statement.delivery"].search([
            ("company_id", "=", self.company.id), ("delivery_type", "=", "scheduled"),
        ])

    # ------------------------------------------------------------------
    # Currency selector
    # ------------------------------------------------------------------

    def test_all_currencies_is_the_unchanged_unified_statement(self):
        self._april_fixture()
        statement = self._generate()
        unified = self._present(statement)
        wizard = self._currency_wizard()
        view = wizard._presentation_for_render()
        self.assertEqual(view["currency_scope"], "All Currencies")
        self.assertFalse(view["is_currency_filtered"])
        self.assertEqual(view["currency_positions"], unified["currency_positions"])
        self.assertEqual([row["move_id"] for row in view["rows"]], [row["move_id"] for row in unified["rows"]])
        wizard.action_generate()
        self.assertNotIn("Currency scope", wizard.preview_html)
        self.assertNotIn("Currency scope", self._xlsx_strings(wizard))

    def test_usd_only_shows_the_tzs_receipt_settlement_without_tzs_totals(self):
        self._april_fixture()
        full = self._present(self._generate())
        view = self._currency_wizard(self.usd)._presentation_for_render()
        self.assertEqual(view["currency_scope"], "USD only")
        self.assertEqual([pos["currency"] for pos in view["currency_positions"]], ["USD"])
        full_usd = next(pos for pos in full["currency_positions"] if pos["currency"] == "USD")
        self.assertEqual(view["currency_positions"][0], full_usd)
        self.assertEqual(view["currency_positions"][0]["outstanding"], 250)
        receipts = [row for row in view["rows"] if row["label"] == "Receipt"]
        self.assertEqual(len(receipts), 2)
        first = next(row for row in receipts if "1,300,000.00" in row["excluded_note"])
        # One row per posted document; its TZS amount stays out of the USD columns.
        self.assertEqual(first["components"], [])
        self.assertIn("not included in USD totals: TZS 1,300,000.00 credit", first["excluded_note"])
        settle = next(app for app in first["applications"] if not app["is_fx_clearing"])
        self.assertEqual((settle["invoice_currency"], settle["invoice_amount"]), ("USD", 500))
        self.assertEqual((settle["receipt_currency"], settle["receipt_amount"]), ("TZS", 1_250_000))
        self.assertEqual(len({row["move_id"] for row in view["rows"]}), len(view["rows"]))
        self.assertFalse([row for row in view["rows"] if row["label"] == "Exchange Adjustment"])

    def test_tzs_only_shows_receipts_and_no_usd_positions(self):
        self._april_fixture()
        full = self._present(self._generate())
        view = self._currency_wizard(self.tzs)._presentation_for_render()
        self.assertEqual(view["currency_scope"], "TZS only")
        self.assertEqual([pos["currency"] for pos in view["currency_positions"]], ["TZS"])
        full_tzs = next(pos for pos in full["currency_positions"] if pos["currency"] == "TZS")
        self.assertEqual(view["currency_positions"][0], full_tzs)
        first = next(row for row in view["rows"] if any(
            component["amount"] == -1_300_000 for component in row["components"]
        ))
        self.assertEqual({component["currency"] for component in first["components"]}, {"TZS"})
        self.assertFalse(first["excluded_note"])
        self.assertTrue(any(app["invoice_currency"] == "USD" for app in first["applications"]))
        self.assertTrue([row for row in view["rows"] if row["label"] == "Exchange Adjustment"])

    def test_opening_only_currency_can_be_selected(self):
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))])
        self._post(date(2026, 4, 10), self.tzs, [(5_000, 5_000, date(2026, 5, 10))])
        eur = self.env.ref("base.EUR")
        wizard = self._currency_wizard()
        self.assertEqual(set(wizard.available_currency_ids.ids), set((self.usd | self.tzs).ids))
        wizard.currency_id = self.usd
        view = wizard._presentation_for_render()
        self.assertEqual(view["rows"], [])
        self.assertEqual(view["currency_positions"][0]["opening"], 100)
        self.assertEqual(view["currency_positions"][0]["outstanding"], 100)
        wizard.action_generate()
        self.assertIn("No transactions", wizard.preview_html)
        wizard.currency_id = eur
        with self.assertRaises(UserError):
            wizard._presentation_for_render()

    def test_preview_pdf_and_excel_use_the_same_currency_scope(self):
        self._april_fixture()
        wizard = self._currency_wizard(self.usd)
        wizard.action_generate()
        pdf_action = self.env.ref("taj_customer_statement.action_report_taj_customer_statement_pdf")
        pdf_html, _kind = self.env["ir.actions.report"]._render_qweb_html(pdf_action.report_name, wizard.ids)
        pdf_html = pdf_html.decode()
        shared = self._xlsx_strings(wizard)
        note = "Posted amount not included in USD totals: TZS 1,300,000.00 credit"
        for output in (wizard.preview_html, pdf_html, shared):
            self.assertIn("USD only", output)
            self.assertIn(note, output)
            self.assertNotIn("Internal Partner Ledger Control", output)
        for output in (wizard.preview_html, pdf_html):
            self.assertIn("Single-currency statement", output)
        self.assertIn("Currency scope", shared)

    def test_filtered_issue_archives_its_scope(self):
        self._april_fixture()
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")):
            usd_issue = self.env["taj.customer.statement.issue"].browse(
                self._currency_wizard(self.usd).action_issue()["res_id"],
            )
            all_issue = self.env["taj.customer.statement.issue"].browse(
                self._currency_wizard().action_issue()["res_id"],
            )
        self.assertTrue(usd_issue.name.endswith("-USD"))
        self.assertEqual(usd_issue.currency_id, self.usd)
        self.assertEqual(usd_issue.currency_scope, "USD only")
        self.assertEqual(usd_issue.dataset["currency_scope"]["currency"], "USD")
        self.assertTrue(usd_issue.dataset["presentation"]["is_currency_filtered"])
        self.assertEqual(usd_issue.dataset["presentation"]["reference"], usd_issue.name)
        self.assertTrue(usd_issue.with_context(bin_size=False).xlsx_file)
        self.assertFalse(all_issue.currency_id)
        self.assertEqual(all_issue.currency_scope, "All Currencies")
        self.assertFalse(all_issue.name.endswith("-USD"))

    # ------------------------------------------------------------------
    # Manual email
    # ------------------------------------------------------------------

    def test_manual_send_issues_archives_and_queues_the_pdf(self):
        self._april_fixture()
        wizard = self._currency_wizard(self.usd, user=self.accountant)
        sender, delivery = self._send_manual(wizard)
        self.assertEqual(sender.email_to, '"Fixture Billing" <billing@customer.example>')
        self.assertEqual(sender.email_cc, '"Fixture Finance" <finance@customer.example>')
        self.assertIn("statements@taj.example", sender.email_from)
        self.assertEqual(sender.currency_scope, "USD only")
        self.assertFalse(sender.blocking_reason)
        self.assertEqual(delivery.state, "queued")
        self.assertEqual(delivery.delivery_type, "manual")
        self.assertEqual(delivery.currency_scope, "USD only")
        self.assertEqual(delivery.create_uid, self.accountant)
        self.assertEqual((sender.to_partner_id, sender.cc_partner_ids), (self.billing, self.cc_contact))
        mail = delivery.sudo().mail_id
        self.assertEqual(mail.state, "outgoing")
        self.assertEqual(mail.email_to, sender.email_to)
        self.assertEqual(mail.email_cc, sender.email_cc)
        self.assertEqual(mail.email_from, sender.email_from)
        self.assertFalse(mail.recipient_ids)
        self.assertEqual(mail.attachment_ids.mapped("name"), [delivery.issue_ids.pdf_filename])
        self.assertIn(delivery.issue_ids.name, mail.subject)
        self.assertIn("USD only", mail.body_html)
        self.assertEqual(delivery.issue_ids.delivery_ids, delivery)
        self.assertTrue(delivery.issue_ids.with_context(bin_size=False).xlsx_file)
        self._mail_outcome(delivery)
        self.assertEqual(delivery.state, "sent")
        self.assertTrue(delivery.sent_at)

    def test_manual_send_can_attach_excel(self):
        self._april_fixture()
        _sender, delivery = self._send_manual(self._currency_wizard(), attach_xlsx=True)
        names = delivery.sudo().mail_id.attachment_ids.mapped("name")
        self.assertEqual(sorted(names), sorted([delivery.issue_ids.pdf_filename, delivery.issue_ids.xlsx_filename]))
        self.assertEqual(delivery.currency_scope, "All Currencies")

    def _contact(self, name, email, parent=None):
        return self.env["res.partner"].create({
            "name": name, "parent_id": (parent or self.customer).id, "type": "contact", "email": email,
        })

    def _open_sender(self, wizard=None):
        wizard = wizard or self._currency_wizard()
        return self.env["taj.customer.statement.send"].browse(wizard.action_open_send()["res_id"])

    def test_authorized_to_and_cc_override_is_used_and_kept_on_retry(self):
        self._april_fixture()
        accounts = self._contact("Fixture Accounts", "accounts@customer.example")
        ops = self._contact("Fixture Ops", "ops@customer.example")
        sender = self._open_sender(self._currency_wizard(user=self.accountant))
        self.assertEqual((sender.to_partner_id, sender.cc_partner_ids), (self.billing, self.cc_contact))
        sender.write({"to_partner_id": accounts.id, "cc_partner_ids": [Command.set(ops.ids)]})
        to_text, cc_text = '"Fixture Accounts" <accounts@customer.example>', '"Fixture Ops" <ops@customer.example>'
        self.assertEqual((sender.email_to, sender.email_cc), (to_text, cc_text))
        self.assertFalse(sender.blocking_reason)
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")):
            delivery = self.env["taj.customer.statement.delivery"].browse(sender.action_send()["res_id"])
        mail = delivery.sudo().mail_id
        self.assertEqual((mail.email_to, mail.email_cc), (to_text, cc_text))
        self.assertEqual((delivery.email_to, delivery.email_cc), (to_text, cc_text))
        # A retry keeps the original recipients, not the customer's settings today; the sender is re-read.
        self._mail_outcome(delivery, "mail_smtp", "Connection refused")
        self.customer.taj_statement_cc_ids = False
        self.billing.email = "moved@customer.example"
        self._settings().email_from = "new-statements@taj.example"
        delivery.with_user(self.accountant).action_retry()
        retried = delivery.sudo().mail_id
        self.assertEqual((retried.email_to, retried.email_cc), (to_text, cc_text))
        self.assertIn("new-statements@taj.example", retried.email_from)
        self.assertEqual((delivery.email_to, delivery.email_cc), (to_text, cc_text))

    def test_override_with_another_customers_or_emailless_contact_is_refused(self):
        self._april_fixture()
        stranger = self._contact(
            "Fixture Stranger", "stranger@other.example",
            parent=self.env["res.partner"].create({"name": "Other fixture customer", "is_company": True}),
        )
        no_email = self._contact("Fixture No Email", False)
        archived = self._contact("Fixture Archived", "archived@customer.example")
        archived.active = False
        issues = self.env["taj.customer.statement.issue"]
        deliveries = self.env["taj.customer.statement.delivery"]
        sender = self._open_sender()
        not_a_contact = "not an active contact of this customer"
        no_valid_email = "needs exactly one valid email"
        # An archived contact drops out of a CC list on its own, so it can only be refused as To.
        for contact, field, message in (
            (stranger, "to_partner_id", not_a_contact), (stranger, "cc_partner_ids", not_a_contact),
            (archived, "to_partner_id", not_a_contact),
            (no_email, "to_partner_id", no_valid_email), (no_email, "cc_partner_ids", no_valid_email),
        ):
            sender.write({"to_partner_id": self.billing.id, "cc_partner_ids": [Command.set(self.cc_contact.ids)]})
            self.assertFalse(sender.blocking_reason)
            sender.write({field: contact.id if field == "to_partner_id" else [Command.link(contact.id)]})
            self.assertIn(contact.display_name, sender.blocking_reason)
            with self.assertRaisesRegex(UserError, message):
                sender.action_send()
        sender.write({"to_partner_id": False, "cc_partner_ids": [Command.clear()]})
        self.assertIn("Choose a To contact", sender.blocking_reason)
        with self.assertRaisesRegex(UserError, "Choose a To contact"):
            sender.action_send()
        self.assertFalse(issues.search_count([("partner_id", "=", self.customer.id)]))
        self.assertFalse(deliveries.search_count([("partner_id", "=", self.customer.id)]))

    def test_unauthorized_user_cannot_send(self):
        self._april_fixture()
        wizard = self._currency_wizard()
        sender = self.env["taj.customer.statement.send"].browse(wizard.action_open_send()["res_id"])
        with self.assertRaises(AccessError):
            sender.with_user(self.outsider).action_send()
        with self.assertRaises(AccessError):
            wizard.with_user(self.outsider).action_open_send()
        _sender, delivery = self._send_manual(wizard)
        self._mail_outcome(delivery, "mail_smtp", "Connection refused")
        with self.assertRaises(AccessError):
            delivery.with_user(self.outsider).action_retry()
        self.assertEqual(delivery.state, "failed")
        self.assertFalse(self.env["taj.customer.statement.issue"].search_count([
            ("create_uid", "=", self.outsider.id),
        ]))

    def test_missing_or_ambiguous_recipients_block_manual_send(self):
        self._april_fixture()
        issues = self.env["taj.customer.statement.issue"]
        wizard = self._currency_wizard()
        self.billing.type = "contact"
        sender = self._open_sender(wizard)
        self.assertIn("no billing contact", sender.blocking_reason)
        with self.assertRaisesRegex(UserError, "no billing contact"):
            sender.action_send()
        self.billing.type = "invoice"
        self.env["res.partner"].create({
            "name": "Second Billing", "parent_id": self.customer.id, "type": "invoice",
            "email": "second@customer.example",
        })
        sender = self._open_sender(wizard)
        self.assertIn("several Invoice Address contacts", sender.blocking_reason)
        with self.assertRaises(UserError):
            sender.action_send()
        self.customer.taj_statement_billing_id = self.billing
        self._settings().email_from = False
        sender = self._open_sender(wizard)
        self.assertIn("no Customer Statement sender", sender.blocking_reason)
        with self.assertRaises(UserError):
            sender.action_send()
        self._settings().email_from = "statements@taj.example"
        self.billing.email = "billing@customer.example, other@customer.example"
        # To and CC are prefilled when the popup opens, so open it again after the settings change.
        sender = self._open_sender(wizard)
        self.assertIn("exactly one valid email", sender.blocking_reason)
        self.assertFalse(issues.search_count([("partner_id", "=", self.customer.id)]))

    def test_manual_send_works_while_automation_is_off(self):
        self._april_fixture()
        self.assertFalse(self._settings().enabled)
        self._settings().emergency_stop = True
        _sender, delivery = self._send_manual(self._currency_wizard())
        self.assertEqual(delivery.state, "queued")

    # ------------------------------------------------------------------
    # Delivery outcomes and retry
    # ------------------------------------------------------------------

    def test_known_failure_retries_with_the_original_archived_files(self):
        self._april_fixture()
        _sender, delivery = self._send_manual(self._currency_wizard(), attach_xlsx=True)
        first_mail = delivery.sudo().mail_id
        files = delivery.attachment_ids
        issue = delivery.issue_ids
        self._mail_outcome(delivery, "mail_smtp", "Connection refused")
        self.assertEqual(delivery.state, "failed")
        self.assertEqual(delivery.reason, "Connection refused")
        delivery.with_user(self.accountant).action_retry()
        self.assertEqual(delivery.state, "queued")
        self.assertEqual(delivery.attempt_count, 2)
        self.assertEqual(delivery.issue_ids, issue)
        self.assertEqual(delivery.attachment_ids, files)
        self.assertNotEqual(delivery.sudo().mail_id, first_mail)
        self.assertEqual(delivery.sudo().mail_id.attachment_ids, files)
        self.assertEqual(first_mail.state, "cancel")
        self.assertEqual(self.env["taj.customer.statement.issue"].search_count([
            ("partner_id", "=", self.customer.id),
        ]), 1)

    def test_uncertain_outcome_requires_review_before_retry(self):
        self._april_fixture()
        _sender, delivery = self._send_manual(self._currency_wizard())
        self._mail_outcome(delivery, "unknown", "Timeout after DATA")
        self.assertEqual(delivery.state, "uncertain")
        with self.assertRaisesRegex(UserError, "Only a failed delivery"):
            delivery.action_retry()
        delivery.with_user(self.accountant).action_confirm_not_delivered()
        self.assertEqual(delivery.state, "failed")
        delivery.action_retry()
        self.assertEqual(delivery.state, "queued")
        delivery.sudo().mail_id.state = "cancel"
        self.env["taj.customer.statement.delivery"]._flag_lost_mails()
        self.assertEqual(delivery.state, "uncertain")
        delivery.action_confirm_delivered()
        self.assertEqual(delivery.state, "sent")

    # ------------------------------------------------------------------
    # Scheduled delivery
    # ------------------------------------------------------------------

    def test_schedule_defaults_and_due_window(self):
        company = self.env["res.company"].create({"name": "Default schedule fixture"})
        settings = self.env["taj.statement.settings"]._get_for_company(company)
        self.assertFalse(settings.enabled)
        self.assertFalse(settings.emergency_stop)
        self.assertEqual((settings.frequency, settings.month_day), ("monthly", "1"))
        self.assertEqual(settings.period_preset, "previous_month")
        self.assertEqual(settings.send_time, 8.0)
        self.assertEqual(settings.tz, "Africa/Dar_es_Salaam")
        cron = self.env.ref("taj_customer_statement.ir_cron_customer_statement_delivery")
        self.assertEqual(cron.code.strip(), "model._cron_dispatch()")

    def test_default_slot_is_due_for_24_hours(self):
        self._april_fixture()
        self._enable_automation()
        self.assertFalse(self._run_cron(datetime(2026, 5, 1, 4, 59)))
        self.assertFalse(self._run_cron(datetime(2026, 5, 2, 5, 0)))
        delivery = self._run_cron(datetime(2026, 5, 2, 4, 59))
        self.assertEqual((delivery.period_start, delivery.period_end), (date(2026, 4, 1), date(2026, 4, 30)))

    def test_automation_disabled_sends_nothing(self):
        self._april_fixture()
        self._opt_in_customer()
        self.assertFalse(self._run_cron())

    def test_emergency_stop_sends_nothing(self):
        self._april_fixture()
        self._enable_automation(emergency_stop=True)
        self.assertFalse(self._run_cron())

    def test_customer_not_opted_in_is_not_sent(self):
        self._april_fixture()
        self._settings().write({"enabled": True, "customer_scope": "included"})
        self.assertFalse(self._run_cron())

    def test_single_qualifying_currency_sends_the_full_unified_statement(self):
        self._april_fixture()
        self._enable_automation(statement_mode="unified")
        delivery = self._run_cron()
        self.assertEqual(len(delivery), 1)
        self.assertEqual(delivery.state, "queued")
        self.assertEqual((delivery.period_start, delivery.period_end), (date(2026, 4, 1), date(2026, 4, 30)))
        issue = delivery.issue_ids
        self.assertFalse(issue.currency_id)
        self.assertEqual(issue.currency_scope, "All Currencies")
        positions = {row["currency"]: row for row in issue.dataset["presentation"]["currency_positions"]}
        self.assertEqual(set(positions), {"USD", "TZS"})
        self.assertEqual(positions["USD"]["outstanding"], 250)
        self.assertEqual(positions["TZS"]["outstanding"], 0)
        self.assertIn("Qualifying statements: All Currencies.", delivery.log)
        mail = delivery.mail_id
        self.assertEqual(mail.email_to, '"Fixture Billing" <billing@customer.example>')
        self.assertEqual(mail.attachment_ids.mapped("name"), [issue.pdf_filename])
        self.assertIn("TZS", mail.body_html)
        self.assertIn("USD", mail.body_html)

    def test_opening_only_positive_balance_qualifies(self):
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))])
        self._enable_automation()
        delivery = self._run_cron()
        self.assertEqual(delivery.state, "queued")
        self.assertTrue(delivery.issue_ids)

    def test_zero_and_credit_only_customers_are_skipped(self):
        self._post(date(2026, 4, 10), self.tzs, [(-5_000, -5_000, False)])
        # The send conditions are explicit settings now: a credit-only balance fails the minimum.
        self._enable_automation(skip_zero_balance=True, min_balance_enabled=True, min_balance_amount=0.0)
        delivery = self._run_cron()
        self.assertEqual(delivery.state, "skipped")
        self.assertIn("minimum positive balance", delivery.reason)
        self.assertFalse(delivery.issue_ids)
        self.assertFalse(delivery.mail_id)

    def test_scheduled_missing_billing_contact_fails_with_reason(self):
        self._april_fixture()
        self.billing.type = "contact"
        self._enable_automation()
        delivery = self._run_cron()
        self.assertEqual(delivery.state, "failed")
        self.assertIn("no billing contact", delivery.reason)
        self.assertFalse(delivery.issue_ids)

    def test_duplicate_scheduled_runs_send_once(self):
        self._april_fixture()
        self._enable_automation()
        first = self._run_cron()
        second = self._run_cron(now=datetime(2026, 5, 1, 9, 0))
        self.assertEqual(first, second)
        self.assertEqual(len(second), 1)
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")):
            outcome = self.env["taj.statement.rule"]._taj_statement_effective_rule(self.customer, self.company)
            again = self.env["taj.customer.statement.delivery"]._claim_run(
                self.company, self.customer, outcome, first.scheduled_slot,
            )
        self.assertFalse(again)
        self.assertEqual(self.env["taj.customer.statement.issue"].search_count([
            ("partner_id", "=", self.customer.id),
        ]), 1)
        self.assertEqual(self.env["mail.mail"].search_count([
            ("model", "=", "taj.customer.statement.delivery"), ("res_id", "=", first.id),
        ]), 1)
        # The database index is the last guard against two concurrent runs.
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            first.sudo().copy({"state": "skipped"})
        # A manual send for the same period is a separate, explicit delivery.
        _sender, manual = self._send_manual(self._currency_wizard())
        self.assertEqual(manual.delivery_type, "manual")

    def test_scheduled_failure_is_isolated_and_recorded(self):
        self._april_fixture()
        self._enable_automation()
        with mute_logger(DELIVERY_LOGGER), patch.object(
            type(self.env["taj.customer.statement.wizard"]), "_issue_statement",
            side_effect=UserError("Archive unavailable"),
        ):
            delivery = self._run_cron()
        self.assertEqual(delivery.state, "failed")
        self.assertIn("Archive unavailable", delivery.reason)
        self.assertFalse(delivery.issue_ids)
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")):
            delivery.action_retry()
        self.assertEqual(delivery.state, "queued")
        self.assertTrue(delivery.issue_ids)

    # ------------------------------------------------------------------
    # Every send and every scheduled run issues a new statement
    # ------------------------------------------------------------------

    def test_every_send_and_scheduled_run_issues_a_new_statement(self):
        self._april_fixture()
        issues = self.env["taj.customer.statement.issue"]
        _sender, first = self._send_manual(self._currency_wizard())
        _sender, second = self._send_manual(self._currency_wizard())
        self.assertNotEqual(first.issue_ids.name, second.issue_ids.name)
        self._enable_automation(statement_mode="unified")
        scheduled = self._run_cron()
        self.assertEqual(scheduled.state, "queued")
        self.assertEqual(issues.search_count([("partner_id", "=", self.customer.id)]), 3)
        self.assertNotIn(scheduled.issue_ids, first.issue_ids | second.issue_ids)
        self.assertEqual(scheduled.mail_id.attachment_ids.mapped("name"), [scheduled.issue_ids.pdf_filename])

    # ------------------------------------------------------------------
    # Scheduled job as ir.cron runs it
    # ------------------------------------------------------------------

    def test_scheduled_job_runs_as_the_cron_user_without_sudo(self):
        self._april_fixture()
        self._enable_automation()
        cron = self.env.ref("taj_customer_statement.ir_cron_customer_statement_delivery")
        self.assertEqual(cron.state, "code")
        self.assertEqual(cron.code.strip(), "model._cron_dispatch()")
        self.assertEqual(cron.user_id, self.env.ref("base.user_root"))
        # ir.cron runs the server action as its user in a clean context.
        cron_env = self.env(user=cron.user_id.id, context={"lastcall": False})
        self.assertEqual(cron_env.uid, SUPERUSER_ID)
        self.assertFalse(cron_env.context.get("allowed_company_ids"))
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(PDF, "pdf")), patch.object(
            fields.Datetime, "now", return_value=DUE_NOW,
        ):
            cron_env["ir.actions.server"].browse(cron.ir_actions_server_id.id).run()
        delivery = self.env["taj.customer.statement.delivery"].search([
            ("company_id", "=", self.company.id), ("delivery_type", "=", "scheduled"),
        ])
        self.assertEqual(delivery.state, "queued", delivery.reason)
        self.assertEqual(delivery.issue_ids.create_uid.id, SUPERUSER_ID)
        self.assertEqual(delivery.create_uid.id, SUPERUSER_ID)
        self.assertTrue(delivery.mail_id)

    # ------------------------------------------------------------------
    # Audit of delivery settings
    # ------------------------------------------------------------------

    def _messages(self, partner):
        return self.env["mail.message"].search([
            ("model", "=", "res.partner"), ("res_id", "=", partner.id),
        ], order="id")

    def test_settings_changes_are_tracked_in_the_settings_chatter(self):
        admin = new_test_user(
            self.env, login="taj-statement-settings-admin", groups="taj_customer_statement.group_customer_statement",
            context={"no_reset_password": True}, company_id=self.company.id,
            company_ids=[Command.set(self.company.ids)],
        )
        settings = self._settings()
        # Settle the creation of the fixtures; their own setup is never tracked.
        self.env.cr.precommit.run()
        before = settings.message_ids
        settings.with_user(admin).write({"enabled": True, "send_time": 9.5, "emergency_stop": False})
        self.env.cr.precommit.run()
        notes = settings.message_ids - before
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes.author_id, admin.partner_id)
        tracked = {value.field_id.name: value for value in notes.tracking_value_ids}
        self.assertEqual(sorted(tracked), ["enabled", "send_time"])
        self.assertEqual((tracked["enabled"].old_value_integer, tracked["enabled"].new_value_integer), (0, 1))
        self.assertEqual((tracked["send_time"].old_value_float, tracked["send_time"].new_value_float), (8.0, 9.5))
        # Writing the same values again records nothing.
        settings.with_user(admin).write({"send_time": 9.5})
        self.env.cr.precommit.run()
        self.assertEqual(settings.message_ids - before, notes)
        # A sender address change names the previous value.
        settings.with_user(admin).write({"email_from": "billing@taj.example"})
        self.env.cr.precommit.run()
        latest = settings.message_ids - before - notes
        self.assertEqual(len(latest), 1)
        value = latest.tracking_value_ids
        self.assertEqual((value.old_value_char, value.new_value_char), ("statements@taj.example", "billing@taj.example"))

    def test_partner_setting_changes_are_tracked_in_the_chatter(self):
        editor = new_test_user(
            self.env, login="taj-statement-partner-editor",
            groups="base.group_partner_manager,taj_customer_statement.group_customer_statement",
            context={"no_reset_password": True}, company_id=self.company.id,
            company_ids=[Command.set(self.company.ids)],
        )
        customer = self.customer.with_user(editor).with_company(self.company)
        other_contact = self.env["res.partner"].create({
            "name": "Second Finance", "parent_id": self.customer.id, "type": "contact",
            "email": "second@customer.example",
        })
        # Settle the creation of the fixtures; their own setup is never tracked.
        self.env.cr.precommit.run()
        for values in (
            {"taj_statement_billing_id": self.billing.id},
            {"taj_statement_cc_ids": [Command.link(other_contact.id)]},
        ):
            customer.write(values)
            # Tracking messages are posted when the transaction commits.
            self.env.cr.precommit.run()
        tracked = self.env["mail.tracking.value"].sudo().search([
            ("mail_message_id.model", "=", "res.partner"),
            ("mail_message_id.res_id", "=", self.customer.id),
            ("field_id.name", "in", ["taj_statement_billing_id", "taj_statement_cc_ids"]),
        ])
        self.assertEqual(
            sorted(tracked.field_id.mapped("name")),
            ["taj_statement_billing_id", "taj_statement_cc_ids"],
        )
        by_field = {value.field_id.name: value for value in tracked}
        self.assertEqual(by_field["taj_statement_billing_id"].new_value_integer, self.billing.id)
        for value in tracked:
            message = value.mail_message_id
            self.assertEqual(message.author_id, editor.partner_id)
