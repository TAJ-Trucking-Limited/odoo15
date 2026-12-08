{
    "name": "TAJ Customer Statement",
    "version": "19.0.1.4.0",
    "category": "Accounting",
    "summary": "Customer statements per currency or unified, PDF, Excel, email delivery, settings and customer rules",
    "description": """
    Provides a read-only data service for generating unified customer statements,
    plus QWeb PDF and report_xlsx workbook renderers from the same dataset, an
    optional single-currency view, and manual and scheduled email delivery.
    """,
    "author": "TAJ",
    "license": "LGPL-3",
    "depends": ["account", "mail", "report_xlsx", "taj_transport_operations"],
    "data": [
        "security/customer_statement_security.xml",
        "security/ir.model.access.csv",
        "data/customer_statement_sequence.xml",
        "views/taj_customer_statement_templates.xml",
        "views/taj_statement_views.xml",
        "views/taj_customer_statement_wizard_views.xml",
        "views/taj_customer_statement_issue_views.xml",
        "data/customer_statement_mail_data.xml",
        "views/taj_customer_statement_delivery_views.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "taj_customer_statement/static/src/scss/customer_statement.scss",
        ],
    },
    "installable": True,
    "application": False,
}
