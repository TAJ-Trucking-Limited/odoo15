# -*- coding: utf-8 -*-
import logging

import psycopg2

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

_logger = logging.getLogger(__name__)

STATEMENT_GROUP = "taj_customer_statement.group_customer_statement"
# Odoo failure types that mean the mail server never accepted the message.
KNOWN_MAIL_FAILURES = {
    "mail_email_invalid", "mail_email_missing", "mail_from_invalid", "mail_from_missing",
    "mail_smtp", "mail_bl", "mail_optout", "mail_dup", "mail_spam",
}


class TajCustomerStatementDelivery(models.Model):
    """One email delivery of an issued statement, manual or scheduled.

    A scheduled delivery is unique per company, customer and reporting period.
    The issued dataset and files live on the issue; a retry reuses them.
    """

    _name = "taj.customer.statement.delivery"
    _description = "Customer Statement Delivery"
    _order = "create_date desc, id desc"
    _check_company_auto = True

    company_id = fields.Many2one("res.company", required=True, readonly=True, index=True)
    partner_id = fields.Many2one(
        "res.partner", string="Commercial Customer", required=True, readonly=True, index=True,
        check_company=True,
    )
    period_start = fields.Date(required=True, readonly=True)
    period_end = fields.Date(required=True, readonly=True)
    delivery_type = fields.Selection(
        [("manual", "Manual"), ("scheduled", "Scheduled")], required=True, readonly=True,
    )
    state = fields.Selection([
        ("queued", "Queued"),
        ("sent", "Sent"),
        ("failed", "Failed"),
        ("uncertain", "Needs Review"),
        ("skipped", "Skipped"),
    ], required=True, readonly=True, index=True)
    reason = fields.Text(readonly=True, help="Why the delivery was skipped, failed or needs review.")
    issue_id = fields.Many2one(
        "taj.customer.statement.issue", string="Issued Statement", readonly=True,
        check_company=True, ondelete="restrict", index="btree_not_null",
    )
    currency_scope = fields.Char(related="issue_id.currency_scope")
    email_from = fields.Char(string="From", readonly=True)
    email_to = fields.Char(string="To", readonly=True)
    email_cc = fields.Char(string="CC", readonly=True)
    attach_xlsx = fields.Boolean(string="Excel Attached", readonly=True)
    attachment_ids = fields.Many2many("ir.attachment", string="Sent Files", readonly=True)
    mail_id = fields.Many2one("mail.mail", string="Email", readonly=True, ondelete="set null", index="btree_not_null")
    requested_by_id = fields.Many2one("res.users", readonly=True)
    queued_at = fields.Datetime(string="Queued At", readonly=True)
    sent_at = fields.Datetime(string="Accepted At", readonly=True, help="Time the mail server accepted the email.")
    attempt_count = fields.Integer(string="Attempts", readonly=True)
    log = fields.Text(readonly=True)
    currency_summary = fields.Json(compute="_compute_currency_summary")

    _unique_scheduled_period = models.UniqueIndex(
        "(company_id, partner_id, period_start, period_end) WHERE delivery_type = 'scheduled'",
        "A scheduled statement already exists for this company, customer and period.",
    )

    @api.depends("partner_id", "period_start", "period_end", "issue_id")
    def _compute_display_name(self):
        for delivery in self:
            delivery.display_name = (
                f"{delivery.issue_id.name or delivery.partner_id.display_name} "
                f"({delivery.period_start} - {delivery.period_end})"
            )

    @api.depends("issue_id")
    def _compute_currency_summary(self):
        for delivery in self:
            presentation = (delivery.issue_id.dataset or {}).get("presentation", {})
            delivery.currency_summary = [
                {
                    "currency": position["currency"],
                    "closing": position["display"]["closing"],
                    "overdue": position["display"]["gross_overdue"],
                }
                for position in presentation.get("currency_positions", [])
            ]

    # ------------------------------------------------------------------
    # Queueing and outcomes
    # ------------------------------------------------------------------

    @api.model
    def _create_for_issue(self, issue, recipients, delivery_type, attach_xlsx=False, override_note=False):
        """Record a delivery for an issued statement and put its email in the mail queue.

        ``override_note`` is the log line for recipients an operator changed from the
        customer's configured contacts.
        """
        delivery = self.sudo().create({
            "company_id": issue.company_id.id,
            "partner_id": issue.partner_id.id,
            "period_start": issue.period_start,
            "period_end": issue.period_end,
            "delivery_type": delivery_type,
            "state": "queued",
            "issue_id": issue.id,
            "attach_xlsx": attach_xlsx,
            "requested_by_id": self.env.uid,
        })
        delivery._queue_mail(recipients)
        if override_note:
            delivery._append_log(override_note)
        return delivery.sudo(False)

    def _queue_mail(self, recipients):
        """Queue one email through the native mail queue with the archived files."""
        self.ensure_one()
        delivery = self.sudo()
        issue = delivery.issue_id.with_context(bin_size=False)
        if not issue.pdf_file or (delivery.attach_xlsx and not issue.xlsx_file):
            raise UserError(_("The issued statement files are unavailable."))
        if not delivery.attachment_ids:
            files = [(issue.pdf_filename, issue.pdf_file)]
            if delivery.attach_xlsx:
                files.append((issue.xlsx_filename, issue.xlsx_file))
            delivery.attachment_ids = self.env["ir.attachment"].sudo().create([
                {
                    "name": name, "datas": datas, "type": "binary",
                    "res_model": issue._name, "res_id": issue.id,
                }
                for name, datas in files
            ])
        template = self.env.ref("taj_customer_statement.mail_template_customer_statement")
        mail_id = template.sudo().send_mail(delivery.id, force_send=False, email_values={
            "email_from": recipients["email_from"],
            "email_to": recipients["email_to"],
            "email_cc": recipients["email_cc"],
            "recipient_ids": [],
            "attachment_ids": [fields.Command.set(delivery.attachment_ids.ids)],
            "auto_delete": False,
        })
        now = fields.Datetime.now()
        delivery.write({
            "state": "queued",
            "reason": False,
            "mail_id": mail_id,
            "email_from": recipients["email_from"],
            "email_to": recipients["email_to"],
            "email_cc": recipients["email_cc"],
            "queued_at": now,
            "sent_at": False,
            "attempt_count": delivery.attempt_count + 1,
        })
        delivery._append_log(_(
            "Attempt %(attempt)s queued by %(user)s to %(to)s%(cc)s.",
            attempt=delivery.attempt_count, user=self.env.user.name, to=recipients["email_to"],
            cc=f" CC {recipients['email_cc']}" if recipients["email_cc"] else "",
        ))

    def _record_mail_outcome(self, delivered_any, failure_type, failure_reason):
        """Map the mail queue result. Only a clean acceptance counts as sent."""
        now = fields.Datetime.now()
        for delivery in self.sudo():
            if not failure_type:
                values = {"state": "sent", "sent_at": now, "reason": False}
                note = _("Accepted by the mail server.")
            elif not delivered_any and failure_type in KNOWN_MAIL_FAILURES:
                values = {"state": "failed", "reason": failure_reason or failure_type}
                note = _("Known failure (%s); retry is allowed.", failure_type)
            else:
                values = {
                    "state": "uncertain",
                    "reason": failure_reason or failure_type,
                }
                note = _("Uncertain outcome (%s); operator review is required before any retry.", failure_type)
            delivery.write(values)
            delivery._append_log(note)

    def _append_log(self, note):
        for delivery in self.sudo():
            stamp = fields.Datetime.to_string(fields.Datetime.now())
            delivery.log = f"{delivery.log or ''}{stamp} {note}\n"

    @api.model
    def _flag_lost_mails(self):
        """A queued email that was cancelled or deleted outside this flow is uncertain."""
        lost = self.sudo().search([("state", "=", "queued")]).filtered(
            lambda delivery: not delivery.mail_id or delivery.mail_id.state == "cancel",
        )
        if lost:
            lost.write({"state": "uncertain", "reason": _("The queued email was cancelled or removed.")})
            lost._append_log(_("Queued email missing; operator review is required."))

    # ------------------------------------------------------------------
    # Operator actions
    # ------------------------------------------------------------------

    def _check_operator(self):
        if not self.env.user.has_group(STATEMENT_GROUP):
            raise AccessError(_("Customer Statement access is required."))
        self.check_access("read")

    def action_retry(self):
        """Retry a known failure with the original issued files."""
        for delivery in self:
            delivery._check_operator()
            if delivery.state != "failed":
                raise UserError(_("Only a failed delivery can be retried. Review uncertain deliveries first."))
            if not delivery.issue_id:
                delivery._process_scheduled()
                continue
            recipients = delivery._retry_recipients()
            old_mail = delivery.sudo().mail_id
            if old_mail.state in ("exception", "outgoing"):
                # Stop the failed message from being resent from the technical mail queue.
                old_mail.write({"state": "cancel"})
            delivery._queue_mail(recipients)
        return True

    def _retry_recipients(self):
        """Keep the recipients of the original delivery, including an operator's override.

        Only the sender comes from the company setting again.
        """
        self.ensure_one()
        delivery = self.sudo()
        sender, errors = self.env["res.partner"]._taj_statement_sender(delivery.company_id)
        if not delivery.email_to:
            errors.append(_("The delivery has no recipient to retry."))
        if errors:
            raise UserError("\n".join(errors))
        return {
            "email_from": sender, "email_to": delivery.email_to, "email_cc": delivery.email_cc or "",
            "errors": [],
        }

    def action_confirm_delivered(self):
        self._review_uncertain("sent", _("Operator confirmed the email was delivered."))

    def action_confirm_not_delivered(self):
        self._review_uncertain("failed", _("Operator confirmed the email was not delivered; retry is allowed."))

    def _review_uncertain(self, state, note):
        for delivery in self:
            delivery._check_operator()
            if delivery.state != "uncertain":
                raise UserError(_("Only a delivery that needs review can be confirmed."))
            delivery.sudo().write({"state": state})
            delivery._append_log(f"{note} ({self.env.user.name})")

    def action_open_issue(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "taj.customer.statement.issue",
            "res_id": self.issue_id.id,
            "view_mode": "form",
        }

    # ------------------------------------------------------------------
    # Scheduled delivery
    # ------------------------------------------------------------------

    @api.model
    def _cron_send_scheduled(self, now=None):
        """The single scheduled action: send due monthly statements to opted-in customers."""
        now = now or fields.Datetime.now()
        self._flag_lost_mails()
        companies = self.env["res.company"].sudo().search([("taj_statement_auto_send", "=", True)])
        for company in companies:
            if company.taj_statement_emergency_stop:
                _logger.info("Customer Statement emergency stop is active for company %s.", company.id)
                continue
            period = company._taj_statement_due_period(now)
            if not period:
                continue
            scoped = self.with_company(company).with_context(allowed_company_ids=company.ids)
            partners = scoped.env["res.partner"].search([("taj_statement_auto_send", "=", True)])
            done = scoped.search([
                ("company_id", "=", company.id), ("delivery_type", "=", "scheduled"),
                ("period_start", "=", period[0]), ("period_end", "=", period[1]),
            ]).partner_id
            for partner in partners.filtered(lambda p: p.commercial_partner_id == p) - done:
                scoped._run_scheduled_customer(company, partner, *period)

    @api.model
    def _run_scheduled_customer(self, company, partner, period_start, period_end):
        base = {
            "company_id": company.id, "partner_id": partner.id,
            "period_start": period_start, "period_end": period_end,
            "delivery_type": "scheduled", "requested_by_id": self.env.uid,
        }
        claimed = self.sudo().search_count([
            (key, "=", value) for key, value in base.items() if key != "requested_by_id"
        ], limit=1)
        if claimed:
            return self.browse()
        try:
            with self.env.cr.savepoint():
                delivery = self.sudo().create({**base, "state": "skipped", "reason": _("Processing")})
        except psycopg2.IntegrityError:
            # Another run already claimed this company, customer and period.
            return self.browse()
        try:
            with self.env.cr.savepoint():
                delivery._process_scheduled()
        except Exception as error:  # noqa: BLE001 - one customer must not stop the others
            _logger.exception("Scheduled Customer Statement failed for partner %s.", partner.id)
            delivery.write({"state": "failed", "reason": _("Could not issue or queue: %s", error)})
            delivery._append_log(_("Known failure before queueing; nothing was sent."))
        return delivery

    def _process_scheduled(self):
        """Evaluate, issue and queue one scheduled delivery. Skips record their reason."""
        self.ensure_one()
        delivery = self.sudo()
        company, partner = delivery.company_id, delivery.partner_id
        if company.taj_statement_emergency_stop or not company.taj_statement_auto_send:
            return delivery._skip(_("Automatic delivery is off or stopped for the company."))
        if not partner.with_company(company).taj_statement_auto_send:
            return delivery._skip(_("The customer is not opted in to automatic statements."))
        wizard = self.env["taj.customer.statement.wizard"].with_company(company).with_context(
            allowed_company_ids=company.ids,
        ).create({
            "company_id": company.id, "partner_id": partner.id,
            "period_start": delivery.period_start, "period_end": delivery.period_end,
        })
        # One statement exists per company, customer, period and scope. When the unified
        # statement was already issued, the latest issue of its chain is sent as it is.
        existing = wizard._latest_archived_issue()
        if existing:
            statement = existing.dataset["statement"]
        else:
            statement = wizard._generate_statement()
            if not statement.get("can_issue"):
                return delivery._skip(_("The statement has scope warnings and needs Accounting review."))
        currencies = self.env["res.currency"]
        qualifying = [
            position["currency"] for position in statement["currency_positions"]
            if not currencies.browse(position["currency_id"]).is_zero(position["outstanding"])
            and position["outstanding"] > 0
        ]
        if not qualifying:
            return delivery._skip(_("No currency has a positive outstanding balance (zero or credit only)."))
        recipients = partner._taj_statement_recipients(company)
        if recipients["errors"]:
            return delivery._skip("\n".join(recipients["errors"]))
        if existing:
            issue = existing
            note = _(
                "Statement %(ref)s already exists for this period; the latest issue of its chain "
                "was sent as it is and no new statement was issued.", ref=issue.name,
            )
            _logger.info("Scheduled Customer Statement for partner %s reuses issue %s.", partner.id, issue.id)
        else:
            # A qualifying run issues the complete unified statement.
            issue = wizard._issue_statement(statement)
            note = False
        delivery.write({"issue_id": issue.id, "attach_xlsx": False})
        delivery._queue_mail(recipients)
        if note:
            delivery._append_log(note)
        delivery._append_log(_("Qualifying currencies: %s.", ", ".join(qualifying)))
        return delivery

    def _skip(self, reason):
        self.sudo().write({"state": "skipped", "reason": reason})
        self._append_log(_("Skipped: %s", reason))
        return self
