from odoo import _, api, fields, models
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
    currency_id = fields.Many2one(
        "res.currency", string="Currency Filter", readonly=True,
        help="Empty for the unified All Currencies statement.",
    )
    currency_scope = fields.Char(compute="_compute_currency_scope", store=True)
    correction_ids = fields.One2many("taj.customer.statement.issue", "correction_of_id", string="Corrections")
    is_latest = fields.Boolean(
        string="Latest In Chain", compute="_compute_is_latest",
        help="True when no correction has been issued after this statement.",
    )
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
    # One original statement per company, customer, period and currency scope
    # (no currency means All Currencies). Later figures go in a correction.
    _unique_original_scope = models.UniqueIndex(
        "(company_id, partner_id, period_start, period_end, (COALESCE(currency_id, 0))) "
        "WHERE correction_of_id IS NULL",
        "A statement was already issued for this company, customer, period and currency scope. "
        "Use Prepare Correction instead.",
    )
    # Corrections form one linear chain: an issue can be corrected only once.
    _unique_correction = models.UniqueIndex(
        "(correction_of_id) WHERE correction_of_id IS NOT NULL",
        "This statement was already corrected. Prepare the correction from the latest statement.",
    )

    @api.depends("currency_id")
    def _compute_currency_scope(self):
        presenter = self.env["taj.customer.statement.presentation"]
        for issue in self:
            issue.currency_scope = presenter.currency_scope_values(issue.currency_id or None)["currency_scope"]

    @api.depends("correction_ids")
    def _compute_is_latest(self):
        for issue in self:
            issue.is_latest = bool(issue.id) and not self.sudo().search_count(
                [("correction_of_id", "=", issue.id)], limit=1,
            )

    @api.model
    def _find_original(self, company_id, partner_id, period_start, period_end, currency_id=False):
        """Return the original (non-correction) issue of a statement scope, if any.

        The lookup is not limited by the caller's record rules, so it always agrees
        with the database index that enforces one original per scope.
        """
        found = self.sudo().search([
            ("company_id", "=", company_id),
            ("partner_id", "=", partner_id),
            ("period_start", "=", period_start),
            ("period_end", "=", period_end),
            ("currency_id", "=", currency_id or False),
            ("correction_of_id", "=", False),
        ], limit=1)
        return self.browse(found.id)

    def _chain_latest(self):
        """Return the newest issue of the correction chain this issue belongs to."""
        self.ensure_one()
        latest = self.sudo()
        while True:
            newer = self.sudo().search([("correction_of_id", "=", latest.id)], limit=1)
            if not newer:
                return self.browse(latest.id)
            latest = newer

    def _check_latest_in_chain(self):
        """Raise unless this issue is the newest statement of its correction chain."""
        self.ensure_one()
        latest = self._chain_latest()
        if latest != self:
            raise UserError(_(
                "Statement %(ref)s was already corrected. A correction must be based on "
                "the latest statement in its chain, %(latest)s.",
                ref=self.name, latest=latest.name,
            ))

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
            "target": "download",
        }

    def _check_latest_to_send(self):
        """Only the newest statement of a chain is sent; an older one was replaced by its correction."""
        self.ensure_one()
        latest = self._chain_latest()
        if latest != self:
            raise UserError(_(
                "Statement %(ref)s was corrected by %(latest)s. Send the latest statement instead.",
                ref=self.name, latest=latest.name,
            ))

    def action_send_by_email(self):
        """Open the send popup for this archived issue; its files are sent without re-issuing."""
        self.ensure_one()
        self.check_access("read")
        self._check_latest_to_send()
        sender = self.env["taj.customer.statement.send"].create({"issue_id": self.id})
        return sender._action_open()

    def action_prepare_correction(self):
        self.ensure_one()
        self.check_access("read")
        self._check_latest_in_chain()
        action = self.env["ir.actions.actions"]._for_xml_id(
            "taj_customer_statement.action_taj_customer_statement_wizard",
        )
        return {**action, "context": {
            "dialog_size": "extra-large",
            "default_company_id": self.company_id.id,
            "default_partner_id": self.partner_id.id,
            "default_period_start": fields.Date.to_string(self.period_start),
            "default_period_end": fields.Date.to_string(self.period_end),
            "default_currency_id": self.currency_id.id,
            "default_statement_mode": "per_currency" if self.currency_id else "unified",
            "default_correction_of_id": self.id,
        }}
