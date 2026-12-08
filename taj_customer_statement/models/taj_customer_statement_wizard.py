# -*- coding: utf-8 -*-
from base64 import b64encode
from io import BytesIO
import re
import zipfile

import psycopg2

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.image import image_data_uri

from .statement_schedule import STATEMENT_MODES


class TajCustomerStatementWizard(models.TransientModel):
    _name = "taj.customer.statement.wizard"
    _description = "TAJ Customer Statement Wizard"

    company_id = fields.Many2one(
        "res.company", string="Company", required=True, default=lambda self: self.env.company,
    )
    # Only commercial partners: contacts such as an invoice address belong to their company's statement.
    partner_id = fields.Many2one(
        "res.partner", string="Commercial Customer", required=True,
        domain="['|', ('is_company', '=', True), ('parent_id', '=', False)]",
    )
    period_start = fields.Date(string="Period Start Date", required=True)
    period_end = fields.Date(string="Period End Date", required=True)
    currency_id = fields.Many2one(
        "res.currency", string="Currency",
        help="Leave empty for the unified All Currencies statement. Select one currency to "
             "show only its balances and settlements; balances are still calculated from "
             "the complete accounting dataset.",
    )
    statement_mode = fields.Selection(
        STATEMENT_MODES, string="Statement Mode", required=True, compute="_compute_statement_mode",
        store=True, readonly=False, precompute=True,
        help="Starts from the company default. One statement per currency gives each currency its own "
             "statement, reference and files and never adds currencies together. Choosing a single "
             "currency always produces one single-currency statement.",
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
    download_file = fields.Binary(attachment=False, readonly=True)
    download_filename = fields.Char(readonly=True)

    @api.depends("company_id", "partner_id")
    def _compute_statement_mode(self):
        for wizard in self:
            wizard.statement_mode = wizard.partner_id.commercial_partner_id._taj_statement_mode_for(
                wizard.company_id,
            )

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

    @api.onchange("company_id", "partner_id", "period_start", "period_end", "currency_id", "statement_mode")
    def _onchange_statement_scope(self):
        self.preview_html = False
        self.book_control_html = False
        self.warnings = False

    def write(self, vals):
        if {"company_id", "partner_id", "period_start", "period_end", "currency_id", "statement_mode"} & vals.keys():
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

    def _statement_scopes(self, statement=None):
        """One currency record per statement this wizard produces.

        A selected currency, or a correction, gives one single-currency statement.
        Per-currency mode with All Currencies gives one per applicable currency,
        including opening-only currencies. An empty record stands for the unified
        statement that lists every currency.
        """
        self.ensure_one()
        if self.correction_of_id:
            return [self.correction_of_id.currency_id]
        if self.currency_id:
            return [self.currency_id]
        if self.statement_mode != "per_currency":
            return [self.env["res.currency"]]
        statement = statement if statement is not None else self._generate_statement()
        return list(self.env["taj.customer.statement.presentation"]._applicable_currencies(statement))

    def _draft_reference(self, currency):
        self.ensure_one()
        return f"DRAFT-{self.id:06d}" + (f"-{currency.name}" if currency else "")

    def _views_for_render(self, statement=None):
        """One presentation view per statement: one per currency, or the unified one."""
        self.ensure_one()
        statement = statement if statement is not None else self._statement_for_render()
        self._check_currency_scope(statement)
        scopes = self._statement_scopes(statement)
        forced = self.env.context.get("taj_statement_currency_id")
        if forced:
            scopes = [currency for currency in scopes if currency.id == forced]
            if not scopes:
                raise UserError(_("That currency is not part of this statement."))
        presenter = self.env["taj.customer.statement.presentation"]
        # Same rule as Odoo's invoice layout: any company logo prints. (uses_default_logo
        # is a stored flag that can be stale after a database upgrade, so it is not used.)
        logo = image_data_uri(self.company_id.logo) if self.company_id.logo else ""
        return [
            {
                **presenter._present(
                    statement,
                    company_name=self.company_id.name,
                    customer_name=self.partner_id.commercial_partner_id.name,
                    currency_id=currency.id,
                ),
                "logo_uri": logo,
                "generated_on": fields.Date.to_string(fields.Date.context_today(self)),
                "reference": self._draft_reference(currency),
                "is_draft": True,
            }
            for currency in scopes
        ]

    def _presentation_for_render(self, statement=None):
        """The single statement a PDF, Excel file or issue is made from."""
        self.ensure_one()
        views = self._views_for_render(statement)
        if len(views) != 1:
            raise UserError(
                _("This customer has no receivable balance or activity up to %s.", self.period_end)
                if not views else
                _("This customer has statements in several currencies. Select one currency, or use "
                  "the Export buttons, which prepare one file per currency.")
            )
        return views[0]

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
            self.preview_html = self.env["ir.qweb"]._render(
                "taj_customer_statement.statement_preview",
                {"docs": self._views_for_render(result)},
            )
        else:
            self.preview_html = False
        action = self.env["ir.actions.actions"]._for_xml_id(
            "taj_customer_statement.action_taj_customer_statement_wizard",
        )
        return {**action, "res_id": self.id}

    def action_export_pdf(self):
        return self._export("taj_customer_statement.action_report_taj_customer_statement_pdf", "pdf")

    def action_export_excel(self):
        return self._export("taj_customer_statement.action_report_taj_customer_statement_xlsx", "xlsx")

    def _export(self, report_xmlid, kind):
        """Download one file, or a zip with one file per currency when there are several.

        A zip keeps each currency's statement an independent file with its own
        header, totals and page numbers, and needs no extra choice from the user.
        """
        self.ensure_one()
        statement = self._statement_for_render()
        scopes = self._statement_scopes(statement)
        report = self.env.ref(report_xmlid)
        if not scopes:
            self._presentation_for_render(statement)  # raises the "nothing to show" message
        all_currencies = _("All Currencies")
        self.partner_id.commercial_partner_id._taj_statement_audit(
            self.company_id, _("exported %s", "PDF" if kind == "pdf" else "Excel"),
            _(
                "%(start)s to %(end)s, %(scope)s", start=self.period_start, end=self.period_end,
                scope=", ".join(currency.name or all_currencies for currency in scopes),
            ),
        )
        if len(scopes) == 1:
            return report.report_action(self)
        customer = re.sub(r"[^\w.-]+", "_", self.partner_id.commercial_partner_id.name or "customer")
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for currency in scopes:
                scoped = self.with_context(taj_statement_currency_id=currency.id)
                reports = scoped.env["ir.actions.report"]
                if kind == "pdf":
                    content, _content_type = reports._render_qweb_pdf(report, res_ids=self.ids)
                else:
                    content, _content_type = reports._render_xlsx(report, self.ids, data=None)
                archive.writestr(f"TAJ_Customer_Statement_{customer}_{currency.name}.{kind}", content)
        self.write({
            "download_file": b64encode(buffer.getvalue()),
            "download_filename": f"TAJ_Customer_Statement_{customer}_by_currency_{kind}.zip",
        })
        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{self._name}/{self.id}/download_file"
                   "?download=true&filename_field=download_filename",
            # "self" downloads in place; "download" opens a window the browser blocks as a pop-up.
            "target": "self",
        }

    def action_issue(self):
        issues = self._issue_statements()
        if len(issues) == 1:
            return {
                "type": "ir.actions.act_window",
                "name": _("Issued Customer Statement"),
                "res_model": issues._name,
                "res_id": issues.id,
                "view_mode": "form",
                "target": "current",
            }
        return {
            "type": "ir.actions.act_window",
            "name": _("Issued Customer Statements"),
            "res_model": issues._name,
            "domain": [("id", "in", issues.ids)],
            "view_mode": "list,form",
            "target": "current",
        }

    def _latest_archived_issue(self, currency=None):
        """Latest archived issue for a currency scope of this wizard, or empty when none or when correcting.

        ``currency`` defaults to the wizard's selection; an empty record is the unified scope.
        A correction wizard always issues a new statement, so it has no archive to reuse.
        """
        self.ensure_one()
        currency = self.currency_id if currency is None else currency
        issues = self.env["taj.customer.statement.issue"]
        if self.correction_of_id:
            return issues
        original = issues._find_original(
            self.company_id.id, self.partner_id.commercial_partner_id.id,
            self.period_start, self.period_end, currency.id,
        )
        return original._chain_latest() if original else original

    def _check_issue_target(self, currency=None):
        """Refuse an issue that would break the statement history rules.

        There is one original statement per company, customer, period and currency
        scope, and corrections form one linear chain that continues from its latest issue.
        """
        self.ensure_one()
        currency = self.currency_id if currency is None else currency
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
        existing = self._latest_archived_issue(currency)
        if existing:
            raise UserError(_(
                "A statement was already issued for %(customer)s, %(start)s to %(end)s, %(scope)s. "
                "To issue updated figures, use Prepare Correction on the latest statement, %(latest)s.",
                customer=self.partner_id.commercial_partner_id.display_name,
                start=self.period_start, end=self.period_end,
                scope=self.env["taj.customer.statement.presentation"].currency_scope_values(
                    currency or None,
                )["currency_scope"],
                latest=existing.name,
            ))

    def action_open_send(self):
        """Show the customer, period, scope and resolved recipients before sending.

        When every statement of the scope already has an archived issue, the popup
        sends those as they are. Otherwise sending issues the missing statements
        (or the correction) first.
        """
        self.ensure_one()
        self.check_access("read")
        scopes = self._statement_scopes()
        archived = self.env["taj.customer.statement.issue"]
        for currency in scopes:
            archived |= self._latest_archived_issue(currency)
        complete = bool(scopes) and len(archived) == len(scopes)
        if complete:
            archived.check_access("read")
        else:
            for currency in scopes:
                self._check_issue_target(currency)
            if not scopes:
                self._presentation_for_render()  # raises the "nothing to show" message
            self._statement_for_render()
        sender = self.env["taj.customer.statement.send"].create({
            "statement_wizard_id": self.id,
            "issue_id": archived.id if complete and len(archived) == 1 else False,
            "issue_ids": [fields.Command.set(archived.ids if complete else [])],
        })
        return sender._action_open()

    def _issues_to_deliver(self):
        """The latest archived issue of every statement scope, issuing the missing ones first."""
        self.ensure_one()
        statement = self._statement_for_render()
        scopes = self._statement_scopes(statement)
        if self.correction_of_id or len(scopes) <= 1:
            return self._issue_statements(statement)
        if any(not self._latest_archived_issue(currency) for currency in scopes):
            self._issue_statements(statement)
        issues = self.env["taj.customer.statement.issue"]
        for currency in scopes:
            issues |= self._latest_archived_issue(currency)
        return issues

    def _issue_statements(self, statement=None):
        """Issue and archive this wizard's statements and return the newly issued ones.

        Per-currency mode with All Currencies issues one statement per applicable
        currency that has none yet, all sharing one sequence number and each
        reference ending in its currency code.
        """
        self.ensure_one()
        statement = statement if statement is not None else self._statement_for_render()
        scopes = self._statement_scopes(statement)
        if not scopes:
            self._presentation_for_render(statement)  # raises the "nothing to show" message
        if len(scopes) == 1:
            return self._issue_statement(statement, currency=scopes[0])
        existing = [self._latest_archived_issue(currency) for currency in scopes]
        if all(existing):
            self._check_issue_target(scopes[0])  # explains that these were already issued
        number = self._next_statement_number()
        issues = self.env["taj.customer.statement.issue"]
        for currency, archived in zip(scopes, existing):
            if not archived:
                issues |= self._issue_statement(statement, currency=currency, number=number)
        return issues

    def _next_statement_number(self):
        number = self.env["ir.sequence"].sudo().next_by_code("taj.customer.statement.issue")
        if not number:
            raise UserError(_("Configure the Customer Statement sequence before issuing."))
        return number

    def _issue_statement(self, statement=None, currency=None, number=None):
        """Issue and archive one statement of this wizard; return the issue.

        ``currency`` picks the statement scope (default: the wizard's selection; an
        empty record is the unified statement). ``number`` reuses a sequence number
        that several per-currency issues of one run share.
        """
        self.ensure_one()
        currency = self.currency_id if currency is None else currency
        self._check_issue_target(currency)
        statement = statement if statement is not None else self._statement_for_render()
        correction_of = self.correction_of_id

        reference = number or self._next_statement_number()
        if currency:
            # A single-currency issue never shares the reference format of a unified issue.
            reference = f"{reference}-{currency.name}"
        scoped = self.with_context(taj_statement_currency_id=currency.id) if currency else self
        presentation = {
            **scoped._presentation_for_render(statement),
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
                    "currency_id": currency.id,
                    "dataset": {
                        "statement": statement,
                        "presentation": presentation,
                        "currency_scope": {
                            "currency_id": currency.id or None,
                            "currency": currency.name or None,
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
            self._check_issue_target(currency)
            raise
        return issue.sudo(False)
