# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.fields import Command

# Gap left between two consecutive stages, so the flow can always be renumbered
# into a clean 10, 20, 30 ... after a stage is inserted or moved.
SEQUENCE_STEP = 10

# How many of a level's approvers it waits for. Set on the workflow, overridden by a
# stage and then by a level, the same way Approve By is.
DECIDED_BY = [('any', 'Any One Approver'), ('all', 'Every Approver')]

STAGE_KINDS = [
    ('native', 'Default'),
    ('custom', 'Custom'),
]


class ApprovalWorkflowStage(models.Model):
    """One step of the flow a document walks: a default stage mirrors a status the model
    really has, a custom one parks the document while its own status stays put."""

    _name = 'approval.workflow.stage'
    _description = 'Approval Workflow Stage'
    _order = 'workflow_id, sequence, id'

    workflow_id = fields.Many2one(
        'approval.workflow', string="Workflow", required=True, ondelete='cascade',
        index=True,
    )
    name = fields.Char(string="Stage", required=True, translate=True)
    sequence = fields.Integer(string="Sequence", default=SEQUENCE_STEP)
    stage_kind = fields.Selection(
        STAGE_KINDS, string="Stage Type", required=True,
        # precompute: the column is NOT NULL, and a stored compute otherwise runs
        # after the insert, so the constraint fires first and every create dies.
        compute='_compute_stage_kind', store=True, readonly=True, precompute=True,
        help="Default stages mirror a status the model already has; custom stages are "
             "the workflow's own. Follows the Model Status rather than being set.",
    )
    native_value = fields.Selection(
        selection='_selection_native_value', string="Model Status",
        help="The model's own status this stage stands for, picked from the statuses "
             "the model really has. Left empty, the stage is the workflow's own.",
    )
    native_method = fields.Selection(
        selection='_selection_native_method', string="Reached By",
        help="What really puts the document into this status: a button of the model's "
             "own. Every button of the flow that lands here runs it.",
    )
    fold = fields.Boolean(
        string="Folded",
        help="Where a document goes when it is given up rather than carried on. The "
             "flow steps over a folded stage rather than routing through it.",
    )

    # --- Approval -----------------------------------------------------
    is_approval = fields.Boolean(
        string="Approval Stage",
        help="The document stops here until every approval level below has approved.",
    )
    approve_by = fields.Selection(
        [('job_position', 'Job Position'), ('user', 'Users')], string="Approve By",
        help="Who the levels of this stage are resolved through. Left empty, the "
             "workflow's own setting applies.",
    )
    decided_by = fields.Selection(
        DECIDED_BY, string="Decided By",
        help="How many of a level's approvers this stage waits for. Left empty, the "
             "workflow's own setting applies.",
    )
    approval_line_ids = fields.Many2many(
        'approval.workflow.line', 'approval_workflow_line_stage_rel',
        'stage_id', 'line_id', string="Approval Levels", copy=True,
        help="The levels this stage waits for, asked one after the other. A level may "
             "be shared with the other stages that need the same people.",
    )
    effective_approve_by = fields.Selection(
        [('job_position', 'Job Position'), ('user', 'Users')],
        string="Resolved Approve By", compute='_compute_effective_approve_by',
        help="What Approve By resolves to once the workflow's own setting is taken "
             "into account. Drives which column the levels below show.",
    )
    level_count = fields.Integer(string="Levels", compute='_compute_level_count')
    placement_warning = fields.Char(
        string="Placement", compute='_compute_placement_warning',
        help="Set when this approval stage is placed where the document type would "
             "walk past it on its own.",
    )
    schedule_activity = fields.Boolean(
        string="Notify Approvers", default=True,
        help="Schedule a to-do for every approver of the level a document is waiting "
             "on, and close it again once they decided.",
    )
    block_self_approval = fields.Boolean(
        string="Requester Cannot Approve", default=True,
        help="Leave the person who raised the document out of this stage's approvers. "
             "A level left with nobody to ask refuses the document up front.\n"
             "On by default: an approval nobody but the requester gave is not one.",
    )
    run_action_as = fields.Selection(
        [('system', 'The system'), ('approver', 'The approver')],
        string="Run The Action As", default='system', required=True,
        help="Who the model action of the Approve button runs as. The system ignores "
             "the approver's own rights; The approver keeps every guard that applies.",
    )

    # --- Flow ---------------------------------------------------------
    transition_ids = fields.One2many(
        'approval.workflow.transition', 'stage_id', string="Buttons", copy=True,
    )
    transition_count = fields.Integer(
        string="Number of Buttons", compute='_compute_transition_count',
    )
    button_summary = fields.Char(
        string="Leads To", compute='_compute_button_summary',
        help="Where the buttons of this stage take a document. The arrow starts here, "
             "on this stage.",
    )
    before_stage_id = fields.Many2one(
        'approval.workflow.stage', string="Before Stage",
        compute='_compute_neighbour_ids', inverse='_inverse_neighbour_ids',
        help="The stage this one comes after. Setting it moves this stage right "
             "behind the one you pick.",
    )
    after_stage_id = fields.Many2one(
        'approval.workflow.stage', string="After Stage",
        compute='_compute_neighbour_ids', inverse='_inverse_neighbour_ids',
        help="The stage that follows this one. Setting it pulls the stage you pick "
             "up to right after this one.",
    )

    _unique_native_value = models.Constraint(
        'UNIQUE (workflow_id, native_value)',
        'A workflow cannot carry the same model status twice!',
    )

    @api.model
    def _selection_native_method(self):
        return self.env['approval.workflow']._native_action_selection(
            self.env.context.get('awf_model_name'),
            self.env.context.get('awf_status_field'),
        )

    @api.model
    def _selection_native_value(self):
        """The statuses a stage can stand for: the ones the model really has, narrowed
        to the workflow's own model wherever the screen says which it is."""
        workflow = self.env['approval.workflow']
        named = self.env.context.get('awf_model_name')
        models_to_offer = [named] if named else sorted(
            workflow.sudo().with_context(active_test=False).search([]).mapped('model_name'),
        )
        owners = {}
        for model_name in models_to_offer:
            if not model_name or model_name not in self.env:
                continue
            description = self.env[model_name]._description
            for value, label, _fold in workflow._status_values_for_screen(
                model_name,
                self.env.context.get('awf_status_field') if named else None,
            ):
                owners.setdefault((value, label), set()).add(description)
        if named:
            return [(value, label) for value, label in owners]
        return sorted(
            (value, '%s (%s)' % (label, ', '.join(sorted(names))))
            for (value, label), names in owners.items()
        )

    # --- Compute -------------------------------------------------------
    @api.depends('approve_by', 'workflow_id.approve_by')
    def _compute_effective_approve_by(self):
        for stage in self:
            stage.effective_approve_by = stage._effective_approve_by()

    @api.depends('approval_line_ids')
    def _compute_level_count(self):
        for stage in self:
            stage.level_count = len(stage.approval_line_ids)

    @api.constrains('approve_by')
    def _check_levels_still_name_somebody(self):
        """Same reason as on the workflow: the levels read their method through here,
        and a constraint on them does not see it change."""
        self.approval_line_ids._check_the_level_names_somebody()
        self.approval_line_ids._check_person_once_per_stage()

    @api.depends('is_approval', 'sequence', 'workflow_id.model_name',
                 'workflow_id.status_field',
                 'workflow_id.stage_ids.sequence',
                 'workflow_id.stage_ids.stage_kind',
                 'workflow_id.stage_ids.native_method',
                 'workflow_id.stage_ids.fold')
    def _compute_placement_warning(self):
        for stage in self:
            stage.placement_warning = stage._placement_warning()

    def _placement_warning(self):
        """Say so where an approval on this stage could never hold a document: nothing it
        could guard comes after it, or the model reaches those statuses by itself. Never a refusal."""
        self.ensure_one()
        workflow = self.workflow_id
        if not self.is_approval or not workflow.model_name:
            return False
        ordered = list(self._ordered_stages())
        if self not in ordered:
            return False
        ahead = [
            item for item in ordered[ordered.index(self) + 1:]
            if item.stage_kind == 'native' and not item.fold
        ]
        # An approval guards the statuses that come after it. With none after it there
        # is nothing to guard, whether the model works its status out or is told it.
        if not ahead:
            return _(
                "%(stage)s is placed after every status a document can be moved into, "
                "so no document will ever stop there and %(document)s will be confirmed "
                "without approval.\n"
                "Move it above the status it is meant to guard.",
                stage=self.name,
                document=self.env[workflow.model_name]._description,
            )
        if not workflow._status_is_derived(workflow.model_name,
                                           workflow.status_field):
            return False
        # The first status after this one that somebody has to press for: a document
        # cannot get past it on its own, so that is where this approval bites.
        pressed = next((item for item in ahead if item.native_method), None)
        # Only what the document reaches by itself before then is walked past. Anything
        # after the pressed status is already behind this approval.
        crossed = ahead[:ahead.index(pressed)] if pressed else []
        if not pressed or not crossed:
            return False
        return _(
            "%(document)s works its own status out instead of being put into it, so it "
            "reaches %(crossed)s by itself — when stock is reserved, when a component "
            "arrives, when the scheduler runs. A document will walk past %(stage)s "
            "without stopping there.\n"
            "Move this approval to just before %(pressed)s, which is the only status "
            "somebody has to press for.",
            document=self.env[workflow.model_name]._description,
            crossed=', '.join(item.name for item in crossed),
            stage=self.name,
            pressed=pressed.name,
        )

    @api.depends('transition_ids')
    def _compute_transition_count(self):
        for stage in self:
            stage.transition_count = len(stage.transition_ids)

    @api.depends('transition_ids.name', 'transition_ids.sequence',
                 'transition_ids.next_stage_id.name')
    def _compute_button_summary(self):
        """Where this stage's buttons lead, read from the stage the row is on, so the
        arrow starts here and a default button reads "-> Purchase Order"."""
        for stage in self:
            parts = []
            for item in stage.transition_ids.sorted('sequence'):
                target = item.next_stage_id.name or _("nowhere")
                parts.append(
                    '\u2192 %s' % target if item.name == item.next_stage_id.name
                    else '%s \u2192 %s' % (item.name, target)
                )
            stage.button_summary = ' \u00b7 '.join(parts) or False

    @api.depends('sequence', 'workflow_id.stage_ids.sequence')
    def _compute_neighbour_ids(self):
        for stage in self:
            ordered = stage._ordered_stages()
            position = ordered.index(stage) if stage in ordered else -1
            stage.before_stage_id = ordered[position - 1] if position > 0 else False
            stage.after_stage_id = (
                ordered[position + 1] if -1 < position < len(ordered) - 1 else False
            )

    def _inverse_neighbour_ids(self):
        """Turn the Before / After choice back into plain sequence numbers. Both fields
        share this inverse so setting the two in one save lands here once."""
        for stage in self:
            ordered = [item for item in stage._ordered_stages() if item != stage]
            position = None
            if stage.before_stage_id and stage.before_stage_id in ordered:
                position = ordered.index(stage.before_stage_id) + 1
            elif stage.after_stage_id and stage.after_stage_id in ordered:
                position = ordered.index(stage.after_stage_id)
            if position is None:
                continue
            ordered.insert(position, stage)
            # The stage that has to follow is pulled up behind it, so "A before me,
            # B after me" reads as A -> me -> B whichever order they were picked in.
            follower = stage.after_stage_id
            if follower and follower in ordered:
                ordered.remove(follower)
                ordered.insert(ordered.index(stage) + 1, follower)
            for number, item in enumerate(ordered, start=1):
                sequence = number * SEQUENCE_STEP
                if item.sequence != sequence:
                    item.sequence = sequence

    @api.depends('native_value')
    def _compute_stage_kind(self):
        for stage in self:
            stage.stage_kind = 'native' if stage.native_value else 'custom'

    @api.onchange('native_value')
    def _onchange_native_value_clear_method(self):
        """A stage that stops standing for a status stops being reached by one, or the
        action would still run on every button landing here."""
        if not self.native_value:
            self.native_method = False
    @api.constrains('stage_kind', 'native_value', 'native_method')
    def _check_native_value(self):
        """A stage nothing in the model stands for cannot be reached by the model: it
        would still run the action and move the document with nowhere to go."""
        for stage in self:
            if not stage.native_value and stage.native_method:
                raise ValidationError(_(
                    "The stage %s stands for no status of the model, so it cannot be "
                    "reached by one of the model's actions.\n"
                    "Give it a Model Status, or clear Reached By: a stage without one "
                    "holds the document where it is while it waits.", stage.name,
                ))

    @api.constrains('is_approval', 'approval_line_ids')
    def _check_approval_levels(self):
        for stage in self:
            if stage.is_approval and not stage.approval_line_ids:
                raise ValidationError(_(
                    "The approval stage %s has no approval level. Add at least one, or "
                    "untick Approval Stage.", stage.name,
                ))

    # --- Flow helpers --------------------------------------------------
    def _ordered_stages(self):
        """Every stage of this stage's workflow, in flow order, as a plain list."""
        self.ensure_one()
        # Sorted here rather than relied upon from _order: during an onchange the
        # records are in memory and the o2m is not re-read from the database.
        return list(self.workflow_id.stage_ids.sorted('sequence'))

    def _is_abandonment(self):
        """Whether this stage is where a document goes when it is given up. A stage folds for
        two reasons, abandonment or the model's bar hiding it, and only the first is a way out."""
        self.ensure_one()
        from .approval_workflow import _is_exit
        return _is_exit(self.native_value or '', self.name or '')

    # --- Approval helpers ----------------------------------------------
    def _effective_approve_by(self):
        self.ensure_one()
        return self.approve_by or self.workflow_id.approve_by

    def _effective_decided_by(self):
        self.ensure_one()
        return self.decided_by or self.workflow_id.decided_by or 'any'

    def _levels(self):
        """The levels of this stage, read as the engine rather than as the reader. Who
        approves is configuration: a document is gated the same whoever is looking at it,
        and only the people who run the approvals are shown the names."""
        return self.sudo().approval_line_ids

    def _applies_to(self):
        """Whether this stage stops a document at all: marked an approval stage and
        given somebody to wait for. One with no level is walked straight through."""
        self.ensure_one()
        return bool(self.is_approval and self._levels())

    def _line_for_level(self, level):
        """The level of this stage numbered ``level`` (an int or a string)."""
        self.ensure_one()
        level = str(level)
        return self._levels().filtered(
            lambda line: line.level == level,
        )[:1]

    def _next_line(self, level):
        """The lowest level of this stage above ``level``, so gaps do not stall a flow."""
        self.ensure_one()
        above = self._levels().filtered(
            lambda line: line.level and int(line.level) > int(level or 0),
        )
        return above.sorted(lambda line: int(line.level))[:1]

    def _first_line(self):
        self.ensure_one()
        return self._next_line(0)

    # --- Onchange ------------------------------------------------------
    @api.onchange('approval_line_ids')
    def _onchange_approval_line_ids(self):
        """Tick Approval Stage on screen, where the level is being typed in, so the
        rest of the Approval group appears while the user is still on the stage."""
        if self.approval_line_ids and not self.is_approval:
            self.is_approval = True
        return self._onchange_is_approval()

    @api.onchange('is_approval')
    def _onchange_is_approval(self):
        """Tell whoever is designing the flow that the document would walk past here,
        while the stage is still on screen."""
        message = self._placement_warning()
        if not message:
            return None
        return {'warning': {
            'title': _("The document would not stop here"),
            'message': message,
        }}

    def _promote_to_approval(self):
        """A stage that has been given levels approves, without a second switch.
        Taking the last one away is left alone: the flow is told, never rewritten."""
        pending = self.filtered(
            lambda stage: stage.approval_line_ids and not stage.is_approval,
        )
        if pending:
            pending.is_approval = True
        return True

    # --- Transitions ---------------------------------------------------
    def _transitions_of_kind(self, trigger):
        self.ensure_one()
        return self.transition_ids.filtered(lambda item: item.trigger == trigger)

    # --- CRUD ----------------------------------------------------------
    @api.model
    def _levels_with_workflow(self, commands, workflow_id):
        """Name the workflow on every level a stage is creating along with itself: a
        many2many level is created before it is linked, so it cannot know on its own."""
        if not workflow_id:
            return commands
        prepared = []
        for command in commands or []:
            if (isinstance(command, (list, tuple)) and len(command) > 2
                    and command[0] == Command.CREATE
                    and isinstance(command[2], dict)
                    and not command[2].get('workflow_id')):
                command = (command[0], command[1],
                           dict(command[2], workflow_id=workflow_id))
            prepared.append(command)
        return prepared

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('approval_line_ids'):
                vals['approval_line_ids'] = self._levels_with_workflow(
                    vals['approval_line_ids'], vals.get('workflow_id'),
                )
        # The levels created along with the stage are linked by this very call, so they
        # are not held to having one until it returns.
        stages = super(ApprovalWorkflowStage, self.with_context(
            awf_linking_levels=True,
        )).create(vals_list)
        stages._promote_to_approval()
        # Not wired here: a stage is created before it is placed, so its sequence says
        # nothing yet. The pass that runs once the workflow is saved draws the buttons.
        return stages

    def write(self, vals):
        if vals.get('approval_line_ids'):
            # One workflow per stage, so a multi-stage write of the same levels is
            # still unambiguous for each of them in turn. The levels this write creates
            # are linked by it, so they are not held to having a stage until it is done.
            for stage in self:
                super(ApprovalWorkflowStage, stage.with_context(
                    awf_linking_levels=True,
                )).write(dict(
                    vals,
                    approval_line_ids=self._levels_with_workflow(
                        vals['approval_line_ids'], stage.workflow_id.id,
                    ),
                ))
        else:
            super().write(vals)
        # Not when the tick is part of the same save: the user has said what they want.
        if 'approval_line_ids' in vals and 'is_approval' not in vals:
            self._promote_to_approval()
        # Only where the stage became, or stopped being, one that asks for an approval.
        # Never on a plain resequence, which happens mid-way through Load Defaults.
        if 'approval_line_ids' in vals or 'is_approval' in vals:
            self._wire_workflow()
        if 'approval_line_ids' in vals:
            # Now the links are in, every level the stage touched has to hold one.
            self.approval_line_ids._check_the_level_holds_a_stage()
        if 'native_method' in vals:
            self._propagate_native_method()
        return True

    def unlink(self):
        self._check_not_still_needed()
        return super().unlink()

    # --- Deletion guard ------------------------------------------------
    def _onward_stages(self):
        """This stage and every stage a document standing on it can still reach by
        pressing the buttons of its workflow."""
        self.ensure_one()
        reached = self
        frontier = self
        while frontier:
            frontier = frontier.transition_ids.next_stage_id - reached
            reached |= frontier
        return reached

    def _check_not_still_needed(self):
        """A stage a pending document has yet to walk through cannot be deleted: its buttons go
        with it and the document is left blocked by the approval with nothing to press."""
        blocked = {}
        for workflow in self.workflow_id:
            doomed = self.filtered(lambda stage: stage.workflow_id == workflow)
            for document, standing, onward in workflow._pending_positions():
                for stage in doomed & onward:
                    blocked.setdefault(stage, []).append((document, standing))
        if not blocked:
            return True
        stage, waiting = max(blocked.items(), key=lambda item: len(item[1]))
        raise self.env['approval.workflow']._deletion_refusal(
            stage.name, waiting,
            _("Deleting the stage would delete its buttons with it and leave them "
              "Pending for Approval with nothing to press."),
        )

    def _wire_workflow(self):
        """Have the workflow give its approval stages the buttons they cannot do without.
        Only on a write, and never while a whole workflow is being saved."""
        if self.env.context.get('awf_defer_wiring'):
            return True
        return self.workflow_id._wire_new_approval_stages()

    def _propagate_native_method(self):
        """Pass a corrected Reached By on to the buttons that land on this stage, and
        only the ones this module drew."""
        for stage in self:
            stage.transition_ids.search([
                ('next_stage_id', '=', stage.id), ('generated', '=', True),
                # Never a way back: reaching a status forward is not returning to it.
                ('trigger', '!=', 'reject'),
            ]).native_method = stage.native_method or False
        return True
