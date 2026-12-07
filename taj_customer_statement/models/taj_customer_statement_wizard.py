# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError


class TajCustomerStatementWizard(models.TransientModel):
    _name = "taj.customer.statement.wizard"
    _description = "TAJ Customer Statement Wizard"

    company_id = fields.Many2one(
        "res.company", string="Company", required=True, default=lambda self: self.env.company,
    )
    partner_id = fields.Many2one("res.partner", string="Commercial Customer", required=True)
    period_start = fields.Date(string="Period Start Date", required=True)
    period_end = fields.Date(string="Period End Date", required=True)
    warnings = fields.Text(string="Warnings", readonly=True)
    preview_html = fields.Html(string="Statement Preview", readonly=True)

    @api.onchange("company_id", "partner_id", "period_start", "period_end")
    def _onchange_statement_scope(self):
        self.preview_html = False
        self.warnings = False

    def write(self, vals):
        if {"company_id", "partner_id", "period_start", "period_end"} & vals.keys():
            vals = {**vals, "preview_html": False, "warnings": False}
        return super().write(vals)

    def _generate_statement(self):
        self.ensure_one()
        self.check_access("read")
        return self.env["taj.customer.statement.service"].generate(
            self.company_id.id,
            self.partner_id.id,
            self.period_start,
            self.period_end,
        )

    def _presentation_for_render(self, statement=None):
        self.ensure_one()
        statement = statement if statement is not None else self._statement_for_render()
        return self.env["taj.customer.statement.presentation"]._present(
            statement,
            company_name=self.company_id.name,
            customer_name=self.partner_id.commercial_partner_id.name,
        )

    def _statement_for_render(self):
        """Load the dataset and refuse customer-facing output when it cannot be issued.

        Scope is enforced inside the service. Financial totals stay in the service;
        renderers only format the returned fields and never include book_control.
        """
        self.ensure_one()
        statement = self._generate_statement()
        if not statement.get("can_issue", False):
            raise UserError(_(
                "This statement cannot be issued because of scope or data warnings: %s"
            ) % statement.get("warnings"))
        return statement

    def action_generate(self):
        self.ensure_one()
        result = self._generate_statement()
        self.warnings = "\n".join(
            f"{warning.get('code')}: {warning.get('date', warning.get('journal_item_id', ''))}"
            for warning in result.get("warnings", [])
        ) or False
        if result.get("can_issue", False):
            view = self._presentation_for_render(result)
            self.preview_html = self.env["ir.qweb"]._render(
                "taj_customer_statement.statement_body", {"doc": view},
            )
        else:
            self.preview_html = False
        return {
            "type": "ir.actions.act_window",
            "res_model": "taj.customer.statement.wizard",
            "res_id": self.id,
            "view_mode": "form",
            "target": "current",
        }

    def action_export_pdf(self):
        self.ensure_one()
        self._statement_for_render()
        return self.env.ref(
            "taj_customer_statement.action_report_taj_customer_statement_pdf"
        ).report_action(self)

    def action_export_excel(self):
        self.ensure_one()
        self._statement_for_render()
        return self.env.ref(
            "taj_customer_statement.action_report_taj_customer_statement_xlsx"
        ).report_action(self)
