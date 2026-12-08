{
    "name": "TAJ Customer Statement",
    "version": "19.0.1.0.4",
    "category": "Accounting",
    "summary": "Read-only unified customer statement dataset, PDF, and Excel workbook",
    "description": """
    Provides a read-only data service for generating unified customer statements,
    plus QWeb PDF and report_xlsx workbook renderers from the same dataset.
    """,
    "author": "TAJ",
    "license": "LGPL-3",
    "depends": ["account", "report_xlsx"],
    "data": [
        "security/customer_statement_security.xml",
        "security/ir.model.access.csv",
        "data/customer_statement_sequence.xml",
        "views/taj_customer_statement_templates.xml",
        "views/taj_customer_statement_wizard_views.xml",
        "views/taj_customer_statement_issue_views.xml",
    ],
    "installable": True,
    "application": False,
}
