# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

TRIGGERS = [
    ('manual', 'Move Forward'),
    ('approve', 'Approve'),
    ('reject', 'Reject / Send Back'),
]

# The two decisions an approver takes, as opposed to a step anybody may press; both
# are offered only to the approvers of the level the document waits on.
DECISIONS = ('approve', 'reject')

BUTTON_STYLES = [
    ('primary', 'Primary'),
    ('secondary', 'Secondary'),
    ('danger', 'Danger'),
]


class ApprovalWorkflowTransition(models.Model):
    """A button on the document, and the stage pressing it moves the document to.
    Its trigger says whether it moves straight on, or records an approver's decision."""

    _name = 'approval.workflow.transition'
    _description = 'Approval Workflow Button'
    # By the stage first, so a list of buttons reads down the flow, stage by stage.
    _order = 'workflow_id, stage_sequence, sequence, id'

    workflow_id = fields.Many2one(
        'approval.workflow', string="Workflow", required=True, ondelete='cascade',
        index=True,
    )
    name = fields.Char(
        string="Button", required=True, translate=True,
        help="Label of the button shown on the document.",
    )
    sequence = fields.Integer(string="Sequence", default=10)
    active = fields.Boolean(string="Active", default=True)
    generated = fields.Boolean(
        string="From the Document Type", copy=False,
        help="Drawn by Load Default Stages & Buttons, and rewired when the flow changes. "
             "One you pointed somewhere yourself is left exactly where you put it.",
    )

    stage_id = fields.Many2one(
        'approval.workflow.stage', string="Current Stage", required=True,
        ondelete='cascade', index=True,
        help="The button only shows while the document sits on this stage.",
    )
    next_stage_id = fields.Many2one(
        'approval.workflow.stage', string="Next Stage", required=True,
        ondelete='cascade',
        help="Where the document lands once the button has done its work.",
    )
    stage_sequence = fields.Integer(
        string="Stage Sequence", related='stage_id.sequence', store=True, index=True,
        help="Position of the current stage in the flow. Stored so the buttons list "
             "reads in flow order; it follows the stage when the flow is rearranged.",
    )
    trigger = fields.Selection(
        TRIGGERS, string="Behaviour", default='manual', required=True,
    )
    button_style = fields.Selection(
        BUTTON_STYLES, string="Style", default='primary', required=True,
    )
    group_ids = fields.Many2many(
        'res.groups', 'approval_workflow_transition_group_rel', 'transition_id',
        'group_id', string="Allowed Groups",
        help="Left empty, anyone who may edit the document sees the button.",
    )
    native_method = fields.Selection(
        selection='_selection_native_method', string="Model Action",
        compute='_compute_native_method', store=True, readonly=False,
        help="Method called on the document when this button fires, so reaching a "
             "default stage really confirms, validates or posts it.",
    )

    @api.model
    def _selection_native_method(self):
        """The actions the document type really offers, and nothing else, narrowed to
        the workflow's own model wherever the screen says which it is."""
        return self.env['approval.workflow']._native_action_selection(
            self.env.context.get('awf_model_name'),
            self.env.context.get('awf_status_field'),
        )

    # --- Compute -------------------------------------------------------
    @api.depends('name', 'stage_id.name', 'next_stage_id.name')
    def _compute_display_name(self):
        """A button reads as the link it is, wherever it is referred to."""
        for transition in self:
            if transition.stage_id and transition.next_stage_id:
                transition.display_name = '%s: %s \u2192 %s' % (
                    transition.name, transition.stage_id.name,
                    transition.next_stage_id.name,
                )
            else:
                transition.display_name = transition.name or _("New Button")

    @api.depends('next_stage_id', 'trigger')
    def _compute_native_method(self):
        """Default the model action from the stage the button lands on.
        Never for a way back: reaching a status forward is not returning to it."""
        for transition in self:
            target = transition.next_stage_id
            transition.native_method = (
                False if transition.trigger == 'reject'
                else target.native_method if target.stage_kind == 'native'
                else False
            )

    # --- Onchange ------------------------------------------------------
    @api.onchange('trigger', 'stage_id')
    def _onchange_trigger(self):
        """Put Behaviour back rather than let the save fail over it: a decision means
        nothing on a stage with no approver, and saying so early beats a later error."""
        if self.trigger not in DECISIONS:
            return
        stage = self.stage_id
        if not stage or stage.is_approval:
            return
        self.trigger = 'manual'
        return {'warning': {
            'title': _("Not an approval stage"),
            'message': _(
                "%s has no approval level, so there is nobody to decide there, and "
                "Behaviour has been set back to Move Forward.\n\n"
                "Give the stage an approver on the Approval Users page instead: its "
                "Approve button is then added for you.",
                stage.name,
            ),
        }}

    # --- Constraints ---------------------------------------------------
    @api.constrains('stage_id', 'next_stage_id', 'workflow_id')
    def _check_stages(self):
        for transition in self:
            stages = transition.stage_id | transition.next_stage_id
            foreign = stages.filtered(
                lambda stage: stage.workflow_id != transition.workflow_id,
            )
            if foreign:
                raise ValidationError(_(
                    "The button %(button)s points at %(stage)s, which belongs to "
                    "another workflow.",
                    button=transition.name, stage=foreign[0].display_name,
                ))
            if transition.stage_id == transition.next_stage_id:
                raise ValidationError(_(
                    "The button %(button)s on %(stage)s leads back to %(stage)s, so "
                    "pressing it would move nothing.\n"
                    "Set Next Stage to where the document should go — the stage after "
                    "it in the flow, or the approval stage it has to pass.",
                    button=transition.name, stage=transition.stage_id.name,
                ))

    @api.constrains('trigger', 'stage_id')
    def _check_trigger(self):
        for transition in self:
            if transition.trigger in DECISIONS and not transition.stage_id.is_approval:
                raise ValidationError(_(
                    "The button %(button)s records a decision, but %(stage)s is not an "
                    "approval stage — there is nobody there to take it. Tick Approval "
                    "Stage on it, or set the button to Move Forward.",
                    button=transition.name, stage=transition.stage_id.name,
                ))

    @api.constrains('stage_id', 'next_stage_id', 'native_method', 'workflow_id')
    def _check_the_button_carries_the_document(self):
        """A button between two default stages has to really move the document, which
        is what Model Action is for. Only default -> default is checked."""
        for transition in self:
            if transition.native_method:
                continue
            origin, target = transition.stage_id, transition.next_stage_id
            if 'native' != origin.stage_kind or 'native' != target.stage_kind:
                continue
            workflow = transition.workflow_id
            model = workflow._document_model()
            document = model._description if model is not None else workflow.display_name
            method = target.native_method
            if method:
                raise ValidationError(_(
                    "The button %(button)s leads from %(origin)s to %(target)s, but its "
                    "Model Action is empty. The document's own status would stay on "
                    "%(origin)s and it would drop straight back there.\n"
                    "Set Model Action to %(method)s.",
                    button=transition.name, origin=origin.name, target=target.name,
                    method=method,
                ))
            raise ValidationError(_(
                "The button %(button)s leads to %(target)s, and nothing on %(document)s "
                "reaches that status by being pressed — it is set elsewhere, the way RFQ "
                "Sent is set by sending the RFQ.\n"
                "Point the button at a stage the document can really be moved to, or at "
                "a custom stage of your own.",
                button=transition.name, target=target.name, document=document,
            ))

    @api.constrains('stage_id', 'native_method')
    def _check_one_button_per_action_and_stage(self):
        """No stage may offer the same action twice in the same way — matched on the
        method, not the label. Behaviour is part of the comparison on purpose."""
        for transition in self:
            if not transition.native_method:
                continue
            twin = self.search([
                ('stage_id', '=', transition.stage_id.id),
                ('native_method', '=', transition.native_method),
                ('trigger', '=', transition.trigger),
                ('id', '!=', transition.id),
            ], limit=1)
            if twin:
                raise ValidationError(_(
                    "%(stage)s already has a button running %(method)s: %(other)s.\n"
                    "Rename or re-point that one instead of adding a second — two "
                    "buttons doing the same thing on the same stage are the same "
                    "button twice.",
                    stage=transition.stage_id.name,
                    method=transition.native_method,
                    other=twin.name,
                ))

    @api.constrains('native_method', 'workflow_id')
    def _check_native_method(self):
        for transition in self:
            method = transition.native_method
            if not method:
                continue
            model = transition.workflow_id._document_model()
            if model is None:
                continue
            if not hasattr(model, method) or method.startswith('_'):
                offered = sorted(
                    name for name, _label
                    in self.env['approval.workflow']._native_action_selection(
                        model._name, transition.workflow_id.status_field,
                    )
                )
                raise ValidationError(_(
                    "%(model)s has no action called %(method)s.\n"
                    "The actions it offers are: %(offered)s.\n"
                    "Pick one of those, leave Model Action empty, or press Load Default "
                    "Stages & Buttons to put the right one back.",
                    model=model._description, method=method,
                    offered=', '.join(offered) or _("none"),
                ))

    # --- CRUD ----------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        # A button added from inside its stage carries only stage_id; the workflow is
        # implied by the stage and filled in here.
        stage_model = self.env['approval.workflow.stage']
        for vals in vals_list:
            if not vals.get('workflow_id') and vals.get('stage_id'):
                vals['workflow_id'] = stage_model.browse(vals['stage_id']).workflow_id.id
        transitions = super().create(vals_list)
        self._forget_drawn_forms()
        return transitions

    # Re-pointing a button is what makes it the user's rather than the module's; a
    # rename or a different Model Action is not.
    LINK_FIELDS = ('stage_id', 'next_stage_id', 'trigger')

    def write(self, vals):
        if vals.get('stage_id') and not vals.get('workflow_id'):
            stage = self.env['approval.workflow.stage'].browse(vals['stage_id'])
            vals = dict(vals, workflow_id=stage.workflow_id.id)
        if 'generated' not in vals and any(name in vals for name in self.LINK_FIELDS):
            vals = dict(vals, generated=False)
        res = super().write(vals)
        self._forget_drawn_forms()
        return res

    def unlink(self):
        self._check_not_still_needed()
        res = super().unlink()
        self._forget_drawn_forms()
        return res

    def _check_not_still_needed(self):
        """A button a pending document may still have to press cannot be deleted: the
        document keeps its Pending status and is left with no way on."""
        blocked = {}
        for workflow in self.workflow_id:
            doomed = self.filtered(lambda item: item.workflow_id == workflow)
            for document, standing, onward in workflow._pending_positions():
                for button in doomed.filtered(lambda item: item.stage_id in onward):
                    blocked.setdefault(button, []).append((document, standing))
        if not blocked:
            return True
        button, waiting = max(blocked.items(), key=lambda item: len(item[1]))
        raise self.env['approval.workflow']._deletion_refusal(
            button.display_name, waiting,
            _("Deleting the button would leave them Pending for Approval with no way "
              "on."),
        )

    @api.model
    def _forget_drawn_forms(self):
        """Let the forms be drawn again: flow buttons are read off these rows as a form is
        composed and cached with it, so an edit here shows only once that cache lets go."""
        self.env.registry.clear_cache('templates')

    # --- Availability --------------------------------------------------
    def _allows(self, user):
        """Whether Allowed Groups admits ``user``; left empty it admits everyone. all_group_ids
        carries the implied groups, so granting a parent group is enough."""
        self.ensure_one()
        return not self.group_ids or bool(self.group_ids & user.all_group_ids)

    def _check_any_allows(self, user):
        """Allowed Groups is a rule on the decision, not only on the button: a stage
        whose buttons of one kind all bar the user offers them no such decision."""
        if not self or self.filtered(lambda item: item._allows(user)):
            return
        raise ValidationError(_(
            "%(button)s is reserved for %(groups)s.",
            button=self[0].name,
            groups=', '.join(self.group_ids.mapped('full_name')),
        ))

    def _is_available(self, document):
        """Whether ``document`` should show this button to the acting user right now."""
        self.ensure_one()
        if not self._allows(document.env.user):
            return False
        waiting = document.approva_state == 'pending'
        if self.trigger in DECISIONS:
            # Only the approvers of the level the document waits on may decide.
            return waiting and document.user_approve_boolean
        # A plain move must not be a way past an approval that is still running, nor a
        # way around one the document has yet to be given.
        return not waiting and not document._approval_skips_a_stage(self.next_stage_id)

