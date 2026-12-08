# -*- coding: utf-8 -*-
"""Customer Statement schedule configuration shared by the system settings and customer rules.

The period, frequency and next-run maths are pure functions: they take plain
values and return dates, so they are tested without a database. The abstract
model holds the one set of configuration fields that both the company default
(``taj.statement.settings``) and a custom customer rule (``taj.statement.rule``)
carry. A custom rule replaces the whole default configuration.
"""
import re
from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from odoo import _, api, fields, models
from odoo.addons.base.models.res_partner import _tz_get
from odoo.exceptions import ValidationError

DEFAULT_STATEMENT_TZ = "Africa/Dar_es_Salaam"
STATEMENT_MODES = [
    ("per_currency", "One statement per currency"),
    ("unified", "Unified (all currencies in one statement)"),
]
PERIOD_PRESETS = [
    ("last_7", "Last 7 completed days"),
    ("last_30", "Last 30 completed days"),
    ("last_60", "Last 60 completed days"),
    ("last_90", "Last 90 completed days"),
    ("custom_days", "Last N completed days"),
    ("previous_week", "Previous week (Monday to Sunday)"),
    ("previous_month", "Previous month"),
    ("month_to_date", "Current month to date"),
    ("last_6_months", "Last 6 months"),
    ("last_1_year", "Last 1 year"),
    ("year_to_date", "Year to date"),
    ("lifetime", "Lifetime"),
]
FIXED_DAY_PRESETS = {"last_7": 7, "last_30": 30, "last_60": 60, "last_90": 90}
FREQUENCIES = [("daily", "Daily"), ("weekly", "Weekly"), ("monthly", "Monthly")]
WEEKDAYS = [
    ("0", "Monday"), ("1", "Tuesday"), ("2", "Wednesday"), ("3", "Thursday"),
    ("4", "Friday"), ("5", "Saturday"), ("6", "Sunday"),
]
MONTH_DAYS = [(str(day), str(day)) for day in range(1, 32)] + [("last", "Last day of the month")]
REPORT_FORMATS = [("pdf", "PDF"), ("xlsx", "Excel"), ("both", "PDF and Excel")]

DEFAULT_MAIL_SUBJECT = "{company} Customer Statement - {customer} ({period})"
DEFAULT_MAIL_BODY = (
    "Dear {customer},\n\n"
    "Please find attached your statement of account for {period}. "
    "Balance due: {balance}.\n\n"
    "Kind regards,\n{company}"
)

# Placeholders of the configurable email subject and message. They are replaced by plain
# text substitution only: nothing is evaluated, so the text can never run code or reach
# other fields. Any other text in braces is printed as typed.
MAIL_PLACEHOLDERS = ("customer", "company", "period", "balance", "reference")
_PLACEHOLDER = re.compile(r"\{(" + "|".join(MAIL_PLACEHOLDERS) + r")\}")
MAIL_PLACEHOLDER_HELP = (
    "Placeholders: {customer}, {company}, {period}, {balance} (one amount per currency, never added "
    "together) and {reference} (the statement reference or references). Nothing else is evaluated."
)

# Configuration carried by the system default and by a custom customer rule.
SCHEDULE_FIELDS = (
    "frequency", "weekday", "month_day", "send_time", "tz",
)
CONFIG_FIELDS = SCHEDULE_FIELDS + (
    "period_preset", "period_days", "skip_zero_balance", "skip_no_activity",
    "min_balance_enabled", "min_balance_amount", "report_format",
    "mail_subject", "mail_body", "statement_mode",
)


# ----------------------------------------------------------------------
# Pure date maths
# ----------------------------------------------------------------------

def render_mail_text(text, values):
    """Replace the documented ``{placeholders}`` in ``text`` with ``values``; leave the rest as it is."""
    return _PLACEHOLDER.sub(lambda match: str(values.get(match.group(1), "")), text or "")


def add_months(day, months):
    """Move a date by whole calendar months, clamping a day the target month lacks."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    month += 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def statement_period(preset, scheduled_date, days=None, lifetime_start=None):
    """Return ``(start, end)`` for a period preset and the scheduled local date.

    Completed-day presets, previous week/month, 6 months, 1 year and Lifetime end
    on the day before the scheduled date and never include the send day. Month
    and year to date include it. ``lifetime_start`` is the earliest eligible
    posting date; without one Lifetime is a single day (the end date).
    """
    yesterday = scheduled_date - timedelta(days=1)
    if preset in FIXED_DAY_PRESETS or preset == "custom_days":
        count = FIXED_DAY_PRESETS.get(preset) or days
        if not count or count < 1:
            raise ValueError("A custom period needs at least one day.")
        return scheduled_date - timedelta(days=count), yesterday
    if preset == "previous_week":
        this_monday = scheduled_date - timedelta(days=scheduled_date.weekday())
        return this_monday - timedelta(days=7), this_monday - timedelta(days=1)
    if preset == "previous_month":
        end = scheduled_date.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    if preset == "month_to_date":
        return scheduled_date.replace(day=1), scheduled_date
    if preset == "year_to_date":
        return scheduled_date.replace(month=1, day=1), scheduled_date
    if preset == "last_6_months":
        return add_months(scheduled_date, -6), yesterday
    if preset == "last_1_year":
        return add_months(scheduled_date, -12), yesterday
    if preset == "lifetime":
        return min(lifetime_start or yesterday, yesterday), yesterday
    raise ValueError(f"Unknown statement period preset {preset!r}.")


def slot_on(local_date, config):
    """Return the UTC slot (naive) on a local date, or None when the date is not a run day.

    A monthly day after the month's length (31, or the last day) runs on the
    month's last day, so day 31 runs on 28 or 29 February.
    """
    frequency = config["frequency"]
    if frequency == "weekly" and local_date.weekday() != int(config["weekday"]):
        return None
    if frequency == "monthly":
        last_day = monthrange(local_date.year, local_date.month)[1]
        month_day = config["month_day"]
        if local_date.day != (last_day if month_day == "last" else min(int(month_day), last_day)):
            return None
    minutes = min(round(config["send_time"] * 60), 24 * 60 - 1)
    local = datetime.combine(
        local_date, time(minutes // 60, minutes % 60), tzinfo=ZoneInfo(config["tz"] or DEFAULT_STATEMENT_TZ),
    )
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def _local_date(moment, config):
    tz = ZoneInfo(config["tz"] or DEFAULT_STATEMENT_TZ)
    return moment.replace(tzinfo=timezone.utc).astimezone(tz).date()


def next_slot(config, after):
    """First slot (naive UTC) strictly after ``after`` (naive UTC)."""
    start = _local_date(after, config)
    for offset in range(-1, 70):
        slot = slot_on(start + timedelta(days=offset), config)
        if slot and slot > after:
            return slot
    return None


def previous_slot(config, at):
    """Latest slot (naive UTC) at or before ``at`` (naive UTC)."""
    start = _local_date(at, config)
    for offset in range(1, -70, -1):
        slot = slot_on(start + timedelta(days=offset), config)
        if slot and slot <= at:
            return slot
    return None


def slot_local_date(slot, config):
    """The scheduled local date of a UTC slot; periods are measured from it."""
    return _local_date(slot, config)


# ----------------------------------------------------------------------
# Shared configuration fields
# ----------------------------------------------------------------------

class TajStatementSchedule(models.AbstractModel):
    _name = "taj.statement.schedule"
    _description = "Customer Statement Schedule Configuration"

    period_preset = fields.Selection(
        PERIOD_PRESETS, string="Report Period", required=True, default="previous_month", tracking=True,
    )
    period_days = fields.Integer(
        string="Custom Days", default=30, tracking=True,
        help="Number of completed days for the Last N completed days period. The send day is not included.",
    )
    frequency = fields.Selection(FREQUENCIES, required=True, default="monthly", tracking=True)
    weekday = fields.Selection(WEEKDAYS, string="Weekday", required=True, default="0", tracking=True)
    month_day = fields.Selection(
        MONTH_DAYS, string="Day of Month", required=True, default="1", tracking=True,
        help="A day after the end of a short month runs on that month's last day.",
    )
    send_time = fields.Float(string="Send Time", required=True, default=8.0, tracking=True)
    tz = fields.Selection(
        _tz_get, string="Timezone", required=True, default=DEFAULT_STATEMENT_TZ, tracking=True,
    )
    skip_zero_balance = fields.Boolean(
        string="Skip Zero Balance", default=True, tracking=True,
        help="Do not send a currency whose closing balance is zero.",
    )
    skip_no_activity = fields.Boolean(
        string="Skip No Activity", tracking=True,
        help="Do not send a currency with no movement in the period.",
    )
    min_balance_enabled = fields.Boolean(string="Minimum Balance Condition", tracking=True)
    min_balance_amount = fields.Float(
        string="Minimum Positive Balance", digits=(16, 2), tracking=True,
        help="Send only when the closing balance of a currency is at least this amount.",
    )
    report_format = fields.Selection(
        REPORT_FORMATS, string="Format", required=True, default="pdf", tracking=True,
    )
    mail_subject = fields.Char(
        string="Email Subject", required=True, default=DEFAULT_MAIL_SUBJECT, tracking=True,
        help=MAIL_PLACEHOLDER_HELP,
    )
    mail_body = fields.Text(
        string="Email Message", required=True, default=DEFAULT_MAIL_BODY, tracking=True,
        help=MAIL_PLACEHOLDER_HELP,
    )
    statement_mode = fields.Selection(
        STATEMENT_MODES, string="Statement Mode", required=True, default="per_currency", tracking=True,
        help="One statement per currency gives each currency its own statement, reference and files "
             "and never adds currencies together. Unified keeps one statement that lists every currency.",
    )
    schedule_label = fields.Char(string="Schedule", compute="_compute_schedule_label")

    def _schedule_config(self):
        """The configuration as a plain dict."""
        self.ensure_one()
        return {name: self[name] for name in CONFIG_FIELDS}

    @api.depends("frequency", "weekday", "month_day", "send_time", "tz")
    def _compute_schedule_label(self):
        weekdays = dict(WEEKDAYS)
        for record in self:
            if record.frequency == "weekly":
                label = _("Weekly on %s", weekdays.get(record.weekday, ""))
            elif record.frequency == "monthly":
                label = _("Monthly, last day") if record.month_day == "last" else _("Monthly, day %s", record.month_day)
            else:
                label = _("Daily")
            record.schedule_label = label

    @api.constrains("period_preset", "period_days", "send_time", "min_balance_amount")
    def _check_schedule_values(self):
        for record in self:
            if record.period_preset == "custom_days" and record.period_days < 1:
                raise ValidationError(_("A custom period needs at least one day."))
            if not 0 <= record.send_time < 24:
                raise ValidationError(_("The send time must be between 00:00 and 23:59."))
            if record.min_balance_enabled and record.min_balance_amount < 0:
                raise ValidationError(_("The minimum balance cannot be negative."))

    def _next_run_after(self, after):
        """Next slot of this configuration strictly after ``after`` (naive UTC)."""
        self.ensure_one()
        return next_slot(self._schedule_config(), after)
