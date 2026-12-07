# -*- coding: utf-8 -*-
from odoo import _, models
from odoo.exceptions import UserError


class ReportTajCustomerStatementPdf(models.AbstractModel):
    _name = "report.taj_customer_statement.report_customer_statement_pdf"
    _description = "TAJ Customer Statement PDF"

    def _prepare_statement_view(self, wizard):
        return wizard._presentation_for_render()

    def _get_report_values(self, docids, data=None):
        wizards = self.env["taj.customer.statement.wizard"].browse(docids).sudo(False)
        if not wizards:
            raise UserError(_("No customer statement to render."))
        statements = {
            wizard.id: self._prepare_statement_view(wizard)
            for wizard in wizards
        }
        return {
            "doc_ids": wizards.ids,
            "doc_model": "taj.customer.statement.wizard",
            "docs": wizards,
            "statements": statements,
        }
