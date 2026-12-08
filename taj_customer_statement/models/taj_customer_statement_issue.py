from odoo import _, fields, models
from odoo.exceptions import UserError


class TajCustomerStatementIssue(models.Model):
    _name = "taj.customer.statement.issue"
    _description = "Issued Customer Statement"
    _order = "issued_at desc, id desc"
    _check_company_auto = True

    name = fields.Char(required=True, readonly=True, index=True)
    company_id = fields.Many2one("res.company", required=True, readonly=True, index=True)
    partner_id = fields.Many2one("res.partner", string="Commercial Customer", required=True, readonly=True, check_company=True)
    period_start = fields.Date(required=True, readonly=True)
    period_end = fields.Date(required=True, readonly=True)
    issued_at = fields.Datetime(required=True, readonly=True)
    issued_by_id = fields.Many2one("res.users", required=True, readonly=True)
    correction_of_id = fields.Many2one(
        "taj.customer.statement.issue", string="Correction of", readonly=True,
        check_company=True, ondelete="restrict",
    )
    dataset = fields.Json(required=True, readonly=True)
    pdf_file = fields.Binary(string="Issued PDF", attachment=True, readonly=True)
    xlsx_file = fields.Binary(string="Issued Excel", attachment=True, readonly=True)
    pdf_filename = fields.Char(readonly=True)
    xlsx_filename = fields.Char(readonly=True)

    _unique_reference = models.Constraint("UNIQUE(name)", "The statement reference must be unique.")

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
        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{self._name}/{self.id}/{file_field}?download=true&filename_field={filename_field}",
            "target": "download",
        }

    def action_prepare_correction(self):
        self.ensure_one()
        self.check_access("read")
        action = self.env["ir.actions.actions"]._for_xml_id(
            "taj_customer_statement.action_taj_customer_statement_wizard",
        )
        return {**action, "context": {
            "dialog_size": "extra-large",
            "default_company_id": self.company_id.id,
            "default_partner_id": self.partner_id.id,
            "default_period_start": fields.Date.to_string(self.period_start),
            "default_period_end": fields.Date.to_string(self.period_end),
            "default_correction_of_id": self.id,
        }}
