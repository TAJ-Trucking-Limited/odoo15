# -*- coding: utf-8 -*-
from odoo.tools.sql import column_exists


def migrate(cr, version):
    """Keep what the automatic rules did, now that the archive switch and the minimum-balance switch are gone."""
    if column_exists(cr, "taj_statement_rule", "active"):
        # An archived rule never sent. As a Disabled rule it still never sends.
        cr.execute("UPDATE taj_statement_rule SET mode = 'disabled', status = 'disabled' WHERE active IS NOT TRUE")
    for table in ("taj_statement_settings", "taj_statement_rule"):
        if column_exists(cr, table, "min_balance_enabled"):
            # A minimum above zero is now the switch. An amount that was switched off is cleared, and a
            # switched-on zero becomes the smallest positive minimum, which still skips credit balances.
            cr.execute(f"UPDATE {table} SET min_balance_amount = 0 WHERE min_balance_enabled IS NOT TRUE")
            cr.execute(
                f"UPDATE {table} SET min_balance_amount = 0.01 "
                "WHERE min_balance_enabled AND COALESCE(min_balance_amount, 0) <= 0"
            )
