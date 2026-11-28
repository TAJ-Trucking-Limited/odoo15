"""Recompute the checkpoint schedule for previously started trips without planning."""

from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    milestones = env["taj.transport.milestone"].search([
        ("trip_id.planned_departure_at", "=", False),
        ("trip_id.started_at", "!=", False),
        ("trip_id.actual_departure_at", "!=", False),
    ])
    env.add_to_compute(milestones._fields["planned_arrival_at"], milestones)
    milestones._recompute_recordset()
