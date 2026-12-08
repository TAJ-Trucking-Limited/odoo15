# -*- coding: utf-8 -*-


def migrate(cr, version):
    """Let this update replace the email template body.

    The template is noupdate, and a body installed before 19.0.1.3.0 reads fields that
    this version removes (issue_id, currency_summary). Clearing the flag makes the update
    load the new body; the data file sets it again afterwards.
    """
    cr.execute(
        "UPDATE ir_model_data SET noupdate = false "
        "WHERE module = 'taj_customer_statement' AND name = 'mail_template_customer_statement'"
    )
