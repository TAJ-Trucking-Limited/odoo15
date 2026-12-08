# -*- coding: utf-8 -*-
from base64 import b64encode

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.image import image_data_uri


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
    book_control_html = fields.Html(string="Accounting Control", readonly=True)
    correction_of_id = fields.Many2one("taj.customer.statement.issue", readonly=True)

    @api.onchange("company_id", "partner_id", "period_start", "period_end")
    def _onchange_statement_scope(self):
        self.preview_html = False
        self.book_control_html = False
        self.warnings = False

    def write(self, vals):
        if {"company_id", "partner_id", "period_start", "period_end"} & vals.keys():
            vals = {**vals, "preview_html": False, "book_control_html": False, "warnings": False}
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
        view = self.env["taj.customer.statement.presentation"]._present(
            statement,
            company_name=self.company_id.name,
            customer_name=self.partner_id.commercial_partner_id.name,
        )
        return {
            **view,
            "logo_uri": image_data_uri(self.company_id.logo_web) if not self.company_id.uses_default_logo else "",
            "generated_on": fields.Date.to_string(fields.Date.context_today(self)),
            "reference": f"DRAFT-{self.id:06d}",
            "is_draft": True,
        }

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
        book = result["book_control"]
        presenter = self.env["taj.customer.statement.presentation"]
        currency_id = self.company_id.currency_id.id
        self.book_control_html = self.env["ir.qweb"]._render(
            "taj_customer_statement.book_control",
            {"currency": book["currency"], "amounts": {
                key: presenter._amount_text(book[key], currency_id)
                for key in ("opening", "debits", "credits", "closing")
            }},
        )
        if result.get("can_issue", False):
            view = self._presentation_for_render(result)
            self.preview_html = self.env["ir.qweb"]._render(
                "taj_customer_statement.statement_body", {"doc": view},
            )
        else:
            self.preview_html = False
        action = self.env["ir.actions.actions"]._for_xml_id(
            "taj_customer_statement.action_taj_customer_statement_wizard",
        )
        return {**action, "res_id": self.id}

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

    def action_issue(self):
        self.ensure_one()
        statement = self._statement_for_render()
        correction_of = self.correction_of_id
        if correction_of:
            correction_of.check_access("read")
            if (
                correction_of.company_id.id != statement["company_id"]
                or correction_of.partner_id.id != statement["customer_id"]
                or correction_of.period_start != self.period_start
                or correction_of.period_end != self.period_end
            ):
                raise UserError(_("A correction must use the original company, customer and period."))

        reference = self.env["ir.sequence"].sudo().next_by_code("taj.customer.statement.issue")
        if not reference:
            raise UserError(_("Configure the Customer Statement sequence before issuing."))
        presentation = {
            **self._presentation_for_render(statement),
            "reference": reference,
            "is_draft": False,
        }
        issues = self.env["taj.customer.statement.issue"]
        # Access and scope are checked by the report service before this
        # narrow write. Users can read issued records and cannot alter them.
        with self.env.cr.savepoint():
            issue = issues.sudo().create({
                "name": reference,
                "company_id": statement["company_id"],
                "partner_id": statement["customer_id"],
                "period_start": statement["period_start"],
                "period_end": statement["period_end"],
                "issued_at": fields.Datetime.now(),
                "issued_by_id": self.env.uid,
                "correction_of_id": correction_of.id,
                "dataset": {"statement": statement, "presentation": presentation},
            })
            reports = self.env["ir.actions.report"]
            pdf, pdf_type = reports._render_qweb_pdf(
                "taj_customer_statement.action_report_statement_issue_pdf", res_ids=issue.ids,
            )
            xlsx, xlsx_type = reports._render_xlsx(
                "taj_customer_statement.action_report_statement_issue_xlsx", issue.ids, data=None,
            )
            if pdf_type != "pdf" or not pdf.startswith(b"%PDF") or xlsx_type != "xlsx" or not xlsx.startswith(b"PK"):
                raise UserError(_("Both the PDF and Excel files must be available to issue a statement."))
            filename = reference.replace("/", "-")
            issue.write({
                "pdf_file": b64encode(pdf),
                "xlsx_file": b64encode(xlsx),
                "pdf_filename": f"{filename}.pdf",
                "xlsx_filename": f"{filename}.xlsx",
            })
        return {
            "type": "ir.actions.act_window",
            "name": _("Issued Customer Statement"),
            "res_model": issues._name,
            "res_id": issue.id,
            "view_mode": "form",
            "target": "current",
        }
