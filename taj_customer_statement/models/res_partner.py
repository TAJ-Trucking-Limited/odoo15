# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.tools.mail import email_normalize, formataddr

STATEMENT_GROUP = "taj_customer_statement.group_customer_statement"


class ResPartner(models.Model):
    _inherit = "res.partner"

    taj_statement_billing_id = fields.Many2one(
        "res.partner", string="Statement Billing Contact", groups=STATEMENT_GROUP, tracking=True,
        help="Recipient (To) for Customer Statements. When empty, the customer's single "
             "Invoice Address contact is used. Several Invoice Address contacts block sending.",
    )
    taj_statement_cc_ids = fields.Many2many(
        "res.partner", "taj_statement_partner_cc_rel", "partner_id", "cc_partner_id",
        string="Statement CC Contacts", groups=STATEMENT_GROUP, tracking=True,
        help="Verified contacts of this customer copied on every Customer Statement email.",
    )

    def _taj_statement_mode_for(self, company):
        """Return ``per_currency`` or ``unified`` for this customer in a company.

        A custom customer rule decides, even when it is paused or the customer is
        excluded from the default schedule. Every other customer follows the
        company's Statement Settings.
        """
        company = company or self.env.company
        rule = self.env["taj.statement.rule"]._find_rule(self[:1], company).sudo() if self else False
        if rule and rule.active and rule.mode == "custom":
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

    def _taj_statement_default_contacts(self):
        """Return the configured ``(billing contact, CC contacts, errors)`` of this customer.

        Nothing is guessed: a missing or ambiguous billing contact is returned as an
        error and an empty recordset. Contacts are validated when they are used.
        """
        self.ensure_one()
        customer = self.commercial_partner_id
        errors = []
        billing = customer.taj_statement_billing_id
        if not billing:
            billing = self.search([
                ("commercial_partner_id", "=", customer.id), ("type", "=", "invoice"),
            ])
            if not billing:
                errors.append(_(
                    "%s has no billing contact. Set a Statement Billing Contact or one "
                    "Invoice Address contact.", customer.display_name,
                ))
            elif len(billing) > 1:
                errors.append(_(
                    "%(customer)s has several Invoice Address contacts (%(names)s). "
                    "Set the Statement Billing Contact.",
                    customer=customer.display_name, names=", ".join(billing.mapped("display_name")),
                ))
                billing = billing.browse()
        return billing, customer.taj_statement_cc_ids, errors

    def _taj_statement_format_recipients(self, company, billing, cc_contacts, prior_errors=()):
        """Validate the chosen To and CC contacts and return the email strings.

        The configured contacts and an operator's override go through the same checks.
        Any error blocks sending.
        """
        self.ensure_one()
        customer = self.commercial_partner_id
        sender, errors = self._taj_statement_sender(company)
        errors.extend(prior_errors)
        to_email = self._taj_statement_contact_email(billing, customer, company, errors) if billing else ""
        cc_emails = []
        for contact in cc_contacts:
            email = self._taj_statement_contact_email(contact, customer, company, errors)
            if email and email != to_email and email not in [cc for _name, cc in cc_emails]:
                cc_emails.append((contact.name, email))
        return {
            "email_from": sender,
            "email_to": formataddr((billing.name, to_email)) if to_email else "",
            "email_cc": ", ".join(formataddr(pair) for pair in cc_emails),
            "errors": errors,
        }

    def _taj_statement_scheduled_recipients(self, company, rule=None):
        """Recipients of an automatic statement: the rule's overrides win only when they are set.

        The configured billing and CC contacts are read again now, so a change since
        the last run is picked up.
        """
        self.ensure_one()
        billing, cc_contacts, errors = self._taj_statement_default_contacts()
        if rule and rule.to_partner_id:
            billing, errors = rule.to_partner_id, []
        if rule and rule.cc_partner_ids:
            cc_contacts = rule.cc_partner_ids
        return self._taj_statement_format_recipients(company, billing, cc_contacts, errors)

    @api.model
    def _taj_statement_contact_email(self, contact, customer, company, errors):
        if (
            not contact.active
            or contact.commercial_partner_id != customer
            or (contact.company_id and contact.company_id != company)
        ):
            errors.append(_("%s is not an active contact of this customer.", contact.display_name))
            return False
        email = email_normalize(contact.email or "", strict=True)
        if not email:
            errors.append(_("%s needs exactly one valid email address.", contact.display_name))
        return email
