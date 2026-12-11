# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class ApprovalUpdateLines(models.TransientModel):
    """Asks the approver for a note, then records the decision, either way.
    The button pressed carries the document on, or back for a refusal."""

    _name = 'approval.update.lines'
    _description = 'Record an Approval Decision'

    res_model = fields.Char(string="Document Model", required=True)
    res_id = fields.Integer(string="Document ID", required=True)
    document_name = fields.Char(string="Document", compute='_compute_document_name')
    transition_id = fields.Many2one(
        'approval.workflow.transition', string="Step",
        help="The button this decision was taken from; it says where the document goes "
             "next once the stage is cleared.",
    )
    stage_name = fields.Char(string="Stage", compute='_compute_document_name')
    approved_date = fields.Datetime(
        string="Approved On", default=lambda self: fields.Datetime.now(),
    )
    note = fields.Text(string="Note")
    decision = fields.Selection(
        [('approve', 'Approve'), ('reject', 'Send Back')],
        string="Decision", default='approve',
        help="Which of the two the approver pressed. The wizard is the same for both "
             "so that the reason is asked for in one place.",
    )

    @api.depends('res_model', 'res_id')
    def _compute_document_name(self):
        for wizard in self:
            document = wizard._document(check=False)
            wizard.document_name = document.sudo().display_name if document else False
            wizard.stage_name = (
                document.sudo().approval_stage_id.name if document else False
            )

    # --- Helpers -------------------------------------------------------
    def _document(self, check=True):
        """The document being decided on, read-checked with the acting user's rights.
        The bookkeeping the decision triggers then runs elevated."""
        self.ensure_one()
        if not self.res_model or self.res_model not in self.env:
            if check:
                raise UserError(_("The document to approve no longer exists."))
            return None
        document = self.env[self.res_model].browse(self.res_id).exists()
        if not document:
            if check:
                raise UserError(_("The document to approve no longer exists."))
            return None
        if 'approva_state' not in document._fields:
            if check:
                raise UserError(_("%s does not use the approval workflow.", self.res_model))
            return None
        document.check_access('read')
        return document

    def _level_line(self, document, stage):
        """The level of the stage the current user is about to decide on: the one the
        document waits for, provided the document names them an approver."""
        line = stage._line_for_level(
            document.level_val or 1,
        ) or stage._first_line()
        if not line:
            return line
        # The document's own approvers, which is what the Approve button is shown by: one rule
        # for both, or a decision could be taken where none is offered.
        if self.env.user in document.approval_user_ids:
            return line
        return self.env['approval.workflow.line']

    def _decision_values(self, document, stage, line, status):
        return {
            'res_model': document._name,
            'res_id': document.id,
            'company_id': (
                document.company_id.id if 'company_id' in document._fields else False
            ),
            'workflow_id': stage.workflow_id.id,
            'wfl_id': line.id,
            'stage_id': stage.id,
            'stage_name': stage.name,
            'job_id': line.job_id.id,
            'level': line.level,
            'approved_user_id': self.env.user.id,
            'delegated_for_id': line._standing_in_for(self.env.user, document).id,
            # Stamped here, never taken from the caller: a decision is timed by the server
            # that records it, not by whoever asks for it to be recorded.
            'approved_date': fields.Datetime.now(),
            'note': self.note,
            'status': status,
        }

    def _prepare(self, trigger='approve'):
        """Resolve document, stage and level, or explain why the decision is refused."""
        self.ensure_one()
        document = self._document()
        stage = document.approval_stage_id
        if not stage or not stage.is_approval:
            raise ValidationError(_(
                "%s is not standing on an approval stage.", document.display_name,
            ))
        if document.approva_state != 'pending':
            raise ValidationError(_(
                "%s is not waiting for an approval.", document.display_name,
            ))
        line = self._level_line(document, stage)
        if not line:
            raise ValidationError(_(
                "You are not an approver of the level %s is currently waiting for.",
                document.display_name,
            ))
        stage._transitions_of_kind(trigger)._check_any_allows(self.env.user)
        return document, stage, line

    def _transition(self, stage, trigger='approve'):
        """The button this decision travels on: the one the approver pressed, else the stage's
        own button of that kind. One whose Allowed Groups bar the user is not one they may use."""
        self.ensure_one()
        allowed = stage._transitions_of_kind(trigger).filtered(
            lambda item: item._allows(self.env.user),
        )
        if self.transition_id and self.transition_id in allowed:
            return self.transition_id
        return allowed[:1]

    # --- Buttons -------------------------------------------------------
    def reject_approval_line(self):
        """Record the refusal and send the document back where the flow says.
        The reason is required: the note is the only place the answer can live."""
        document, stage, line = self._prepare('reject')
        if not (self.note or '').strip():
            raise UserError(_(
                "Say why %s is being sent back. The reason is kept with the document "
                "and shown to whoever raised it.", document.display_name,
            ))
        # The same rights the Approve beside it runs on: an approver who may say yes has to be
        # able to say no. The chatter is still posted from the acting user.
        self._acting_document(document, stage)._approval_send_back(
            self._transition(stage, 'reject'),
            self._decision_values(document, stage, line, 'rejected'),
            self.note,
        )
        return {'type': 'ir.actions.act_window_close'}

    def update_approval_line(self):
        """Record the approval and either open the next level or move the document on."""
        if self.decision == 'reject':
            return self.reject_approval_line()
        document, stage, line = self._prepare()
        record = self.env['approval.record'].sudo().create(
            dict(self._decision_values(document, stage, line, 'approved'),
                 approval_status=True),
        )
        document.invalidate_recordset(['approval_level_ids'])
        # Asked first, so the note tells the requester the outcome, not every step.
        waiting_on_more = document._approval_open_next_level(stage)
        document._approval_log_decision(
            self.note, tell_requester=not waiting_on_more,
            standing_in_for=record.delegated_for_id,
        )
        if waiting_on_more:
            # Another level still has to approve; the document stays on this stage.
            return {'type': 'ir.actions.act_window_close'}

        transition = self._transition(stage)
        if transition:
            acting = self._acting_document(document, stage)
            answer = acting._approval_apply_transition(transition)
            # An action that stops to ask something is handed to the screen, not dropped, or the
            # document is left behind its approval. One that only shows something is let go.
            if isinstance(answer, dict) and answer.get('target') == 'new':
                return answer
            # The same rights as the Approve it follows: pressing Confirm With is the
            # flow carrying on by itself, not the approver acting a second time.
            acting._approval_auto_confirm()
        return {'type': 'ir.actions.act_window_close'}

    @api.model
    def _acting_document(self, document, stage):
        """The document as the stage says the model action should be run on it.
        Elevated by default; a stage may say The approver and use their own rights."""
        if stage.run_action_as == 'approver':
            return document
        return document.sudo()
