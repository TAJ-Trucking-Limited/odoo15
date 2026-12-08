# -*- coding: utf-8 -*-
from odoo import _, models
from odoo.exceptions import UserError


class ReportTajCustomerStatementPdf(models.AbstractModel):
    _name = "report.taj_customer_statement.report_customer_statement_pdf"
    _description = "TAJ Customer Statement PDF"
    _statement_model = "taj.customer.statement.wizard"

    def _prepare_statement_view(self, wizard):
        return wizard._presentation_for_render()

    def _get_report_values(self, docids, data=None):
        records = self.env[self._statement_model].browse(docids).sudo(False)
        if not records:
            raise UserError(_("No customer statement to render."))
        statements = {
            record.id: self._prepare_statement_view(record)
            for record in records
        }
        return {
            "doc_ids": records.ids,
            "doc_model": self._statement_model,
            "docs": records,
            "statements": statements,
        }


class ReportTajStatementIssuePdf(models.AbstractModel):
    _name = "report.taj_customer_statement.report_statement_issue_pdf"
    _inherit = "report.taj_customer_statement.report_customer_statement_pdf"
    _description = "Issued Customer Statement PDF"
    _statement_model = "taj.customer.statement.issue"
