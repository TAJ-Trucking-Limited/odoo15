# -*- coding: utf-8 -*-
from base64 import b64encode

import psycopg2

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
    currency_id = fields.Many2one(
        "res.currency", string="Currency",
        help="Leave empty for the unified All Currencies statement. Select one currency to "
             "show only its balances and settlements; balances are still calculated from "
             "the complete accounting dataset.",
    )
    available_currency_ids = fields.Many2many(
        "res.currency", compute="_compute_available_currency_ids",
        help="Currencies with posted receivable items for this customer up to the period end, "
             "including currencies that only have an opening balance.",
    )
    warnings = fields.Text(string="Warnings", readonly=True)
    preview_html = fields.Html(string="Statement Preview", readonly=True)
    book_control_html = fields.Html(string="Accounting Control", readonly=True)
    correction_of_id = fields.Many2one("taj.customer.statement.issue", readonly=True)

    @api.depends("company_id", "partner_id", "period_end")
    def _compute_available_currency_ids(self):
        lines = self.env["account.move.line"]
        for wizard in self:
            if not (wizard.company_id and wizard.partner_id and wizard.period_end):
                wizard.available_currency_ids = False
                continue
            groups = lines._read_group([
                ("company_id", "=", wizard.company_id.id),
                ("partner_id.commercial_partner_id", "=", wizard.partner_id.commercial_partner_id.id),
                ("parent_state", "=", "posted"),
                ("account_id.account_type", "=", "asset_receivable"),
                ("date", "<=", wizard.period_end),
            ], ["currency_id"])
            wizard.available_currency_ids = [currency.id for (currency,) in groups]

    @api.onchange("company_id", "partner_id", "period_start", "period_end", "currency_id")
    def _onchange_statement_scope(self):
        self.preview_html = False
        self.book_control_html = False
        self.warnings = False

    def write(self, vals):
        if {"company_id", "partner_id", "period_start", "period_end", "currency_id"} & vals.keys():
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
        self._check_currency_scope(statement)
        view = self.env["taj.customer.statement.presentation"]._present(
            statement,
            company_name=self.company_id.name,
            customer_name=self.partner_id.commercial_partner_id.name,
            currency_id=self.currency_id.id,
        )
        return {
            **view,
            "logo_uri": image_data_uri(self.company_id.logo_web) if not self.company_id.uses_default_logo else "",
            "generated_on": fields.Date.to_string(fields.Date.context_today(self)),
            "reference": f"DRAFT-{self.id:06d}",
            "is_draft": True,
        }

    def _check_currency_scope(self, statement):
        """A single-currency statement needs that currency in the complete dataset.

        Positions include opening-only currencies, so a currency with an opening
        balance and no activity in the period is valid.
        """
        self.ensure_one()
        if self.currency_id and self.currency_id.id not in {
            position["currency_id"] for position in statement.get("currency_positions", [])
        }:
            raise UserError(_(
                "%(customer)s has no %(currency)s receivable items up to %(end)s. "
                "Select another currency or All Currencies.",
                customer=self.partner_id.commercial_partner_id.display_name,
                currency=self.currency_id.name,
                end=self.period_end,
            ))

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
        issue = self._issue_statement()
        return {
            "type": "ir.actions.act_window",
            "name": _("Issued Customer Statement"),
            "res_model": issue._name,
            "res_id": issue.id,
            "view_mode": "form",
            "target": "current",
        }

    def _currency_scope_label(self):
        self.ensure_one()
        return self.env["taj.customer.statement.presentation"].currency_scope_values(
            self.currency_id or None,
        )["currency_scope"]

    def _latest_archived_issue(self):
        """Latest archived issue for this wizard's scope, or empty when none or when correcting.

        A correction wizard always issues a new statement, so it has no archive to reuse.
        """
        self.ensure_one()
        issues = self.env["taj.customer.statement.issue"]
        if self.correction_of_id:
            return issues
        original = issues._find_original(
            self.company_id.id, self.partner_id.commercial_partner_id.id,
            self.period_start, self.period_end, self.currency_id.id,
        )
        return original._chain_latest() if original else original

    def _check_issue_target(self):
        """Refuse an issue that would break the statement history rules.

        There is one original statement per company, customer, period and currency
        scope, and corrections form one linear chain that continues from its latest issue.
        """
        self.ensure_one()
        correction_of = self.correction_of_id
        if correction_of:
            correction_of.check_access("read")
            if (
                correction_of.company_id != self.company_id
                or correction_of.partner_id != self.partner_id.commercial_partner_id
                or correction_of.period_start != self.period_start
                or correction_of.period_end != self.period_end
                or correction_of.currency_id != self.currency_id
            ):
                raise UserError(_(
                    "A correction must use the original company, customer, period and currency scope."
                ))
            correction_of._check_latest_in_chain()
            return
        existing = self._latest_archived_issue()
        if existing:
            raise UserError(_(
                "A statement was already issued for %(customer)s, %(start)s to %(end)s, %(scope)s. "
                "To issue updated figures, use Prepare Correction on the latest statement, %(latest)s.",
                customer=self.partner_id.commercial_partner_id.display_name,
                start=self.period_start, end=self.period_end,
                scope=self._currency_scope_label(), latest=existing.name,
            ))

    def action_open_send(self):
        """Show the customer, period, scope and resolved recipients before sending.

        When the scope already has an archived statement, the popup sends that
        statement as it is. Otherwise sending issues a new statement or a correction.
        """
        self.ensure_one()
        self.check_access("read")
        archived = self._latest_archived_issue()
        if archived:
            archived.check_access("read")
        else:
            self._check_issue_target()
            self._statement_for_render()
        sender = self.env["taj.customer.statement.send"].create({
            "statement_wizard_id": self.id, "issue_id": archived.id,
        })
        return sender._action_open()

    def _issue_statement(self, statement=None):
        """Issue and archive the statement shown by this wizard; return the issue."""
        self.ensure_one()
        self._check_issue_target()
        statement = statement if statement is not None else self._statement_for_render()
        correction_of = self.correction_of_id

        reference = self.env["ir.sequence"].sudo().next_by_code("taj.customer.statement.issue")
        if not reference:
            raise UserError(_("Configure the Customer Statement sequence before issuing."))
        if self.currency_id:
            # A filtered issue never shares the reference format of a unified issue.
            reference = f"{reference}-{self.currency_id.name}"
        presentation = {
            **self._presentation_for_render(statement),
            "reference": reference,
            "is_draft": False,
        }
        issues = self.env["taj.customer.statement.issue"]
        # Access and scope are checked by the report service before this
        # narrow write. Users can read issued records and cannot alter them.
        try:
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
                    "currency_id": self.currency_id.id,
                    "dataset": {
                        "statement": statement,
                        "presentation": presentation,
                        "currency_scope": {
                            "currency_id": self.currency_id.id or None,
                            "currency": self.currency_id.name or None,
                            "label": presentation["currency_scope"],
                        },
                    },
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
        except psycopg2.IntegrityError:
            # A concurrent run won the race for this scope or chain: explain it plainly.
            self._check_issue_target()
            raise
        return issue.sudo(False)
