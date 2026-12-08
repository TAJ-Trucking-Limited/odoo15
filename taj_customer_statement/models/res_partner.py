# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.tools.mail import email_normalize, email_split, formataddr

STATEMENT_GROUP = "taj_customer_statement.group_customer_statement"


def single_email(value):
    """Return the normalized address when value holds exactly one valid email."""
    addresses = email_split(value or "")
    if len(addresses) != 1:
        return False
    return email_normalize(addresses[0], strict=True) or False


class ResPartner(models.Model):
    _inherit = "res.partner"

    taj_statement_auto_send = fields.Boolean(
        string="Automatic Customer Statement", company_dependent=True, groups=STATEMENT_GROUP, tracking=True,
        help="Opt this customer in to the monthly automatic Customer Statement for the current company.",
    )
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
    taj_statement_last_delivery_id = fields.Many2one(
        "taj.customer.statement.delivery", string="Last Statement Delivery",
        compute="_compute_taj_statement_last_delivery_id", groups=STATEMENT_GROUP,
    )

    def _track_get_default_log_message(self, tracked_fields):
        """Say which company a delivery setting changed in; the tracked values name the field."""
        if set(tracked_fields) & {"taj_statement_auto_send", "taj_statement_billing_id", "taj_statement_cc_ids"}:
            return _("Customer Statement delivery settings changed in company %s.", self.env.company.name)
        return super()._track_get_default_log_message(tracked_fields)

    @api.depends_context("company")
    def _compute_taj_statement_last_delivery_id(self):
        deliveries = self.env["taj.customer.statement.delivery"]
        for partner in self:
            partner.taj_statement_last_delivery_id = deliveries.search([
                ("partner_id", "=", partner.commercial_partner_id.id),
                ("company_id", "=", self.env.company.id),
            ], limit=1) if partner.id else False

    @api.model
    def _taj_statement_sender(self, company):
        """Return the configured sender as ``(formatted address, errors)``."""
        errors = []
        sender = single_email(company.taj_statement_email_from)
        if not (company.taj_statement_email_from or "").strip():
            errors.append(_("The company has no Customer Statement sender configured."))
        elif not sender:
            errors.append(_("The Customer Statement sender must be exactly one valid email address."))
        return (formataddr((company.name, sender)) if sender else ""), errors

    def _taj_statement_default_contacts(self, company):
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

    def _taj_statement_recipients(self, company):
        """Resolve the configured sender, verified billing To and configured CC."""
        self.ensure_one()
        billing, cc_contacts, errors = self._taj_statement_default_contacts(company)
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
        email = single_email(contact.email)
        if not email:
            errors.append(_("%s needs exactly one valid email address.", contact.display_name))
        return email
