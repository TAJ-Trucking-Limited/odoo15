# -*- coding: utf-8 -*-
from odoo import models


class MailMail(models.Model):
    _inherit = "mail.mail"

    def _postprocess_sent_message(self, success_pids, success_emails, failure_reason=False, failure_type=None):
        # Record the queue outcome on Customer Statement deliveries before the
        # standard post-processing, which may delete auto-deleted mails.
        deliveries = self.env["taj.customer.statement.delivery"].sudo().search([
            ("mail_id", "in", self.ids), ("state", "=", "queued"),
        ])
        if deliveries:
            deliveries._record_mail_outcome(bool(success_pids or success_emails), failure_type, failure_reason)
        return super()._postprocess_sent_message(
            success_pids, success_emails, failure_reason=failure_reason, failure_type=failure_type,
        )
