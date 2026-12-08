# -*- coding: utf-8 -*-
import psycopg2

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools.mail import email_normalize


class TajStatementSettings(models.Model):
    """Automatic Customer Statement defaults of one company.

    The company default schedule applies to every eligible customer whose rule is
    Inherit. It is off until Accounting approves it. The emergency stop suspends
    all automatic delivery, including custom customer rules. Every change is
    recorded in the chatter.
    """

    _name = "taj.statement.settings"
    _description = "Customer Statement Settings"
    _inherit = ["taj.statement.schedule", "mail.thread"]
    _rec_name = "company_id"
    _check_company_auto = True

    company_id = fields.Many2one(
        "res.company", string="Company", required=True, index=True, ondelete="cascade",
        default=lambda self: self.env.company,
    )
    enabled = fields.Boolean(
        string="System Default Enabled", tracking=True,
        help="Controls the default schedule only. Custom customer rules and manual statements "
             "are not affected. Off until the default schedule is approved.",
    )
    emergency_stop = fields.Boolean(
        string="Emergency Stop", tracking=True,
        help="Suspend every automatic Customer Statement delivery of this company now, "
             "including custom customer rules. Manual statements stay available.",
    )
    customer_scope = fields.Selection(
        [("all", "All eligible customers"), ("included", "Selected customers only")],
        string="Customer Selection", required=True, default="all", tracking=True,
    )
    included_partner_ids = fields.Many2many(
        "res.partner", "taj_statement_settings_included_rel", "settings_id", "partner_id",
        string="Included Customers", tracking=True,
        help="With Selected customers only, the default schedule applies to these customers.",
    )
    excluded_partner_ids = fields.Many2many(
        "res.partner", "taj_statement_settings_excluded_rel", "settings_id", "partner_id",
        string="Excluded Customers", tracking=True,
        help="These customers do not receive the default schedule. A custom enabled rule still sends.",
    )
    email_from = fields.Char(
        string="Sender", tracking=True,
        help="One email address used as the sender for manual and automatic Customer Statements.",
    )

    _unique_company = models.Constraint(
        "UNIQUE(company_id)", "There is already a Customer Statement Settings record for this company.",
    )

    def write(self, vals):
        result = super().write(vals)
        if {"enabled", "emergency_stop", "customer_scope", "included_partner_ids", "excluded_partner_ids"} & vals.keys():
            # A stop, or a change of who the default reaches, withdraws queued, unsent email.
            for settings in self:
                self.env["taj.customer.statement.delivery"]._cancel_unsent(settings.company_id)
        return result

    @api.constrains("email_from")
    def _check_email_from(self):
        for settings in self:
            if settings.email_from and not email_normalize(settings.email_from, strict=True):
                raise ValidationError(_("The Customer Statement sender must be exactly one valid email address."))

    @api.model
    def _get_for_company(self, company=None):
        """Return the company's settings, creating them with the defaults on first use."""
        company = company or self.env.company
        found = self.sudo().search([("company_id", "=", company.id)], limit=1)
        if not found:
            try:
                with self.env.cr.savepoint():
                    found = self.sudo().with_context(
                        mail_create_nosubscribe=True, mail_create_nolog=True,
                    ).create({"company_id": company.id})
            except psycopg2.IntegrityError:
                # Another transaction created the record first.
                found = self.sudo().search([("company_id", "=", company.id)], limit=1)
        return self.browse(found.id)

    @api.model
    def action_open_settings(self):
        """Open the form of the current company's settings."""
        settings = self._get_for_company(self.env.company)
        return {
            "type": "ir.actions.act_window",
            "name": _("Statement Settings"),
            "res_model": self._name,
            "res_id": settings.id,
            "view_mode": "form",
            "target": "current",
        }
