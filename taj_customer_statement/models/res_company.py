# -*- coding: utf-8 -*-
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.addons.base.models.res_partner import _tz_get
from odoo.exceptions import ValidationError

DEFAULT_STATEMENT_TZ = "Africa/Dar_es_Salaam"


class ResCompany(models.Model):
    _inherit = "res.company"

    taj_statement_auto_send = fields.Boolean(
        string="Automatic Customer Statements",
        help="Send the previous completed month's statement to opted-in customers on the monthly slot. "
             "Manual sending stays available when this is off.",
    )
    taj_statement_emergency_stop = fields.Boolean(
        string="Customer Statement Emergency Stop",
        help="Suspend every automatic Customer Statement delivery for this company immediately.",
    )
    taj_statement_send_day = fields.Integer(string="Statement Send Day", default=1)
    taj_statement_send_time = fields.Float(string="Statement Send Time", default=8.0)
    taj_statement_tz = fields.Selection(_tz_get, string="Statement Timezone", default=DEFAULT_STATEMENT_TZ)
    taj_statement_email_from = fields.Char(
        string="Customer Statement Sender",
        help="One email address used as the sender for manual and automatic Customer Statements.",
    )

    def write(self, vals):
        audited = [name for name in vals if name.startswith("taj_statement_")]
        if not audited:
            return super().write(vals)
        before = {company.id: {name: company[name] for name in audited} for company in self}
        result = super().write(vals)
        for company in self:
            company._taj_statement_audit(before[company.id])
        return result

    def _taj_statement_audit(self, before):
        """Record changed delivery settings in the chatter of the company's partner.

        res.company has no chatter of its own. The note names each field with its
        old and new value, and the user who made the change.
        """
        self.ensure_one()
        changes = [
            (self._fields[name].string, before[name], self[name], name)
            for name in before if self[name] != before[name]
        ]
        if not changes:
            return
        items = Markup("").join(
            Markup("<li>%s: %s &rarr; %s</li>") % (
                label, self._taj_statement_audit_value(name, old), self._taj_statement_audit_value(name, new),
            )
            for label, old, new, name in changes
        )
        self.partner_id.sudo().message_post(
            body=Markup("<p>%s</p><ul>%s</ul>") % (
                _("Customer Statement delivery settings changed by %s:", self.env.user.name), items,
            ),
            author_id=self.env.user.partner_id.id,
            message_type="notification",
            subtype_xmlid="mail.mt_note",
        )

    def _taj_statement_audit_value(self, name, value):
        field = self._fields[name]
        if field.type == "boolean":
            return _("Yes") if value else _("No")
        if name == "taj_statement_send_time":
            return "%02d:%02d" % divmod(round(value * 60), 60)
        return _("(empty)") if value is False or value is None or value == "" else value

    @api.constrains("taj_statement_send_day", "taj_statement_send_time")
    def _check_taj_statement_schedule(self):
        for company in self:
            if not 1 <= company.taj_statement_send_day <= 28:
                raise ValidationError(_("The statement send day must be between 1 and 28."))
            if not 0 <= company.taj_statement_send_time < 24:
                raise ValidationError(_("The statement send time must be between 00:00 and 23:59."))

    def _taj_statement_due_period(self, now):
        """Return (period_start, period_end) when the monthly slot is due, else None.

        The slot is the configured day and time in the company timezone. It is due
        from the slot time until 24 hours later, which lets an hourly cron catch up
        after a short outage without sending a stale month when automation is
        switched on later in the month. The period is the previous completed month.
        """
        self.ensure_one()
        tz = ZoneInfo(self.taj_statement_tz or DEFAULT_STATEMENT_TZ)
        local_now = now.replace(tzinfo=timezone.utc).astimezone(tz)
        minutes = round(self.taj_statement_send_time * 60)
        slot = local_now.replace(
            day=self.taj_statement_send_day, hour=minutes // 60, minute=minutes % 60,
            second=0, microsecond=0,
        )
        if not slot <= local_now < slot + timedelta(days=1):
            return None
        period_end = slot.date().replace(day=1) - timedelta(days=1)
        return period_end.replace(day=1), period_end
