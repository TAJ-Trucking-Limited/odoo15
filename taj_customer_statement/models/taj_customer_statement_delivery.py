# -*- coding: utf-8 -*-
from datetime import timedelta

from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import html_escape
from odoo.tools.misc import format_date

from .statement_schedule import render_mail_text

STATEMENT_GROUP = "taj_customer_statement.group_customer_statement"
# Odoo failure types that mean the mail server never accepted the message.
KNOWN_MAIL_FAILURES = {
    "mail_email_invalid", "mail_email_missing", "mail_from_invalid", "mail_from_missing",
    "mail_smtp", "mail_bl", "mail_optout", "mail_dup", "mail_spam",
}
# A scheduled run that fails in a way that may pass (generation error, known mail failure)
# is tried again up to MAX_RETRIES times, waiting longer each time. After that it is Failed
# and an operator can use Retry.
MAX_RETRIES = 3
BACKOFF_MINUTES = (5, 15, 60)


class TajCustomerStatementDelivery(models.Model):
    """One email delivery of an issued statement, manual or scheduled (the Delivery History).

    A scheduled delivery is the run of one scheduled slot: it is unique per company,
    customer and scheduled UTC slot, and the dispatcher claims it before any work
    starts. The issued dataset and files live on the issue; a retry reuses them.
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
    scheduled_slot = fields.Datetime(
        string="Scheduled Time", readonly=True, index=True,
        help="The UTC slot a scheduled run belongs to. Empty for a manual delivery.",
    )
    state = fields.Selection([
        ("processing", "Processing"),
        ("retry", "Waiting to Retry"),
        ("queued", "Queued"),
        ("sent", "Sent"),
        ("failed", "Failed"),
        ("uncertain", "Needs Review"),
        ("skipped", "Skipped"),
        ("cancelled", "Cancelled"),
    ], string="Status", required=True, readonly=True, index=True)
    reason = fields.Text(
        string="Error / Reason", readonly=True,
        help="Why the delivery was skipped, cancelled, failed or needs review.",
    )
    next_attempt_at = fields.Datetime(
        string="Next Attempt", readonly=True, help="When the dispatcher tries a waiting run again (UTC).",
    )
    config_snapshot = fields.Json(
        string="Rule Snapshot", readonly=True,
        help="The effective configuration (schedule, conditions, format, mode, email text) this run used.",
    )
    currency_totals = fields.Json(
        string="Currency Totals", readonly=True,
        help="Opening, debit, credit, closing and overdue of each currency, whether it qualified, and its "
             "statement reference. Currencies are never added together.",
    )
    issue_ids = fields.Many2many(
        "taj.customer.statement.issue", "taj_statement_delivery_issue_rel", "delivery_id", "issue_id",
        string="Issued Statements", readonly=True, check_company=True,
        help="The statements this email carries: one per currency in per-currency mode.",
    )
    issue_id = fields.Many2one(
        "taj.customer.statement.issue", string="Issued Statement", compute="_compute_issue_id", store=True,
        check_company=True, ondelete="restrict", index="btree_not_null",
        help="The first issued statement of this email.",
    )
    reference_summary = fields.Char(string="Statement Reference", compute="_compute_reference_summary", store=True)
    currency_scope = fields.Char(compute="_compute_reference_summary", store=True)
    email_from = fields.Char(string="From", readonly=True)
    email_to = fields.Char(string="To", readonly=True)
    email_cc = fields.Char(string="CC", readonly=True)
    attach_pdf = fields.Boolean(string="PDF Attached", readonly=True, default=True)
    attach_xlsx = fields.Boolean(string="Excel Attached", readonly=True)
    report_format = fields.Selection(
        [("pdf", "PDF"), ("xlsx", "Excel"), ("both", "PDF and Excel")], string="Format",
        compute="_compute_report_format", store=True,
    )
    attachment_ids = fields.Many2many("ir.attachment", string="Sent Files", readonly=True)
    mail_id = fields.Many2one("mail.mail", string="Email", readonly=True, ondelete="set null", index="btree_not_null")
    requested_by_id = fields.Many2one("res.users", readonly=True)
    queued_at = fields.Datetime(string="Queued At", readonly=True)
    sent_at = fields.Datetime(string="Accepted At", readonly=True, help="Time the mail server accepted the email.")
    attempt_count = fields.Integer(
        string="Attempts", readonly=True,
        help="Failed generation attempts plus emails queued, counted over the life of this delivery.",
    )
    log = fields.Text(readonly=True)
    currency_summary = fields.Json(compute="_compute_currency_summary")

    # The atomic claim: the first insert for a slot wins, any other raises IntegrityError.
    _unique_scheduled_slot = models.UniqueIndex(
        "(company_id, partner_id, scheduled_slot) WHERE delivery_type = 'scheduled'",
        "A scheduled statement was already claimed for this company, customer and slot.",
    )

    @api.depends("partner_id", "period_start", "period_end", "issue_id")
    def _compute_display_name(self):
        for delivery in self:
            delivery.display_name = (
                f"{delivery.issue_id.name or delivery.partner_id.display_name} "
                f"({delivery.period_start} - {delivery.period_end})"
            )

    @api.depends("attach_pdf", "attach_xlsx")
    def _compute_report_format(self):
        for delivery in self:
            delivery.report_format = (
                "both" if delivery.attach_pdf and delivery.attach_xlsx
                else "xlsx" if delivery.attach_xlsx else "pdf"
            )

    @api.depends("issue_ids")
    def _compute_issue_id(self):
        for delivery in self:
            delivery.issue_id = delivery.issue_ids.sorted(lambda issue: (issue.name, issue.id))[:1]

    @api.depends("issue_ids.name", "issue_ids.currency_scope")
    def _compute_reference_summary(self):
        for delivery in self:
            issues = delivery.issue_ids.sorted(lambda issue: (issue.name, issue.id))
            delivery.reference_summary = ", ".join(issues.mapped("name"))
            delivery.currency_scope = ", ".join(issues.mapped("currency_scope"))

    @api.depends("issue_ids")
    def _compute_currency_summary(self):
        for delivery in self:
            delivery.currency_summary = [
                {
                    "currency": position["currency"],
                    "closing": position["display"]["closing"],
                    "overdue": position["display"]["gross_overdue"],
                }
                for issue in delivery.issue_ids.sorted(lambda issue: (issue.name, issue.id))
                for position in (issue.dataset or {}).get("presentation", {}).get("currency_positions", [])
            ]

    # ------------------------------------------------------------------
    # Queueing and outcomes
    # ------------------------------------------------------------------

    @api.model
    def _create_for_issues(self, issues, recipients, delivery_type, attach_xlsx=False, override_note=False):
        """Record one delivery for issued statements and put its email in the mail queue.

        One email carries every statement given (one per currency in per-currency
        mode), each with its own attachment.

        ``override_note`` is the log line for recipients an operator changed from the
        customer's configured contacts.
        """
        issue = issues[:1]
        delivery = self.sudo().create({
            "company_id": issue.company_id.id,
            "partner_id": issue.partner_id.id,
            "period_start": issue.period_start,
            "period_end": issue.period_end,
            "delivery_type": delivery_type,
            "state": "queued",
            "issue_ids": [Command.set(issues.ids)],
            "attach_xlsx": attach_xlsx,
            "requested_by_id": self.env.uid,
        })
        delivery._queue_mail(recipients)
        if override_note:
            delivery._append_log(override_note)
        if delivery_type == "manual":
            issue.partner_id._taj_statement_audit(
                issue.company_id, _("sent by email"),
                _(
                    "%(refs)s to %(to)s (delivery %(delivery)s)",
                    refs=delivery.reference_summary, to=recipients["email_to"], delivery=delivery.display_name,
                ),
            )
        return delivery.sudo(False)

    def _attachment_files(self):
        """The ``(issue, filename, content)`` triples this delivery attaches, per its format."""
        self.ensure_one()
        issues = self.issue_ids.with_context(bin_size=False).sorted(lambda issue: (issue.name, issue.id))
        files = []
        for issue in issues:
            if self.attach_pdf:
                files.append((issue, issue.pdf_filename, issue.pdf_file))
            if self.attach_xlsx:
                files.append((issue, issue.xlsx_filename, issue.xlsx_file))
        return files

    def _mail_text_values(self):
        """The subject and HTML body of a scheduled run, rendered from its rule snapshot.

        Only the placeholders {customer}, {company}, {period}, {balance} and {reference}
        are replaced, by plain text substitution: no expression or attribute is ever
        evaluated. The configured text and every value are HTML-escaped. Without a
        snapshot (a manual delivery) nothing is returned and the mail template is used.
        """
        self.ensure_one()
        config = self.config_snapshot
        if not config or not config.get("mail_subject"):
            return {}
        values = {
            "customer": self.partner_id.name or "",
            "company": self.company_id.name or "",
            "period": f"{format_date(self.env, self.period_start)} - {format_date(self.env, self.period_end)}",
            "balance": ", ".join(f"{row['currency']} {row['closing']}" for row in self.currency_summary or []),
            "reference": self.reference_summary or "",
        }
        subject = " ".join(render_mail_text(config["mail_subject"], values).split())
        escaped = {key: html_escape(value) for key, value in values.items()}
        body = render_mail_text(html_escape(config.get("mail_body") or ""), escaped).replace("\n", "<br/>")
        return {"subject": subject, "body_html": f'<div style="font-size: 13px;">{body}</div>'}

    def _queue_mail(self, recipients):
        """Queue one email through the native mail queue with the archived files."""
        self.ensure_one()
        delivery = self.sudo()
        issues = delivery.issue_ids
        files = delivery._attachment_files()
        if not issues or not files or any(not content for _issue, _name, content in files):
            raise UserError(_("The issued statement files are unavailable."))
        if not delivery.attachment_ids:
            delivery.attachment_ids = self.env["ir.attachment"].sudo().create([
                {
                    "name": name, "datas": datas, "type": "binary",
                    "res_model": issue._name, "res_id": issue.id,
                }
                for issue, name, datas in files
            ])
        old_mail = delivery.mail_id
        if old_mail.state in ("exception", "outgoing"):
            # Stop the earlier message from being resent from the technical mail queue.
            old_mail.write({"state": "cancel"})
        template = self.env.ref("taj_customer_statement.mail_template_customer_statement")
        mail_id = template.sudo().send_mail(delivery.id, force_send=False, email_values={
            **delivery._mail_text_values(),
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
            "next_attempt_at": False,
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

    @staticmethod
    def _backoff(attempt_count):
        return timedelta(minutes=BACKOFF_MINUTES[min(max(attempt_count, 1), len(BACKOFF_MINUTES)) - 1])

    def _record_mail_outcome(self, delivered_any, failure_type, failure_reason):
        """Map the mail queue result. Only a clean acceptance counts as sent.

        A known failure of a scheduled run waits and retries the same run (never a new
        one) up to MAX_RETRIES times; after that, and for a manual delivery, it is Failed.
        """
        now = fields.Datetime.now()
        for delivery in self.sudo():
            if not failure_type:
                values = {"state": "sent", "sent_at": now, "reason": False, "next_attempt_at": False}
                note = _("Accepted by the mail server.")
            elif not delivered_any and failure_type in KNOWN_MAIL_FAILURES:
                reason = failure_reason or failure_type
                if delivery.delivery_type == "scheduled" and delivery.attempt_count <= MAX_RETRIES:
                    retry_at = now + self._backoff(delivery.attempt_count)
                    values = {"state": "retry", "reason": reason, "next_attempt_at": retry_at}
                    note = _("Known failure (%(type)s); the same run retries after %(at)s.",
                             type=failure_type, at=fields.Datetime.to_string(retry_at))
                else:
                    values = {"state": "failed", "reason": reason}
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
        """Retry a failed delivery with the original issued files, on the same record."""
        for delivery in self:
            delivery._check_operator()
            if delivery.state != "failed":
                raise UserError(_("Only a failed delivery can be retried. Review uncertain deliveries first."))
            if not delivery.issue_ids:
                # The run failed before it issued anything: run it again from the start.
                delivery.sudo()._run_claimed()
            else:
                delivery._queue_mail(delivery._retry_recipients())
            delivery.partner_id._taj_statement_audit(
                delivery.company_id, _("retried"),
                _("delivery %(delivery)s, attempt %(attempt)s", delivery=delivery.display_name,
                  attempt=delivery.attempt_count),
            )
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
        if len(self.issue_ids) > 1:
            return {
                "type": "ir.actions.act_window",
                "name": _("Issued Customer Statements"),
                "res_model": "taj.customer.statement.issue",
                "domain": [("id", "in", self.issue_ids.ids)],
                "view_mode": "list,form",
            }
        return {
            "type": "ir.actions.act_window",
            "res_model": "taj.customer.statement.issue",
            "res_id": self.issue_id.id,
            "view_mode": "form",
        }
