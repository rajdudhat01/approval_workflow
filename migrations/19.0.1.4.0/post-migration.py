# -*- coding: utf-8 -*-
"""Redraw the documents, so the Approval Levels page carries the bin.
The same pass gives a header to a form that has none, and so showed no flow at all.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    env['approval.workflow'].sudo()._sync_document_ui()
    _logger.info(
        "anansi_approval_workflow: redrew the flow on %s",
        ', '.join(sorted(env['approval.workflow'].sudo()._ui_models())) or 'nothing',
    )
