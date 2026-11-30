# -*- coding: utf-8 -*-
"""Draw the flow on every form a model is really edited on, not only the default one.
One built view per form the database's own menus open; the nameless one goes.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    workflows = env['approval.workflow'].sudo()
    workflows._sync_document_ui()
    for model_name in sorted(workflows._ui_models()):
        forms = workflows._document_form_views(model_name)
        _logger.info(
            "anansi_approval_workflow: %s is drawn on %s form(s): %s",
            model_name, len(forms), ', '.join(map(str, forms.ids)) or 'none',
        )
