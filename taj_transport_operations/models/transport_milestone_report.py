"""Internal, company-scoped milestone comparison email delivery."""

import json
import logging
import re
from io import BytesIO

import pytz
import xlsxwriter

from odoo import Command, _, api, fields, models
from odoo.exceptions import AccessError, UserError

from .transport_settings import (
    MILESTONE_REPORT_DEFAULT_TZ, milestone_report_schedule, milestone_schedule_key,
    next_customer_report_at, normalize_staff_recipients,
)
from .transport_trip_email import REPORT_XLSX_MIMETYPE

_logger = logging.getLogger(__name__)


class TajTransportTrip(models.Model):
    _inherit = "taj.transport.trip"

    @api.model
    def _staff_milestone_trips(self, company, domain=None):
        if company not in self.env.companies:
            raise AccessError(_("Select an allowed company."))
        return self.search([("company_id", "=", company.id)] + (
            domain if domain is not None else [("state", "=", "in_progress")]
        ), order="id")

    def _prepare_staff_milestone_tables(self, timezone):
        """One independent comparison per route template, using trip snapshots."""
        tz = pytz.timezone(timezone)
        tables = []
        groups = self.grouped("route_id")
        for route, trips in sorted(groups.items(), key=lambda item: (
            not bool(item[0]), (item[0].name or "").casefold(), item[0].id or 0,
        )):
            name = route.name if route else _("No Route Template")
            labels = {}
            trip_rows = []
            for trip in trips.sorted("id"):
                arrivals = {}
                occurrences = {}
                for checkpoint in trip.milestone_ids.sorted(lambda m: (m.sequence, m.id)):
                    # Preserve repeated checkpoint names within a route.
                    key_name = checkpoint.name.strip().casefold()
                    occurrences[key_name] = occurrences.get(key_name, 0) + 1
                    key = (key_name, occurrences[key_name])
                    labels.setdefault(key, checkpoint.name)
                    planned = checkpoint.planned_arrival_at
                    actual = checkpoint.actual_arrival_at
                    def local(value):
                        return pytz.utc.localize(value).astimezone(tz).replace(tzinfo=None) if value else None
                    arrivals[key] = (
                        local(planned), local(actual),
                        (actual - planned).total_seconds() / 3600 if actual and planned else None,
                    )
                truck = trip.current_vehicle_id or trip.last_vehicle_id
                trip_rows.append((truck.license_plate or truck.name or "", trip.name, arrivals))
            rows = []
            for truck, trip_name, arrivals in trip_rows:
                row = [truck, trip_name]
                for key in labels:
                    row.extend(arrivals.get(key, (None, None, None)))
                rows.append(row)
            tables.append({
                "route_name": name,
                "headers": [_("Truck"), _("Trip Reference")] + [
                    _("Planned Arrival"), _("Actual Arrival"), _("Difference (hours)"),
                ] * len(labels),
                "groups": list(labels.values()),
                "time_heading": _("%(route)s | Times shown in %(timezone)s", route=name, timezone=timezone),
                "rows": rows,
            })
        return tables

    @api.model
    def _staff_milestone_sheet_name(self, name, used):
        # Excel sheet names are limited to 31 characters, cannot contain
        # certain punctuation, and must be unique case-insensitively.
        base = re.sub(r"[\\/:*?\[\]\x00-\x1f]", "-", name).strip(" '") or "Route"
        base = base[:31].rstrip("'")
        if base.casefold() == "history":
            base = "History - Route"
        candidate = base
        index = 2
        while candidate.casefold() in used:
            suffix = " (%s)" % index
            candidate = base[:31 - len(suffix)].rstrip("'") + suffix
            index += 1
        used.add(candidate.casefold())
        return candidate

    def _render_staff_milestone_workbook(self, tables):
        output = BytesIO()
        with xlsxwriter.Workbook(output, {
            "in_memory": True, "strings_to_formulas": False,
            "strings_to_urls": False, "default_date_format": "yyyy-mm-dd hh:mm",
        }) as workbook:
            header = workbook.add_format({"bold": True})
            used = set()
            for table in tables:
                name = self._staff_milestone_sheet_name(table["route_name"], used)
                self._write_milestone_comparison(workbook, table, header, sheet_name=name)
        return output.getvalue()

    def _queue_staff_milestone_report(self, company, schedule):
        self.check_access("read")
        if not (self.env.su or self.env.user.has_group("taj_transport_operations.group_transport_user")):
            raise AccessError(_("Transport Operations access is required."))
        if company not in self.env.companies or any(trip.company_id != company for trip in self):
            raise AccessError(_("The report must contain trips from one allowed company."))
        if not self:
            raise UserError(_("No trips match the milestone report."))
        if any(trip.state not in ("in_progress", "completed") for trip in self):
            raise UserError(_("Only started or completed trips can be included."))
        recipients = normalize_staff_recipients(", ".join(schedule.get("recipients", [])))
        if not recipients:
            raise UserError(_("Configure the staff recipient emails in TAJ Operations Settings."))
        timezone = schedule.get("timezone", MILESTONE_REPORT_DEFAULT_TZ)
        now = fields.Datetime.now()
        tables = self._prepare_staff_milestone_tables(timezone)
        content = self._render_staff_milestone_workbook(tables)
        attachment = self.env["ir.attachment"].sudo().with_company(company).create({
            "name": "Milestone_Comparison_{:%Y-%m-%d_%H%M%S}.xlsx".format(now),
            "raw": content, "mimetype": REPORT_XLSX_MIMETYPE,
            "company_id": company.id,
        })
        mail = self.env["mail.mail"].sudo().with_company(company).create({
            "subject": _("Internal Milestone Comparison - %s") % company.display_name,
            "body_html": _("<p>Attached is the internal milestone comparison for %(trips)s trips, grouped into %(routes)s route tabs.</p>",
                           trips=len(self), routes=len(tables)),
            "email_from": company.partner_id.email_formatted or self.env.user.partner_id.email_formatted,
            "email_to": ", ".join(recipients),
            "attachment_ids": [Command.link(attachment.id)],
            "auto_delete": False,
        })
        attachment.write({"res_model": "mail.message", "res_id": mail.mail_message_id.id})
        return mail

    @api.model
    def _cron_send_staff_milestone_reports(self):
        companies = self.env["res.company"].sudo().search([]) if self.env.su else self.env.user.company_ids
        for company in companies:
            try:
                with self.env.cr.savepoint():
                    trips_model = self.with_context(allowed_company_ids=[company.id]).with_company(company)
                    params = self.env["ir.config_parameter"].sudo()
                    record = params.search([("key", "=", milestone_schedule_key(company))]).try_lock_for_update()
                    if not record:
                        continue
                    record.invalidate_recordset(["value"])
                    schedule = json.loads(record.value)
                    now = fields.Datetime.now()
                    due = fields.Datetime.to_datetime(schedule.get("next_send_at"))
                    if not schedule.get("times") or not schedule.get("recipients") or not due or due > now:
                        continue
                    trips = trips_model._staff_milestone_trips(company)
                    if trips:
                        trips._queue_staff_milestone_report(company, schedule)
                    schedule["next_send_at"] = next_customer_report_at(
                        schedule["times"], schedule["timezone"], now,
                    )
                    record.value = json.dumps(schedule)
            except Exception:
                _logger.exception("Could not queue internal milestone report for company %s", company.id)
