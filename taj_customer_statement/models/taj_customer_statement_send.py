# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.misc import format_date


class TajCustomerStatementSend(models.TransientModel):
    """Confirm a manual Customer Statement email before it is queued.

    The popup starts from a statement wizard or from an archived issue.
    To and CC start as the customer's configured contacts. An authorized operator
    can pick other active contacts of the same customer that have an email; the
    choice is validated again on send and the override is logged on the delivery.
    When an issue already exists for the wizard's scope (and the wizard is not a
    correction), the popup sends that archived statement as it is and never
    issues a new one. A correction wizard issues the correction, then sends it.
    """

    _name = "taj.customer.statement.send"
    _description = "Send Customer Statement"

    statement_wizard_id = fields.Many2one(
        "taj.customer.statement.wizard", readonly=True, ondelete="cascade",
    )
    issue_id = fields.Many2one(
        "taj.customer.statement.issue", string="Archived Statement", readonly=True, ondelete="cascade",
        help="The archived statement this email sends as it is. Empty when sending issues a new statement.",
    )
    issue_ids = fields.Many2many(
        "taj.customer.statement.issue", "taj_statement_send_issue_rel", "send_id", "issue_id",
        string="Archived Statements", readonly=True,
        help="Archived single-currency statements this email sends as they are, one attachment each.",
    )
    company_id = fields.Many2one("res.company", compute="_compute_statement")
    partner_id = fields.Many2one("res.partner", string="Customer", compute="_compute_statement")
    period_start = fields.Date(compute="_compute_statement")
    period_end = fields.Date(compute="_compute_statement")
    currency_scope = fields.Char(compute="_compute_statement")
    correction_of_id = fields.Many2one("taj.customer.statement.issue", compute="_compute_statement")
    archived_notice = fields.Char(compute="_compute_statement")
    sends_archived = fields.Boolean(compute="_compute_statement")
    to_partner_id = fields.Many2one(
        "res.partner", string="To", compute="_compute_default_contacts", store=True, readonly=False,
        help="Starts as the customer's configured billing contact. Pick another active contact "
             "of this customer with an email to override it for this email only.",
    )
    cc_partner_ids = fields.Many2many(
        "res.partner", "taj_statement_send_cc_rel", "send_id", "partner_id", string="CC",
        compute="_compute_default_contacts", store=True, readonly=False,
        help="Starts as the customer's configured CC contacts.",
    )
    email_from = fields.Char(string="From", compute="_compute_recipients")
    email_to = fields.Char(string="To address", compute="_compute_recipients")
    email_cc = fields.Char(string="CC addresses", compute="_compute_recipients")
    blocking_reason = fields.Text(compute="_compute_recipients")
    attach_xlsx = fields.Boolean(
        string="Also attach Excel",
        help="The PDF is always attached. Both files are archived in the issue history either way.",
    )

    def _source(self):
        """The archived issue to describe the statement, else the wizard it comes from."""
        self.ensure_one()
        return (self.issue_id | self.issue_ids)[:1] or self.statement_wizard_id

    @api.depends("statement_wizard_id", "issue_id", "issue_ids")
    def _compute_statement(self):
        presenter = self.env["taj.customer.statement.presentation"]
        for sender in self:
            issues, wizard = sender.issue_id | sender.issue_ids, sender.statement_wizard_id
            issues = issues.sorted(lambda issue: (issue.name, issue.id))
            source = sender._source()
            sender.sends_archived = bool(issues)
            sender.company_id = source.company_id
            sender.partner_id = source.partner_id.commercial_partner_id
            sender.period_start = source.period_start
            sender.period_end = source.period_end
            sender.correction_of_id = source.correction_of_id
            if len(issues) > 1:
                sender.currency_scope = ", ".join(issues.mapped("currency_scope"))
            elif source._name == wizard._name and not source.currency_id and source.statement_mode == "per_currency":
                sender.currency_scope = _("One statement per currency")
            else:
                sender.currency_scope = presenter.currency_scope_values(source.currency_id or None)["currency_scope"]
            sender.archived_notice = _(
                "Sends archived %(label)s %(ref)s issued %(date)s; "
                "to send updated figures, prepare a correction first.",
                label=_("statements") if len(issues) > 1 else _("statement"),
                ref=", ".join(issues.mapped("name")),
                date=format_date(
                    self.env, fields.Datetime.context_timestamp(sender, issues[0].issued_at).date(),
                ),
            ) if issues else False

    @api.depends("statement_wizard_id", "issue_id", "issue_ids")
    def _compute_default_contacts(self):
        """Prefill To and CC from the customer's configured contacts."""
        for sender in self:
            source = sender._source()
            if not source:
                sender.to_partner_id = False
                sender.cc_partner_ids = False
                continue
            billing, cc_contacts, _errors = source.partner_id.commercial_partner_id \
                ._taj_statement_default_contacts(source.company_id)
            sender.to_partner_id = billing
            sender.cc_partner_ids = cc_contacts

    @api.depends("statement_wizard_id", "issue_id", "issue_ids", "to_partner_id", "cc_partner_ids")
    def _compute_recipients(self):
        empty = {"email_from": "", "email_to": "", "email_cc": "", "errors": []}
        for sender in self:
            recipients = sender._resolve_recipients() if sender._source() else empty
            sender.email_from = recipients["email_from"]
            sender.email_to = recipients["email_to"]
            sender.email_cc = recipients["email_cc"]
            sender.blocking_reason = "\n".join(recipients["errors"]) or False

    def _resolve_recipients(self):
        """Validate the chosen contacts with the same checks as the configured ones."""
        self.ensure_one()
        source = self._source()
        customer = source.partner_id.commercial_partner_id
        prior_errors = []
        if not self.to_partner_id:
            # Without a To contact, say why the configured one could not be resolved.
            _billing, _cc_contacts, prior_errors = customer._taj_statement_default_contacts(source.company_id)
            prior_errors = prior_errors or [_("Choose a To contact.")]
        return customer._taj_statement_format_recipients(
            source.company_id, self.to_partner_id, self.cc_partner_ids, prior_errors,
        )

    def _override_note(self, recipients):
        """Describe a To or CC that differs from the configured contacts; False when it matches."""
        self.ensure_one()
        source = self._source()
        customer = source.partner_id.commercial_partner_id
        billing, cc_contacts, _errors = customer._taj_statement_default_contacts(source.company_id)
        if self.to_partner_id == billing and set(self.cc_partner_ids.ids) == set(cc_contacts.ids):
            return False
        configured = customer._taj_statement_recipients(source.company_id)
        return _(
            "Recipients overridden by %(user)s: To %(to)s, CC %(cc)s (configured: To %(default_to)s, CC %(default_cc)s).",
            user=self.env.user.name,
            to=recipients["email_to"] or _("none"), cc=recipients["email_cc"] or _("none"),
            default_to=configured["email_to"] or _("none"), default_cc=configured["email_cc"] or _("none"),
        )

    def _action_open(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Send Customer Statement"),
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
        }

    def _issues_to_send(self):
        """Return the archived issues to send as they are, or issue the missing ones first."""
        self.ensure_one()
        wizard, issues = self.statement_wizard_id, self.issue_id | self.issue_ids
        if issues:
            issues.check_access("read")
            for issue in issues:
                issue._check_latest_to_send()
            return issues
        if not wizard:
            raise UserError(_("There is no customer statement to send."))
        wizard.check_access("read")
        return wizard._issues_to_deliver()

    def action_send(self):
        """Queue the email with the PDF, issuing and archiving the statement first when needed."""
        self.ensure_one()
        self.check_access("write")
        source = self._source()
        source.check_access("read")
        recipients = self._resolve_recipients()
        if recipients["errors"]:
            raise UserError("\n".join(recipients["errors"]))
        override_note = self._override_note(recipients)
        issues = self._issues_to_send()
        delivery = self.env["taj.customer.statement.delivery"]._create_for_issues(
            issues, recipients, "manual", attach_xlsx=self.attach_xlsx, override_note=override_note,
        )
        return {
            "type": "ir.actions.act_window",
            "name": _("Customer Statement Delivery"),
            "res_model": delivery._name,
            "res_id": delivery.id,
            "view_mode": "form",
            "target": "current",
        }
