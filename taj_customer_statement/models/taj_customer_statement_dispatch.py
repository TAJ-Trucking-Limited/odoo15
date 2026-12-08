# -*- coding: utf-8 -*-
"""The scheduled dispatcher of Customer Statements (spec section 14).

Every five minutes the dispatcher looks at each company. For each customer it
resolves the effective rule, works out which schedule slots have come due since the
last processed one, and claims each slot as a run (a ``taj.customer.statement.delivery``
row with ``delivery_type = 'scheduled'``). The claim is an INSERT guarded by a unique
index on (company, customer, UTC slot), so two dispatchers can never both own a slot.

Schedule state is derived from the run table: the last processed slot of a customer
is the latest ``scheduled_slot`` of its runs. Skipped runs are rows too, so the
schedule advances for every processed slot, for Inherit customers as well as custom
rules. A custom rule additionally shows ``last_run_at`` and ``next_run_at``.
"""
import logging
from datetime import timedelta

import psycopg2

from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError

from .statement_schedule import next_slot, slot_local_date, statement_period
from .taj_customer_statement_delivery import MAX_RETRIES

_logger = logging.getLogger(__name__)

# A customer that never ran: only a slot of the last day is still sent. A slot older than
# that was before the schedule was switched on and is not sent late.
FIRST_RUN_GRACE = timedelta(days=1)
# After an outage, older missed slots are logged as skipped runs back this far.
MISSED_LOOKBACK = timedelta(days=35)
MAX_SLOTS_PER_TICK = 100


class TajCustomerStatementDispatch(models.Model):
    _inherit = "taj.customer.statement.delivery"

    # ------------------------------------------------------------------
    # The cron entry point
    # ------------------------------------------------------------------

    @api.model
    def _cron_dispatch(self, now=None):
        """The scheduled action: claim and process every slot that is due, for every company."""
        now = now or fields.Datetime.now()
        self._flag_lost_mails()
        for company in self.env["res.company"].sudo().search([]):
            scoped = self.with_company(company).with_context(allowed_company_ids=company.ids)
            scoped._dispatch_company(company, now)

    @api.model
    def _dispatch_company(self, company, now):
        settings = self.env["taj.statement.settings"]._get_for_company(company)
        if settings.emergency_stop:
            # The emergency stop suspends everything: nothing is claimed, and mail that
            # was queued but not yet sent is withdrawn.
            self._cancel_unsent(company)
            return
        self._cancel_unsent(company)
        self._retry_due(company, now)
        rules = self.env["taj.statement.rule"].sudo()
        for partner in rules._taj_statement_scheduled_partners(company):
            try:
                with self.env.cr.savepoint():
                    self._dispatch_customer(company, partner, now)
            except Exception:  # noqa: BLE001 - one customer must not stop the others
                _logger.exception("Customer Statement dispatch failed for partner %s.", partner.id)

    @api.model
    def _dispatch_customer(self, company, partner, now):
        rules = self.env["taj.statement.rule"].sudo()
        outcome = rules._taj_statement_effective_rule(partner, company)
        if not outcome["send"]:
            _logger.info(
                "Customer Statement not sent to partner %s in company %s: %s",
                partner.id, company.id, outcome["code"],
            )
            return
        config = outcome["config"]
        slots = self._due_slots(company, partner, config, now)
        if not slots:
            return
        latest = slots[-1]
        for slot in slots[:-1]:
            self._claim_run(company, partner, outcome, slot, state="skipped", reason=_(
                "Missed slot: the dispatcher did not run at this time; only the latest missed slot, "
                "%s UTC, is processed.", fields.Datetime.to_string(latest),
            ))
        run = self._claim_run(company, partner, outcome, latest)
        if run:
            run._run_claimed(now)
        rule = outcome["rule"]
        if outcome["source"] == "custom":
            rule.write({"last_run_at": latest, "next_run_at": next_slot(config, max(now, latest))})

    @api.model
    def _due_slots(self, company, partner, config, now):
        """The slots to process, oldest first: those after the last processed slot, up to now."""
        last = self.sudo().search([
            ("company_id", "=", company.id), ("partner_id", "=", partner.id),
            ("delivery_type", "=", "scheduled"), ("scheduled_slot", "!=", False),
        ], order="scheduled_slot desc", limit=1).scheduled_slot
        cursor = max(last, now - MISSED_LOOKBACK) if last else now - FIRST_RUN_GRACE
        slots = []
        while len(slots) < MAX_SLOTS_PER_TICK:
            slot = next_slot(config, cursor)
            if not slot or slot > now:
                break
            slots.append(slot)
            cursor = slot
        return slots

    # ------------------------------------------------------------------
    # Claiming
    # ------------------------------------------------------------------

    @api.model
    def _claim_run(self, company, partner, outcome, slot, state="processing", reason=False):
        """Claim a slot: insert its run under a savepoint; an empty record means someone else owns it.

        The unique index on (company, customer, slot) is the lock. A concurrent
        dispatcher blocks on the index until the first one finishes, then gets an
        IntegrityError and treats the slot as already claimed.
        """
        config = outcome["config"]
        slot_key = [
            ("company_id", "=", company.id), ("partner_id", "=", partner.id),
            ("delivery_type", "=", "scheduled"), ("scheduled_slot", "=", slot),
        ]
        if self.sudo().search_count(slot_key, limit=1):
            return self.browse()
        scheduled_date = slot_local_date(slot, config)
        lifetime_start = (
            partner._taj_statement_lifetime_start(company, scheduled_date - timedelta(days=1))
            if config["period_preset"] == "lifetime" else False
        )
        period_start, period_end = statement_period(
            config["period_preset"], scheduled_date, config["period_days"], lifetime_start or None,
        )
        try:
            with self.env.cr.savepoint():
                run = self.sudo().create({
                    "company_id": company.id, "partner_id": partner.id,
                    "period_start": period_start, "period_end": period_end,
                    "delivery_type": "scheduled", "scheduled_slot": slot,
                    "state": state, "reason": reason,
                    "config_snapshot": {**config, "source": outcome["source"], "rule_id": outcome["rule"].id},
                    "requested_by_id": self.env.uid,
                })
        except psycopg2.IntegrityError:
            return self.browse()
        if state == "skipped":
            run._append_log(_("Skipped: %s", reason))
        return run

    # ------------------------------------------------------------------
    # Processing one claimed run
    # ------------------------------------------------------------------

    def _run_claimed(self, now=None):
        """Process a claimed run so that its failure never stops the other customers.

        A refusal that a person has to fix (UserError, such as a missing sequence) fails
        the run at once. Any other error may pass, so the run waits and retries.
        """
        self.ensure_one()
        delivery = self.sudo()
        now = now or fields.Datetime.now()
        try:
            with self.env.cr.savepoint():
                delivery._process_scheduled(now)
        except UserError as error:
            _logger.warning("Scheduled Customer Statement for partner %s failed: %s", delivery.partner_id.id, error)
            delivery._fail(_("Could not issue or queue: %s", error))
        except Exception as error:  # noqa: BLE001
            _logger.exception("Scheduled Customer Statement failed for partner %s.", delivery.partner_id.id)
            delivery._schedule_retry(_("Could not issue or queue: %s", error), now)
        return delivery

    def _process_scheduled(self, now=None):
        """Evaluate, issue and queue one scheduled run. A run that sends nothing records why."""
        self.ensure_one()
        delivery = self.sudo()
        now = now or fields.Datetime.now()
        company, partner = delivery.company_id, delivery.partner_id
        rules = self.env["taj.statement.rule"].sudo()
        effective = rules._taj_statement_effective_rule(partner, company)
        if not effective["send"]:
            return delivery._skip(effective["reason"])
        config = effective["config"]
        delivery.config_snapshot = {**config, "source": effective["source"], "rule_id": effective["rule"].id}

        wizard = self.env["taj.customer.statement.wizard"].with_company(company).with_context(
            allowed_company_ids=company.ids,
        ).create({
            "company_id": company.id, "partner_id": partner.id,
            "period_start": delivery.period_start, "period_end": delivery.period_end,
            "statement_mode": config["statement_mode"],
        })
        statement = wizard._generate_statement()
        if not statement.get("can_issue"):
            return delivery._skip(_("The statement has scope warnings and needs Accounting review."))
        scopes = wizard._statement_scopes(statement)
        if not scopes:
            return delivery._skip(_("The customer has no receivable balance or activity for this period."))

        # One statement per scope. An archived statement of the same period is sent as it
        # is, so the figures the conditions see are the ones the customer receives.
        archived = {currency: wizard._latest_archived_issue(currency) for currency in scopes}
        evaluation = []
        for currency in scopes:
            source = archived[currency].dataset["statement"] if archived[currency] else statement
            passed, why = delivery._check_conditions(currency, source, config)
            evaluation.append((currency, source, passed, why))
        delivery.currency_totals = delivery._currency_totals(evaluation)
        qualifying = [currency for currency, _source, passed, _why in evaluation if passed]
        if not qualifying:
            return delivery._skip(_("No statement meets the send conditions: %s", "; ".join(
                why for _currency, _source, passed, why in evaluation if not passed
            )))

        recipients = partner._taj_statement_scheduled_recipients(company, effective["rule"])
        if recipients["errors"]:
            # Flagged, not guessed: this customer fails with the reason, the others carry on.
            return delivery._fail("\n".join(recipients["errors"]))

        issues = self.env["taj.customer.statement.issue"]
        number = False
        notes = []
        for currency in qualifying:
            if archived[currency]:
                issues |= archived[currency]
                notes.append(_(
                    "Statement %(ref)s already exists for this period; the latest issue of its chain "
                    "was sent as it is and no new statement was issued.", ref=archived[currency].name,
                ))
                _logger.info(
                    "Scheduled Customer Statement for partner %s reuses issue %s.", partner.id, archived[currency].id,
                )
                continue
            number = number or wizard._next_statement_number()
            issues |= wizard._issue_statement(statement, currency=currency, number=number)

        # Recheck just before queueing: a stop or a rule change since this run started wins.
        effective = rules._taj_statement_effective_rule(partner, company)
        if not effective["send"]:
            return delivery._cancel(effective["reason"])

        fmt = config["report_format"]
        delivery.write({
            "issue_ids": [Command.set(issues.ids)],
            "attach_pdf": fmt in ("pdf", "both"),
            "attach_xlsx": fmt in ("xlsx", "both"),
            "currency_totals": delivery._currency_totals(evaluation, issues),
        })
        delivery._queue_mail(recipients)
        for note in notes:
            delivery._append_log(note)
        if recipients["override_note"]:
            delivery._append_log(recipients["override_note"])
        all_currencies = _("All Currencies")
        delivery._append_log(_(
            "Qualifying statements: %s.", ", ".join(currency.name or all_currencies for currency in qualifying),
        ))
        return delivery

    # ------------------------------------------------------------------
    # Send conditions
    # ------------------------------------------------------------------

    def _check_conditions(self, currency, statement, config):
        """Apply the enabled send conditions to one statement scope; return ``(passed, reason)``.

        A per-currency statement is judged on its own currency. The unified statement
        (an empty ``currency``) is judged as a whole: it has a zero balance only when
        every currency is zero, no activity only when no currency moved, and it meets
        the minimum when at least one currency does. Currencies are never added.
        Every enabled condition must pass.
        """
        positions = [
            position for position in statement.get("currency_positions", [])
            if not currency or position["currency_id"] == currency.id
        ]
        currencies = self.env["res.currency"]
        label = currency.name or _("All Currencies")

        def zero(position, field):
            return currencies.browse(position["currency_id"]).is_zero(position[field])

        failed = []
        if config["skip_zero_balance"] and all(zero(position, "closing") for position in positions):
            failed.append(_("%s has a zero balance", label))
        if config["skip_no_activity"] and all(
            zero(position, "debits") and zero(position, "credits") and zero(position, "allocation_effect")
            for position in positions
        ):
            failed.append(_("%s has no activity in the period", label))
        if config["min_balance_enabled"] and not any(
            position["closing"] > 0 and position["closing"] >= config["min_balance_amount"]
            for position in positions
        ):
            failed.append(_("%(label)s balance is below the minimum positive balance of %(minimum).2f",
                            label=label, minimum=config["min_balance_amount"]))
        return not failed, "; ".join(failed)

    def _currency_totals(self, evaluation, issues=None):
        """The per-currency figures kept on the run: totals, whether each qualified, its reference."""
        presenter_text = self.env["taj.customer.statement.presentation"]._amount_text
        references = {issue.currency_id.id: issue.name for issue in issues or []}
        unified_reference = (issues[:1].name if issues else False)
        totals = []
        for currency, source, passed, why in evaluation:
            for position in source.get("currency_positions", []):
                if currency and position["currency_id"] != currency.id:
                    continue
                totals.append({
                    "currency": position["currency"],
                    "opening": position["opening"], "debit": position["debits"],
                    "credit": position["credits"], "closing": position["closing"],
                    "overdue": position["gross_overdue"],
                    "display_closing": presenter_text(position["closing"], position["currency_id"]),
                    "qualified": passed, "reason": why or False,
                    "reference": references.get(currency.id) if currency else unified_reference,
                })
        return totals

    # ------------------------------------------------------------------
    # Outcomes without a mail
    # ------------------------------------------------------------------

    def _skip(self, reason):
        """The run has nothing to send. Its slot still counts as processed."""
        self.sudo().write({"state": "skipped", "reason": reason, "next_attempt_at": False})
        self._append_log(_("Skipped: %s", reason))
        return self

    def _fail(self, reason):
        self.sudo().write({"state": "failed", "reason": reason, "next_attempt_at": False})
        self._append_log(_("Failed: %s", reason))
        return self

    def _cancel(self, reason):
        """Stop a run that has not been sent. Its queued email, if still unsent, is withdrawn."""
        for delivery in self.sudo():
            mail = delivery.mail_id
            delivery.write({"state": "cancelled", "reason": reason, "next_attempt_at": False})
            # The run is marked first, so the lost-mail check does not flag the withdrawn email.
            if mail and mail.state == "outgoing":
                mail.write({"state": "cancel"})
            delivery._append_log(_("Cancelled: %s", reason))
        return self

    def _schedule_retry(self, reason, now):
        """A failure that may pass: wait and try this same run again, up to MAX_RETRIES times."""
        self.ensure_one()
        delivery = self.sudo()
        attempts = delivery.attempt_count + 1
        if attempts > MAX_RETRIES:
            delivery.attempt_count = attempts
            return delivery._fail(reason)
        retry_at = now + delivery._backoff(attempts)
        delivery.write({
            "state": "retry", "reason": reason, "attempt_count": attempts, "next_attempt_at": retry_at,
        })
        delivery._append_log(_(
            "Attempt %(attempt)s failed (%(reason)s); the same run retries after %(at)s UTC.",
            attempt=attempts, reason=reason, at=fields.Datetime.to_string(retry_at),
        ))
        return delivery

    @api.model
    def _cancel_unsent(self, company, partner=None):
        """Cancel the scheduled runs of a company (or one customer) that may no longer send.

        A run that is waiting to retry, or whose email is still ``outgoing``, is
        cancelled when its customer's effective rule no longer sends: the emergency stop,
        a disabled or paused rule, or lost eligibility. Already sent mail is left alone.
        """
        domain = [
            ("company_id", "=", company.id), ("delivery_type", "=", "scheduled"),
            ("state", "in", ("queued", "retry")),
        ]
        if partner:
            domain.append(("partner_id", "=", partner.commercial_partner_id.id))
        rules = self.env["taj.statement.rule"].sudo()
        for delivery in self.sudo().search(domain):
            if delivery.state == "queued" and delivery.mail_id.state != "outgoing":
                continue
            outcome = rules._taj_statement_effective_rule(delivery.partner_id, company)
            if not outcome["send"]:
                delivery._cancel(outcome["reason"])

    @api.model
    def _retry_due(self, company, now):
        """Try again the runs of a company whose wait is over, after rechecking their eligibility."""
        rules = self.env["taj.statement.rule"].sudo()
        due = self.sudo().search([
            ("company_id", "=", company.id), ("delivery_type", "=", "scheduled"),
            ("state", "=", "retry"), ("next_attempt_at", "<=", now),
        ], order="next_attempt_at, id")
        for delivery in due:
            outcome = rules._taj_statement_effective_rule(delivery.partner_id, company)
            if not outcome["send"]:
                delivery._cancel(outcome["reason"])
                continue
            if not delivery.issue_ids:
                delivery._run_claimed(now)
                continue
            try:
                with self.env.cr.savepoint():
                    delivery._queue_mail(delivery._retry_recipients())
            except UserError as error:
                delivery._fail(str(error))
            except Exception as error:  # noqa: BLE001
                _logger.exception("Customer Statement mail retry failed for delivery %s.", delivery.id)
                delivery._schedule_retry(_("Could not queue the email: %s", error), now)
