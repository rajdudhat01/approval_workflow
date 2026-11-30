# -*- coding: utf-8 -*-
"""Give every approved document type a chatter, and redraw its forms to show it.
A built view is only rebuilt when the module asks, hence this pass.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    workflows = env['approval.workflow'].sudo()
    workflows._sync_document_ui()
    for model_name in sorted(workflows._ui_models()):
        if model_name not in env:
            continue
        _logger.info(
            "anansi_approval_workflow: %s %s a chatter to record its approvals in",
            model_name,
            "now has" if 'message_follower_ids' in env[model_name]._fields
            else "still has no",
        )
