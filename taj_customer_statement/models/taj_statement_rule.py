# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .statement_schedule import CONFIG_FIELDS, SCHEDULE_FIELDS, next_slot

STATEMENT_GROUP = "taj_customer_statement.group_customer_statement"
# Changing one of these moves the rule's next run.
NEXT_RUN_TRIGGERS = set(SCHEDULE_FIELDS) | {"mode", "paused", "active"}


class TajStatementRule(models.Model):
    """The automatic Customer Statement rule of one customer in one company.

    Inherit follows the company default. Custom replaces the whole default
    schedule and conditions for this customer. Disabled never sends. A paused
    custom rule stays visible and never falls back to the default. A customer
    without a rule record counts as Inherit.
    """

    _name = "taj.statement.rule"
    _description = "Customer Statement Rule"
    _inherit = ["taj.statement.schedule", "mail.thread"]
    _order = "partner_id, id"
    _check_company_auto = True

    company_id = fields.Many2one(
        "res.company", string="Company", required=True, index=True, ondelete="cascade",
        default=lambda self: self.env.company,
    )
    partner_id = fields.Many2one(
        "res.partner", string="Customer", required=True, index=True, ondelete="cascade", check_company=True,
        help="The commercial customer. A contact is replaced by its commercial customer.",
    )
    active = fields.Boolean(
        default=True, tracking=True,
        help="An archived rule never sends and never falls back to the default.",
    )
    mode = fields.Selection(
        [("inherit", "Inherit"), ("custom", "Custom"), ("disabled", "Disabled")],
        string="Mode", required=True, default="inherit", tracking=True,
        help="Inherit: follow the system default. Custom: this rule replaces the default schedule "
             "and conditions. Disabled: never send automatically.",
    )
    paused = fields.Boolean(
        tracking=True,
        help="Pause a custom rule without deleting it. A paused rule never falls back to the system default.",
    )
    to_partner_id = fields.Many2one(
        "res.partner", string="To Override", tracking=True, check_company=True,
        domain="[('commercial_partner_id', '=', partner_id), ('email', '!=', False)]",
        help="Optional. Replaces the customer's billing contact for this rule's emails.",
    )
    cc_partner_ids = fields.Many2many(
        "res.partner", "taj_statement_rule_cc_rel", "rule_id", "partner_id",
        string="CC Override", tracking=True, check_company=True,
        domain="[('commercial_partner_id', '=', partner_id), ('email', '!=', False)]",
        help="Optional. Replaces the customer's statement CC contacts for this rule's emails.",
    )
    last_run_at = fields.Datetime(string="Last Run", readonly=True)
    next_run_at = fields.Datetime(string="Next Run", readonly=True)
    status = fields.Selection(
        [
            ("inherit", "Inherits default"), ("custom", "Custom"), ("paused", "Paused"),
            ("disabled", "Disabled"), ("archived", "Archived"),
        ],
        compute="_compute_status", store=True, index=True,
    )
    effective_source = fields.Selection(
        [("system", "System default"), ("custom", "Customer rule"), ("none", "No automatic send")],
        string="Effective Rule", compute="_compute_effective",
    )
    effective_reason = fields.Char(string="Effective Result", compute="_compute_effective")
    recipients_summary = fields.Char(string="Recipients", compute="_compute_recipients_summary")

    _unique_company_partner = models.Constraint(
        "UNIQUE(company_id, partner_id)", "This customer already has a Customer Statement rule in this company.",
    )

    @api.depends("partner_id", "company_id")
    def _compute_display_name(self):
        for rule in self:
            rule.display_name = rule.partner_id.display_name or _("Customer Statement Rule")

    @api.depends("mode", "paused", "active")
    def _compute_status(self):
        for rule in self:
            if not rule.active:
                rule.status = "archived"
            elif rule.mode == "disabled":
                rule.status = "disabled"
            elif rule.mode == "custom":
                rule.status = "paused" if rule.paused else "custom"
            else:
                rule.status = "inherit"

    @api.depends(
        "partner_id", "company_id", "mode", "paused", "active", "to_partner_id", "cc_partner_ids",
        *SCHEDULE_FIELDS,
    )
    def _compute_effective(self):
        for rule in self:
            if not (rule.partner_id and rule.company_id):
                rule.effective_source = "none"
                rule.effective_reason = False
                continue
            result = self._taj_statement_effective_rule(rule.partner_id, rule.company_id, rule=rule)
            rule.effective_source = result["source"] or "none"
            rule.effective_reason = result["reason"] or False

    @api.depends("to_partner_id", "cc_partner_ids", "partner_id")
    def _compute_recipients_summary(self):
        for rule in self:
            if rule.to_partner_id or rule.cc_partner_ids:
                parts = []
                if rule.to_partner_id:
                    parts.append(_("To %s", rule.to_partner_id.display_name))
                if rule.cc_partner_ids:
                    parts.append(_("CC %s", ", ".join(rule.cc_partner_ids.mapped("display_name"))))
                rule.recipients_summary = "; ".join(parts)
            else:
                billing = rule.partner_id.sudo().taj_statement_billing_id
                rule.recipients_summary = _("Default: %s", billing.display_name) if billing else _("Customer defaults")

    @api.constrains("partner_id", "to_partner_id", "cc_partner_ids")
    def _check_partners(self):
        for rule in self:
            if rule.partner_id != rule.partner_id.commercial_partner_id:
                raise ValidationError(_("A Customer Statement rule belongs to a commercial customer."))
            for contact in rule.to_partner_id | rule.cc_partner_ids:
                if contact.commercial_partner_id != rule.partner_id:
                    raise ValidationError(_("%s is not a contact of this customer.", contact.display_name))

    @api.model
    def default_get(self, fields_list):
        """A new rule starts as a copy of the company's system default configuration."""
        values = super().default_get(fields_list)
        wanted = [name for name in CONFIG_FIELDS if name in fields_list]
        if wanted:
            company = self.env["res.company"].browse(values.get("company_id") or self.env.company.id)
            settings = self.env["taj.statement.settings"]._get_for_company(company)
            for name in wanted:
                values[name] = settings[name]
        return values

    # ------------------------------------------------------------------
    # Lifecycle and audit
    # ------------------------------------------------------------------

    def _check_manager(self):
        if not self.env.su and not self.env.user.has_group(STATEMENT_GROUP):
            raise AccessError(_("Customer Statement access is required."))

    @api.model_create_multi
    def create(self, vals_list):
        partners = self.env["res.partner"]
        for vals in vals_list:
            if vals.get("partner_id"):
                vals["partner_id"] = partners.browse(vals["partner_id"]).commercial_partner_id.id
        rules = super().create(vals_list)
        rules._refresh_next_run()
        return rules

    def write(self, vals):
        if vals.get("partner_id"):
            vals = {**vals, "partner_id": self.env["res.partner"].browse(vals["partner_id"]).commercial_partner_id.id}
        result = super().write(vals)
        if NEXT_RUN_TRIGGERS & vals.keys():
            self._refresh_next_run()
        if {"mode", "paused", "active"} & vals.keys():
            # A rule that no longer sends withdraws its queued, unsent email at once.
            deliveries = self.env["taj.customer.statement.delivery"]
            for rule in self:
                deliveries._cancel_unsent(rule.company_id, rule.partner_id)
        return result

    def _refresh_next_run(self, now=None):
        """Store the next UTC slot of a running custom rule; clear it for any other rule."""
        now = now or fields.Datetime.now()
        for rule in self:
            running = rule.active and rule.mode == "custom" and not rule.paused
            nxt = next_slot(rule._schedule_config(), now) if running else False
            if rule.next_run_at != nxt:
                rule.next_run_at = nxt

    def action_revert_to_inherit(self):
        """Hand the customer back to the system default. The custom values are kept."""
        self._check_manager()
        self.write({"mode": "inherit", "paused": False, "active": True})
        return True

    # ------------------------------------------------------------------
    # Lookup and priority
    # ------------------------------------------------------------------

    @api.model
    def _find_rule(self, partner, company):
        """The rule record of a customer in a company, including an archived one; else empty."""
        rule = self.sudo().with_context(active_test=False).search([
            ("company_id", "=", company.id), ("partner_id", "=", partner.commercial_partner_id.id),
        ], limit=1)
        return self.browse(rule.id)

    @api.model
    def _get_or_create_for_partner(self, partner, company=None):
        """The customer's rule for a company, created as Inherit on first use."""
        company = company or self.env.company
        rule = self._find_rule(partner, company)
        if not rule:
            rule = self.with_context(mail_create_nosubscribe=True).create({
                "company_id": company.id, "partner_id": partner.commercial_partner_id.id,
            })
        return rule

    @api.model
    def _taj_statement_effective_rule(self, partner, company, rule=None):
        """Resolve the single effective automatic rule of a customer (spec section 7).

        Returns ``{"send": False, "code", "reason", "source": False, "config": None}``
        when nothing is sent, else ``{"send": True, "source": "system" | "custom",
        "config": {...}}``. ``rule`` and ``settings`` are always returned. The checks
        run in this order, and the first one that applies decides:

        1. Emergency stop: no send, whatever the rule.
        2. An archived or Disabled rule, or a paused custom rule: no send. A paused
           custom rule never falls back to the system default.
        3. Custom enabled: send with the customer's configuration, even when the
           customer is excluded from the default.
        4. Inherit (also a customer with no rule): send with the system default only
           when it is on and the customer is eligible.
        """
        settings = self.env["taj.statement.settings"]._get_for_company(company)
        rule = self._find_rule(partner, company) if rule is None else rule
        outcome = {"send": False, "source": False, "config": None, "rule": rule, "settings": settings}

        def stop(code, reason):
            return {**outcome, "code": code, "reason": reason}

        if settings.emergency_stop:
            return stop("emergency_stop", _("The emergency stop suspends all automatic statements."))
        if rule and not rule.active:
            return stop("archived", _("The customer rule is archived."))
        mode = rule.mode if rule else "inherit"
        if mode == "disabled":
            return stop("disabled", _("The customer rule is disabled."))
        if mode == "custom":
            if rule.paused:
                return stop("paused", _("The customer rule is paused."))
            config = {**rule._schedule_config(), "email_from": settings.email_from}
            return {**outcome, "send": True, "source": "custom", "code": "custom", "reason": False, "config": config}
        if not settings.enabled:
            return stop("system_off", _("The system default is off and the customer follows it."))
        ineligible = settings._ineligible_code(partner)
        if ineligible == "excluded":
            return stop("excluded", _("The customer is excluded from the system default."))
        if ineligible == "not_included":
            return stop("not_included", _("The customer is not in the system default's customer list."))
        config = {**settings._schedule_config(), "email_from": settings.email_from}
        return {**outcome, "send": True, "source": "system", "code": "system", "reason": False, "config": config}

    @api.model
    def _taj_statement_scheduled_partners(self, company):
        """Commercial customers the dispatcher evaluates for a company.

        Running custom rules, plus the customers the system default could reach.
        The effective rule still decides for each one.
        """
        settings = self.env["taj.statement.settings"]._get_for_company(company)
        partners = self.sudo().search([
            ("company_id", "=", company.id), ("mode", "=", "custom"), ("paused", "=", False),
        ]).partner_id
        if settings.enabled and not settings.emergency_stop:
            if settings.customer_scope == "included":
                partners |= settings.included_partner_ids.commercial_partner_id
            else:
                grouped = self.env["account.move.line"].sudo()._read_group([
                    ("company_id", "=", company.id), ("parent_state", "=", "posted"),
                    ("account_id.account_type", "=", "asset_receivable"), ("partner_id", "!=", False),
                ], ["partner_id"])
                partners |= self.env["res.partner"].browse(
                    [partner.id for (partner,) in grouped]
                ).commercial_partner_id
        return partners
