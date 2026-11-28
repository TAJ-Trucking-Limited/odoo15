"""Staff-only reporting wizard; filters do not affect the scheduled report."""

from datetime import datetime, time, timedelta

import pytz

from odoo import _, fields, models
from odoo.exceptions import AccessError, UserError

from ..models.transport_settings import MILESTONE_REPORT_DEFAULT_TZ, milestone_report_schedule


class TajStaffMilestoneReport(models.TransientModel):
    _name = "taj.transport.staff.milestone.report"
    _description = "Internal Milestone Comparison Report"

    company_id = fields.Many2one("res.company", default=lambda self: self.env.company, required=True, readonly=True)
    state_filter = fields.Selection([
        ("in_progress", "In Progress"), ("completed", "Completed"), ("both", "In Progress and Completed"),
    ], default="in_progress", required=True, string="Trip Status")
    date_from = fields.Date(string="Trip Start From")
    date_to = fields.Date(string="Trip Start To")
    customer_id = fields.Many2one("res.partner", string="Customer")
    truck_id = fields.Many2one("fleet.vehicle", string="Current / Last Truck")
    route_id = fields.Many2one("taj.transport.route", string="Route Template")

    def _report_trips(self):
        self.ensure_one()
        self.check_access("read")
        if not (self.env.su or self.env.user.has_group("taj_transport_operations.group_transport_user")):
            raise AccessError(_("Transport Operations access is required."))
        if self.company_id not in self.env.companies:
            raise AccessError(_("Select an allowed company."))
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise UserError(_("The start date must not be after the end date."))
        schedule = milestone_report_schedule(self.env, self.company_id)
        timezone = schedule.get("timezone", MILESTONE_REPORT_DEFAULT_TZ)
        tz = pytz.timezone(timezone)

        def utc_start(date):
            return tz.localize(datetime.combine(date, time.min), is_dst=False).astimezone(pytz.utc).replace(tzinfo=None)

        domain = [("state", "in", ["in_progress", "completed"] if self.state_filter == "both" else [self.state_filter])]
        if self.date_from:
            domain.append(("actual_departure_at", ">=", utc_start(self.date_from)))
        if self.date_to:
            domain.append(("actual_departure_at", "<", utc_start(self.date_to + timedelta(days=1))))
        if self.customer_id:
            domain.append(("commercial_partner_id", "=", self.customer_id.commercial_partner_id.id))
        if self.route_id:
            domain.append(("route_id", "=", self.route_id.id))
        trips = self.env["taj.transport.trip"]._staff_milestone_trips(self.company_id, domain)
        if self.truck_id:
            trips = trips.filtered(lambda trip: (trip.current_vehicle_id or trip.last_vehicle_id) == self.truck_id)
        if not trips:
            raise UserError(_("No trips match the milestone report."))
        return trips, schedule, timezone

    def action_preview(self):
        trips, schedule, timezone = self._report_trips()
        return trips._open_trip_report_preview(timezone, comparison_only=True, group_by_route=True)

    def action_send_now(self):
        trips, schedule, timezone = self._report_trips()
        trips._queue_staff_milestone_report(self.company_id, schedule)
        return {
            "type": "ir.actions.client", "tag": "display_notification",
            "params": {"title": _("Milestone Report"), "message": _("Internal report queued for delivery."),
                       "type": "success", "next": {"type": "ir.actions.act_window_close"}},
        }
