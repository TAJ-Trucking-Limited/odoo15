# -*- coding: utf-8 -*-
from odoo import _, api, models
from odoo.tools.mail import email_normalize, formataddr


class ResPartner(models.Model):
    _inherit = "res.partner"

    def _taj_statement_mode_for(self, company):
        """Return ``per_currency`` or ``unified`` for this customer in a company.

        A custom customer rule decides, even when it is paused or the customer is
        excluded from the default schedule. Every other customer follows the
        company's Statement Settings.
        """
        company = company or self.env.company
        rule = self.env["taj.statement.rule"]._find_rule(self[:1], company).sudo() if self else False
        if rule and rule.mode == "custom":
            return rule.sudo().statement_mode
        return self.env["taj.statement.settings"]._get_for_company(company).sudo().statement_mode

    @api.model
    def _taj_statement_sender(self, company):
        """Return the configured sender as ``(formatted address, errors)``."""
        errors = []
        email_from = self.env["taj.statement.settings"]._get_for_company(company).sudo().email_from
        sender = email_normalize(email_from or "", strict=True)
        if not (email_from or "").strip():
            errors.append(_("The company has no Customer Statement sender configured."))
        elif not sender:
            errors.append(_("The Customer Statement sender must be exactly one valid email address."))
        return (formataddr((company.name, sender)) if sender else ""), errors

    def _taj_statement_audit(self, company, action, detail):
        """Record a manual export or download as an internal note on the commercial customer.

        Sends and retries are recorded in the delivery log. The note says who did what,
        in which company, and for which statement. It stores no amounts.
        """
        self.ensure_one()
        self.commercial_partner_id.sudo().message_post(
            body=_(
                "Customer Statement %(action)s by %(user)s in %(company)s: %(detail)s.",
                action=action, user=self.env.user.name, company=company.name, detail=detail,
            ),
            message_type="notification", subtype_xmlid="mail.mt_note",
        )

    def action_open_taj_statement_rule(self):
        """Open, or create as Inherit, this company's Customer Statement rule for the customer."""
        self.ensure_one()
        rule = self.env["taj.statement.rule"]._get_or_create_for_partner(self, self.env.company)
        return {
            "type": "ir.actions.act_window",
            "name": _("Customer Statement Rule"),
            "res_model": "taj.statement.rule",
            "res_id": rule.id,
            "view_mode": "form",
            "context": {"active_test": False},
        }

    def _taj_statement_lifetime_start(self, company, end):
        """Earliest posted receivable date of this customer up to ``end``; False when there is none."""
        self.ensure_one()
        found = self.env["account.move.line"].sudo()._read_group([
            ("company_id", "=", company.id),
            ("partner_id.commercial_partner_id", "=", self.commercial_partner_id.id),
            ("parent_state", "=", "posted"),
            ("account_id.account_type", "=", "asset_receivable"),
            ("date", "<=", end),
        ], [], ["date:min"])
        return found[0][0] if found else False

    def _taj_statement_default_emails(self):
        """Return the customer's ``(To, CC)``: its Email and its Additional Emails."""
        self.ensure_one()
        customer = self.commercial_partner_id
        return customer.email or "", customer.transport_report_additional_emails or ""

    def _taj_statement_format_recipients(self, company, to_value, cc_value):
        """Validate To (one address) and CC (comma-separated) and return the email strings.

        The customer's own addresses and an operator's override go through the same
        checks. Any error blocks sending.
        """
        self.ensure_one()
        customer = self.commercial_partner_id
        sender, errors = self._taj_statement_sender(company)
        to_email = email_normalize(to_value or "", strict=True)
        if not (to_value or "").strip():
            errors.append(_("%s has no email address.", customer.display_name))
        elif not to_email:
            errors.append(_("To must be exactly one valid email address."))
        cc_emails = []
        for item in (cc_value or "").split(","):
            if not item.strip():
                continue
            email = email_normalize(item, strict=True)
            if not email:
                errors.append(_("%s is not a valid CC email address.", item.strip()))
            elif email != to_email and email not in cc_emails:
                cc_emails.append(email)
        return {
            "email_from": sender,
            "email_to": formataddr((customer.name, to_email)) if to_email else "",
            "email_cc": ", ".join(cc_emails),
            "errors": errors,
        }

    def _taj_statement_scheduled_recipients(self, company, rule=None):
        """Recipients of an automatic statement: the rule's overrides win only when they are set.

        The customer's addresses are read again now, so a change since the last run is picked up.
        """
        self.ensure_one()
        to_value, cc_value = self._taj_statement_default_emails()
        if rule and rule.to_email:
            to_value = rule.to_email
        if rule and rule.cc_emails:
            cc_value = rule.cc_emails
        return self._taj_statement_format_recipients(company, to_value, cc_value)
