# -*- coding: utf-8 -*-
from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    taj_statement_auto_send = fields.Boolean(related="company_id.taj_statement_auto_send", readonly=False)
    taj_statement_emergency_stop = fields.Boolean(related="company_id.taj_statement_emergency_stop", readonly=False)
    taj_statement_send_day = fields.Integer(related="company_id.taj_statement_send_day", readonly=False)
    taj_statement_send_time = fields.Float(related="company_id.taj_statement_send_time", readonly=False)
    taj_statement_tz = fields.Selection(related="company_id.taj_statement_tz", readonly=False)
    taj_statement_email_from = fields.Char(related="company_id.taj_statement_email_from", readonly=False)
