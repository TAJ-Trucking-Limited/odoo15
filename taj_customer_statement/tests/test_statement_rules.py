# -*- coding: utf-8 -*-
"""Statement Settings, Customer Rules, rule priority, period and schedule maths.

Every customer here is synthetic. The pure date maths needs no data; the rule and
dispatcher tests reuse the delivery fixtures.
"""
from datetime import date, datetime, timedelta

import psycopg2

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, tagged
from odoo.tests.common import new_test_user
from odoo.tools import mute_logger

from odoo.addons.taj_customer_statement.models.statement_schedule import (
    add_months, next_slot, previous_slot, slot_local_date, slot_on, statement_period,
)

from . import test_statement_delivery as delivery_tests

SEND_DAY = date(2026, 5, 20)  # a Wednesday


def schedule(**values):
    return {
        "frequency": "monthly", "weekday": "0", "month_day": "1", "send_time": 8.0,
        "tz": "Africa/Dar_es_Salaam", **values,
    }


@tagged("post_install", "-at_install")
class TestStatementScheduleMaths(TransactionCase):
    """Period presets and next-run maths are pure functions."""

    def test_completed_day_presets_exclude_the_send_day(self):
        for preset, expected in (
            ("last_7", (date(2026, 5, 13), date(2026, 5, 19))),
            ("last_30", (date(2026, 4, 20), date(2026, 5, 19))),
            ("last_60", (date(2026, 3, 21), date(2026, 5, 19))),
            ("last_90", (date(2026, 2, 19), date(2026, 5, 19))),
        ):
            self.assertEqual(statement_period(preset, SEND_DAY), expected, preset)
        self.assertEqual(statement_period("custom_days", SEND_DAY, days=10), (date(2026, 5, 10), date(2026, 5, 19)))
        self.assertEqual(statement_period("custom_days", SEND_DAY, days=1), (date(2026, 5, 19), date(2026, 5, 19)))
        with self.assertRaises(ValueError):
            statement_period("custom_days", SEND_DAY)

    def test_previous_week_and_month(self):
        self.assertEqual(statement_period("previous_week", SEND_DAY), (date(2026, 5, 11), date(2026, 5, 17)))
        # A Monday send day still reports the week before it, Monday to Sunday.
        self.assertEqual(
            statement_period("previous_week", date(2026, 5, 18)), (date(2026, 5, 11), date(2026, 5, 17)),
        )
        self.assertEqual(statement_period("previous_month", SEND_DAY), (date(2026, 4, 1), date(2026, 4, 30)))
        self.assertEqual(
            statement_period("previous_month", date(2026, 1, 1)), (date(2025, 12, 1), date(2025, 12, 31)),
        )
        self.assertEqual(
            statement_period("previous_month", date(2026, 3, 31)), (date(2026, 2, 1), date(2026, 2, 28)),
        )

    def test_month_and_year_to_date_include_the_send_day(self):
        self.assertEqual(statement_period("month_to_date", SEND_DAY), (date(2026, 5, 1), SEND_DAY))
        self.assertEqual(statement_period("year_to_date", SEND_DAY), (date(2026, 1, 1), SEND_DAY))
        self.assertEqual(statement_period("month_to_date", date(2026, 5, 1)), (date(2026, 5, 1), date(2026, 5, 1)))

    def test_six_months_and_one_year_end_the_day_before_and_clamp_invalid_days(self):
        self.assertEqual(statement_period("last_6_months", SEND_DAY), (date(2025, 11, 20), date(2026, 5, 19)))
        self.assertEqual(statement_period("last_1_year", SEND_DAY), (date(2025, 5, 20), date(2026, 5, 19)))
        # 31 August minus six months has no 31 February: clamp to its last day.
        self.assertEqual(
            statement_period("last_6_months", date(2026, 8, 31)), (date(2026, 2, 28), date(2026, 8, 30)),
        )
        self.assertEqual(
            statement_period("last_6_months", date(2028, 8, 31)), (date(2028, 2, 29), date(2028, 8, 30)),
        )
        self.assertEqual(
            statement_period("last_6_months", date(2026, 3, 31)), (date(2025, 9, 30), date(2026, 3, 30)),
        )
        # 29 February minus one year has no 29 February.
        self.assertEqual(
            statement_period("last_1_year", date(2028, 2, 29)), (date(2027, 2, 28), date(2028, 2, 28)),
        )
        self.assertEqual(add_months(date(2026, 1, 31), 1), date(2026, 2, 28))

    def test_lifetime_runs_from_the_earliest_posting_through_the_preceding_day(self):
        self.assertEqual(
            statement_period("lifetime", SEND_DAY, lifetime_start=date(2024, 2, 10)),
            (date(2024, 2, 10), date(2026, 5, 19)),
        )
        # No entries: it starts at the end date.
        self.assertEqual(statement_period("lifetime", SEND_DAY), (date(2026, 5, 19), date(2026, 5, 19)))

    def test_monthly_day_31_runs_on_the_last_day_of_february(self):
        config = schedule(month_day="31")
        self.assertEqual(slot_local_date(next_slot(config, datetime(2027, 2, 1)), config), date(2027, 2, 28))
        self.assertEqual(slot_local_date(next_slot(config, datetime(2028, 2, 1)), config), date(2028, 2, 29))
        self.assertEqual(slot_local_date(next_slot(config, datetime(2026, 4, 1)), config), date(2026, 4, 30))
        self.assertEqual(slot_local_date(next_slot(config, datetime(2026, 5, 1)), config), date(2026, 5, 31))
        last = schedule(month_day="last")
        self.assertEqual(slot_local_date(next_slot(last, datetime(2027, 2, 1)), last), date(2027, 2, 28))
        self.assertIsNone(slot_on(date(2027, 2, 27), config))
        self.assertEqual(slot_on(date(2027, 2, 28), config), datetime(2027, 2, 28, 5, 0))

    def test_weekly_and_daily_slots(self):
        weekly = schedule(frequency="weekly", weekday="0")
        # Friday 1 May 2026 12:00 UTC: the next Monday 08:00 EAT is 05:00 UTC.
        self.assertEqual(next_slot(weekly, datetime(2026, 5, 1, 12, 0)), datetime(2026, 5, 4, 5, 0))
        daily = schedule(frequency="daily")
        self.assertEqual(next_slot(daily, datetime(2026, 5, 1, 4, 59)), datetime(2026, 5, 1, 5, 0))
        # A slot is strictly after the given moment; the moment itself is the previous slot.
        self.assertEqual(next_slot(daily, datetime(2026, 5, 1, 5, 0)), datetime(2026, 5, 2, 5, 0))
        self.assertEqual(previous_slot(daily, datetime(2026, 5, 1, 5, 0)), datetime(2026, 5, 1, 5, 0))
        self.assertEqual(previous_slot(daily, datetime(2026, 5, 1, 4, 59)), datetime(2026, 4, 30, 5, 0))

    def test_next_run_across_a_timezone_boundary(self):
        # 00:30 EAT on the 1st is still the 30th in UTC. The slot belongs to the local date.
        config = schedule(send_time=0.5)
        slot = next_slot(config, datetime(2026, 4, 30, 20, 0))
        self.assertEqual(slot, datetime(2026, 4, 30, 21, 30))
        self.assertEqual(slot_local_date(slot, config), date(2026, 5, 1))
        self.assertEqual(statement_period("previous_month", slot_local_date(slot, config)), (
            date(2026, 4, 1), date(2026, 4, 30),
        ))
        # After that slot the next one is a month later.
        self.assertEqual(next_slot(config, slot), datetime(2026, 5, 31, 21, 30))
        # A zone behind UTC: 23:30 in New York on the 1st is already the 2nd in UTC.
        west = schedule(send_time=23.5, tz="America/New_York")
        slot = next_slot(west, datetime(2026, 5, 1, 0, 0))
        self.assertEqual(slot, datetime(2026, 5, 2, 3, 30))
        self.assertEqual(slot_local_date(slot, west), date(2026, 5, 1))

    def test_daily_slots_follow_daylight_saving_time(self):
        config = schedule(frequency="daily", tz="America/New_York")
        self.assertEqual(slot_on(date(2026, 3, 7), config), datetime(2026, 3, 7, 13, 0))
        self.assertEqual(slot_on(date(2026, 3, 9), config), datetime(2026, 3, 9, 12, 0))


@tagged("post_install", "-at_install")
class TestCustomerStatementRules(delivery_tests.TestCustomerStatementDelivery):
    """Inherit the delivery fixtures; the parent tests are not run a second time."""

    for _name in [name for name in dir(delivery_tests.TestCustomerStatementDelivery) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rules = cls.env["taj.statement.rule"]
        cls.other = cls.env["res.partner"].create({"name": "Other rule customer", "is_company": True})
        cls.other_billing = cls.env["res.partner"].create({
            "name": "Other Billing", "parent_id": cls.other.id, "type": "invoice", "email": "billing@other.example",
        })

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _effective(self, partner=None):
        return self.rules._taj_statement_effective_rule(partner or self.customer, self.company)

    def _rule(self, partner=None, **values):
        rule = self.rules._get_or_create_for_partner(partner or self.customer, self.company)
        if values:
            rule.write(values)
        return rule

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def test_settings_defaults_and_lazy_creation(self):
        company = self.env["res.company"].create({"name": "Lazy settings company"})
        settings_model = self.env["taj.statement.settings"]
        self.assertFalse(settings_model.sudo().search([("company_id", "=", company.id)]))
        settings = settings_model._get_for_company(company)
        self.assertEqual(settings_model._get_for_company(company), settings)
        self.assertFalse(settings.enabled)
        self.assertFalse(settings.emergency_stop)
        self.assertEqual(settings.customer_scope, "all")
        self.assertEqual(
            (settings.period_preset, settings.frequency, settings.month_day, settings.send_time, settings.tz),
            ("previous_month", "monthly", "1", 8.0, "Africa/Dar_es_Salaam"),
        )
        self.assertEqual(settings.report_format, "pdf")
        self.assertEqual(settings.statement_mode, "per_currency")
        # v1.1 §6 default: send even with no activity if a balance remains.
        self.assertTrue(settings.skip_zero_balance)
        self.assertFalse(settings.skip_no_activity or settings.min_balance_enabled)
        self.assertIn("{customer}", settings.mail_subject)
        self.assertIn("{balance}", settings.mail_body)

    def test_settings_are_unique_per_company(self):
        settings_model = self.env["taj.statement.settings"]
        existing = self._settings()
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            settings_model.create({"company_id": self.company.id})
        self.assertEqual(settings_model.sudo().search_count([("company_id", "=", self.company.id)]), 1)
        self.assertEqual(settings_model._get_for_company(self.company), existing)

    def test_settings_open_action_targets_the_current_company(self):
        action = self.env["taj.statement.settings"].action_open_settings()
        self.assertEqual(action["res_id"], self._settings().id)
        self.assertEqual(action["res_model"], "taj.statement.settings")

    def test_settings_values_are_validated(self):
        settings = self._settings()
        with self.assertRaises(ValidationError):
            settings.send_time = 24.0
        with self.assertRaises(ValidationError):
            settings.write({"period_preset": "custom_days", "period_days": 0})
        with self.assertRaises(ValidationError):
            settings.email_from = "one@x.example, two@x.example"

    def test_every_settings_change_is_tracked(self):
        settings = self._settings()
        self.env.cr.precommit.run()
        before = settings.message_ids
        changes = {
            "enabled": True, "emergency_stop": True, "customer_scope": "included",
            "included_partner_ids": [Command.set(self.customer.ids)],
            "excluded_partner_ids": [Command.set(self.other.ids)],
            "period_preset": "last_30", "period_days": 45, "frequency": "weekly", "weekday": "3",
            "month_day": "last", "send_time": 6.5, "tz": "Europe/London",
            "skip_zero_balance": False, "skip_no_activity": True, "min_balance_enabled": True,
            "min_balance_amount": 100.0, "report_format": "both", "mail_subject": "Subject {customer}",
            "mail_body": "Body {balance}", "email_from": "audit@taj.example", "statement_mode": "per_currency",
        }
        settings.write(changes)
        self.env.cr.precommit.run()
        tracked = (settings.message_ids - before).tracking_value_ids.field_id.mapped("name")
        self.assertEqual(sorted(tracked), sorted(changes))

    # ------------------------------------------------------------------
    # Rules: uniqueness, defaults, tracking
    # ------------------------------------------------------------------

    def test_rule_is_unique_per_company_and_commercial_partner(self):
        rule = self._rule()
        self.assertEqual(self._rule(), rule)
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self.rules.create({"company_id": self.company.id, "partner_id": self.customer.id})
        # A contact is stored as its commercial customer, so it cannot add a second rule.
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self.rules.create({"company_id": self.company.id, "partner_id": self.billing.id})
        self.assertEqual(self.rules._get_or_create_for_partner(self.billing, self.company), rule)
        self.assertEqual(rule.partner_id, self.customer)
        # Another company may have its own rule for the same customer.
        other_company = self.env["res.company"].create({"name": "Second rule company"})
        second = self.rules.create({"company_id": other_company.id, "partner_id": self.customer.id})
        self.assertNotEqual(second, rule)

    def test_new_custom_rule_starts_as_a_copy_of_the_system_default(self):
        self._settings().write({"period_preset": "last_30", "frequency": "weekly", "report_format": "both"})
        rule = self._rule(self.other)
        self.assertEqual(rule.mode, "inherit")
        self.assertEqual((rule.period_preset, rule.frequency, rule.report_format), ("last_30", "weekly", "both"))
        self._settings().period_preset = "previous_week"
        self.assertEqual(rule.period_preset, "last_30")

    def test_rule_changes_are_tracked_in_the_rule_chatter(self):
        admin = new_test_user(
            self.env, login="taj-rule-admin", groups="taj_customer_statement.group_customer_statement",
            context={"no_reset_password": True}, company_id=self.company.id,
            company_ids=[Command.set(self.company.ids)],
        )
        rule = self._rule()
        self.env.cr.precommit.run()
        before = rule.message_ids
        changes = {
            "mode": "custom", "paused": True, "period_preset": "last_7", "period_days": 12,
            "frequency": "daily", "weekday": "2", "month_day": "15", "send_time": 7.25, "tz": "Europe/London",
            "skip_zero_balance": False, "skip_no_activity": True, "min_balance_enabled": True,
            "min_balance_amount": 50.0, "report_format": "xlsx", "mail_subject": "S {customer}",
            "mail_body": "B {period}", "statement_mode": "per_currency",
            "to_partner_id": self.billing.id, "cc_partner_ids": [Command.set(self.cc_contact.ids)],
        }
        rule.with_user(admin).write(changes)
        self.env.cr.precommit.run()
        messages = rule.message_ids - before
        self.assertEqual(messages.author_id, admin.partner_id)
        self.assertEqual(sorted(messages.tracking_value_ids.field_id.mapped("name")), sorted(changes))
        # Archiving is tracked too.
        before = rule.message_ids
        rule.with_user(admin).active = False
        self.env.cr.precommit.run()
        self.assertEqual((rule.message_ids - before).tracking_value_ids.field_id.name, "active")

    def test_status_and_next_run_follow_the_rule(self):
        rule = self._rule()
        self.assertEqual((rule.status, rule.next_run_at), ("inherit", False))
        rule.write({"mode": "custom", "frequency": "daily"})
        self.assertEqual(rule.status, "custom")
        self.assertEqual(rule.next_run_at.hour, 5)
        self.assertGreater(rule.next_run_at, fields.Datetime.now())
        self.assertLessEqual(rule.next_run_at, fields.Datetime.now() + timedelta(days=1, minutes=1))
        rule.paused = True
        self.assertEqual((rule.status, rule.next_run_at), ("paused", False))
        rule.write({"paused": False, "mode": "disabled"})
        self.assertEqual((rule.status, rule.next_run_at), ("disabled", False))
        rule.write({"mode": "custom", "active": False})
        self.assertEqual((rule.status, rule.next_run_at), ("archived", False))

    def test_revert_to_inherit(self):
        rule = self._rule(mode="custom", paused=True, period_preset="last_7")
        outsider = self.outsider
        with self.assertRaises(AccessError):
            rule.with_user(outsider).action_revert_to_inherit()
        rule.with_user(self.accountant).action_revert_to_inherit()
        self.assertEqual((rule.mode, rule.paused, rule.active, rule.status), ("inherit", False, True, "inherit"))
        self.assertFalse(rule.next_run_at)
        # The custom values stay on the record, and the revert is in the audit trail.
        self.assertEqual(rule.period_preset, "last_7")
        self.env.cr.precommit.run()
        self.assertIn("mode", rule.message_ids.tracking_value_ids.field_id.mapped("name"))
        self._settings().write({"enabled": True})
        self.assertEqual(self._effective()["source"], "system")

    # ------------------------------------------------------------------
    # Rule priority (spec section 7)
    # ------------------------------------------------------------------

    def test_priority_default_on_inherit_eligible_sends_with_the_system_config(self):
        self._settings().write({"enabled": True, "period_preset": "last_30"})
        for rule_exists in (False, True):
            if rule_exists:
                self._rule()
            result = self._effective()
            self.assertTrue(result["send"])
            self.assertEqual(result["source"], "system")
            self.assertEqual(result["config"]["period_preset"], "last_30")
            self.assertEqual(result["config"]["email_from"], "statements@taj.example")

    def test_priority_default_on_inherit_excluded_does_not_send(self):
        self._settings().write({"enabled": True, "excluded_partner_ids": [Command.set(self.customer.ids)]})
        result = self._effective()
        self.assertFalse(result["send"])
        self.assertEqual(result["code"], "excluded")
        self.assertIsNone(result["config"])
        # A contact of an excluded customer is excluded with it.
        self.assertEqual(self._effective(self.billing)["code"], "excluded")
        self.assertTrue(self._effective(self.other)["send"])

    def test_priority_default_on_inherit_not_in_the_inclusion_list_does_not_send(self):
        self._settings().write({
            "enabled": True, "customer_scope": "included", "included_partner_ids": [Command.set(self.other.ids)],
        })
        self.assertEqual(self._effective()["code"], "not_included")
        self.assertTrue(self._effective(self.other)["send"])
        # The exclusion list still wins inside the inclusion list.
        self._settings().excluded_partner_ids = [Command.set(self.other.ids)]
        self.assertEqual(self._effective(self.other)["code"], "excluded")

    def test_priority_default_off_inherit_does_not_send(self):
        self.assertFalse(self._settings().enabled)
        self.assertEqual(self._effective()["code"], "system_off")
        self._rule()
        self.assertEqual(self._effective()["code"], "system_off")

    def test_priority_custom_enabled_sends_with_the_customer_config_even_when_default_is_off(self):
        self._rule(mode="custom", period_preset="last_7", frequency="daily", report_format="xlsx")
        self.assertFalse(self._settings().enabled)
        result = self._effective()
        self.assertTrue(result["send"])
        self.assertEqual(result["source"], "custom")
        self.assertEqual(result["config"]["period_preset"], "last_7")
        self.assertEqual(result["config"]["report_format"], "xlsx")
        self._settings().write({"enabled": True, "period_preset": "last_30"})
        self.assertEqual(self._effective()["config"]["period_preset"], "last_7")

    def test_priority_custom_enabled_sends_even_when_excluded_from_the_default(self):
        self._settings().write({"enabled": True, "excluded_partner_ids": [Command.set(self.customer.ids)]})
        self.assertEqual(self._effective()["code"], "excluded")
        self._rule(mode="custom")
        self.assertEqual(self._effective()["source"], "custom")
        self._settings().write({
            "customer_scope": "included", "included_partner_ids": [Command.set(self.other.ids)],
        })
        self.assertEqual(self._effective()["source"], "custom")

    def test_priority_disabled_does_not_send(self):
        self._rule(mode="disabled")
        self.assertEqual(self._effective()["code"], "disabled")
        self._settings().enabled = True
        self.assertEqual(self._effective()["code"], "disabled")

    def test_priority_paused_custom_rule_never_falls_back_to_the_default(self):
        self._settings().enabled = True
        self.assertEqual(self._effective()["source"], "system")
        self._rule(mode="custom", paused=True)
        result = self._effective()
        self.assertFalse(result["send"])
        self.assertEqual(result["code"], "paused")
        # Paused and excluded, or default off: still no send.
        self._settings().write({"excluded_partner_ids": [Command.set(self.customer.ids)]})
        self.assertEqual(self._effective()["code"], "paused")
        self._settings().enabled = False
        self.assertEqual(self._effective()["code"], "paused")
        self.assertEqual(self._rule().status, "paused")

    def test_priority_archived_rule_does_not_send_and_does_not_fall_back(self):
        self._settings().enabled = True
        self._rule(mode="custom", active=False)
        self.assertEqual(self._effective()["code"], "archived")

    def test_priority_emergency_stop_suspends_every_case(self):
        settings = self._settings()
        settings.write({"enabled": True, "emergency_stop": True})
        self.assertEqual(self._effective()["code"], "emergency_stop")
        self._rule(mode="custom")
        self.assertEqual(self._effective()["code"], "emergency_stop")
        settings.excluded_partner_ids = [Command.set(self.customer.ids)]
        self.assertEqual(self._effective()["code"], "emergency_stop")
        settings.emergency_stop = False
        self.assertEqual(self._effective()["source"], "custom")

    def test_effective_result_is_shown_on_the_rule(self):
        rule = self._rule()
        self.assertEqual(rule.effective_source, "none")
        self.assertIn("off", rule.effective_reason)
        self._settings().enabled = True
        rule.invalidate_recordset(["effective_source", "effective_reason"])
        self.assertEqual(rule.effective_source, "system")
        rule.mode = "custom"
        self.assertEqual(rule.effective_source, "custom")

    # ------------------------------------------------------------------
    # Statement mode, recipients
    # ------------------------------------------------------------------

    def test_statement_mode_comes_from_the_rule_or_the_settings(self):
        self.assertEqual(self.customer._taj_statement_mode_for(self.company), "unified")
        self._settings().statement_mode = "per_currency"
        self.assertEqual(self.customer._taj_statement_mode_for(self.company), "per_currency")
        rule = self._rule(mode="custom", statement_mode="unified")
        self.assertEqual(self.customer._taj_statement_mode_for(self.company), "unified")
        self.assertEqual(self.billing._taj_statement_mode_for(self.company), "unified")
        self.assertEqual(self.other._taj_statement_mode_for(self.company), "per_currency")
        rule.mode = "inherit"
        self.assertEqual(self.customer._taj_statement_mode_for(self.company), "per_currency")
        self.assertEqual(self.env["res.partner"]._taj_statement_mode_for(self.company), "per_currency")

    def test_recipients_follow_the_customer_unless_a_rule_override_is_set(self):
        rule = self._rule(mode="custom")
        recipients = self.customer._taj_statement_scheduled_recipients(self.company, rule)
        self.assertFalse(recipients["errors"])
        self.assertEqual(recipients["email_to"], '"Fixture Billing" <billing@customer.example>')
        self.assertEqual(recipients["email_cc"], '"Fixture Finance" <finance@customer.example>')
        self.assertFalse(recipients["override_note"])
        # The defaults are read again at send time.
        self.billing.email = "new-billing@customer.example"
        self.assertEqual(
            self.customer._taj_statement_scheduled_recipients(self.company, rule)["email_to"],
            '"Fixture Billing" <new-billing@customer.example>',
        )
        new_contact = self.env["res.partner"].create({
            "name": "Rule Contact", "parent_id": self.customer.id, "type": "contact", "email": "rule@customer.example",
        })
        rule.to_partner_id = new_contact
        recipients = self.customer._taj_statement_scheduled_recipients(self.company, rule)
        self.assertEqual(recipients["email_to"], '"Rule Contact" <rule@customer.example>')
        self.assertEqual(recipients["email_cc"], '"Fixture Finance" <finance@customer.example>')
        self.assertIn("(To)", recipients["override_note"])
        rule.cc_partner_ids = self.billing
        recipients = self.customer._taj_statement_scheduled_recipients(self.company, rule)
        self.assertEqual(recipients["email_cc"], '"Fixture Billing" <new-billing@customer.example>')
        self.assertIn("(To, CC)", recipients["override_note"])
        # Overrides must be contacts of the same customer.
        with self.assertRaises(ValidationError):
            rule.to_partner_id = self.other_billing

    def test_a_to_override_replaces_a_missing_billing_contact(self):
        self.billing.type = "contact"
        rule = self._rule(mode="custom")
        self.assertIn("no billing contact", "\n".join(
            self.customer._taj_statement_scheduled_recipients(self.company, rule)["errors"],
        ))
        rule.to_partner_id = self.cc_contact
        self.assertFalse(self.customer._taj_statement_scheduled_recipients(self.company, rule)["errors"])

    # ------------------------------------------------------------------
    # Dispatcher on the new models
    # ------------------------------------------------------------------

    def _second_customer_fixture(self):
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))], partner=self.other)

    def _delivered_partners(self, now=delivery_tests.DUE_NOW):
        return self._run_cron(now).partner_id

    def test_default_off_and_one_custom_enabled_customer_sends_only_that_customer(self):
        self._april_fixture()
        self._second_customer_fixture()
        self._rule(self.other, mode="custom")
        self.assertFalse(self._settings().enabled)
        deliveries = self._run_cron()
        self.assertEqual(deliveries.partner_id, self.other)
        self.assertEqual(deliveries.state, "queued")
        self.assertEqual(deliveries.mail_id.email_to, '"Other Billing" <billing@other.example>')

    def test_excluded_customer_with_an_enabled_custom_rule_sends_and_a_paused_one_does_not(self):
        self._april_fixture()
        self._second_customer_fixture()
        self._settings().write({
            "enabled": True, "excluded_partner_ids": [Command.set((self.customer | self.other).ids)],
        })
        self._rule(self.customer, mode="custom", paused=True)
        self._rule(self.other, mode="custom")
        self.assertEqual(self._delivered_partners(), self.other)

    def test_default_on_sends_to_every_eligible_customer_with_a_receivable_ledger(self):
        self._april_fixture()
        self._second_customer_fixture()
        self._settings().write({"enabled": True})
        self.assertEqual(self._delivered_partners(), self.customer | self.other)

    def test_custom_rule_period_schedule_and_bookkeeping(self):
        self._april_fixture()
        rule = self._rule(mode="custom", frequency="daily", period_preset="last_30")
        rule.next_run_at = datetime(2026, 5, 1, 5, 0)
        deliveries = self._run_cron()
        self.assertEqual(len(deliveries), 1)
        # 08:00 EAT on 1 May: the last 30 completed days are 1 to 30 April.
        self.assertEqual((deliveries.period_start, deliveries.period_end), (date(2026, 4, 1), date(2026, 4, 30)))
        self.assertEqual(rule.last_run_at, datetime(2026, 5, 1, 5, 0))
        self.assertEqual(rule.next_run_at, datetime(2026, 5, 2, 5, 0))

    def test_custom_rule_sends_the_resolved_period_of_a_weekly_slot(self):
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))])
        self._rule(mode="custom", frequency="weekly", weekday="0", period_preset="previous_week")
        # Monday 4 May 2026, 08:00 EAT: the week before is Monday 27 April to Sunday 3 May.
        deliveries = self._run_cron(datetime(2026, 5, 4, 5, 30))
        self.assertEqual((deliveries.period_start, deliveries.period_end), (date(2026, 4, 27), date(2026, 5, 3)))
        self.assertFalse(self._run_cron(datetime(2026, 5, 5, 5, 30)) - deliveries)

    def test_lifetime_period_starts_at_the_first_posting(self):
        self._post(date(2026, 3, 20), self.usd, [(250_000, 100, date(2026, 4, 20))])
        self.assertEqual(self.customer._taj_statement_lifetime_start(self.company, date(2026, 4, 30)), date(2026, 3, 20))
        self.assertFalse(self.other._taj_statement_lifetime_start(self.company, date(2026, 4, 30)))
        self._rule(mode="custom", frequency="daily", period_preset="lifetime")
        deliveries = self._run_cron()
        self.assertEqual((deliveries.period_start, deliveries.period_end), (date(2026, 3, 20), date(2026, 4, 30)))

    def test_emergency_stop_and_disabled_rules_send_nothing_from_the_dispatcher(self):
        self._april_fixture()
        self._rule(mode="custom")
        self._settings().emergency_stop = True
        self.assertFalse(self._run_cron())
        self._settings().emergency_stop = False
        self._rule().mode = "disabled"
        self.assertFalse(self._run_cron())

    def test_processing_rechecks_the_effective_rule(self):
        self._april_fixture()
        self._enable_automation()
        base = {
            "company_id": self.company.id, "partner_id": self.customer.id, "period_start": date(2026, 4, 1),
            "period_end": date(2026, 4, 30), "delivery_type": "scheduled", "state": "processing",
        }
        delivery = self.env["taj.customer.statement.delivery"].sudo().create(base)
        self._settings().emergency_stop = True
        delivery._process_scheduled()
        self.assertEqual(delivery.state, "skipped")
        self.assertIn("emergency stop", delivery.reason)

    def test_rule_override_use_is_logged_on_the_delivery(self):
        self._april_fixture()
        self._rule(mode="custom", to_partner_id=self.cc_contact.id, frequency="daily")
        deliveries = self._run_cron()
        self.assertEqual(deliveries.mail_id.email_to, '"Fixture Finance" <finance@customer.example>')
        self.assertIn("Recipients taken from the customer rule override", deliveries.log)

    # ------------------------------------------------------------------
    # Access, partner shortcut, menus
    # ------------------------------------------------------------------

    def test_access_is_limited_to_the_statement_group_and_the_company(self):
        rule = self._rule()
        settings = self._settings()
        for record in (rule, settings):
            with self.assertRaises(AccessError):
                record.with_user(self.outsider).check_access("read")
            record.with_user(self.accountant).check_access("write")
            with self.assertRaises(AccessError):
                record.with_user(self.accountant).check_access("unlink")
        other_company = self.env["res.company"].create({"name": "Hidden rule company"})
        hidden_rule = self.rules.create({"company_id": other_company.id, "partner_id": self.customer.id})
        hidden_settings = self.env["taj.statement.settings"]._get_for_company(other_company)
        accountant = self.accountant.with_context(allowed_company_ids=self.company.ids)
        self.assertEqual(self.rules.with_user(accountant).search([]), rule)
        self.assertEqual(self.env["taj.statement.settings"].with_user(accountant).search([]), settings)
        with self.assertRaises(AccessError):
            hidden_rule.with_user(accountant).check_access("read")
        with self.assertRaises(AccessError):
            self.rules.with_user(self.outsider).search([])

    def test_partner_shortcut_opens_or_creates_the_rule_of_the_commercial_customer(self):
        self.assertFalse(self.rules.search([("partner_id", "=", self.customer.id)]))
        action = self.billing.with_user(self.accountant).with_company(self.company).action_open_taj_statement_rule()
        rule = self.rules.browse(action["res_id"])
        self.assertEqual(action["res_model"], "taj.statement.rule")
        self.assertEqual((rule.partner_id, rule.company_id, rule.mode), (self.customer, self.company, "inherit"))
        again = self.customer.with_user(self.accountant).with_company(self.company).action_open_taj_statement_rule()
        self.assertEqual(again["res_id"], rule.id)
        form = self.env["res.partner"].with_user(self.accountant).get_view(view_type="form")
        self.assertIn("action_open_taj_statement_rule", form["arch"])

    def test_menus_and_views_are_in_place(self):
        root = self.env.ref("taj_customer_statement.menu_customer_statement_root")
        config = self.env.ref("taj_customer_statement.menu_statement_configuration")
        self.assertEqual(config.parent_id, root)
        for xml_id, name in (
            ("menu_statement_settings", "Statement Settings"),
            ("menu_statement_rules", "Customer Rules"),
            ("menu_statement_delivery", "Delivery History"),
        ):
            menu = self.env.ref(f"taj_customer_statement.{xml_id}")
            self.assertEqual((menu.parent_id, menu.name), (config, name))
        self.assertEqual(
            self.env.ref("taj_customer_statement.menu_customer_statement").parent_id, root,
        )
        server_action = self.env.ref("taj_customer_statement.action_statement_rule_revert")
        self.assertEqual(server_action.binding_model_id.model, "taj.statement.rule")
        for view in ("list", "form", "search"):
            self.assertTrue(self.rules.get_view(view_type=view)["arch"])
