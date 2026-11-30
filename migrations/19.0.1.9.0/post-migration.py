# -*- coding: utf-8 -*-
"""Redraw the document forms so the flow's bar really replaces the model's own.
The arch is built from the bars the header really shows, not from the flow's field.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    workflows = env['approval.workflow'].sudo()
    workflows._sync_document_ui()
    for model_name in sorted(workflows._ui_models()):
        _logger.info(
            "anansi_approval_workflow: %s now hides %s",
            model_name,
            ', '.join(sorted({
                bar
                for form in workflows._document_form_views(model_name)
                for bar in workflows._document_status_bars(
                    _arch_of(env, model_name, form.id), model_name,
                )
            })) or 'no bar of its own',
        )


def _arch_of(env, model_name, view_id):
    from lxml import etree
    return etree.fromstring(
        env[model_name].sudo().get_view(view_type='form', view_id=view_id)['arch'],
    )
