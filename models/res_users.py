# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

# How far a delegation is followed. A stands in for B who stands in for C is ordinary;
# much beyond that is a configuration nobody can read, and the chain stops.
DELEGATION_DEPTH = 10


class ResUsers(models.Model):
    """Who approves in an approver's place while they are away. Time Off is what says
    when, so the whole thing is offered only where Time Off is installed; Out of Office
    narrows it to a window for anyone who wants one."""

    _inherit = 'res.users'

    approval_delegate_id = fields.Many2one(
        'res.users', string="Approval Delegate", domain=[('share', '=', False)],
        help="Who is asked to approve in your place while you are away. With Out of "
             "Office dates set they stand in between them; left empty, your Time Off "
             "says when, so booking leave is all there is to keep.",
    )
    approval_delegate_active = fields.Boolean(
        string="Delegating Approvals", compute='_compute_approval_delegate_active',
        help="Set while the delegate is actually standing in: a delegate is named and "
             "today is a day this user is away.",
    )
    approval_time_off_installed = fields.Boolean(
        string="Time Off Installed", compute='_compute_approval_time_off_installed',
        help="Whether Time Off is installed. Delegation is asked of it, so without it "
             "there is nothing to say when anybody is away and the option is not shown.",
    )

    @property
    def SELF_READABLE_FIELDS(self):
        return super().SELF_READABLE_FIELDS + [
            'approval_delegate_id', 'approval_delegate_active',
            'approval_time_off_installed',
        ]

    @property
    def SELF_WRITEABLE_FIELDS(self):
        # Their own stand-in is theirs to name: being away is not something an
        # administrator has to be found for.
        return super().SELF_WRITEABLE_FIELDS + ['approval_delegate_id']

    def _compute_approval_time_off_installed(self):
        installed = self._approval_time_off_installed()
        for user in self:
            user.approval_time_off_installed = installed

    @api.model
    def _approval_time_off_installed(self):
        """Whether Time Off is installed, which is the only thing that says who is away."""
        return 'is_absent' in self.env['hr.employee']._fields

    @api.depends('approval_delegate_id', 'out_of_office_from', 'out_of_office_to')
    def _compute_approval_delegate_active(self):
        for user in self:
            user.approval_delegate_active = user._approval_delegating()

    @api.constrains('approval_delegate_id')
    def _check_approval_delegate(self):
        """A delegate has to be somebody else, and the chain has to end somewhere."""
        for user in self:
            delegate = user.approval_delegate_id
            if not delegate:
                continue
            if delegate == user:
                raise ValidationError(_(
                    "%s cannot be their own approval delegate.", user.display_name,
                ))
            seen, step = {user.id}, delegate
            while step:
                if step.id in seen:
                    raise ValidationError(_(
                        "%(user)s delegating to %(delegate)s closes a ring of "
                        "delegates, and an approval handed round it would never be "
                        "taken.\nPick somebody who is not already standing in for you.",
                        user=user.display_name, delegate=delegate.display_name,
                    ))
                seen.add(step.id)
                step = step.approval_delegate_id

    def _approval_delegating(self):
        """Whether this user's approvals go to their delegate right now. Out of Office is
        read as the away window where either date is set; left empty, Time Off is asked
        instead, so a leave booked once drives the delegation on its own."""
        self.ensure_one()
        delegate = self.approval_delegate_id
        if not delegate or not delegate.active or delegate.share:
            return False
        # Time Off is what the whole thing rests on: without it nothing can say who is
        # away, the option is not offered, and a delegate left over from before is inert.
        if not self._approval_time_off_installed():
            return False
        if self.out_of_office_from or self.out_of_office_to:
            now = fields.Datetime.now()
            if self.out_of_office_from and now < self.out_of_office_from:
                return False
            if self.out_of_office_to and now > self.out_of_office_to:
                return False
            return True
        # None where this user has no employee record: Time Off can never call them
        # away, so they are not.
        return bool(self._approval_away_on_leave())

    def _approval_away_on_leave(self):
        """Whether Time Off says this user is absent today, or None where it cannot say."""
        self.ensure_one()
        employee = self.env['hr.employee'].sudo().search(
            [('user_id', '=', self.id)], limit=1,
        )
        if not employee or not self._approval_time_off_installed():
            return None
        return employee.is_absent

    def _approval_stand_in(self):
        """Who decides for this user now: themselves, or whoever is standing in at the
        end of the delegation chain."""
        self.ensure_one()
        user, seen = self, set()
        for _step in range(DELEGATION_DEPTH):
            if user.id in seen or not user._approval_delegating():
                break
            seen.add(user.id)
            user = user.approval_delegate_id
        return user

    def _approval_stand_ins(self):
        """These users, with everyone who is away replaced by whoever stands in."""
        standing = self.browse()
        for user in self:
            standing |= user._approval_stand_in()
        return standing

    def _approval_lines_naming(self):
        """The approval levels that could be asking for these users, by name or by job:
        what a change of delegate, or an archiving, has to be carried through to."""
        # Past the active flag on both: archiving a user archives their employee record,
        # and a level still asks for the job they held.
        jobs = self.env['hr.employee'].sudo().with_context(active_test=False).search(
            [('user_id', 'in', self.ids)],
        ).job_id
        return self.env['approval.workflow.line'].sudo().search([
            '|', ('user_ids', 'in', self.ids), ('job_id', 'in', jobs.ids),
        ])

    @api.model
    def _cron_resync_approval_delegations(self):
        """Hand documents back when a delegation lapses. A leave ending writes nothing of
        its own, so what waits on a stand-in is resolved again once a day."""
        delegating = self.sudo().search([('approval_delegate_id', '!=', False)])
        touched = delegating | delegating.approval_delegate_id
        if touched:
            touched._approval_lines_naming()._resync_waiting_documents()
        return True

    def write(self, vals):
        # active among them: archiving an approver takes them off every document waiting
        # on them, which has to be said out loud rather than left to be discovered.
        watched = {'approval_delegate_id', 'out_of_office_from', 'out_of_office_to',
                   'active'}
        if not watched & set(vals):
            return super().write(vals)
        # Both sides of the change: the documents the outgoing delegate holds have to be
        # handed back as surely as the new one's are handed over.
        touched = self | self.approval_delegate_id
        res = super().write(vals)
        touched |= self.approval_delegate_id
        touched._approval_lines_naming()._resync_waiting_documents()
        return res
