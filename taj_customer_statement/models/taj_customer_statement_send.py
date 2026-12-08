# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError


class TajCustomerStatementSend(models.TransientModel):
    """Confirm a manual Customer Statement email before it is queued.

    The popup starts from a statement wizard. To and CC start as the customer's
    configured contacts. An authorized operator can pick other active contacts of
    the same customer that have an email; the choice is validated again on send.
    Sending issues a new statement for the wizard's scope, then queues the email.
    """

    _name = "taj.customer.statement.send"
    _description = "Send Customer Statement"

    statement_wizard_id = fields.Many2one(
        "taj.customer.statement.wizard", readonly=True, ondelete="cascade",
    )
    company_id = fields.Many2one("res.company", related="statement_wizard_id.company_id")
    partner_id = fields.Many2one(
        "res.partner", string="Customer", related="statement_wizard_id.partner_id.commercial_partner_id",
    )
    period_start = fields.Date(related="statement_wizard_id.period_start")
    period_end = fields.Date(related="statement_wizard_id.period_end")
    currency_scope = fields.Char(compute="_compute_currency_scope")
    default_errors = fields.Text(compute="_compute_default_contacts", store=True)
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

    @api.depends("statement_wizard_id.currency_id", "statement_wizard_id.statement_mode")
    def _compute_currency_scope(self):
        presenter = self.env["taj.customer.statement.presentation"]
        for sender in self:
            wizard = sender.statement_wizard_id
            if not wizard.currency_id and wizard.statement_mode == "per_currency":
                sender.currency_scope = _("One statement per currency")
            else:
                sender.currency_scope = presenter.currency_scope_values(wizard.currency_id or None)["currency_scope"]

    @api.depends("statement_wizard_id")
    def _compute_default_contacts(self):
        """Prefill To and CC from the customer's configured contacts."""
        for sender in self:
            if not sender.partner_id:
                sender.to_partner_id = sender.cc_partner_ids = sender.default_errors = False
                continue
            billing, cc_contacts, errors = sender.partner_id._taj_statement_default_contacts()
            sender.to_partner_id = billing
            sender.cc_partner_ids = cc_contacts
            sender.default_errors = "\n".join(errors) or False

    @api.depends("statement_wizard_id", "to_partner_id", "cc_partner_ids")
    def _compute_recipients(self):
        empty = {"email_from": "", "email_to": "", "email_cc": "", "errors": []}
        for sender in self:
            recipients = sender._resolve_recipients() if sender.statement_wizard_id else empty
            sender.email_from = recipients["email_from"]
            sender.email_to = recipients["email_to"]
            sender.email_cc = recipients["email_cc"]
            sender.blocking_reason = "\n".join(recipients["errors"]) or False

    def _resolve_recipients(self):
        """Validate the chosen contacts with the same checks as the configured ones."""
        self.ensure_one()
        prior_errors = []
        if not self.to_partner_id:
            # Without a To contact, say why the configured one could not be resolved.
            prior_errors = (self.default_errors or "").splitlines() or [_("Choose a To contact.")]
        return self.partner_id._taj_statement_format_recipients(
            self.company_id, self.to_partner_id, self.cc_partner_ids, prior_errors,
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

    def action_send(self):
        """Issue and archive the statement, then queue the email with its files."""
        self.ensure_one()
        self.check_access("write")
        wizard = self.statement_wizard_id
        if not wizard:
            raise UserError(_("There is no customer statement to send."))
        wizard.check_access("read")
        recipients = self._resolve_recipients()
        if recipients["errors"]:
            raise UserError("\n".join(recipients["errors"]))
        delivery = self.env["taj.customer.statement.delivery"]._create_for_issues(
            wizard._issue_statements(), recipients, "manual",
            report_format="both" if self.attach_xlsx else "pdf",
        )
        return {
            "type": "ir.actions.act_window",
            "name": _("Customer Statement Delivery"),
            "res_model": delivery._name,
            "res_id": delivery.id,
            "view_mode": "form",
            "target": "current",
        }
