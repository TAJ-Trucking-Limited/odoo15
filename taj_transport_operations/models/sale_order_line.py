import re

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from .transport_trip_file import SHIPMENT_FIELDS, _FILE_SHIPMENT_WRITE
from .transport_settings import CONFIGURABLE_SHIPMENT_FIELDS

_CONFIRMED_PRICE_WRITE = object()
# Only the confirmation warning's Proceed button can supply this object.
_CONFIRM_MISSING_SHIPMENT_FIELDS = object()
# Only the Duplicate Line wizard can supply this object. Its copies may keep
# required shipment fields empty; the next save of the order checks them.
_DUPLICATE_LINE_DEFERS_REQUIRED_FIELDS = object()


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    def _missing_required_shipment_fields(self):
        """One message per line listing its empty configured shipment fields."""
        missing = []
        for line in self:
            if (
                line.display_type not in (False, "product")
                or line.is_downpayment
                or line.order_id.state == "cancel"
            ):
                continue
            names = line.company_id.sudo().transport_required_shipment_fields or []
            labels = []
            for name in CONFIGURABLE_SHIPMENT_FIELDS:
                if name not in names or (
                    name == "file_type_id" and line.product_id.type != "consu"
                ):
                    continue
                value = line[name]
                if not (value.strip() if isinstance(value, str) else value):
                    labels.append(line._fields[name]._description_string(self.env))
            if labels:
                missing.append(
                    _("%(order)s — line %(line)s (%(product)s): %(fields)s")
                    % {
                        "order": line.order_id.display_name,
                        "line": line.order_id.order_line.ids.index(line.id) + 1,
                        "product": line.product_id.display_name or line.name,
                        "fields": ", ".join(labels),
                    }
                )
        return missing

    def _check_required_shipment_fields(self):
        # The confirmation warning already told the user and they chose to proceed.
        if (
            self.env.context.get("_confirm_missing_shipment_fields")
            is _CONFIRM_MISSING_SHIPMENT_FIELDS
            or self.env.context.get("_duplicate_line_defers_required_fields")
            is _DUPLICATE_LINE_DEFERS_REQUIRED_FIELDS
        ):
            return
        missing = self._missing_required_shipment_fields()
        if missing:
            raise ValidationError(
                _("Missing required shipment fields:\n%s") % "\n".join(missing)
            )

    allocation_date = fields.Datetime(
        string="Allocation Date",
        readonly=True,
        copy=False,
        help="Time the Sales line first received a truck. Replacements preserve this date.",
    )
    transport_allocated_driver_id = fields.Many2one(
        "res.partner",
        string="Driver at Allocation",
        readonly=True,
        copy=False,
        help="Driver selected with the first Sales truck, used when a Trip is created later.",
    )
    transport_driver_choice_set = fields.Boolean(
        readonly=True,
        copy=False,
        help="The Assign Truck dialog explicitly selected a driver (or no driver).",
    )
    transport_allocated_trailer_id = fields.Many2one(
        "fleet.vehicle",
        string="Trailer at Allocation",
        readonly=True,
        copy=False,
        help="Trailer selected with the Sales truck allocation, used when a Trip is created later.",
    )
    transport_trailer_choice_set = fields.Boolean(
        readonly=True,
        copy=False,
        help="The Assign Truck / Edit Info dialog explicitly selected a trailer (or no trailer).",
    )

    transport_dispatch_driver_id = fields.Many2one(
        "res.partner",
        string="Driver",
        compute="_compute_transport_dispatch_driver_id",
        readonly=True,
        help="Driver selected during allocation; if a Trip has Resources, "
        "show their assigned driver instead. Older lines fall back "
        "to the Fleet truck's default driver.",
    )

    @api.depends(
        "vehicle_id",
        "vehicle_id.driver_id",
        "transport_allocated_driver_id",
        "transport_driver_choice_set",
        "transport_trip_ids.state",
        "transport_trip_ids.current_assignment_id.driver_id",
    )
    def _compute_transport_dispatch_driver_id(self):
        for line in self:
            open_trip = line.transport_trip_ids.filtered(
                lambda trip: (
                    trip.state in ("draft", "ready") and trip.current_assignment_id
                )
            )[:1]
            if open_trip:
                line.transport_dispatch_driver_id = (
                    open_trip.current_assignment_id.driver_id
                )
            elif line.transport_driver_choice_set:
                # A deliberately blank driver choice must stay blank.
                line.transport_dispatch_driver_id = line.transport_allocated_driver_id
            else:
                line.transport_dispatch_driver_id = line.vehicle_id.driver_id

    def _lock_transport_vehicle(self, creating_trip=False):
        """Serialize first allocation with assignment backfill and trip creation."""
        self.check_access("read")
        self.flush_recordset(["vehicle_id", "allocation_date"])
        self.env.cr.execute(
            # The wizard/trip foreign keys hold KEY SHARE locks on this row.
            # Only non-key values change: avoid a lock upgrade deadlock between dialogs.
            "SELECT id FROM sale_order_line WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE",
            (sorted(self.ids),),
        )
        if creating_trip:
            # The trip is a reverse FK, invisible to an older repeatable-read
            # snapshot. Advance the source row version so allocators retry and
            # see the new trip; keep the commercial timestamp unchanged.
            self.env.cr.execute(
                "UPDATE sale_order_line SET write_date = write_date WHERE id = ANY(%s)",
                (sorted(self.ids),),
            )
        self.invalidate_recordset(
            ["vehicle_id", "allocation_date", "transport_trip_ids"]
        )

    transport_file_line_ids = fields.One2many(
        "taj.transport.trip.file.line",
        "sale_line_id",
        readonly=True,
        copy=False,
    )
    transport_file_id = fields.Many2one(
        "taj.transport.trip.file",
        string="File Number",
        compute="_compute_transport_file_id",
        store=True,
        readonly=True,
    )

    @api.depends("transport_file_line_ids.file_id")
    def _compute_transport_file_id(self):
        for line in self:
            line.transport_file_id = line.transport_file_line_ids[:1].file_id

    def _file_shipment_display_value(self, name):
        self.ensure_one()
        value = self[name]
        field = self._fields[name]
        if field.type == "many2one":
            return value.display_name or ""
        if field.type == "selection":
            return dict(field._description_selection(self.env)).get(value, "")
        if field.type == "datetime" and value:
            return "%s UTC" % fields.Datetime.to_string(value)
        return str(value) if value is not False and value is not None else ""

    def _write_file_shipment(self, values, row):
        self.ensure_one()
        row.ensure_one()
        row.check_access("write")
        self.check_access("read")
        if not (
            self.env.su
            or self.env.user.has_group(
                "taj_transport_operations.group_shipment_data_entry"
            )
            or self.env.user.has_group("taj_transport_operations.group_transport_user")
            or self.env.user.has_group("base.group_system")
        ):
            raise AccessError(_("Shipment editing permission is required."))
        if (
            set(values) - set(SHIPMENT_FIELDS)
            or row.sale_line_id != self
            or row.file_id.sale_order_id != self.order_id
        ):
            raise AccessError(
                _(
                    "Only this file's shipment fields may be changed; prices cannot be edited."
                )
            )
        if self.company_id not in self.env.companies or self.order_id.state == "cancel":
            raise AccessError(
                _(
                    "This shipment cannot be edited in the current company or order state."
                )
            )
        if "product_id" in values and values["product_id"] != self.product_id.id:
            if (
                not values["product_id"]
                or self.transport_trip_ids
                or self.qty_invoiced
                or self.qty_delivered
            ):
                raise UserError(
                    _(
                        "The Product cannot be changed after a trip, invoice or delivery exists."
                    )
                )
        # Do not expose a general Sales write capability. All incoming keys were checked.
        values = dict(
            values,
            price_unit=self.price_unit,
            technical_price_unit=self.technical_price_unit,
        )
        return (
            self.sudo()
            .with_context(_file_shipment_write=_FILE_SHIPMENT_WRITE)
            .write(values)
        )

    def _get_protected_fields(self):
        protected = super()._get_protected_fields()
        if self.env.context.get("_confirmed_price_write") is _CONFIRMED_PRICE_WRITE:
            return [name for name in protected if name != "price_unit"]
        if self.env.context.get("_file_shipment_write") is _FILE_SHIPMENT_WRITE:
            allowed = set(SHIPMENT_FIELDS) | {
                "price_unit",
                "technical_price_unit",
                "name",
            }
            return [name for name in protected if name not in allowed]
        return protected

    def action_open_confirmed_price_wizard(self):
        self.ensure_one()
        self.check_access("write")
        if not self.env.user.has_group(
            "taj_transport_operations.group_edit_confirmed_sale_orders"
        ):
            raise AccessError(
                _("Confirmed Sales Order Price Editing permission is required.")
            )
        if (
            self.order_id.state not in ("sale", "done")
            or self.display_type
            or self.is_downpayment
        ):
            raise UserError(_("Choose a confirmed product line."))
        return {
            "type": "ir.actions.act_window",
            "name": _("Edit Unit Price"),
            "res_model": "taj.transport.sale.price.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_sale_line_id": self.id,
                "default_price_unit": self.price_unit,
            },
        }

    @api.depends(
        "product_id",
        "state",
        "qty_invoiced",
        "qty_delivered",
        "order_id.locked",
        "transport_trip_ids",
    )
    @api.depends_context("_file_shipment_write")
    def _compute_product_updatable(self):
        super()._compute_product_updatable()
        if self.env.context.get("_file_shipment_write") is _FILE_SHIPMENT_WRITE:
            for line in self:
                if not (
                    line.is_downpayment
                    or line.state == "cancel"
                    or line.transport_trip_ids
                    or line.qty_invoiced
                    or line.qty_delivered
                ):
                    line.product_updatable = True

    vehicle_id = fields.Many2one(readonly=True, copy=False)
    trip_type_id = fields.Many2one(
        "taj.transport.trip.type",
        string="Trip Type",
        ondelete="restrict",
    )
    file_type_id = fields.Many2one(
        "taj.transport.file.type",
        string="File Type",
        ondelete="restrict",
    )
    clearing_service = fields.Selection(
        [("included", "Included"), ("not_included", "Not Included")],
        string="Clearing Service",
    )

    @api.onchange("file_type_id")
    def _onchange_file_type_clearing_service(self):
        for line in self:
            if line.display_type in (False, "product") and not line.is_downpayment:
                line.clearing_service = line.file_type_id.clearing_service

    bill_of_lading = fields.Char(string="Bill of Lading")
    eta = fields.Date(string="ETA")
    weight = fields.Char(help="Enter a number such as 1250 or 1250.5, without units.")
    analytic_account_id = fields.Many2one(
        domain="[('company_id', 'in', [False, company_id])]"
    )
    etol = fields.Date(
        string="ETOL",
        help="Estimated time of loading (estimated loading date).",
    )
    shipping_line = fields.Char(string="Shipping Line")

    @api.model
    def _suggest_route_trip_type(self, product_tmpl, company):
        """Suggest a type only when all active product routes agree.

        Never guess between differently classified routes; blank legacy
        routes also make the choice ambiguous. Explicit Sales choices win.
        """
        TripType = self.env["taj.transport.trip.type"]
        if not product_tmpl or not company:
            return TripType
        routes = (
            self.env["taj.transport.route"]
            .sudo()
            .search(
                [
                    ("product_tmpl_id", "=", product_tmpl.id),
                    ("company_id", "=", company.id),
                    ("active", "=", True),
                ]
            )
        )
        if not routes:
            return TripType
        types = routes.mapped("trip_type_id")
        if (
            len(types) == 1
            and types.active
            and all(route.trip_type_id == types for route in routes)
        ):
            return types
        return TripType

    @api.onchange("product_id", "product_template_id", "order_id")
    def _onchange_route_trip_type(self):
        for line in self:
            if line.display_type not in (False, "product") or line.is_downpayment:
                continue
            template = line.product_id.product_tmpl_id or line.product_template_id
            company = line.order_id.company_id or self.env.company
            # The user may change this selection afterward. Do not use a
            # computed/related field, which would overwrite manual choices.
            line.trip_type_id = self._suggest_route_trip_type(template, company)

    def action_open_duplicate_line_wizard(self):
        order = self.env["sale.order"].browse(self.env.context.get("order_id")).exists()
        if not order:
            raise UserError(
                _("Save the quotation or sales order before duplicating a line.")
            )
        order.ensure_one()
        order.check_access("write")
        order._check_confirmed_sale_edit_access()
        if order.locked or order.state not in ("draft", "sent", "sale"):
            raise UserError(
                _(
                    "Lines can only be duplicated on an unlocked quotation or sales order."
                )
            )
        return {
            "type": "ir.actions.act_window",
            "name": _("Duplicate Line"),
            "res_model": "taj.transport.duplicate.sale.line.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_sale_order_id": order.id},
        }

    @api.constrains(
        "product_id", "trip_type_id", "order_id", "display_type", "is_downpayment"
    )
    def _check_goods_transport_configuration(self):
        for line in self:
            if (
                line.display_type not in (False, "product")
                or line.is_downpayment
                or line.product_id.type != "consu"
            ):
                continue
            line._check_required_shipment_fields()
            # Sales users need not have route-maintenance read access.
            routes = (
                self.env["taj.transport.route"]
                .sudo()
                .search(
                    [
                        ("product_tmpl_id", "=", line.product_id.product_tmpl_id.id),
                        ("company_id", "=", line.company_id.id),
                        ("active", "=", True),
                    ]
                )
            )
            if not routes:
                raise ValidationError(
                    _(
                        "Goods product %(product)s needs an active Route Template "
                        "linked to it in company %(company)s."
                    )
                    % {
                        "product": line.product_id.display_name,
                        "company": line.company_id.display_name,
                    }
                )
            # Unclassified legacy templates are compatible with any chosen
            # Trip Type; classified templates must agree with the Sales line.
            if line.trip_type_id and not any(
                not route.trip_type_id or route.trip_type_id == line.trip_type_id
                for route in routes
            ):
                raise ValidationError(
                    _(
                        "No active Route Template for Goods product %(product)s "
                        "matches Trip Type %(trip_type)s. Choose a matching "
                        "Trip Type or configure a matching Route Template."
                    )
                    % {
                        "product": line.product_id.display_name,
                        "trip_type": line.trip_type_id.display_name,
                    }
                )

    @api.constrains("trip_type_id")
    def _check_existing_trip_route_trip_type(self):
        # Preserve compatibility with the routes already selected for this line.
        for line in self:
            if any(
                trip.route_id.trip_type_id
                and trip.route_id.trip_type_id != line.trip_type_id
                for trip in line.transport_trip_ids
            ):
                raise ValidationError(
                    _(
                        "The Trip Type cannot differ from the Route Template "
                        "of an existing transport trip."
                    )
                )

    transport_planned_departure_at = fields.Datetime(
        string="Planned Departure",
        copy=False,
        help="Copied to a new trip; later edits do not update existing trips.",
    )
    transport_planned_arrival_at = fields.Datetime(
        string="Planned Arrival",
        copy=False,
        help="Copied to a new trip; later edits do not update existing trips.",
    )

    @api.constrains("transport_planned_departure_at", "transport_planned_arrival_at")
    def _check_transport_planned_schedule(self):
        for line in self:
            if (
                line.transport_planned_departure_at
                and line.transport_planned_arrival_at
                and line.transport_planned_arrival_at
                < line.transport_planned_departure_at
            ):
                raise ValidationError(
                    _(
                        "Transport planned arrival cannot be earlier than the planned departure."
                    )
                )

    transport_trip_ids = fields.One2many(
        "taj.transport.trip",
        "sale_line_id",
        string="Transport Trip",
        readonly=True,
    )
    transport_trip_count = fields.Integer(
        string="Transport Trips",
        compute="_compute_transport_trip_count",
    )

    @api.depends("transport_trip_ids")
    def _compute_transport_trip_count(self):
        for line in self:
            line.transport_trip_count = len(line.transport_trip_ids)

    @api.depends(
        "product_id",
        "order_id",
        "order_partner_id",
        "name",
        "vehicle_id",
        "vehicle_id.license_plate",
        "container_num",
    )
    @api.depends_context("transport_line_label")
    def _compute_display_name(self):
        if not self.env.context.get("transport_line_label"):
            return super()._compute_display_name()
        for line in self:
            label = "%s — %s" % (
                line.product_id.display_name or line.name or "",
                line.vehicle_id.license_plate or _("No truck"),
            )
            if line.container_num:
                label += " — " + line.container_num
            # Distinguish repeated product/truck/container combinations.
            line.display_name = "%s [#%s]" % (label, line.id)

    def _check_single_dispatch_selection(self):
        if not self.env.user.has_group("taj_transport_operations.group_transport_user"):
            raise AccessError(_("Transport Operations access is required."))
        if len(self) != 1:
            raise UserError(_("Select exactly one shipment line to continue."))
        self.check_access("read")

    def action_create_selected_transport_trip(self):
        """Selection toolbar on the not-started dispatch worklist."""
        self._check_single_dispatch_selection()
        return self.action_open_or_create_transport_trip()

    def action_assign_selected_truck(self):
        """Selection toolbar on the unallocated dispatch worklist."""
        self._check_single_dispatch_selection()
        if self.vehicle_id:
            raise UserError(_("This line already has a truck. Refresh the worklist."))
        return self.action_open_assign_truck_wizard()

    def action_edit_selected_info(self):
        """Selection toolbar on the Trip Not Started worklist."""
        self._check_single_dispatch_selection()
        return self.action_open_edit_info()

    def action_open_assign_truck_wizard(self):
        self.ensure_one()
        self.check_access("read")
        return {
            "type": "ir.actions.act_window",
            "name": _("Assign Truck"),
            "res_model": "taj.transport.assign.truck.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_sale_line_id": self.id},
        }

    def action_open_edit_info(self):
        self.ensure_one()
        self.check_access("read")
        if not self.env.user.has_group("taj_transport_operations.group_transport_user"):
            raise AccessError(_("Transport Operations access is required."))
        return {
            "type": "ir.actions.act_window",
            "name": _("Edit Info"),
            "res_model": "taj.transport.edit.shipment.resources.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_sale_line_id": self.id},
        }

    def _write_transport_allocation_snapshot(self, vals):
        """Trusted Transport dialogs write allocation metadata on locked Sales lines."""
        self.ensure_one()
        allowed = {
            "vehicle_id",
            "transport_allocated_driver_id",
            "transport_driver_choice_set",
            "transport_allocated_trailer_id",
            "transport_trailer_choice_set",
        }
        if not vals or set(vals) - allowed:
            raise UserError(_("Only Transport allocation fields may be updated."))
        if not (
            self.env.su
            or self.env.user.has_group("taj_transport_operations.group_transport_user")
        ):
            raise AccessError(_("Transport Operations access is required."))
        self.check_access("read")
        return self.sudo().write(vals)

    def action_prepare_transport_trip(self):
        self.ensure_one()
        self.check_access("read")
        existing = self.transport_trip_ids[:1]
        if existing:
            return existing.get_formview_action()
        self.env["taj.transport.trip"]._validate_sale_line(self)
        return {
            "type": "ir.actions.act_window",
            "name": _("Create Transport Trip"),
            "res_model": "taj.transport.trip",
            "view_mode": "form",
            "target": "current",
            "views": [
                (
                    self.env.ref(
                        "taj_transport_operations.view_transport_trip_form"
                    ).id,
                    "form",
                )
            ],
            "context": {
                "default_sale_order_id": self.order_id.id,
                "default_sale_line_id": self.id,
                "transport_trip_entry": True,
            },
        }

    cargo_type_id = fields.Many2one(
        "taj.transport.cargo.type",
        string="Cargo Type",
        help="Optional cargo classification copied onto the new trip for "
        "this sales line. Later line edits do not update existing trips.",
    )
    cargo_description = fields.Text(
        string="Cargo Description",
        help="Optional goods description copied onto the new trip for "
        "this sales line. Later line edits do not update existing trips.",
    )
    special_handling_instructions = fields.Text(
        string="Special Handling Instructions",
        help="Optional handling notes copied onto the new trip for "
        "this sales line. Later line edits do not update existing trips.",
    )

    @api.model
    def _normalize_shipment_weight(self, vals):
        if "weight" not in vals:
            return vals
        vals = dict(vals)
        value = vals["weight"]
        if value is False or value is None or value == "":
            vals["weight"] = False
        else:
            value = str(value).strip()
            if not value:
                vals["weight"] = False
            elif not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                raise ValidationError(
                    _(
                        "Weight must be a number, such as 1250 or 1250.5. Do not include units."
                    )
                )
            else:
                vals["weight"] = value
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        vals_list = [self._normalize_shipment_weight(vals) for vals in vals_list]
        if any("allocation_date" in vals for vals in vals_list):
            raise UserError(_("Allocation Date is recorded automatically."))
        default_vehicle = self.default_get(["vehicle_id"]).get("vehicle_id")
        default_file_type = self.default_get(["file_type_id"]).get("file_type_id")
        vals_list = [dict(vals) for vals in vals_list]
        default_order_id = (
            self.default_get(["order_id"]).get("order_id")
            if any("order_id" not in vals for vals in vals_list)
            else False
        )
        for vals in vals_list:
            vals["allocation_date"] = (
                fields.Datetime.now()
                if vals.get("vehicle_id", default_vehicle)
                else False
            )
            if (
                "trip_type_id" not in vals
                and "default_trip_type_id" not in self.env.context
                and vals.get("display_type") in (False, None, "product")
                and not vals.get("is_downpayment")
            ):
                template = (
                    self.env["product.template"].browse(vals["product_template_id"])
                    if vals.get("product_template_id")
                    else self.env["product.product"]
                    .browse(vals.get("product_id"))
                    .product_tmpl_id
                )
                order = self.env["sale.order"].browse(
                    vals.get("order_id") or default_order_id
                )
                trip_type = self._suggest_route_trip_type(
                    template, order.company_id or self.env.company
                )
                if trip_type:
                    vals["trip_type_id"] = trip_type.id
            if (
                "clearing_service" not in vals
                and "default_clearing_service" not in self.env.context
                and vals.get("display_type") in (False, None, "product")
                and not vals.get("is_downpayment")
            ):
                file_type_id = vals.get("file_type_id", default_file_type)
                if file_type_id:
                    vals["clearing_service"] = (
                        self.env["taj.transport.file.type"]
                        .browse(file_type_id)
                        .clearing_service
                    )
        order_ids = [vals.get("order_id", default_order_id) for vals in vals_list]
        self.env["sale.order"].browse(
            [order_id for order_id in order_ids if order_id]
        )._check_confirmed_sale_edit_access()
        lines = super().create(vals_list)
        lines._check_required_shipment_fields()
        confirmed = lines.filtered(lambda line: line.order_id.state in ("sale", "done"))
        self.env["taj.transport.trip.file"]._ensure_for_sale_lines(confirmed)
        return lines

    def write(self, vals):
        vals = self._normalize_shipment_weight(vals)
        if "file_type_id" in vals and "clearing_service" not in vals:
            vals = dict(
                vals,
                clearing_service=self.env["taj.transport.file.type"]
                .browse(vals["file_type_id"])
                .clearing_service,
            )
        if (
            set(vals) == {"etol"}
            and not self.env.su
            and self.env.user.has_group("taj_transport_operations.group_transport_user")
            and any(line.order_id.state in ("sale", "done", "cancel") for line in self)
        ):
            self.check_access("read")
            self._lock_transport_vehicle()
            for line in self:
                if (
                    line.order_id.state not in ("sale", "done")
                    or line.vehicle_id
                    or line.transport_trip_ids
                    or line.company_id not in self.env.companies
                ):
                    raise AccessError(
                        _("Only confirmed, unallocated shipments can be edited.")
                    )
                row = line.transport_file_line_ids
                if len(row) != 1:
                    raise AccessError(_("A single shipment file row is required."))
                line._write_file_shipment(vals, row)
            return True
        analytic_only = set(vals) == {"analytic_account_id"}
        if analytic_only:
            self.check_access("write")
            account = (
                self.env["account.analytic.account"]
                .browse(vals["analytic_account_id"])
                .exists()
            )
            if vals["analytic_account_id"] and not account:
                raise ValidationError(_("The analytical account does not exist."))
            if account:
                account.check_access("read")
            if account and any(
                account.company_id and account.company_id != line.company_id
                for line in self
            ):
                raise ValidationError(
                    _(
                        "The analytical account must belong to the order company or be shared."
                    )
                )
            old_accounts = {
                line.id: (
                    line.analytic_account_id.id,
                    line.analytic_account_id.display_name,
                )
                for line in self
            }
        if "allocation_date" in vals:
            raise UserError(_("Allocation Date is recorded automatically."))
        if vals and not analytic_only:
            self.order_id._check_confirmed_sale_edit_access()
            if vals.get("order_id"):
                self.env["sale.order"].browse(
                    vals["order_id"]
                )._check_confirmed_sale_edit_access()
        if "order_id" in vals and any(
            line.order_id.id != vals["order_id"]
            and self.env["taj.transport.trip"]
            .sudo()
            .search_count([("sale_line_id", "=", line.id)])
            for line in self
        ):
            raise UserError(
                _("A sales line linked to a trip cannot move to another Sales Order.")
            )
        if vals.get("order_id") and any(
            line.order_id.id != vals["order_id"] and line.transport_file_line_ids
            for line in self
        ):
            raise UserError(
                _(
                    "A shipment linked to a File Number cannot move to another Sales Order."
                )
            )
        tracked = set(vals) & set(SHIPMENT_FIELDS)
        rows = (
            self.env["taj.transport.trip.file.line"]
            .sudo()
            .search([("sale_line_id", "in", self.ids)])
            if tracked
            else self.env["taj.transport.trip.file.line"]
        )
        before = {
            row.sale_line_id.id: {
                name: row.sale_line_id._file_shipment_display_value(name)
                for name in tracked
            }
            for row in rows
        }
        if vals.get("vehicle_id"):
            self._lock_transport_vehicle()
            first_allocations = self.filtered(lambda line: not line.allocation_date)
            if first_allocations:
                super(SaleOrderLine, first_allocations).write(
                    {
                        "allocation_date": fields.Datetime.now(),
                    }
                )
        # An account-only change must not trigger the unrelated VAT synchronizer.
        target = (
            self.with_context(move_invoice_line_skip_vat_percentage_sync=True)
            if analytic_only
            else self
        )
        result = super(SaleOrderLine, target).write(vals)
        self._check_required_shipment_fields()
        if analytic_only:
            for line in self.filtered(
                lambda item: item.order_id.state in ("sale", "done")
            ):
                old_id, old_name = old_accounts[line.id]
                new_account = line.analytic_account_id
                if old_id != new_account.id:
                    old = "%s (#%s)" % (old_name, old_id) if old_id else _("Empty")
                    new = (
                        "%s (#%s)" % (new_account.display_name, new_account.id)
                        if new_account
                        else _("Empty")
                    )
                    line.order_id.message_post(
                        body=Markup("<p>Analytical account on line #%s: %s → %s</p>")
                        % (line.id, old, new)
                    )
        for row in rows:
            line = row.sale_line_id
            changes = []
            for name in sorted(tracked):
                old = before[line.id][name]
                new = line._file_shipment_display_value(name)
                if old != new:
                    changes.append(
                        Markup("<li><strong>%s</strong>: %s → %s</li>")
                        % (
                            line._fields[name]._description_string(self.env),
                            old or _("Empty"),
                            new or _("Empty"),
                        )
                    )
            if changes:
                body = Markup("<p>Shipment line #%s — %s</p><ul>%s</ul>") % (
                    line.id,
                    line.product_id.display_name,
                    Markup("").join(changes),
                )
                row.file_id.sudo()._log_shipment_change(body)
        return result

    def unlink(self):
        self.order_id._check_confirmed_sale_edit_access()
        return super().unlink()

    def action_open_or_create_transport_trip(self):
        self.ensure_one()
        trip = self.transport_trip_ids[:1]
        if trip:
            return {
                "type": "ir.actions.act_window",
                "name": _("Transport Trip"),
                "res_model": "taj.transport.trip",
                "res_id": trip.id,
                "view_mode": "form",
                "target": "current",
            }
        Trip = self.env["taj.transport.trip"]
        Trip._validate_sale_line(self)
        routes = self.env["taj.transport.route"]._matching_for_sale_line(self)
        if not routes:
            raise UserError(
                _(
                    "No active route template is linked to product %(product)s "
                    "for company %(company)s. Ask a Transport Manager to link a "
                    "route template to this product, then try again."
                )
                % {
                    "product": self.product_id.display_name,
                    "company": (
                        self.company_id or self.order_id.company_id
                    ).display_name,
                }
            )
        if len(routes) > 1:
            return {
                "type": "ir.actions.act_window",
                "name": _("Choose Route Template"),
                "res_model": "taj.transport.trip.route.chooser.wizard",
                "view_mode": "form",
                "target": "new",
                "context": {"default_sale_line_id": self.id},
            }
        trip = Trip.create(
            {
                "sale_line_id": self.id,
                "route_id": routes.id,
            }
        )
        return {
            "type": "ir.actions.act_window",
            "name": _("Transport Trip"),
            "res_model": "taj.transport.trip",
            "res_id": trip.id,
            "view_mode": "form",
            "target": "current",
        }
