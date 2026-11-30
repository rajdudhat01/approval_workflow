# -*- coding: utf-8 -*-
"""Give every approval stage already drawn a way back, as Send Back is now a button.
Only where the stage has none and there is somewhere to send the document back to.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    workflows = env['approval.workflow'].sudo().with_context(active_test=False).search([])
    before = env['approval.workflow.transition'].sudo().search_count(
        [('trigger', '=', 'reject')],
    )
    workflows._wire_new_approval_stages()
    drawn = env['approval.workflow.transition'].sudo().search_count(
        [('trigger', '=', 'reject')],
    ) - before
    _logger.info(
        "anansi_approval_workflow: drew %s Send Back button(s) across %s workflow(s)",
        drawn, len(workflows),
    )
