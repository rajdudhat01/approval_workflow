# -*- coding: utf-8 -*-
from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import AccessError

from .approval_workflow import APPROVAL_LEVELS


class ApprovalRecord(models.Model):
    """One approval step taken on one document — the audit trail of the workflow.
    Referenced by model and id, so one table serves every document type."""

    _name = 'approval.record'
    _description = 'Document Approval'
    _order = 'res_model, res_id, level, id'

    res_model = fields.Char(string="Document Model", required=True, index=True)
    res_id = fields.Integer(string="Document ID", required=True, index=True)
    res_ref = fields.Char(string="Document", compute='_compute_res_ref')
    orphan_state = fields.Selection(
        [('missing', 'Model Not Loaded'), ('uninstalled', 'Module Uninstalled')],
        string="Set Aside", copy=False, index='btree_not_null',
        help="Set on a step whose document type this database cannot reach any more. "
             "Model Not Loaded lifts itself once the model is back, Uninstalled never.",
    )

    company_id = fields.Many2one(
        'res.company', string="Company", index='btree_not_null',
        help="The company of the document the decision was taken on. Keeps one "
             "company's approval history out of the other companies' reach.",
    )
    workflow_id = fields.Many2one('approval.workflow', string="Workflow", ondelete='set null')
    wfl_id = fields.Many2one('approval.workflow.line', string="Workflow Level", ondelete='set null')
    # Stored rather than read back through wfl_id: the level may be reconfigured away,
    # and the engine must keep telling which stages a document has cleared.
    stage_id = fields.Many2one(
        'approval.workflow.stage', string="Stage", ondelete='set null', index='btree_not_null',
    )
    stage_name = fields.Char(
        string="Stage Name",
        help="Name the stage carried when the decision was taken, so the history still "
             "reads correctly after the workflow is redrawn.",
    )

    approved_user_id = fields.Many2one('res.users', string="Approved By")
    delegated_for_id = fields.Many2one(
        'res.users', string="Standing In For", ondelete='set null',
        help="Set where the decision was taken by a delegate: the approver the level "
             "names, who was out of office at the time.",
    )
    approved_date = fields.Datetime(string="Approved On")
    user_name = fields.Char(string="User Names", compute='_compute_user_name')
    user_ids = fields.Many2many(
        'res.users', 'approval_record_user_rel', 'approval_id', 'user_id',
        string="Users",
    )
    status = fields.Selection(
        [('pending', 'Pending'), ('rejected', 'Rejected'), ('approved', 'Approved')],
        string="Status",
        help="Rejected is no longer written: the flow goes one way. The value is kept "
             "so steps recorded while rejection existed still read as what they were.",
    )
    level = fields.Selection(APPROVAL_LEVELS, string="Approval Level")
    note = fields.Text(string="Note")
    job_id = fields.Many2one('hr.job', string="Job Position")
    is_cancelled = fields.Boolean(string="Document reset to draft?")
    approval_status = fields.Boolean(string="Approval Status")

    _res_idx = models.Index("(res_model, res_id)")

    @api.depends('user_ids')
    def _compute_user_name(self):
        # Told what it follows, so the names change with the users.
        for rec in self:
            rec.user_name = ','.join(rec.user_ids.mapped('name'))

    @api.depends('res_model', 'res_id')
    def _compute_res_ref(self):
        by_model = defaultdict(list)
        for rec in self:
            if rec.res_model and rec.res_id:
                by_model[rec.res_model].append(rec.res_id)
        names = {}
        for model_name, ids in by_model.items():
            model = self.env.get(model_name)
            if model is None:
                continue
            for document in model.sudo().browse(ids).exists():
                names[(model_name, document.id)] = document.display_name
        for rec in self:
            rec.res_ref = names.get((rec.res_model, rec.res_id)) or (
                "%s,%s" % (rec.res_model, rec.res_id) if rec.res_model else False
            )

    # --- Who may see a step --------------------------------------------
    def _steps_out_of_reach(self):
        """The steps of `self` taken on a document this user may not open. A step naming them
        stays theirs, and an approval administrator keeps the whole trail."""
        if self.env.su or not self or self.env.user.has_group(
                'anansi_approval_workflow.group_approval_manager'):
            return self.browse()
        user = self.env.user
        # Elevated: these are the very rows whose readability is being decided.
        theirs = self.sudo().filtered(
            lambda rec: rec.approved_user_id != user and user not in rec.user_ids,
        )
        access = self.env['ir.model.access']
        by_model, out = defaultdict(list), []
        for rec in theirs:
            if rec.res_model and rec.res_id:
                by_model[rec.res_model].append(rec)
            else:
                out.append(rec.id)
        for model_name, steps in by_model.items():
            model = self.env.get(model_name)
            if model is None or not access.check(model_name, 'read', False):
                out.extend(rec.id for rec in steps)
                continue
            allowed = set(model.browse({rec.res_id for rec in steps})
                          .exists()._filtered_access('read').ids)
            out.extend(rec.id for rec in steps if rec.res_id not in allowed)
        return self.browse(out)

    @api.model
    def _search(self, domain, offset=0, limit=None, order=None, *,
                bypass_access=False, **kwargs):
        """Drop the steps whose document the searcher cannot open. The history points at a model
        and an id, not a relation, so no record rule reaches it: the question is asked here."""
        query = super()._search(domain, offset, limit, order,
                                bypass_access=bypass_access, **kwargs)
        if bypass_access or self.env.su:
            return query
        found = self.browse(query)
        out = found._steps_out_of_reach()
        return (found - out)._as_query(order) if out else query

    def _check_access(self, operation):
        """The same question for a step reached by id rather than by search."""
        result = super()._check_access(operation)
        if operation != 'read':
            return result
        out = self._steps_out_of_reach()
        if not out:
            return result
        forbidden = (result[0] | out) if result else out
        return forbidden, lambda: AccessError(_(
            "You are not allowed to read the approval history of documents you "
            "cannot open.",
        ))

    @api.model
    def _read_group(self, domain, groupby=(), aggregates=(), having=(), offset=0,
                    limit=None, order=None):
        """Grouping builds its own query and never asks _search, so a count or a
        grouped note would otherwise say what the rows themselves may not."""
        if not self.env.su:
            domain = list(domain) + [('id', 'in', self.search(domain).ids)]
        return super()._read_group(domain, groupby, aggregates, having,
                                   offset, limit, order)

    # --- Taking an approval back --------------------------------------
    def action_remove_entry(self):
        """Take these approval steps back as though never given; unlink realigns the document.
        Elevated because the history is read-only, and checked here: a public method is callable."""
        if not self.env.user.has_group(
                'anansi_approval_workflow.group_approval_manager'):
            raise AccessError(_(
                "Only an approval administrator may take an approval back."))
        documents = self._documents_in_play()
        self.sudo().unlink()
        if not self.env.context.get('awf_no_reload'):
            return {'type': 'ir.actions.client', 'tag': 'reload'}
        return len(documents)

    def unlink(self):
        """Delete steps, and leave no document standing on an approval it has not got.
        The document's own status is never rewound — only its Cancel or Reset to Draft."""
        documents = self._documents_in_play()
        result = super().unlink()
        for document in documents:
            # The deleted rows are still in the cache the computed one2many was read
            # into, so the reset would otherwise write to rows that are gone.
            document.invalidate_recordset(['approval_level_ids'])
            document._approval_reset()
        return result

    def _documents_in_play(self):
        """The documents whose approval, right now, rests on these steps.
        Elevated on purpose: deleting the step is the decision, the rest is bookkeeping."""
        by_model = defaultdict(list)
        for rec in self:
            if rec.res_model and rec.res_id and not rec.is_cancelled and not rec.orphan_state:
                by_model[rec.res_model].append(rec.res_id)
        documents = []
        for model_name, ids in by_model.items():
            model = self.env.get(model_name)
            if model is None or 'approva_state' not in model._fields:
                continue
            found = model.sudo().browse(ids).exists()
            if found:
                documents.append(found)
        return documents

    def action_open_document(self):
        """Open the document this approval step belongs to."""
        self.ensure_one()
        if self.res_model not in self.env:
            return False
        return {
            'type': 'ir.actions.act_window',
            'name': self.res_ref or self.res_model,
            'res_model': self.res_model,
            'res_id': self.res_id,
            'view_mode': 'form',
        }
