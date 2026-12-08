# -*- coding: utf-8 -*-
"""The scheduled dispatcher (spec section 14), per-currency delivery and the audit trail.

Every customer is synthetic. Mail stays in the mail.mail queue (Odoo never sends it
during tests) and mail outcomes are simulated through the queue's own post-processing
hook. The dispatcher takes ``now`` as an argument, so every test runs on a fixed clock.
"""
import ast
from datetime import date, datetime, timedelta
from unittest.mock import patch

import psycopg2
from lxml import etree

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger
from odoo.tools.misc import format_date

from odoo.addons.taj_customer_statement.models.taj_customer_statement_delivery import BACKOFF_MINUTES

from . import test_statement_delivery as delivery_tests

DUE_NOW = delivery_tests.DUE_NOW  # 08:30 on 1 May 2026 in Africa/Dar_es_Salaam
SLOT = datetime(2026, 5, 1, 5, 0)  # the 08:00 EAT slot of that day, in UTC
DISPATCH_LOGGER = "odoo.addons.taj_customer_statement.models.taj_customer_statement_dispatch"


@tagged("post_install", "-at_install")
class TestStatementDispatch(delivery_tests.TestCustomerStatementDelivery):
    """Inherit the delivery fixtures; the parent tests are not run a second time."""

    for _name in [name for name in dir(delivery_tests.TestCustomerStatementDelivery) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rules = cls.env["taj.statement.rule"]
        cls.deliveries = cls.env["taj.customer.statement.delivery"]
        cls.other = cls.env["res.partner"].create({"name": "Other dispatch customer", "is_company": True})
        cls.other_billing = cls.env["res.partner"].create({
            "name": "Other Billing", "parent_id": cls.other.id, "type": "invoice", "email": "billing@other.example",
        })
        cls.third = cls.env["res.partner"].create({"name": "Third dispatch customer", "is_company": True})
        cls.third_billing = cls.env["res.partner"].create({
            "name": "Third Billing", "parent_id": cls.third.id, "type": "invoice", "email": "billing@third.example",
        })

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _rule(self, partner=None, **values):
        rule = self.rules._get_or_create_for_partner(partner or self.customer, self.company)
        rule.write({"mode": "custom", **values})
        return rule

    def _dispatch(self, now=DUE_NOW):
        """Run the dispatcher on a fixed clock; return the company's scheduled runs, oldest slot first."""
        self._run_cron(now)
        return self._runs()

    def _runs(self, partner=None):
        runs = self.deliveries.search([
            ("company_id", "=", self.company.id), ("delivery_type", "=", "scheduled"),
        ], order="scheduled_slot, id")
        return runs.filtered(lambda run: run.partner_id == partner) if partner else runs

    def _two_currencies(self, partner=None):
        """USD 250 and TZS 100,000 receivable, both with activity in April 2026."""
        self._post(date(2026, 4, 10), self.usd, [(625_000, 250, date(2026, 5, 10))], partner=partner)
        self._post(date(2026, 4, 12), self.tzs, [(100_000, 100_000, date(2026, 5, 12))], partner=partner)

    def _settled_usd(self, partner=None):
        """USD receivable with activity in April and a zero closing balance."""
        self._post(date(2026, 4, 5), self.usd, [(250_000, 100, False)], partner=partner)
        self._post(date(2026, 4, 6), self.usd, [(-250_000, -100, False)], partner=partner)

    def _names(self, run):
        return sorted(run.mail_id.attachment_ids.mapped("name"))

    def _notes(self, partner):
        return self.env["mail.message"].search([
            ("model", "=", "res.partner"), ("res_id", "=", partner.id), ("body", "ilike", "Customer Statement"),
        ]).mapped("body")

    # ------------------------------------------------------------------
    # Rule priority through the dispatcher
    # ------------------------------------------------------------------

    def test_cron_runs_every_five_minutes_and_the_template_is_noupdate(self):
        cron = self.env.ref("taj_customer_statement.ir_cron_customer_statement_delivery")
        self.assertEqual((cron.interval_number, cron.interval_type), (5, "minutes"))
        self.assertEqual(cron.code.strip(), "model._cron_dispatch()")
        data = self.env["ir.model.data"].search([
            ("module", "=", "taj_customer_statement"),
            ("name", "in", ("mail_template_customer_statement", "ir_cron_customer_statement_delivery")),
        ])
        self.assertEqual({record.name: record.noupdate for record in data}, {
            "mail_template_customer_statement": True, "ir_cron_customer_statement_delivery": False,
        })

    def test_default_off_with_a_custom_enabled_customer_sends_only_that_customer(self):
        self._april_fixture()
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))], partner=self.other)
        self._rule(self.other)
        self.assertFalse(self._settings().enabled)
        runs = self._dispatch()
        self.assertEqual(runs.partner_id, self.other)
        self.assertEqual(runs.state, "queued")
        self.assertEqual(runs.config_snapshot["source"], "custom")
        self.assertFalse(self._runs(self.customer))

    def test_excluded_customer_with_custom_enabled_sends_and_a_paused_one_does_not(self):
        self._april_fixture()
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))], partner=self.other)
        self._settings().write({
            "enabled": True, "excluded_partner_ids": [Command.set((self.customer | self.other).ids)],
        })
        self._rule(self.customer, paused=True)
        self._rule(self.other)
        runs = self._dispatch()
        self.assertEqual(runs.partner_id, self.other)
        self.assertEqual(runs.state, "queued")

    # ------------------------------------------------------------------
    # Slots: month length, claiming, missed slots, schedule advance
    # ------------------------------------------------------------------

    def test_monthly_day_31_runs_on_the_last_day_of_february(self):
        self._post(date(2027, 1, 10), self.usd, [(250_000, 100, date(2027, 2, 10))])
        rule = self._rule(frequency="monthly", month_day="31")
        self.assertFalse(self._dispatch(datetime(2027, 2, 27, 5, 30)))
        runs = self._dispatch(datetime(2027, 2, 28, 5, 30))
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs.scheduled_slot, datetime(2027, 2, 28, 5, 0))
        self.assertEqual((runs.period_start, runs.period_end), (date(2027, 1, 1), date(2027, 1, 31)))
        self.assertEqual(runs.state, "queued")
        self.assertEqual(rule.next_run_at, datetime(2027, 3, 31, 5, 0))

    def test_concurrent_dispatch_claims_one_run(self):
        self._april_fixture()
        self._rule()
        self._dispatch()
        self._dispatch()
        self.assertEqual(len(self._runs()), 1)
        outcome = self.rules._taj_statement_effective_rule(self.customer, self.company)
        run = self._runs()
        # A second dispatcher that races past the pre-check meets the unique index.
        with mute_logger("odoo.sql_db"), patch.object(type(self.deliveries), "search_count", return_value=0):
            again = self.deliveries._claim_run(self.company, self.customer, outcome, SLOT)
        self.assertFalse(again)
        self.assertFalse(self.deliveries._claim_run(self.company, self.customer, outcome, SLOT))
        self.assertEqual(self._runs(), run)
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            run.sudo().copy({"state": "skipped"})
        self.env.cr.execute("SELECT 1 FROM pg_indexes WHERE indexname ILIKE '%unique_scheduled_slot%'")
        self.assertTrue(self.env.cr.fetchone())
        self.assertEqual(self.env["mail.mail"].search_count([
            ("model", "=", "taj.customer.statement.delivery"), ("res_id", "=", run.id),
        ]), 1)

    def test_only_the_latest_missed_slot_is_processed_and_older_ones_are_logged(self):
        self._april_fixture()
        rule = self._rule(frequency="daily", period_preset="last_30")
        self._dispatch(DUE_NOW)
        runs = self._dispatch(datetime(2026, 5, 4, 5, 30))
        self.assertEqual(
            [(run.scheduled_slot.day, run.state) for run in runs],
            [(1, "queued"), (2, "skipped"), (3, "skipped"), (4, "queued")],
        )
        for older in runs[1:3]:
            self.assertIn("Missed slot", older.reason)
            self.assertFalse(older.mail_id)
            self.assertFalse(older.issue_ids)
        self.assertEqual(self.env["mail.mail"].search_count([
            ("model", "=", "taj.customer.statement.delivery"), ("res_id", "in", runs.ids),
        ]), 2)
        self.assertEqual(rule.last_run_at, datetime(2026, 5, 4, 5, 0))
        self.assertEqual(rule.next_run_at, datetime(2026, 5, 5, 5, 0))

    def test_a_delayed_run_uses_the_original_scheduled_date_for_its_period(self):
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))])
        self._rule(frequency="weekly", weekday="0", period_preset="previous_week")
        first = self._dispatch(datetime(2026, 5, 4, 5, 30))
        self.assertEqual((first.period_start, first.period_end), (date(2026, 4, 27), date(2026, 5, 3)))
        # The dispatcher was down on Monday 11 May and runs on Wednesday 13 May.
        late = self._dispatch(datetime(2026, 5, 13, 9, 0)) - first
        self.assertEqual(late.scheduled_slot, datetime(2026, 5, 11, 5, 0))
        self.assertEqual((late.period_start, late.period_end), (date(2026, 5, 4), date(2026, 5, 10)))

    def test_the_schedule_advances_on_a_skipped_run_for_custom_and_inherit_customers(self):
        self._settled_usd()
        rule = self._rule(frequency="daily", skip_zero_balance=True)
        run = self._dispatch()
        self.assertEqual(run.state, "skipped")
        self.assertIn("zero balance", run.reason)
        self.assertEqual((rule.last_run_at, rule.next_run_at), (SLOT, datetime(2026, 5, 2, 5, 0)))
        self.assertEqual(len(self._dispatch(DUE_NOW + timedelta(hours=1))), 1)
        self.assertEqual(len(self._dispatch(datetime(2026, 5, 2, 5, 30))), 2)

        # An Inherit customer has no schedule record: its runs are the schedule state.
        self._post(date(2026, 4, 5), self.usd, [(250_000, 100, False)], partner=self.other)
        self._post(date(2026, 4, 6), self.usd, [(-250_000, -100, False)], partner=self.other)
        self._settings().write({
            "enabled": True, "customer_scope": "included", "skip_zero_balance": True,
            "included_partner_ids": [Command.set(self.other.ids)],
        })
        self.assertFalse(self.rules._find_rule(self.other, self.company))
        self.assertEqual(self._dispatch(datetime(2026, 6, 1, 5, 30)).filtered(
            lambda row: row.partner_id == self.other).state, "skipped")
        self.assertEqual(len(self._dispatch(datetime(2026, 6, 1, 9, 0)).filtered(
            lambda row: row.partner_id == self.other)), 1)
        self.assertEqual(len(self._dispatch(datetime(2026, 7, 1, 5, 30)).filtered(
            lambda row: row.partner_id == self.other)), 2)

    # ------------------------------------------------------------------
    # Send conditions
    # ------------------------------------------------------------------

    def test_no_activity_with_a_positive_opening_sends_unless_skip_no_activity_is_set(self):
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))])
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))], partner=self.other)
        self._rule(self.customer, statement_mode="per_currency")
        self._rule(self.other, statement_mode="per_currency", skip_no_activity=True)
        runs = self._dispatch()
        sends, skips = runs.filtered(lambda r: r.partner_id == self.customer), runs.filtered(
            lambda r: r.partner_id == self.other)
        self.assertEqual(sends.state, "queued")
        self.assertTrue(sends.issue_ids.pdf_file)
        self.assertEqual(skips.state, "skipped")
        self.assertIn("no activity", skips.reason)
        self.assertFalse(skips.issue_ids)

    def test_usd_and_tzs_give_independent_totals_and_files_in_one_email(self):
        self._two_currencies()
        self._rule(statement_mode="per_currency", report_format="both")
        run = self._dispatch()
        self.assertEqual(run.state, "queued")
        self.assertEqual(len(run.issue_ids), 2)
        usd, tzs = run.issue_ids.sorted("name")[1], run.issue_ids.sorted("name")[0]
        self.assertEqual((tzs.currency_id, usd.currency_id), (self.tzs, self.usd))
        self.assertTrue(usd.name.endswith("-USD") and tzs.name.endswith("-TZS"))
        totals = {row["currency"]: row for row in run.currency_totals}
        self.assertEqual((totals["USD"]["closing"], totals["USD"]["debit"]), (250, 250))
        self.assertEqual((totals["TZS"]["closing"], totals["TZS"]["debit"]), (100_000, 100_000))
        self.assertEqual((totals["USD"]["reference"], totals["TZS"]["reference"]), (usd.name, tzs.name))
        for issue in (usd, tzs):
            self.assertEqual({row["currency"] for row in issue.dataset["presentation"]["currency_positions"]},
                             {issue.currency_id.name})
        self.assertEqual(self.env["mail.mail"].search_count([("id", "=", run.mail_id.id)]), 1)
        self.assertEqual(self._names(run), sorted([
            usd.pdf_filename, usd.xlsx_filename, tzs.pdf_filename, tzs.xlsx_filename,
        ]))
        self.assertEqual(run.report_format, "both")
        self.assertEqual(run.reference_summary, f"{tzs.name}, {usd.name}")

    def test_conditions_apply_per_currency_and_only_the_qualifying_currency_is_attached(self):
        self._two_currencies()
        self._rule(statement_mode="per_currency", min_balance_enabled=True, min_balance_amount=1000.0)
        run = self._dispatch()
        self.assertEqual(run.state, "queued")
        self.assertEqual(run.issue_ids.currency_id, self.tzs)
        self.assertEqual(self._names(run), [run.issue_ids.pdf_filename])
        totals = {row["currency"]: row for row in run.currency_totals}
        self.assertEqual((totals["USD"]["qualified"], totals["TZS"]["qualified"]), (False, True))
        self.assertIn("minimum positive balance", totals["USD"]["reason"])
        self.assertFalse(totals["USD"]["reference"])

    def test_a_zero_balance_currency_is_skipped_while_another_currency_is_sent(self):
        self._settled_usd()
        self._post(date(2026, 4, 12), self.tzs, [(100_000, 100_000, date(2026, 5, 12))])
        self._rule(statement_mode="per_currency", skip_zero_balance=True)
        run = self._dispatch()
        self.assertEqual(run.issue_ids.currency_id, self.tzs)
        totals = {row["currency"]: row for row in run.currency_totals}
        self.assertIn("USD has a zero balance", totals["USD"]["reason"])
        self.assertTrue(totals["TZS"]["qualified"])

    def test_no_currency_qualifying_skips_the_run_with_the_reasons(self):
        self._two_currencies()
        self._rule(statement_mode="per_currency", min_balance_enabled=True, min_balance_amount=10.0 ** 9)
        run = self._dispatch()
        self.assertEqual(run.state, "skipped")
        self.assertIn("USD balance is below the minimum", run.reason)
        self.assertIn("TZS balance is below the minimum", run.reason)
        self.assertFalse(run.issue_ids)
        self.assertFalse(run.mail_id)

    def test_unified_mode_applies_the_conditions_to_the_statement_as_a_whole(self):
        self._settled_usd()
        self._post(date(2026, 4, 12), self.tzs, [(100_000, 100_000, date(2026, 5, 12))])
        self._rule(statement_mode="unified", skip_zero_balance=True)
        run = self._dispatch()
        # TZS keeps the whole statement from being zero: one unified statement, both currencies.
        self.assertEqual(run.state, "queued")
        self.assertEqual(len(run.issue_ids), 1)
        self.assertFalse(run.issue_ids.currency_id)
        self.assertEqual({row["currency"] for row in run.currency_totals}, {"USD", "TZS"})
        self._settled_usd(self.other)
        self._rule(self.other, statement_mode="unified", skip_zero_balance=True)
        other = self._dispatch().filtered(lambda row: row.partner_id == self.other)
        self.assertEqual(other.state, "skipped")

    def test_report_format_pdf_excel_or_both(self):
        self._april_fixture()
        for fmt, suffixes in (("pdf", {".pdf"}), ("xlsx", {".xlsx"}), ("both", {".pdf", ".xlsx"})):
            partner = self.env["res.partner"].create({"name": f"Format {fmt}", "is_company": True})
            self.env["res.partner"].create({
                "name": f"Billing {fmt}", "parent_id": partner.id, "type": "invoice", "email": f"{fmt}@format.example",
            })
            self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))], partner=partner)
            self._rule(partner, report_format=fmt)
            run = self._dispatch().filtered(lambda row: row.partner_id == partner)
            self.assertEqual(run.report_format, fmt)
            self.assertEqual({name[name.rindex("."):] for name in self._names(run)}, suffixes, fmt)

    # ------------------------------------------------------------------
    # Recipients, recheck and cancelling
    # ------------------------------------------------------------------

    def test_a_missing_or_invalid_recipient_fails_that_customer_and_the_others_continue(self):
        for partner in (self.customer, self.other, self.third):
            self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))], partner=partner)
            self._rule(partner)
        self.other_billing.type = "contact"
        self.third_billing.email = "not an email"
        runs = self._dispatch()
        states = {run.partner_id.name: run.state for run in runs}
        self.assertEqual(states, {
            self.customer.name: "queued", self.other.name: "failed", self.third.name: "failed",
        })
        other = runs.filtered(lambda run: run.partner_id == self.other)
        self.assertIn("no billing contact", other.reason)
        self.assertIn("Failed: ", other.log)
        self.assertIn("valid email", runs.filtered(lambda run: run.partner_id == self.third).reason)
        self.assertFalse(other.mail_id)
        # Fixing the contact and pressing Retry runs the same record again.
        self.other_billing.type = "invoice"
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(delivery_tests.PDF, "pdf")):
            other.with_user(self.accountant).action_retry()
        self.assertEqual(other.state, "queued")
        self.assertEqual(len(self._runs(self.other)), 1)

    def test_eligibility_is_rechecked_just_before_queueing(self):
        self._april_fixture()
        self._rule()
        original = type(self.env["taj.customer.statement.wizard"])._issue_statement
        settings = self._settings()

        def stop_while_issuing(wizard, *args, **kwargs):
            issued = original(wizard, *args, **kwargs)
            settings.emergency_stop = True
            return issued

        with patch.object(type(self.env["taj.customer.statement.wizard"]), "_issue_statement", stop_while_issuing):
            run = self._dispatch()
        self.assertEqual(run.state, "cancelled")
        self.assertIn("emergency stop", run.reason)
        self.assertFalse(run.mail_id)

    def test_pausing_or_disabling_a_rule_cancels_its_queued_unsent_mail(self):
        for partner in (self.customer, self.other):
            self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))], partner=partner)
        paused = self._rule(self.customer)
        disabled = self._rule(self.other)
        runs = self._dispatch()
        self.assertEqual(set(runs.mapped("state")), {"queued"})
        mails = runs.mapped("mail_id")
        self.assertEqual(set(mails.mapped("state")), {"outgoing"})
        paused.paused = True
        disabled.mode = "disabled"
        self.assertEqual(set(runs.mapped("state")), {"cancelled"})
        self.assertEqual(set(mails.mapped("state")), {"cancel"})
        self.assertIn("paused", runs.filtered(lambda run: run.partner_id == self.customer).reason)
        self.assertIn("disabled", runs.filtered(lambda run: run.partner_id == self.other).reason)
        self.deliveries._flag_lost_mails()
        self.assertEqual(set(runs.mapped("state")), {"cancelled"})

    def test_the_dispatcher_withdraws_queued_mail_when_the_emergency_stop_is_on(self):
        self._april_fixture()
        self._rule()
        run = self._dispatch()
        self.assertEqual(run.mail_id.state, "outgoing")
        # Set the stop behind the model's back, so only the dispatcher's own check can react.
        self.env.cr.execute(
            "UPDATE taj_statement_settings SET emergency_stop = true WHERE company_id = %s", [self.company.id],
        )
        self.env.invalidate_all()
        self.assertFalse(self._dispatch(datetime(2026, 5, 2, 5, 30)) - run)
        self.assertEqual((run.state, run.mail_id.state), ("cancelled", "cancel"))

    def test_the_emergency_stop_of_one_company_does_not_stop_another_company(self):
        self._april_fixture()
        self._rule()
        elsewhere = self.env["res.company"].create({"name": "Dispatch company two"})
        self.env["taj.statement.settings"]._get_for_company(elsewhere).emergency_stop = True
        run = self._dispatch()
        self.assertEqual(run.state, "queued")
        self.assertFalse(self.deliveries.search([("company_id", "=", elsewhere.id)]))
        # And the stop of this company leaves the other one's settings alone.
        self._settings().emergency_stop = True
        self.assertEqual(run.state, "cancelled")
        self.assertTrue(self.env["taj.statement.settings"]._get_for_company(elsewhere).emergency_stop)

    # ------------------------------------------------------------------
    # Failures and retries
    # ------------------------------------------------------------------

    def test_a_transient_generation_failure_retries_three_times_with_backoff(self):
        self._april_fixture()
        self._rule()
        wizard_class = type(self.env["taj.customer.statement.wizard"])
        with mute_logger(DISPATCH_LOGGER), patch.object(
            wizard_class, "_generate_statement", side_effect=RuntimeError("Temporary outage"),
        ):
            run = self._dispatch(DUE_NOW)
            self.assertEqual((run.state, run.attempt_count), ("retry", 1))
            self.assertEqual(run.next_attempt_at, DUE_NOW + timedelta(minutes=BACKOFF_MINUTES[0]))
            self.assertIn("Temporary outage", run.reason)
            self._dispatch(DUE_NOW + timedelta(minutes=4))
            self.assertEqual(run.attempt_count, 1)
            self._dispatch(DUE_NOW + timedelta(minutes=5))
            self.assertEqual((run.state, run.attempt_count), ("retry", 2))
            self.assertEqual(run.next_attempt_at, DUE_NOW + timedelta(minutes=5 + BACKOFF_MINUTES[1]))
            self._dispatch(run.next_attempt_at)
            self.assertEqual((run.state, run.attempt_count), ("retry", 3))
            self._dispatch(run.next_attempt_at)
            self.assertEqual((run.state, run.attempt_count), ("failed", 4))
            self.assertFalse(run.next_attempt_at)
            self._dispatch(DUE_NOW + timedelta(hours=5))
            self.assertEqual(run.attempt_count, 4)
        self.assertEqual(len(self._runs()), 1)
        # Once the cause is fixed an operator retries the same run.
        with patch.object(self.report_class, "_render_qweb_pdf", return_value=(delivery_tests.PDF, "pdf")):
            run.with_user(self.accountant).action_retry()
        self.assertEqual(run.state, "queued")
        self.assertEqual(len(self._runs()), 1)

    def test_a_retry_that_succeeds_sends_from_the_same_run(self):
        self._april_fixture()
        self._rule()
        wizard_class = type(self.env["taj.customer.statement.wizard"])
        original = wizard_class._generate_statement
        calls = []

        def flaky(wizard):
            if not calls:
                calls.append(1)
                raise RuntimeError("One-off blip")
            return original(wizard)

        with mute_logger(DISPATCH_LOGGER), patch.object(wizard_class, "_generate_statement", flaky):
            run = self._dispatch(DUE_NOW)
            self.assertEqual(run.state, "retry")
            self._dispatch(run.next_attempt_at)
        self.assertEqual((run.state, run.attempt_count), ("queued", 2))
        self.assertFalse(run.next_attempt_at)
        self.assertEqual(len(self._runs()), 1)

    def test_a_known_mail_failure_retries_the_same_run_and_an_uncertain_one_waits_for_review(self):
        self._april_fixture()
        self._rule()
        run = self._dispatch()
        first_mail = run.mail_id
        self._mail_outcome(run, "mail_smtp", "Connection refused")
        self.assertEqual((run.state, run.attempt_count), ("retry", 1))
        self.assertTrue(run.next_attempt_at)
        self.assertEqual(run.reason, "Connection refused")
        run.next_attempt_at = DUE_NOW + timedelta(minutes=10)
        self._dispatch(DUE_NOW + timedelta(minutes=9))
        self.assertEqual((run.state, run.mail_id), ("retry", first_mail))
        self._dispatch(DUE_NOW + timedelta(minutes=10))
        self.assertEqual(len(self._runs()), 1)
        self.assertEqual((run.state, run.attempt_count), ("queued", 2))
        self.assertNotEqual(run.mail_id, first_mail)
        self.assertEqual(first_mail.state, "cancel")
        self.assertEqual(self._names(run), sorted(first_mail.attachment_ids.mapped("name")))
        # An uncertain outcome is never retried by the dispatcher.
        self._mail_outcome(run, "unknown", "Timeout after DATA")
        self.assertEqual(run.state, "uncertain")
        self._dispatch(DUE_NOW + timedelta(hours=2))
        self.assertEqual(run.state, "uncertain")
        with self.assertRaisesRegex(UserError, "Only a failed delivery"):
            run.action_retry()
        # After the automatic retries are used up, the failure waits for an operator.
        run.write({"state": "queued", "attempt_count": 4})
        self._mail_outcome(run, "mail_smtp", "Still refused")
        self.assertEqual(run.state, "failed")

    # ------------------------------------------------------------------
    # Email template
    # ------------------------------------------------------------------

    def test_subject_and_message_render_the_documented_placeholders_safely(self):
        self._two_currencies()
        self.customer.name = "Fixture & <Co>"
        self._rule(
            statement_mode="per_currency",
            mail_subject="Statement for {customer} / {company} ({period}) {reference} {unknown}",
            mail_body="Dear <b>{customer}</b>,\nBalance: {balance}\n{customer.__class__} {unknown}",
        )
        run = self._dispatch()
        mail = run.mail_id
        period = f"{format_date(self.env, date(2026, 4, 1))} - {format_date(self.env, date(2026, 4, 30))}"
        self.assertEqual(
            mail.subject,
            f"Statement for Fixture & <Co> / {self.company.name} ({period}) {run.reference_summary} {{unknown}}",
        )
        self.assertIn("Dear &lt;b&gt;Fixture &amp; &lt;Co&gt;&lt;/b&gt;,<br/>", mail.body_html)
        self.assertIn("Balance: TZS 100,000.00, USD 250.00", mail.body_html)
        # Nothing is evaluated: attribute access and unknown names print as typed.
        self.assertIn("{customer.__class__} {unknown}", mail.body_html)
        self.assertNotIn("<b>", mail.body_html)

    def test_a_manual_send_still_uses_the_mail_template(self):
        self._april_fixture()
        _sender, delivery = self._send_manual(self._currency_wizard())
        self.assertFalse(delivery.config_snapshot)
        self.assertIn(delivery.reference_summary, delivery.mail_id.subject)
        self.assertIn("Please find attached Customer Statement", delivery.mail_id.body_html)

    # ------------------------------------------------------------------
    # Audit
    # ------------------------------------------------------------------

    def test_manual_exports_and_downloads_are_audited_but_sends_and_retries_are_not(self):
        self._april_fixture()
        self.assertFalse(self._notes(self.customer))
        wizard = self._currency_wizard(user=self.accountant)
        wizard.action_export_pdf()
        wizard.action_export_excel()
        notes = " ".join(self._notes(self.customer))
        self.assertIn("exported PDF", notes)
        self.assertIn("exported Excel", notes)
        self.assertIn(self.accountant.name, notes)
        message = self.env["mail.message"].search([
            ("model", "=", "res.partner"), ("res_id", "=", self.customer.id), ("body", "ilike", "exported PDF"),
        ])
        self.assertEqual(message.author_id, self.accountant.partner_id)
        self.assertEqual(message.message_type, "notification")
        _sender, delivery = self._send_manual(self._currency_wizard())
        issue = delivery.issue_ids
        issue.with_user(self.accountant).action_download_pdf()
        issue.with_user(self.accountant).action_download_xlsx()
        self.assertIn("downloaded PDF", " ".join(self._notes(self.customer)))
        self.assertIn("downloaded Excel", " ".join(self._notes(self.customer)))
        # Sends and retries are recorded in the delivery log, not on the customer.
        self._mail_outcome(delivery, "mail_smtp", "Connection refused")
        delivery.with_user(self.accountant).action_retry()
        notes = " ".join(self._notes(self.customer))
        self.assertNotIn("sent by email", notes)
        self.assertNotIn("retried", notes)
        self.assertIn("queued by", delivery.log)

    # ------------------------------------------------------------------
    # Delivery History
    # ------------------------------------------------------------------

    def test_delivery_history_shows_the_required_fields_and_filters(self):
        self._april_fixture()
        self._rule()
        run = self._dispatch()
        arch = self.deliveries.get_view(view_type="list")["arch"]
        for name in (
            "reference_summary", "partner_id", "period_start", "period_end", "email_to", "report_format",
            "scheduled_slot", "sent_at", "state", "reason", "attempt_count",
        ):
            self.assertIn(f'name="{name}"', arch)
        form = self.deliveries.get_view(view_type="form")["arch"]
        self.assertIn('name="action_retry"', form)
        self.assertEqual((run.report_format, run.scheduled_slot), ("pdf", SLOT))
        search = etree.fromstring(self.deliveries.get_view(view_type="search")["arch"])
        filters = {node.get("name"): node.get("domain") for node in search.iter("filter") if node.get("domain")}
        self.assertGreaterEqual(set(filters), {"failed", "waiting", "skipped", "cancelled", "sent", "scheduled"})
        for domain in filters.values():
            self.deliveries.search(ast.literal_eval(domain))
        self.assertEqual(self.deliveries.search(ast.literal_eval(filters["scheduled"])), run)
        self.assertEqual(self.deliveries.search([("reference_summary", "ilike", run.issue_ids[:1].name)]), run)
