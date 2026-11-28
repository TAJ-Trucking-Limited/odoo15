"""Internal report delivery, filtering, configuration and scheduling."""
import json
from datetime import datetime, timedelta
from base64 import b64decode
from xml.etree import ElementTree
from io import BytesIO
from zipfile import ZipFile

from freezegun import freeze_time

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo import Command
from odoo.tests import tagged

from ..models.transport_settings import CUSTOMER_REPORT_SCHEDULE_PARAM, milestone_report_schedule
from .phase3_case import TajTransportPhase3Case


@tagged("post_install", "-at_install")
class TestStaffMilestoneReport(TajTransportPhase3Case):
    user_tag = "staff_milestone"

    def _configure(self, **overrides):
        vals = {
            "milestone_report_recipients": "ops@staff.example, manager@staff.example, OPS@STAFF.EXAMPLE",
            "milestone_report_send_time_ids": [Command.create({"send_time": 8.0}), Command.create({"send_time": 14.0})],
            "milestone_report_timezone": "Africa/Dar_es_Salaam",
            **overrides,
        }
        self.env["taj.transport.settings"].with_user(self.manager).create(vals).action_save()

    def _mails(self):
        return self.env["mail.mail"].sudo().search([("subject", "like", "Internal Milestone Comparison")])

    def _strings(self, mail):
        with ZipFile(BytesIO(mail.attachment_ids.raw)) as workbook:
            self.assertIn(b"<sheet ", workbook.read("xl/workbook.xml"))
            return workbook.read("xl/sharedStrings.xml").decode()

    def test_staff_manual_report_filter_and_recipients(self):
        route = self._route("Staff report route")
        first = self._started_trip(route)
        second = self._started_trip(route)
        completed = self._completed_trip(route)
        self._configure(milestone_report_send_time_ids=[Command.clear()])
        before = self._mails()
        wizard = self.env["taj.transport.staff.milestone.report"].with_user(self.dispatcher).create({
            "route_id": route.id, "truck_id": self.truck.id,
        })
        self.assertEqual(wizard._report_trips()[0].ids, (first | second).ids)
        preview = wizard.action_preview()
        self.assertEqual(preview["res_model"], "taj.transport.customer.report.preview")
        self.assertEqual(self._mails(), before)
        wizard.action_send_now()
        mail = self._mails() - before
        self.assertEqual(len(mail), 1)
        self.assertEqual(mail.email_to, "ops@staff.example, manager@staff.example")
        strings = self._strings(mail)
        for trip in first | second:
            self.assertIn(trip.name, strings)
        self.assertNotIn(completed.name, strings)
        self.assertFalse((first | second).email_dispatch_ids)
        wizard.state_filter = "completed"
        self.assertEqual(wizard._report_trips()[0], completed)

    def test_schedule_once_per_slot_and_disable(self):
        route = self._route("Staff cron route")
        first = self._started_trip(route)
        second = self._started_trip(route)
        completed = self._completed_trip(route)
        cron = self.env["taj.transport.trip"]._cron_send_staff_milestone_reports
        before = self._mails()
        with freeze_time(datetime(2026, 11, 28, 4, 0)):
            self._configure()
            self.assertEqual(milestone_report_schedule(self.env, self.company)["next_send_at"], "2026-11-28 05:00:00")
            cron()
            self.assertEqual(self._mails(), before)
        with freeze_time(datetime(2026, 11, 28, 5, 0)):
            cron()
            cron()
            first_mail = self._mails() - before
            self.assertEqual(len(first_mail), 1)
            strings = self._strings(first_mail)
            self.assertIn(first.name, strings)
            self.assertIn(second.name, strings)
            self.assertNotIn(completed.name, strings)
        with freeze_time(datetime(2026, 11, 28, 11, 0)):
            cron()
            self.assertEqual(len(self._mails() - before), 2)
            self._configure(milestone_report_send_time_ids=[Command.clear()])
        with freeze_time(datetime(2026, 11, 29, 5, 0)):
            cron()
            self.assertEqual(len(self._mails() - before), 2)

    def test_invalid_config_and_missing_recipient(self):
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self._configure(milestone_report_recipients="not-an-email")
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self._configure(milestone_report_send_time_ids=[Command.create({"send_time": 25.0})])
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self._configure(milestone_report_recipients=False)
        self._configure(milestone_report_recipients=False, milestone_report_send_time_ids=[Command.clear()])
        trip = self._started_trip(self._route("No recipients"))
        wizard = self.env["taj.transport.staff.milestone.report"].with_user(self.dispatcher).create({
            "route_id": trip.route_id.id,
        })
        with self.assertRaises(UserError):
            wizard.action_send_now()

    def test_schedule_lines_reload_edit_clear_and_validate(self):
        settings = self.env["taj.transport.settings"].with_user(self.manager)
        params = self.env["ir.config_parameter"].sudo()
        with freeze_time(datetime(2026, 11, 28, 4, 0)):
            params.set_param(CUSTOMER_REPORT_SCHEDULE_PARAM, json.dumps({
                "times": ["00:00", "08:17", "23:59"],
                "timezone": "Africa/Dar_es_Salaam",
                "next_send_at": "2026-11-28 05:17:00",
            }))
            self._configure()
            wizard = settings.create({})
            self.assertEqual(wizard.customer_report_send_time_ids._schedule_times(),
                             ["00:00", "08:17", "23:59"])
            self.assertEqual(wizard.milestone_report_send_time_ids._schedule_times(),
                             ["08:00", "14:00"])
            wizard.action_save()
            self.assertEqual(json.loads(params.get_param(CUSTOMER_REPORT_SCHEDULE_PARAM))["next_send_at"],
                             "2026-11-28 05:17:00")
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                duplicate = settings.create({
                    "customer_report_send_time_ids": [
                        Command.create({"send_time": 8.0}), Command.create({"send_time": 8.0}),
                    ],
                })
                duplicate.action_save()
            wizard.customer_report_send_time_ids = [
                Command.clear(), Command.create({"send_time": 9.5}),
            ]
            wizard.action_save()
            self.assertEqual(json.loads(params.get_param(CUSTOMER_REPORT_SCHEDULE_PARAM))["times"], ["09:30"])
            wizard.customer_report_send_time_ids = [Command.clear()]
            wizard.milestone_report_send_time_ids = [Command.clear()]
            wizard.action_save()
            self.assertEqual(json.loads(params.get_param(CUSTOMER_REPORT_SCHEDULE_PARAM))["times"], [])
            self.assertFalse(milestone_report_schedule(self.env, self.company)["next_send_at"])

    def _sheet_strings(self, data):
        result = {}
        with ZipFile(BytesIO(data)) as workbook:
            names = ElementTree.fromstring(workbook.read("xl/workbook.xml"))
            strings = ElementTree.fromstring(workbook.read("xl/sharedStrings.xml"))
            for i, sheet in enumerate(names.findall(".//{*}sheet"), 1):
                cells = ElementTree.fromstring(workbook.read("xl/worksheets/sheet%s.xml" % i))
                result[sheet.attrib["name"]] = [
                    "".join(strings[int(cell.findtext("{*}v"))].itertext())
                    for cell in cells.findall(".//{*}c") if cell.get("t") == "s"
                ]
        return result

    def test_grouped_route_workbook_preview_and_scheduled_email(self):
        route_a = self._route("Dar es Salaam / Lusaka", [
            {"name": "Tunduma", "milestone_type_id": self.type_border.id, "planned_offset_hours": 24},
            {"name": "Lusaka", "milestone_type_id": self.type_offloading.id, "planned_offset_hours": 72},
        ])
        route_b = self._route("Dar es Salaam / Lubumbashi", [
            {"name": "Kasumbalesa", "milestone_type_id": self.type_border.id, "planned_offset_hours": 48},
            {"name": "Lubumbashi", "milestone_type_id": self.type_offloading.id, "planned_offset_hours": 96},
        ])
        first = self._started_trip(route_a)
        second = self._started_trip(route_a)
        third = self._started_trip(route_b)
        completed = self._completed_trip(route_b)
        wizard = self.env["taj.transport.staff.milestone.report"].with_user(self.dispatcher).create({})
        action = wizard.action_preview()
        preview = self.env[action["res_model"]].with_user(self.dispatcher).browse(action["res_id"])
        sheets = self._sheet_strings(b64decode(preview.report_file))
        a = sheets["Dar es Salaam - Lusaka"]
        b = sheets["Dar es Salaam - Lubumbashi"]
        self.assertIn(first.name, a)
        self.assertIn(second.name, a)
        self.assertNotIn(third.name, a)
        self.assertIn("Tunduma", a)
        self.assertNotIn("Kasumbalesa", a)
        self.assertIn(third.name, b)
        self.assertIn("Kasumbalesa", b)
        self.assertNotIn("Tunduma", b)
        self.assertNotIn(completed.name, b)
        self.assertIn(route_a.name, preview.comparison_html)
        self.assertIn(route_b.name, preview.comparison_html)
        before = self._mails()
        cron = self.env["taj.transport.trip"]._cron_send_staff_milestone_reports
        with freeze_time(datetime(2026, 11, 28, 4, 0)):
            self._configure()
        with freeze_time(datetime(2026, 11, 28, 5, 0)):
            cron()
            cron()
            mail = self._mails() - before
            self.assertEqual(len(mail), 1)
            self.assertEqual(len(mail.attachment_ids), 1)
            self.assertEqual(self._sheet_strings(mail.attachment_ids.raw), sheets)

    def test_route_sheet_names_are_excel_safe_and_unique(self):
        trips = self.env["taj.transport.trip"]
        used = set()
        names = [trips._staff_milestone_sheet_name(name, used) for name in (
            "Long route name that exceeds 31 characters A",
            "Long route name that exceeds 31 characters B",
            "Route / A", "route - a", "History", "[]:*?/\\",
        )]
        self.assertEqual(len(set(name.casefold() for name in names)), len(names))
        self.assertTrue(all(len(name) <= 31 for name in names))
        self.assertTrue(all(not any(c in name for c in "[]:*?/\\") for name in names))
