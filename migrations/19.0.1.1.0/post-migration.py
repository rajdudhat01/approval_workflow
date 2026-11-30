# -*- coding: utf-8 -*-
"""A status kept in a stage model is written down by name, not by a record id.
Stages, parked documents and the document forms are all rewritten to match.
"""
import logging

from odoo import SUPERUSER_ID, api
from odoo.tools import sql

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    workflows = env['approval.workflow']
    for workflow in workflows.with_context(active_test=False).search([]):
        model = env.get(workflow.model_name) if workflow.model_name else None
        if model is None:
            continue
        field = workflows._status_field(workflow.model_name)
        if not field or model._fields[field].type != 'many2one':
            continue
        comodel = env[model._fields[field].comodel_name].sudo()
        _rename_stages(workflows, workflow, comodel)
        _rename_parked_documents(cr, workflows, model, comodel)
    _keep_what_was_built(env)
    env['approval.workflow'].sudo()._sync_document_ui()


def _rename_stages(workflows, workflow, comodel):
    """Have every default stage stand for a status the document type really answers with,
    by the record its id named or, failing that, by the stage's own name."""
    keys = {
        key for key, _label, _fold, _written
        in workflows._status_entries(workflow.model_name)
    }
    taken = {stage.native_value for stage in workflow.stage_ids if stage.native_value}
    for stage in workflow.stage_ids:
        if stage.stage_kind != 'native' or not stage.native_value:
            continue
        if stage.native_value in keys:
            continue
        candidates = []
        if stage.native_value.isdigit():
            record = comodel.browse(int(stage.native_value)).exists()
            if record:
                candidates.append(workflows._stage_key(record.display_name))
        candidates.append(workflows._stage_key(stage.name))
        key = next((
            item for item in candidates if item in keys and item not in taken
        ), False)
        if not key:
            _logger.warning(
                "%s: the stage %s of the %s workflow stands for %s, which %s does not "
                "answer with any more; left as it is for somebody to place by hand",
                'anansi_approval_workflow', stage.name, workflow.display_name,
                stage.native_value, workflow.model_name,
            )
            continue
        taken.discard(stage.native_value)
        taken.add(key)
        stage.native_value = key


def _rename_parked_documents(cr, workflows, model, comodel):
    """Say the status a parked document is waiting with the way the flow says it now."""
    if not sql.column_exists(cr, model._table, 'approval_parked_state'):
        return
    cr.execute(
        "SELECT id, approval_parked_state FROM %s "
        "WHERE approval_parked_state ~ '^[0-9]+$'" % model._table,
    )
    rows = cr.fetchall()
    for document_id, parked in rows:
        record = comodel.browse(int(parked)).exists()
        key = workflows._stage_key(record.display_name) if record else False
        cr.execute(
            "UPDATE %s SET approval_parked_state = %%s WHERE id = %%s" % model._table,
            (key or None, document_id),
        )
    if rows:
        _logger.info(
            "%s: %s documents of %s were waiting with a status written down as an id",
            'anansi_approval_workflow', len(rows), model._name,
        )


def _keep_what_was_built(env):
    """Flag the built external ids noupdate, so _process_end does not delete the forms
    this module built at the end of the update."""
    env['ir.model.data'].sudo().search([
        ('module', '=', 'anansi_approval_workflow'),
        ('name', '=like', 'awf\\_%'),
        ('noupdate', '=', False),
    ]).noupdate = True
