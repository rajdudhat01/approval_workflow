# -*- coding: utf-8 -*-
"""The Approval Type is gone; a workflow now names a model and the field it runs on.
Model, operation and stage field are written out into fields of their own.
"""
import logging

from odoo import SUPERUSER_ID, api
from odoo.tools import sql

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    workflows = env['approval.workflow'].with_context(active_test=False)

    _fill_model_from_type(cr, env)
    _settle_the_domain(cr)
    _freeze_the_stage_field(workflows)
    _drop_the_type_column(cr)

    # The readings that hang off the stage field are cached per model, and the forms
    # drawn on the documents are built from them.
    env.registry.clear_cache()
    env.registry.clear_cache('templates')
    env['approval.workflow'].sudo()._sync_document_ui()


def _fill_model_from_type(cr, env):
    """Take the model, and any operation, out of the old Selection value — recomputed
    even where stored, since an imported row may never have been through the compute."""
    if not sql.column_exists(cr, 'approval_workflow', 'type'):
        return
    cr.execute(
        "SELECT id, type, unavailable_type, model_name FROM approval_workflow "
        "WHERE type IS NOT NULL OR unavailable_type IS NOT NULL",
    )
    for workflow_id, approval_type, unavailable, model_name in cr.fetchall():
        held = approval_type or unavailable or ''
        model, _sep, operation_id = held.partition(',')
        if not model:
            continue
        # Only where it disagrees, so a workflow moved by hand since is not dragged
        # back to what its old type said.
        if approval_type and model_name != model:
            cr.execute(
                "UPDATE approval_workflow SET model_name = %s WHERE id = %s",
                (model, workflow_id),
            )
            _logger.info("%s: workflow %s now names the model %s", __name__,
                         workflow_id, model)
        if unavailable and unavailable != model:
            cr.execute(
                "UPDATE approval_workflow SET unavailable_type = %s WHERE id = %s",
                (model, workflow_id),
            )
        if operation_id:
            _operation_to_domain(cr, env, workflow_id, model, operation_id)


def _operation_to_domain(cr, env, workflow_id, model_name, operation_id):
    """Say in a domain what the operation half of a type used to say. Where the model
    is gone the Applies To is left open rather than guessed at."""
    field = env['approval.workflow']._operation_field(model_name) if model_name in env else False
    if not field:
        _logger.warning(
            "%s: the workflow %s was typed %s,%s and this database cannot say which "
            "field told those operations apart; it now covers every %s. Narrow it by "
            "hand with Applies To if that is not what you want.",
            __name__, workflow_id, model_name, operation_id, model_name,
        )
        return
    domain = "[('%s', '=', %s)]" % (field, int(operation_id))
    cr.execute(
        "UPDATE approval_workflow SET applies_to_domain = %s WHERE id = %s",
        (domain, workflow_id),
    )
    _logger.info(
        "%s: the workflow %s drove one operation of %s and now says so as %s",
        __name__, workflow_id, model_name, domain,
    )


def _settle_the_domain(cr):
    """Give every workflow that has no Applies To the same empty one, so the check that
    refuses two workflows over the same documents cannot be fooled by a NULL."""
    cr.execute(
        "UPDATE approval_workflow SET applies_to_domain = '[]' "
        "WHERE applies_to_domain IS NULL OR btrim(applies_to_domain) = ''",
    )


def _freeze_the_stage_field(workflows):
    """Write down the field each workflow is running on, exactly as it runs today.
    Read with _status_field: _model_status_field answers with what is written here."""
    engine = workflows.env['approval.workflow']
    fields_model = workflows.env['ir.model.fields'].sudo()
    for workflow in workflows.search([]):
        if workflow.status_field_id or not workflow.model_name:
            continue
        if workflow.model_name not in workflows.env:
            continue
        detected = engine._status_field(workflow.model_name)
        if not detected:
            _logger.warning(
                "%s: the workflow %s runs on %s and this database cannot say which "
                "field carries its status; pick one in Stage Field.",
                __name__, workflow.name, workflow.model_name,
            )
            continue
        field = fields_model.search([
            ('model', '=', workflow.model_name), ('name', '=', detected),
        ], limit=1)
        if not field:
            continue
        workflow.status_field_id = field
        _logger.info("%s: the workflow %s is frozen to %s.%s", __name__,
                     workflow.name, workflow.model_name, detected)


def _drop_the_type_column(cr):
    """Take the old column away, once everything it held has been written out."""
    if sql.column_exists(cr, 'approval_workflow', 'type'):
        cr.execute("ALTER TABLE approval_workflow DROP COLUMN type")
        _logger.info("%s: the Approval Type column is gone", __name__)
