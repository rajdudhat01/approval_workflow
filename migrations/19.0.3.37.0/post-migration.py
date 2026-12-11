# -*- coding: utf-8 -*-
"""Rebuild the Pending for Approval menus: their action used to list every waiting
document, rather than the ones waiting on whoever opens it.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    workflows = env['approval.workflow'].sudo()
    workflows._sync_document_ui()
    _logger.info(
        "anansi_approval_workflow: Pending for Approval now lists only what waits on "
        "the user who opens it; %s menu(s) rebuilt: %s",
        len(workflows._ui_models()), ', '.join(sorted(workflows._ui_models())) or 'none',
    )
