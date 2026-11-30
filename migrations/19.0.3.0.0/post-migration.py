# -*- coding: utf-8 -*-
"""Take away the forms this module used to write into the database.
_get_view draws the flow as a form is rendered, so a built view is it drawn twice.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    workflows = env['approval.workflow'].sudo()
    workflows._drop_leftover_document_views()
    _logger.info(
        "anansi_approval_workflow: the flow is drawn as a form is rendered now; "
        "%s left to draw on demand: %s",
        len(workflows._ui_models()), ', '.join(sorted(workflows._ui_models())) or 'none',
    )
