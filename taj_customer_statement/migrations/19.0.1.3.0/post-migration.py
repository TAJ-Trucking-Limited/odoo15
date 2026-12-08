# -*- coding: utf-8 -*-
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """Reload the noupdate email template: the old body reads fields this version removes."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    template = env.ref("taj_customer_statement.mail_template_customer_statement", raise_if_not_found=False)
    if template:
        template.reset_template()
