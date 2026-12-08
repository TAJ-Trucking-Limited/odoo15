from odoo import _, api, fields, models
from odoo.exceptions import UserError


class TajCustomerStatementIssue(models.Model):
    _name = "taj.customer.statement.issue"
    _description = "Issued Customer Statement"
    _order = "create_date desc, id desc"
    _check_company_auto = True

    name = fields.Char(required=True, readonly=True, index=True)
    company_id = fields.Many2one("res.company", required=True, readonly=True, index=True)
    partner_id = fields.Many2one("res.partner", string="Commercial Customer", required=True, readonly=True, check_company=True)
    period_start = fields.Date(required=True, readonly=True)
    period_end = fields.Date(required=True, readonly=True)
    currency_id = fields.Many2one(
        "res.currency", string="Currency Filter", readonly=True,
        help="Empty for the unified All Currencies statement.",
    )
    currency_scope = fields.Char(compute="_compute_currency_scope", store=True)
    delivery_ids = fields.Many2many(
        "taj.customer.statement.delivery", "taj_statement_delivery_issue_rel", "issue_id", "delivery_id",
        string="Email Deliveries", readonly=True,
        help="Emails that carry this statement. One email can carry several single-currency statements.",
    )
    dataset = fields.Json(required=True, readonly=True)
    pdf_file = fields.Binary(string="Issued PDF", attachment=True, readonly=True)
    xlsx_file = fields.Binary(string="Issued Excel", attachment=True, readonly=True)
    pdf_filename = fields.Char(readonly=True)
    xlsx_filename = fields.Char(readonly=True)

    _unique_reference = models.Constraint("UNIQUE(name)", "The statement reference must be unique.")

    @api.depends("currency_id")
    def _compute_currency_scope(self):
        presenter = self.env["taj.customer.statement.presentation"]
        for issue in self:
            issue.currency_scope = presenter.currency_scope_values(issue.currency_id or None)["currency_scope"]

    def _presentation_for_render(self):
        self.ensure_one()
        self.check_access("read")
        if self.pdf_file or self.xlsx_file:
            raise UserError(_("Download the saved files for an issued statement."))
        return self.dataset["presentation"]

    def action_download_pdf(self):
        return self._download("pdf_file", "pdf_filename")

    def action_download_xlsx(self):
        return self._download("xlsx_file", "xlsx_filename")

    def _download(self, file_field, filename_field):
        self.ensure_one()
        self.check_access("read")
        if not self[file_field]:
            raise UserError(_("This statement file is unavailable."))
        self.partner_id._taj_statement_audit(
            self.company_id, _("downloaded %s", "PDF" if file_field == "pdf_file" else "Excel"),
            _("archived statement %s", self.name),
        )
        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{self._name}/{self.id}/{file_field}?download=true&filename_field={filename_field}",
            "target": "self",
        }
