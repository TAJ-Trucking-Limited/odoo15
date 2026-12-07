# Deliverable 2 Enterprise shipment check

Use this check on the verified TAJ Odoo.sh staging build after the reviewed addon is installed through the normal staging process. Use a posted customer invoice or credit note with at least two linked shipment sale lines and an Accounting user who has the intended transport read access. The command uses only existing records, reads under that user's permissions, and rolls back a separate read-only cursor. It prints counts and field names, without printing customer or transport values.

Copy the numeric invoice and user IDs from the staging records. Set `EXPECTED_DB` to the verified staging database name if the build was replaced.

```bash
TAJ_INVOICE_ID=0 TAJ_ACCOUNTANT_ID=0 odoo-bin shell -d "$PGDATABASE" --shell-interface=python <<'PY'
import os
from contextlib import closing
from odoo import api

EXPECTED_DB = "taj-limited-19-upgrade-42926821"
if env.cr.dbname != EXPECTED_DB:
    raise RuntimeError("Run only on the verified TAJ staging database.")
invoice_id = int(os.environ["TAJ_INVOICE_ID"])
user_id = int(os.environ["TAJ_ACCOUNTANT_ID"])
if not invoice_id or user_id <= 1:
    raise RuntimeError("Supply a staging invoice ID and a non-superuser Accounting user ID.")

with closing(env.registry.cursor()) as cr:
    cr.execute("SET TRANSACTION READ ONLY")
    cr.execute("SET LOCAL statement_timeout = '15s'")
    try:
        accounting = api.Environment(cr, user_id, {"allowed_company_ids": [1]})
        move = accounting["account.move"].browse(invoice_id).exists()
        if not move:
            raise RuntimeError("Invoice is missing.")
        move.check_access("read")
        if (
            move.company_id.id != 1
            or move.state != "posted"
            or move.move_type not in ("out_invoice", "out_refund")
        ):
            raise RuntimeError("Choose a posted TAJ customer invoice or credit note.")
        scope = move.company_id, move.commercial_partner_id
        service = accounting["taj.customer.statement.service"]
        dataset = service.generate(scope[0].id, scope[1].id, move.date, move.date)
        if not dataset["can_issue"]:
            raise RuntimeError("Scope warning. Choose a staging example eligible for issue.")
        presentation = accounting["taj.customer.statement.presentation"]
        view = presentation._present(dataset)
        rows = [row for row in view["rows"] if row["move_id"] == invoice_id]
        if len(rows) != 1 or len(rows[0]["shipments"]) < 2:
            raise RuntimeError("Expected one financial row with at least two accessible shipments.")
        source_links = []
        for line in move.invoice_line_ids.filtered(lambda line: line.display_type == "product"):
            for sale in line.sale_line_ids or line.route_id:
                sale.check_access("read")
                if sale.company_id == scope[0] and sale.order_partner_id.commercial_partner_id == scope[1]:
                    source_links.append(sale)
        distinct_links = {sale.id for sale in source_links}
        if len(distinct_links) < 2 or len(distinct_links) != len(rows[0]["shipments"]):
            raise RuntimeError("Shipment count does not match the authorized source links.")
        counts = {
            field: sum(bool(shipment[field]) for shipment in rows[0]["shipments"])
            for field in ("bill_of_lading", "file_no", "trip_type", "truck", "container_number", "consignee")
        }
        print("TAJ_SHIPMENT_CHECK", {"financial_rows": 1, "shipments": len(distinct_links), "populated_fields": counts})
    finally:
        cr.rollback()
PY
```

In **Accounting → Reporting → Customer Statement**, generate the same period and compare each shipment with its own invoice line, sale line and linked transport record. In particular, check that the truck matches the posted invoice snapshot or the trip's original truck, even if the current truck changed. Confirm preview, PDF and Excel show the same shipment grouping and one financial document. Test a separate posted item with no shipment links to confirm its financial row remains visible. Keep test downloads internal.
