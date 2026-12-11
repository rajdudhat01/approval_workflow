# -*- coding: utf-8 -*-
import copy
import difflib
import json
import logging
import re

from lxml import etree
from markupsafe import Markup

from odoo import _, api, fields, models, tools
from odoo.exceptions import ValidationError
from odoo.tools import SQL
# Odoo refuses to delete a field that is not a manual one unless this is set; it
# is the same door the uninstaller goes through to take its own fields away.
from odoo.addons.base.models.ir_model import MODULE_UNINSTALL_FLAG
from odoo.fields import Command
from odoo.tools.safe_eval import safe_eval

from .approval_workflow_mixin import (
    ENGINE_FIELDS, EXCLUSION_PARAMETER, KEY_MIXIN, MIXIN, MODULE, RAW_VIEW,
    _domain_field_names, approval_models, domain_paths, engine_field_names,
    is_approval_model, offer_models, status_fields,
)
from .approval_workflow_stage import DECIDED_BY, SEQUENCE_STEP

_logger = logging.getLogger(__name__)

# Documents named one by one in the message that refuses a deletion.
DOCUMENTS_LISTED = 5

# What a domain may hold besides its own conditions.
DOMAIN_OPERATORS = ('&', '|', '!')

# Approval levels, shared by the configuration lines and the recorded steps.
APPROVAL_LEVELS = [
    ('1', 'First'),
    ('2', 'Second'),
    ('3', 'Third'),
    ('4', 'Fourth'),
    ('5', 'Fifth'),
    ('6', 'Sixth'),
    ('7', 'Seventh'),
    ('8', 'Eighth'),
    ('9', 'Ninth'),
]

# A change to any of these says who approves a level, so documents already waiting on
# it have to be told again.
APPROVER_FIELDS = frozenset(('user_ids', 'job_id', 'approve_by', 'decided_by'))

# Words that say nothing about which status a button reaches, on either side of the
# match: the grammar of a status name, and the house style of an Odoo method name.
NOISE_WORDS = frozenset((
    'a', 'and', 'by', 'for', 'in', 'is', 'not', 'of', 'on', 'or', 'the', 'to', 'under',
    'with', 'state', 'status', 'order', 'action', 'button', 'do', 'open', 'view',
    'wizard', 'print', 'send',
))

# Shortest word that may decide a match. Below it, *end* would answer for *done*.
MATCH_LENGTH = 4

# How many statuses a model may have before its flow stops being seeded with all of
# them. A number about what a person can read, not about any particular model.
SEEDED_STATUS_LIMIT = 15

# What a view writes on a field it hides outright, rather than under a condition.
ALWAYS_HIDDEN = ('1', 'True', 'true')

# The condition this module adds to the bar it takes over, read back before judging.
# Which bar each model's form shows: a setting of the form's, not of one workflow's.
STATUS_BAR_PARAMETER = 'anansi_approval_workflow.status_bar'

OWN_CONDITION = 'approval_enabled'

# What reaches a status on a document type whose own status bar is clickable. A method
# of the engine's, so every document type given the engine offers it.
SET_STATUS = "action_approval_set_status"

# Seeding hints for document types the generic reading gets wrong: ones with several
# statuses named after approval, or a status order that is not the order of work.
# They steer the first draft of a flow only; a flow already drawn is never touched.
#   actions      which method really reaches a status (None: nothing presses into it)
#   gate_before  the status the approval stage is seeded in front of
#   send_back_to the status Send Back returns the document to
SEEDING_HINTS = {
    # Three statuses read as approval here — To Approve, Second Approval, Approved —
    # so matching on the name alone lands action_approve on the first of them.
    'hr.leave': {
        'actions': {'validate': 'action_approve',
                    'confirm': 'action_back_to_approval',
                    'validate1': None},
        'gate_before': 'validate',
        'send_back_to': 'confirm',
    },
    # Expense carries on into accounting and payment after it is approved, so the last
    # status anyone presses is a payment wizard rather than the approval itself.
    'hr.expense': {
        'gate_before': 'approved',
    },
    # Paid is where reconciliation leaves a payment rather than a step anybody presses,
    # so the last status reached by a button is not the one worth approving. Posting is:
    # that is what writes the journal entry and lets the money go.
    'account.payment': {
        'gate_before': 'in_process',
    },
}

# The vocabulary of abandonment: a status named after one of these is folded away, so
# an approval never holds a document back from it. Only ever a default.
EXIT_WORDS = ('cancel', 'refuse', 'reject', 'abandon', 'void', 'expire')

# What a change is noticed on where a workflow names nothing: who the document is with,
# what it comes to, what its lines are for, and when it falls due — terms are as much
# of the deal as the price. Only ever a default.
RECHECK_DOCUMENT_FIELDS = ('partner_id', 'amount_total', 'amount_untaxed',
                           'payment_term_id', 'invoice_payment_term_id')
RECHECK_LINE_FIELDS = ('product_id', 'product_uom_qty', 'product_qty', 'quantity',
                       'price_unit', 'price_subtotal')


class _Blank(list):
    """Stands in for a field the blank document has not got, so a leaf built from
    it is told apart from a False the domain itself was written with."""


def _widen(leaf):
    """A leaf built from a field the blank document has not got asks for nothing, so
    it is widened to "some". A False written into the domain means what it says."""
    if not (isinstance(leaf, (list, tuple)) and len(leaf) == 3):
        return leaf
    name, operator, value = leaf
    if not isinstance(value, _Blank):
        return leaf
    return (name, '!=', False) if operator in ('=', 'in') else (name, operator, False)


def _words(text):
    """The meaningful words of a method name or a status label, lowercased."""
    return [
        word for word in re.split(r'[^a-z0-9]+', (text or '').lower())
        if len(word) > 1 and word not in NOISE_WORDS
    ]


def _same_word(one, other):
    """Whether two words name the same thing — *confirm* and *confirmed* do."""
    short, long = sorted((one, other), key=len)
    return len(short) >= MATCH_LENGTH and long.startswith(short)


def _is_exit(value, label):
    """Whether a status is where a document goes when it is given up."""
    return any(
        _same_word(word, other)
        for word in EXIT_WORDS
        for other in _words('%s %s' % (value, label))
    )


def _parse(arch):
    """The arch of a view as a tree, whichever way the string was handed over."""
    return etree.fromstring(arch.encode() if isinstance(arch, str) else arch)


def _raw(model):
    """A model to ask for its form as its own modules wrote it, with no flow on it, so
    a reading of the model's header is never a reading of this module's own work."""
    return model.with_context(**{RAW_VIEW: True})


def _own_condition_removed(expression):
    """A node's `invisible` as the document type itself wrote it, with the condition
    this module added taken back out. What cannot be taken apart is left alone."""
    parts = [_unwrapped(part) for part in re.split(r'\bor\b', expression or '')]
    return ' or '.join(
        part for part in parts if part and part != OWN_CONDITION
    )


def _unwrapped(expression):
    """An expression with the brackets view inheritance wrapped it in taken off, so the
    `1` of a field the form hides outright comes back as `1` rather than `(1)`."""
    expression = (expression or '').strip()
    while expression.startswith('(') and expression.endswith(')'):
        expression = expression[1:-1].strip()
    return expression


def _button_shows(expression, values):
    """Whether a header button is offered while the document holds `values`. One whose
    condition cannot be read is taken to show, rather than to disappear."""
    if not expression:
        return True
    try:
        return not safe_eval(expression, dict(values))
    except Exception:
        return True


# The flow on the document's own form, grafted onto it as the form is rendered.
# Nothing here is ever written into an ir.ui.view.
HEADER_ARCH = """
<data>
    <field name="approval_enabled" invisible="1"/>
    <field name="approval_workflow_ref" invisible="1"/>
    <field name="user_approve_boolean" invisible="1"/>
    <field name="approval_native_actions" invisible="1"/>
    <field name="approva_state" invisible="1" readonly="1"/>
    <!-- Read by the condition every one of the flow's buttons carries, so it has to be
         on the form: a field a condition names and the arch does not carry is a field
         the web client never reads. -->
    <field name="approval_transition_ids" invisible="1"/>
    <!-- Read by the patched status control, which offers these in place of the list
         it was written with. Hidden, so a browser without the patch draws nothing. -->
    <field name="approval_status_options" invisible="1"/>
</data>
"""

# The class the web client draws a header button with. The screen says "Primary"
# rather than "btn-primary", so it can be set up without knowing Bootstrap.
BUTTON_CLASSES = {
    'primary': 'btn-primary',
    'secondary': 'btn-secondary',
    'danger': 'btn-danger',
}

# The flow's own bar, drawn only where it took the document's over: every stage, none
# behind a drop-down, because the flow parks documents on stages the model hides.
FLOW_BAR_ARCH = """
<data>
    <field name="approval_stage_id" widget="statusbar"
           options="{'clickable': 0}"
           domain="[('workflow_id', '=', approval_workflow_ref)]"
           invisible="not approval_enabled"/>
</data>
"""

# The approval in words as a badge, for a form keeping its own status control; no
# class="btn", so it sits with the status bar. Stood down where that control carries it.
DOCUMENT_STATUS_ARCH = """
<data>
    <field name="approval_status_label" nolabel="1" widget="badge"
           decoration-success="approva_state == 'approved'"
           decoration-warning="approva_state == 'pending'"
           decoration-info="approva_state not in ('approved', 'pending')"
           class="align-self-center me-2"
           invisible="not approval_enabled or approval_status_options or not approval_status_label"/>
</data>
"""

# What hides the document's own header button for an action the flow already offers
# here, so the same method is never on the form twice.
NATIVE_BUTTON_CONDITION = (
    "approval_native_actions and '%s' in approval_native_actions"
)


def _depends_on_the_record(model, domain):
    """Whether a field's `domain` narrows it per record: one written as a string
    naming a field of it. The quoted parts name the comodel, so only the rest is read."""
    if not isinstance(domain, str):
        return False
    unquoted = re.sub(r"'[^']*'|\"[^\"]*\"", ' ', domain)
    return any(word in model._fields for word in re.findall(r'\w+', unquoted))


def _domain_points_at(domain, field_name, res_id):
    """Whether `domain` pins `field_name` to the record `res_id`: the leaf a workflow
    keyed on one Project carries, however the domain was written around it."""
    for leaf in domain:
        if not isinstance(leaf, (list, tuple)) or len(leaf) != 3:
            continue
        name, operator, value = leaf
        if name != field_name:
            continue
        if operator in ('=', '==') and value == res_id:
            return True
        if operator == 'in' and res_id in (value if isinstance(value, (list, tuple)) else [value]):
            return True
    return False


def _also_invisible(node, condition):
    """Hide a node under `condition` as well as under whatever it already carries, both
    sides bracketed so an `or` on either side cannot swallow the other."""
    carried = (node.get('invisible') or '').strip()
    node.set(
        'invisible',
        '(%s) or (%s)' % (carried, condition) if carried else condition,
    )

# The fields this module puts in a header, read off the arches so the two cannot
# drift. Every arch, whichever of them a given form ends up carrying.
OWN_HEADER_FIELDS = frozenset(
    node.get('name')
    for arch in (HEADER_ARCH, FLOW_BAR_ARCH, DOCUMENT_STATUS_ARCH)
    for node in _parse(arch).iter('field') if node.get('name')
)


MAIN_FIELDS_ARCH = """
<data>
    <field name="approva_state" readonly="1" widget="badge"
           decoration-success="approva_state == 'approved'"
           decoration-warning="approva_state == 'pending'"
           decoration-info="approva_state not in ('approved', 'pending')"
           invisible="not approval_enabled and approva_state in [False, 'draft']"/>
</data>
"""

LEVELS_PAGE_ARCH = """
<data>
    <!-- Shown while there is anything to see: a document left by an archived workflow
         has no enabled flow, and hiding the page leaves it nowhere to be unstuck. -->
    <page name="approval_levels" string="Approval Levels"
          invisible="not approval_enabled and approva_state in [False, 'draft']">
        <button name="action_approval_reset" type="object" string="Clear Approval"
                class="btn-link text-danger float-end"
                groups="anansi_approval_workflow.group_approval_manager"
                invisible="approva_state in [False, 'draft']"
                confirm="Clear this approval? The document goes back to the start of its flow and has to be approved again. The steps already recorded are kept as history."/>
        <group>
            <group>
                <field name="approval_stage_id" readonly="1"/>
                <field name="approva_state" readonly="1"/>
            </group>
            <group>
                <field name="check_user" invisible="1"/>
                <field name="approval_user_ids" widget="many2many_tags"
                       readonly="approva_state == 'approved' or not check_user"/>
            </group>
        </group>
        <field name="approval_level_ids" readonly="1">
            <list edit="0" create="0" string="Approval Levels">
                <field name="stage_name" string="Stage"/>
                <field name="level"/>
                <field name="job_id" optional="hide"/>
                <field name="approved_user_id"/>
                <field name="approved_date"/>
                <field name="note"/>
                <field name="status" widget="badge"
                       decoration-success="status == 'approved'"
                       decoration-danger="status == 'rejected'"
                       decoration-warning="status == 'pending'"/>
                <field name="is_cancelled" optional="hide"/>
                <!-- An approval given by mistake is taken back here; deleting the step
                     sends the document back to the start of its flow. -->
                <button name="action_remove_entry" type="object" icon="fa-trash-o"
                        title="Remove this approval"
                        groups="anansi_approval_workflow.group_approval_manager"
                        confirm="Remove this approval? The document loses the clearance it was given and has to be approved again. Its own status is not rewound."/>
            </list>
        </field>
    </page>
</data>
"""


class ApprovalWorkflow(models.Model):
    """One approval workflow per document type: its stage flow and its buttons, drawn
    from the model's own statuses and the buttons its form really offers."""

    _name = 'approval.workflow'
    _description = 'Approval Workflow'
    _rec_name = 'name'

    # Not a SQL key: "one active workflow per document type per company" is something
    # a UNIQUE index cannot say, so _check_one_workflow_per_company reads it instead.

    name = fields.Char(
        string="Name", compute='_compute_name', store=True, readonly=False,
        help="Left empty, the document type names the workflow.",
    )
    model_name = fields.Selection(
        selection='_selection_model', string="Model", copy=False,
        index='btree_not_null',
        help="The Odoo model this workflow drives: every model this database has that "
             "can carry a flow, minus the system parameter %s."
             % EXCLUSION_PARAMETER,
    )
    unavailable_type = fields.Char(
        string="Unavailable Model", readonly=True, copy=False,
        index='btree_not_null',
        help="The model this workflow drove before the module that brought it was "
             "uninstalled. Installing that module again puts the model back.",
    )
    back_into_service = fields.Boolean(
        string="Back Into Service On Return", readonly=True, copy=False,
        help="Whether this workflow was in service when its model's module was "
             "uninstalled, and is therefore put back into service when it returns.",
    )
    model_label = fields.Char(
        string="Model Name", compute='_compute_model_label',
        help="What the model calls itself, for reading; model_name is the technical one.",
    )
    available_status_field_ids = fields.Many2many(
        'ir.model.fields', string="Possible Stage Fields",
        compute='_compute_available_status_field_ids',
        help="The fields of the chosen model that could carry a document through a "
             "flow: its own status, or a link to a model of stages.",
    )
    status_field_id = fields.Many2one(
        'ir.model.fields', string="Stage Field", ondelete='set null', copy=True,
        domain="[('id', 'in', available_status_field_ids)]",
        compute='_compute_status_field_id', store=True, readonly=False, precompute=True,
        help="The field of the model this flow's stages stand for, chosen rather than "
             "guessed. Left empty, the model's own form is read instead.",
    )
    status_field = fields.Char(
        string="Stage Field (technical)", compute='_compute_status_field', store=True,
        help="Technical name of the stage field, which is what the engine reads.",
    )
    applies_to_domain = fields.Char(
        string="Applies To", default='[]', copy=True,
        # The thresholds a document is gated on: who is paid attention to and from what
        # amount. The engine reads it elevated, so only the people who set it ever see it.
        groups='anansi_approval_workflow.group_approval_manager',
        help="Which documents of the model this workflow drives. Narrowed, another "
             "workflow drives the rest; the narrower one wins.",
    )
    available_recheck_field_ids = fields.Many2many(
        'ir.model.fields', string="Possible Re-approval Fields",
        compute='_compute_available_recheck_field_ids',
        help="The stored fields of the chosen model, which is where a change can be "
             "noticed at all.",
    )
    recheck_field_ids = fields.Many2many(
        'ir.model.fields', 'approval_workflow_recheck_field_rel',
        'workflow_id', 'field_id', string="Changes Needing Re-approval", copy=True,
        domain="[('id', 'in', available_recheck_field_ids)]",
        help="Fields that undo the approvals already given when they change, so the "
             "document has to be sent for approval again. Left empty, the document's "
             "partner, its lines and its total are watched. Applies To always counts.",
    )
    status_bar = fields.Selection(
        [('auto', "Whichever suits the document"),
         ('document', "The document's own status bar"),
         ('flow', "The flow's own stages")],
        string="Status Bar", compute='_compute_status_bar',
        inverse='_inverse_status_bar', readonly=False,
        help="Which status bar the document's form shows, so it never shows two.\n"
             "Left automatic, the document keeps its own wherever the flow's single "
             "list of stages could not stand in for it — a Task, whose stages belong "
             "to the project it is in — and the flow draws its own everywhere else.\n"
             "It is the form's setting, so every workflow over the same model shows "
             "and changes the same one.",
    )
    active = fields.Boolean(string="Active", default=True)
    company_id = fields.Many2one(
        'res.company', string="Company", index='btree_not_null',
        help="Company this workflow applies to. Left empty it applies to all of them; "
             "a company's own workflow wins over the empty one for its documents.",
    )
    approve_by = fields.Selection(
        [('job_position', 'Job Position'), ('user', 'Users')],
        string="Approve By", default='job_position', required=True,
        help="Default for the approval stages of this workflow; a stage may override it.",
    )
    decided_by = fields.Selection(
        DECIDED_BY, string="Decided By", default='any', required=True,
        help="How many of a level's approvers have to approve. Any One Approver clears "
             "the level on the first decision; Every Approver waits for each of them. "
             "Default for this workflow; a stage or a level may override it.",
    )
    after_approval = fields.Selection(
        [('manual', 'Manual Next Stage'), ('automatic', 'Automatic Next Stage')],
        string="After Approval", default='manual', required=True,
        help="Manual: after its final approval the document waits until somebody presses "
             "the next button. Automatic: the button chosen in Confirm With is pressed as "
             "soon as the final approval is given.",
    )
    email_notification = fields.Boolean(
        string="Email Notification",
        help="Also email whoever raised the document when it is sent back or finally "
             "approved. The Odoo notification is sent either way.",
    )
    confirm_transition_options = fields.Many2many(
        'approval.workflow.transition', relation='approval_workflow_confirm_option_rel',
        string="Buttons After Approval", compute='_compute_confirm_transition_options',
    )
    confirm_transition_id = fields.Many2one(
        'approval.workflow.transition', string="Confirm With", ondelete='set null',
        domain="[('id', 'in', confirm_transition_options)]",
        help="The button pressed automatically after the final approval, among the "
             "buttons that leave the stage the approval lands the document on.",
    )
    stage_ids = fields.One2many(
        'approval.workflow.stage', 'workflow_id', string="Stages", copy=True,
    )
    transition_ids = fields.One2many(
        'approval.workflow.transition', 'workflow_id', string="Buttons", copy=True,
    )
    approval_line_ids = fields.One2many(
        'approval.workflow.line', 'workflow_id', string="Approval Levels", copy=True,
    )
    stage_count = fields.Integer(
        string="Number of Stages", compute='_compute_counts',
    )
    approval_stage_count = fields.Integer(
        string="Number of Approval Stages", compute='_compute_counts',
    )
    flow_summary = fields.Char(
        string="Flow", compute='_compute_flow_summary',
        help="The configured flow read left to right.",
    )
    broken_action_count = fields.Integer(
        string="Wrong Model Actions", compute='_compute_broken_action_count',
        help="Buttons whose Model Action names something this document type has no "
             "method for. One of them is enough to stop the workflow being saved.",
    )
    placement_warning = fields.Char(
        string="Placement Warning", compute='_compute_placement_warning',
        help="Set when one of the approval stages is placed where this document type "
             "would walk past it on its own.",
    )
    default_button_preview = fields.Html(
        string="Default Buttons", compute='_compute_default_button_preview',
        help="The buttons the document type brings with it. They become real rows as "
             "soon as the workflow is saved.",
    )

    # --- The models this database has -------------------------------------
    @api.model
    def _excluded_models(self):
        """The models this database says are not documents anybody approves: names and
        `prefix.*` patterns in a system parameter, which is configuration, not code."""
        raw = self.env['ir.config_parameter'].sudo().get_param(EXCLUSION_PARAMETER, '')
        return tuple(name for name in re.split(r'[,\s]+', raw or '') if name)

    @api.model
    def _is_excluded(self, model_name):
        for pattern in self._excluded_models():
            if pattern.endswith('*'):
                if model_name.startswith(pattern[:-1]):
                    return True
            elif model_name == pattern:
                return True
        return False

    @api.model
    def _approval_models(self):
        """Every model that has the engine, or would be given it on the next load: the
        ones that look like documents plus the ones somebody has configured."""
        return sorted(
            name for name in approval_models(self.env.registry)
            if not self._is_excluded(name)
        )

    @api.model
    def _document_models(self):
        """Every model the Model drop-down offers: all of them this database has that
        can hold an approval at all, narrowed only by the database's own list."""
        return sorted(
            name for name in offer_models(self.env.registry)
            if not self._is_excluded(name)
        )

    @api.model
    def _model_apps(self):
        """The app each model is opened from, by the name on this database's own menus.
        The app with the most menus for it wins; this module's own are left out."""
        self.env['ir.ui.menu'].flush_model(['action', 'parent_path'])
        self.env.cr.execute("""
            SELECT action.res_model,
                   split_part(menu.parent_path, '/', 1)::int AS root,
                   count(*) AS menus
              FROM ir_ui_menu menu
              JOIN ir_act_window action
                ON menu.action = 'ir.actions.act_window,' || action.id
             WHERE action.res_model IS NOT NULL
               AND menu.parent_path IS NOT NULL
               AND menu.active
               AND menu.id NOT IN (
                   SELECT data.res_id FROM ir_model_data data
                    WHERE data.module = %s AND data.model = 'ir.ui.menu'
               )
             GROUP BY 1, 2
             ORDER BY 1, menus DESC, root
        """, (MODULE,))
        first = {}
        for model_name, root, _menus in self.env.cr.fetchall():
            first.setdefault(model_name, root)
        roots = self.env['ir.ui.menu'].sudo().browse(set(first.values())).exists()
        names = {menu.id: menu.name for menu in roots}
        return {
            model_name: names[root]
            for model_name, root in first.items() if names.get(root)
        }

    @api.model
    def _live_models(self):
        """The models this database really has, right now, as a label per name: app,
        description and technical name, since people know a model by any of the three."""
        apps = self._model_apps()
        labels = {}
        for name in self._document_models():
            description = self.env[name]._description
            app = apps.get(name)
            labels[name] = (
                '%s / %s (%s)' % (app, description, name)
                if app and app.casefold() not in description.casefold()
                else '%s (%s)' % (description, name)
            )
        return labels

    @api.model
    def _selection_model(self):
        """What the Model drop-down offers: the models this database has, plus any a
        workflow still carries, named as gone so the client can still draw them."""
        selection = self._live_models()
        # Read in SQL, so what the ORM is still holding has to be written down first.
        self.flush_model(['model_name'])
        self.env.cr.execute(
            "SELECT DISTINCT model_name FROM approval_workflow WHERE model_name IS NOT NULL",
        )
        for (value,) in self.env.cr.fetchall():
            if value not in selection:
                selection[value] = _("%s (no longer installed)", self._model_label_for(value))
        return sorted(selection.items(), key=lambda item: item[1])

    @api.model
    def _model_label_for(self, model_name):
        """What a stored model name reads as, even once the model itself has gone."""
        model = self.env.get(model_name)
        return model._description if model is not None else (model_name or '')

    @api.model
    @tools.ormcache('model_name', cache='templates')
    def _operation_field(self, model_name):
        """The field a model's own operations are told apart by, or False. Kept only to
        turn an operation a workflow used to be typed by into an Applies To domain."""
        model = self.env.get(model_name)
        if model is None:
            return False
        try:
            arch = _parse(model.get_view(view_type='search')['arch'])
        except Exception:
            return False
        grouped = set()
        for node in arch.iter('filter'):
            try:
                value = safe_eval(node.get('context') or '{}').get('group_by') or ()
            except Exception:
                continue
            grouped.update([value] if isinstance(value, str) else value)
        for name in sorted(grouped):
            field = model._fields.get(str(name).split(':')[0])
            if not field or field.type != 'many2one' or not field.store or not field.required:
                continue
            comodel = self.env.get(field.comodel_name)
            if comodel is not None and 'sequence_id' in comodel._fields:
                return field.name
        return False


    # --- Following the modules this database has ---------------------------
    @api.model
    def _sync_installed_types(self):
        """Put every workflow where the modules installed right now leave it: archived
        where its model has gone, restored where it is back. Returns the ones it moved."""
        live = self._live_models()
        workflows = self.sudo().with_context(active_test=False).search(
            ['|', ('model_name', '!=', False), ('unavailable_type', '!=', False)],
        )
        moved = self.browse()
        for workflow in workflows:
            if workflow.model_name and workflow.model_name not in live:
                _logger.info("%s: %s is gone; archiving the workflow %s",
                             MODULE, workflow.model_name, workflow.name)
                workflow.write({
                    'unavailable_type': workflow.model_name,
                    'back_into_service': workflow.active,
                    'model_name': False,
                    'active': False,
                })
                moved |= workflow
            elif workflow.unavailable_type and workflow.unavailable_type in live:
                values = {
                    'model_name': workflow.unavailable_type,
                    'unavailable_type': False,
                    'back_into_service': False,
                }
                # Back into service only if it was in service when its model went and
                # nothing else drives the same documents meanwhile.
                taken = self.search([
                    ('model_name', '=', workflow.unavailable_type),
                    ('id', '!=', workflow.id),
                    ('company_id', '=', workflow.company_id.id),
                    ('applies_to_domain', '=', workflow.applies_to_domain),
                ], limit=1) if workflow.back_into_service else self.browse()
                if workflow.back_into_service and not taken:
                    values['active'] = True
                    kept_back = ""
                elif taken:
                    kept_back = " (left archived: %s drives it now)" % taken.name
                else:
                    kept_back = " (left archived, as it already was)"
                _logger.info("%s: %s is back; restoring the workflow %s%s",
                             MODULE, workflow.unavailable_type, workflow.name, kept_back)
                workflow.write(values)
                moved |= workflow
        return moved

    @api.model
    def _set_aside_documents_that_have_gone(self):
        """Flag, never delete, the approval history of models this database has not
        loaded. Returns the number of steps it set aside."""
        records = self.env['approval.record'].sudo()
        records.flush_model(['res_model', 'orphan_state'])
        self.env.cr.execute(
            "SELECT DISTINCT res_model, orphan_state FROM approval_record "
            "WHERE res_model IS NOT NULL",
        )
        gone, back = set(), set()
        for model_name, orphan_state in self.env.cr.fetchall():
            if model_name in self.env:
                if orphan_state == 'missing':
                    back.add(model_name)
            elif not orphan_state:
                gone.add(model_name)
        count = 0
        if gone:
            rows = records.search([
                ('res_model', 'in', sorted(gone)), ('orphan_state', '=', False),
            ])
            count = len(rows)
            rows.write({'orphan_state': 'missing'})
            _logger.info(
                "%s: %d approval step(s) taken on %s are kept and set aside; this "
                "database has not loaded their model",
                MODULE, count, ', '.join(sorted(gone)),
            )
        if back:
            rows = records.search([
                ('res_model', 'in', sorted(back)), ('orphan_state', '=', 'missing'),
            ])
            rows.write({'orphan_state': False})
            _logger.info("%s: %d approval step(s) taken on %s are back in service",
                         MODULE, len(rows), ', '.join(sorted(back)))
        return count

    def _document_model(self):
        """The model this workflow drives, or None when the type is gone."""
        self.ensure_one()
        return self.env.get(self.model_name) if self.model_name else None

    def _pending_documents(self):
        """The documents this workflow still owes an approval, archived included.
        Superuser: whoever configures a flow need not be able to read them."""
        self.ensure_one()
        model = self._document_model()
        if (model is None or model._abstract or model._transient
                or 'approva_state' not in model._fields):
            return []
        documents = model.sudo().with_context(active_test=False).search(
            [('approva_state', '=', 'pending')],
        )
        return documents.filtered(lambda document: document.approval_workflow_id == self)

    def _pending_positions(self):
        """Each document still waiting for an approval, the stage it stands on, and
        everything it can still reach from there by pressing the flow's buttons."""
        self.ensure_one()
        for document in self._pending_documents():
            standing = document.approval_stage_id
            if standing:
                yield document, standing, standing._onward_stages()

    @api.model
    def _deletion_refusal(self, subject, waiting, consequence):
        """The refusal to delete something a pending document has still to walk through,
        naming the documents so the reader can go and finish them."""
        listed = '\n'.join(
            _("- %(document)s, waiting on %(stage)s",
              document=document.display_name, stage=standing.name)
            for document, standing in waiting[:DOCUMENTS_LISTED]
        )
        if len(waiting) > DOCUMENTS_LISTED:
            listed += _("\n- and %s more", len(waiting) - DOCUMENTS_LISTED)
        return ValidationError(_(
            "%(subject)s cannot be deleted: %(count)s document(s) are still waiting for "
            "an approval and have to pass through it to finish.\n\n%(listed)s\n\n"
            "%(consequence)s Approve them, send them back, or clear their approval "
            "first.",
            subject=subject, count=len(waiting), listed=listed, consequence=consequence,
        ))

    def _own_status_field(self):
        """The field this workflow reads its statuses from, saved or not: its own Stage
        Field first, since _model_status_field only sees the flows already saved."""
        self.ensure_one()
        if not self.model_name:
            return False
        return self._status_field_for(self.model_name, self.status_field)

    # --- What the model's own form offers ----------------------------------
    @api.model
    @tools.ormcache('model_name', cache='templates')
    def _header_fields(self, model_name):
        """The fields the header of the model's own form carries, in its own order, as
        ((name, shown), ...) where shown is False for one hidden outright."""
        model = self.env.get(model_name)
        try:
            arch = _parse(_raw(model).get_view(view_type='form')['arch'])
        except Exception:
            return ()
        return tuple(
            (node.get('name'),
             _own_condition_removed(node.get('invisible')) not in ALWAYS_HIDDEN)
            for header in arch.iter('header')
            for node in header.iter('field') if node.get('name')
        )

    @api.model
    def _status_field_for(self, model_name, field_name=None):
        """The field a reading of `model_name`'s statuses is to be made with: the one
        the caller names, else the one the model as a whole runs on."""
        model = self.env.get(model_name)
        if model is None:
            return False
        if field_name and field_name in model._fields:
            return field_name
        field = self._model_status_field(model_name)
        return field if field and field in model._fields else False

    @api.model
    @tools.ormcache('model_name')
    def _model_status_field(self, model_name):
        """The field the flows configured for `model_name` actually run on: the one
        somebody chose, failing that the one the model's own form shows."""
        configured = self.sudo().with_context(active_test=False).search([
            ('model_name', '=', model_name), ('status_field', '!=', False),
        ], limit=1)
        if configured and configured.status_field in self.env[model_name]._fields:
            return configured.status_field
        return self._status_field(model_name)

    @api.model
    @tools.ormcache('model_name', cache='templates')
    def _status_field(self, model_name):
        """The field `model_name`'s own form says it keeps its status in: whatever its
        header really shows, falling back on `state`. The guess, not the answer."""
        model = self.env.get(model_name)
        if model is None:
            return False
        candidates = status_fields(self.env.registry, model._fields.values())
        header = [
            (name, shown) for name, shown in self._header_fields(model_name)
            if name in candidates
        ]
        shown = [name for name, on_show in header if on_show]
        if shown:
            return 'state' if 'state' in shown else shown[0]
        if 'state' in candidates:
            return 'state'
        # Nothing on show and no `state`: a status the header carries hidden is still
        # a better answer than no flow at all.
        return header[0][0] if header else False

    @api.model
    def _status_is_derived(self, model_name, field_name=None):
        """Whether `model_name` works its status out rather than being put into it.
        Worked out and not writable, read off the field rather than a list of names."""
        model = self.env.get(model_name)
        field = self._status_field_for(model_name, field_name)
        if not field:
            return False
        status = model._fields[field]
        return bool(status.compute and status.store and status.readonly)

    @api.model
    def _status_entries(self, model_name, field_name=None, pinned=None):
        """Every status of `model_name`: ((key, label, folded, as_written), ...), one
        entry per name rather than per record, and read live rather than cached."""
        model = self.env.get(model_name)
        field = self._status_field_for(model_name, field_name)
        if not field:
            return ()
        if model._fields[field].type != 'many2one':
            on_the_bar = self._status_bar(model_name, field)[0]
            return tuple(
                (value, label,
                 _is_exit(value, label) or bool(on_the_bar and value not in on_the_bar),
                 value)
                for value, label in model._fields[field]._description_selection(self.env)
            )
        comodel = self.env[model._fields[field].comodel_name].sudo()
        stages = comodel.search(
            self._reachable_status_domain(model_name, field, pinned))
        folded = 'fold' in stages._fields
        copies = {}
        for stage in stages:
            key = self._stage_key(stage.display_name)
            if key:
                copies.setdefault(key, []).append(stage)
        entries = []
        # Insertion order, so the statuses come out in the stage model's own.
        for key, found in copies.items():
            # The first copy speaks for the rest, and what it says about folding is
            # what every container says about the stages Odoo creates there.
            stage = found[0]
            entries.append((
                key, stage.display_name,
                bool(folded and stage.fold) or _is_exit('', stage.display_name),
                stage.id,
            ))
        return tuple(entries)

    @api.model
    def _reachable_status_domain(self, model_name, field_name, pinned=None):
        """Which records of a stage model a document could really hold, from the field's own
        domain. `pinned` carries what Applies To fixes, so a one-project flow gets its stages."""
        model = self.env[model_name]
        field = model._fields[field_name]
        domain = field.domain
        if callable(domain):
            try:
                domain = domain(model)
            except Exception:
                return []
        if isinstance(domain, str):
            blank = model.new(dict(pinned or {}))
            names = set(re.findall(r'[A-Za-z_]\w*', domain)) & set(model._fields)
            values = {}
            for name in names:
                try:
                    value = blank[name]
                except Exception:
                    continue
                value = (
                    (value.id if model._fields[name].type == 'many2one' else value.ids)
                    if isinstance(value, models.BaseModel) else value
                )
                values[name] = value if value else _Blank()
            try:
                domain = safe_eval(domain, dict(values, uid=self.env.uid))
            except Exception:
                return []
            domain = [_widen(leaf) for leaf in (domain or [])]
        domain = list(domain or [])
        # A domain that leaves out every record is not narrowing the statuses down, it
        # is reading the model wrongly; the model's own stages answer better than none.
        comodel = self.env.get(getattr(field, 'comodel_name', None))
        if domain and comodel is not None:
            comodel = comodel.sudo()
            if not comodel.search_count(domain, limit=1) and comodel.search_count([], limit=1):
                _logger.info(
                    "%s: the domain of %s.%s reaches no %s at all in this database (%s); "
                    "every status of the model is offered instead",
                    MODULE, model_name, field_name, field.comodel_name, domain,
                )
                return []
        return domain

    @api.model
    def _status_values(self, model_name, field_name=None, pinned=None):
        """The statuses of `model_name`, in the model's own order, as
        ((key, label, folded), ...) — _status_entries without the value it holds."""
        return tuple(
            entry[:3] for entry in self._status_entries(model_name, field_name, pinned)
        )

    @api.model
    @tools.ormcache('model_name', 'field_name', cache='templates')
    def _status_bar(self, model_name, field_name=None):
        """What the model's own status bar says about itself, as (the statuses it shows,
        whether one is reached by picking it). Empty means it shows them all."""
        field = self._status_field_for(model_name, field_name)
        try:
            arch = _parse(_raw(self.env[model_name]).get_view(view_type='form')['arch'])
        except Exception:
            return frozenset(), False
        shown, clickable = set(), False
        for node in arch.xpath("//header//field[@name='%s']" % field) if field else ():
            shown.update((node.get('statusbar_visible') or '').split(','))
            try:
                options = safe_eval(node.get('options') or '{}')
            except Exception:
                options = {}
            clickable = clickable or bool(
                options.get('clickable') and node.get('readonly') not in ('1', 'True'),
            )
        shown.discard('')
        return frozenset(shown), clickable

    @api.model
    @tools.ormcache('model_name', cache='templates')
    def _own_bars(self, model_name):
        """The fields the model's own header really draws a status bar on. This module's own
        fields are left out, so a form already carrying the flow answers the same."""
        try:
            arch = _parse(_raw(self.env[model_name]).get_view(view_type='form')['arch'])
        except Exception:
            return frozenset()
        return frozenset(
            node.get('name')
            for header in arch.iter('header') for node in header.iter('field')
            if node.get('name') and node.get('name') not in OWN_HEADER_FIELDS
            and 'statusbar' in (node.get('widget') or '')
            and _own_condition_removed(node.get('invisible')) not in ALWAYS_HIDDEN
        )

    @api.model
    def _status_is_pickable(self, model_name, field_name=None):
        """Whether a document is simply put into a status rather than reaching it by one of
        its own buttons: a status field the model itself leaves writable."""
        model = self.env.get(model_name)
        field = self._status_field_for(model_name, field_name)
        if model is None or not field:
            return False
        status = model._fields[field]
        return bool(getattr(status, 'store', True) and not status.readonly)

    @api.model
    def _status_clickable(self, model_name, field_name=None):
        """Whether a status of `model_name` is reached by picking it on its own bar,
        which is how such a document type is carried through its stages."""
        return self._status_bar(model_name, field_name)[1]

    @api.model
    @tools.ormcache('model_name', 'field_name', cache='templates')
    def _document_buttons(self, model_name, field_name=None):
        """The buttons in the header of the model's form, and where each one shows, as
        ((method, label, (states it shows in, ...)), ...)."""
        model = self.env.get(model_name)
        field = self._status_field_for(model_name, field_name)
        if not field:
            return ()
        try:
            arch = _parse(_raw(model).get_view(view_type='form')['arch'])
        except Exception:
            _logger.warning("%s: cannot read the form of %s", self._name, model_name)
            return ()
        statuses = self._status_entries(model_name, field)
        blank = dict.fromkeys(model._fields, False)
        engine = type(self.env[MIXIN])
        buttons, seen = [], set()
        for header in arch.iter('header'):
            for node in header.iter('button'):
                method = node.get('name')
                if (not method or method in seen or method.startswith('_')
                        or node.get('type') not in (None, 'object')
                        or not hasattr(model, method)
                        # This module's own buttons, by the method rather than its
                        # name, so a model with an Approve of its own keeps it.
                        or getattr(type(model), method) is getattr(engine, method, None)):
                    continue
                seen.add(method)
                buttons.append((
                    method, node.get('string') or method,
                    # Asked with the value the field really holds, and answered with
                    # the key the flow writes the status down as.
                    tuple(key for key, _label, _fold, written in statuses
                          if _button_shows(node.get('invisible'), dict(
                              blank, **{field: written},
                          ))),
                ))
        return tuple(buttons)

    @api.model
    def _document_side_states(self, model_name, field_name=None):
        """The statuses of `model_name` that are not steps of its flow: the ones its own
        bar folds away or keeps off itself, and the ones named after abandonment."""
        return frozenset(
            value for value, _label, fold in self._status_values(model_name, field_name)
            if fold
        )

    @api.model
    def _document_state_actions(self, model_name, field_name=None):
        """Which button moves a document into which of its own statuses, worked out from
        the model's own form: by name, then by where the button stops being offered."""
        field = self._status_field_for(model_name, field_name)
        statuses = self._status_values(model_name, field)
        if not statuses:
            return {}
        model = self.env[model_name]
        if (model._fields[field].type == 'many2one'
                and self._status_clickable(model_name, field)):
            return {value: SET_STATUS for value, _label, _fold in statuses}
        states = [value for value, _label, _fold in statuses]
        labels = {value: label for value, label, _fold in statuses}
        position = {value: number for number, value in enumerate(states)}
        buttons = self._document_buttons(model_name, field)
        actions, pending = {}, []
        for method, _label, visible in buttons:
            words = _words(method)
            match = next((
                value for value in states
                # Still offered there means the button acts on that status rather than
                # reaching it, so the name counts for nothing and the next reading answers.
                if value not in actions and value not in visible
                and any(_same_word(word, other)
                        for word in words
                        for other in _words('%s %s' % (value, labels.get(value, ''))))
            ), None)
            if match:
                actions[match] = method
            else:
                pending.append((method, visible))
        side = self._document_side_states(model_name, field)
        for method, visible in pending:
            if not visible:
                continue
            for value in states[max(position[item] for item in visible) + 1:]:
                # Never a status the flow steps over, which would put a document one
                # step short of where it was going.
                if value not in actions and value not in visible and value not in side:
                    actions[value] = method
                    break
        if (self._status_clickable(model_name, field)
                or self._status_is_pickable(model_name, field)):
            # A status nothing reaches by being pressed, on a field the document leaves
            # writable: the flow puts the document there itself.
            for value in states:
                actions.setdefault(value, SET_STATUS)
        # Last word to the hints, and only for a status the model really has.
        for value, method in SEEDING_HINTS.get(model_name, {}).get('actions', {}).items():
            if value not in position:
                continue
            if method and hasattr(model, method):
                actions[value] = method
            elif not method:
                actions.pop(value, None)
        return actions

    @api.model
    def _native_action_labels(self, model_name, field_name=None):
        """What the model's own header calls each of its actions, read from its form so
        a document type says what its own buttons are called."""
        return {
            method: label
            for method, label, _visible in self._document_buttons(model_name, field_name)
        }

    @api.model
    def _native_action_selection(self, model_name=None, field_name=None):
        """Every action the document types offer, with who offers it, read from their
        own forms. Narrowed to one model where the caller says which."""
        owners = {}
        for name in [model_name] if model_name else self._document_models():
            model = self.env.get(name)
            if model is None:
                continue
            field = field_name if name == model_name else None
            for method, _label, _visible in self._document_buttons(name, field):
                owners.setdefault(method, set()).add(model._description)
            if (self._status_clickable(name, field)
                    or self._status_is_pickable(name, field)):
                owners.setdefault(SET_STATUS, set()).add(model._description)
        return sorted(
            (method, "%s (%s)" % (method, ', '.join(sorted(names))))
            for method, names in owners.items()
        )

    # --- Compute -----------------------------------------------------------
    @api.depends('model_name')
    def _compute_name(self):
        for workflow in self:
            if not workflow.name:
                workflow.name = self._model_label_for(workflow.model_name) or False

    @api.depends('model_name')
    def _compute_model_label(self):
        for workflow in self:
            workflow.model_label = self._model_label_for(workflow.model_name) or False

    @api.depends('model_name')
    def _compute_available_status_field_ids(self):
        """The fields of the chosen model a flow could run on, asked of the model and
        never of its form, which is the whole point of choosing."""
        field_model = self.env['ir.model.fields'].sudo()
        cache = {}
        for workflow in self:
            name = workflow.model_name
            if not name or name not in self.env:
                workflow.available_status_field_ids = [Command.clear()]
                continue
            if name not in cache:
                candidates = status_fields(
                    self.env.registry, self.env[name]._fields.values(),
                )
                cache[name] = field_model.search([
                    ('model', '=', name), ('name', 'in', candidates),
                ]).ids
            workflow.available_status_field_ids = [Command.set(cache[name])]

    @api.depends('model_name')
    def _compute_status_field_id(self):
        """Offer the field the model's own form points at, and let it be changed: a
        default rather than a rule, so a workflow left alone behaves as it always did."""
        field_model = self.env['ir.model.fields'].sudo()
        for workflow in self:
            name = workflow.model_name
            if not name or name not in self.env:
                workflow.status_field_id = False
                continue
            available = workflow.available_status_field_ids
            if workflow.status_field_id and workflow.status_field_id in available:
                continue
            detected = self._status_field(name)
            workflow.status_field_id = available.filtered(
                lambda field: field.name == detected,
            )[:1] or field_model.browse()

    @api.depends('status_field_id')
    def _compute_status_field(self):
        for workflow in self:
            workflow.status_field = workflow.status_field_id.name or False

    @api.depends('stage_ids', 'stage_ids.is_approval')
    def _compute_counts(self):
        for workflow in self:
            workflow.stage_count = len(workflow.stage_ids)
            workflow.approval_stage_count = len(
                workflow.stage_ids.filtered('is_approval'),
            )

    @api.depends('model_name', 'status_field', 'unavailable_type',
                 'stage_ids.is_approval', 'stage_ids.sequence',
                 'stage_ids.native_method', 'stage_ids.fold')
    def _compute_placement_warning(self):
        for workflow in self:
            warnings = [
                message for message in (
                    stage._placement_warning()
                    for stage in workflow.stage_ids.filtered('is_approval')
                ) if message
            ]
            # A flow with no stages saves without complaint and then gates nothing,
            # which is only ever a mistake worth saying out loud.
            if workflow.model_name and not workflow.unavailable_type \
                    and not workflow.stage_ids:
                warnings.insert(0, _(
                    "No statuses were found for %(model)s, so this workflow has no "
                    "stages and holds no document back. Open the Stages page and press "
                    "Load Default Stages & Buttons, or add the stages by hand.",
                    model=workflow.model_label or workflow.model_name,
                ))
            workflow.placement_warning = '\n\n'.join(warnings) or False

    @api.depends('transition_ids.native_method', 'model_name')
    def _compute_broken_action_count(self):
        for workflow in self:
            workflow.broken_action_count = len(workflow._broken_action_transitions())

    @api.depends('model_name', 'stage_ids', 'stage_ids.sequence', 'transition_ids')
    def _compute_default_button_preview(self):
        """The default buttons, drawn as they will be created, for an unsaved flow."""
        for workflow in self:
            stages = workflow.stage_ids.sorted('sequence')
            wanted = (workflow._native_transition_values(stages)
                      if workflow.model_name else [])
            if not wanted or workflow.transition_ids:
                workflow.default_button_preview = False
                continue
            by_id = {stage.id: stage for stage in stages}
            workflow.default_button_preview = Markup("<ul class='mb-0'>%s</ul>") % Markup(
                ''.join(Markup(
                    "<li><b>%s</b> on <b>%s</b> → <b>%s</b>%s</li>"
                ) % (
                    values['name'],
                    by_id[values['stage_id']].name,
                    by_id[values['next_stage_id']].name,
                    Markup("<span class='text-muted'> (%s)</span>")
                    % values['native_method'] if values.get('native_method') else '',
                ) for values in wanted),
            )

    @api.depends('stage_ids', 'stage_ids.name', 'stage_ids.sequence')
    def _compute_flow_summary(self):
        for workflow in self:
            workflow.flow_summary = ' → '.join(
                workflow.stage_ids.sorted('sequence').mapped('name'),
            ) or False

    # --- Constraints ---------------------------------------------------------
    @api.depends('transition_ids.trigger', 'transition_ids.stage_id',
                 'transition_ids.next_stage_id', 'transition_ids.next_stage_id.fold')
    def _compute_confirm_transition_options(self):
        """The buttons carrying a document on from where an Approve button lands it. One that
        gives the document up instead — folded away, or a way out by name — is never offered:
        approving is not a reason to cancel, and the only option on offer is pre-selected."""
        for workflow in self:
            transitions = workflow.transition_ids
            landing = transitions.filtered(lambda item: item.trigger == 'approve').next_stage_id
            workflow.confirm_transition_options = transitions.filtered(
                lambda item: item.trigger == 'manual' and item.stage_id in landing
                and not item.next_stage_id.fold
                and not item.next_stage_id._is_abandonment(),
            )

    @api.onchange('after_approval')
    def _onchange_after_approval(self):
        if (self.after_approval == 'automatic' and not self.confirm_transition_id
                and len(self.confirm_transition_options) == 1):
            self.confirm_transition_id = self.confirm_transition_options

    @api.constrains('approve_by')
    def _check_levels_still_name_somebody(self):
        """The levels resolve Approve By through the workflow, and a constraint does not
        follow a relation: changing it here has to re-check them itself."""
        self.approval_line_ids._check_the_level_names_somebody()
        self.approval_line_ids._check_person_once_per_stage()

    @api.constrains('after_approval', 'confirm_transition_id')
    def _check_confirm_with(self):
        for workflow in self:
            if workflow.after_approval != 'automatic':
                continue
            button = workflow.confirm_transition_id
            if not button and not workflow.confirm_transition_options:
                raise ValidationError(_(
                    "%s has nothing to press after its final approval: no button "
                    "carries the document on from the stage the Approve button lands "
                    "it on. Give that stage a button leading forward, or leave After "
                    "Approval on Manual Next Stage.", workflow.display_name,
                ))
            if not button:
                raise ValidationError(_(
                    "Automatic Next Stage needs a button in Confirm With: the one to "
                    "press once %s is fully approved.", workflow.display_name,
                ))
            if button not in workflow.confirm_transition_options:
                raise ValidationError(_(
                    "%(button)s cannot be pressed after approval in %(workflow)s: Confirm "
                    "With has to be a button leaving the stage the Approve button lands "
                    "the document on.",
                    button=button.display_name, workflow=workflow.display_name,
                ))

    def _applies_to_fault(self, model_name, path):
        """What is wrong with the field path ``path`` on ``model_name``, said in a line,
        or None where the whole path resolves."""
        model = model_name
        names = path.split('.')
        for position, name in enumerate(names):
            fields_of = self.env[model]._fields
            field = fields_of.get(name)
            if field is None:
                close = difflib.get_close_matches(name, fields_of, 3, 0.7)
                return _(
                    "%(model)s has no field %(name)s.%(hint)s",
                    model=self._model_label_for(model), name=name,
                    hint=(_(" Did you mean %s?", ', '.join(close)) if close else ''),
                )
            if position == len(names) - 1:
                return None
            if not field.comodel_name or field.comodel_name not in self.env:
                # More path than there is anything to follow: a plain value has no
                # fields of its own to go on to.
                return _(
                    "%(name)s on %(model)s is not a link to another record, so there "
                    "is no %(rest)s to read on it.",
                    name=name, model=self._model_label_for(model),
                    rest='.'.join(names[position + 1:]),
                )
            model = field.comodel_name
        return None

    def _applies_to_leaves(self, value):
        """``value`` as a domain's own conditions and operators, or None where it is not one.
        Anything else reads as no conditions, which is a workflow over every document."""
        if not isinstance(value, (list, tuple)):
            return None
        for item in value:
            if isinstance(item, str):
                if item not in DOMAIN_OPERATORS:
                    return None
            elif not (isinstance(item, (list, tuple)) and len(item) == 3
                      and isinstance(item[0], str)):
                return None
        return list(value)

    @api.constrains('model_name', 'applies_to_domain')
    def _check_applies_to_domain(self):
        """Applies To has to name fields the model really has: one that cannot be read drives
        no document at all, so the approval is switched off and nothing says so."""
        for workflow in self:
            raw = (workflow.applies_to_domain or '').strip()
            model_name = workflow.model_name
            if not raw or not model_name or model_name not in self.env:
                continue
            try:
                leaves = self._applies_to_leaves(safe_eval(raw))
            except Exception:
                leaves = None
            if leaves is None:
                raise ValidationError(_(
                    "The Applies To of %(workflow)s is not a list of conditions:\n"
                    "%(domain)s\n"
                    "Write it like [('amount_total', '>=', 1000)].",
                    workflow=workflow.display_name, domain=raw,
                ))
            paths = domain_paths(leaves)
            for path in paths:
                fault = self._applies_to_fault(model_name, path)
                if not fault:
                    continue
                raise ValidationError(_(
                    "The Applies To of %(workflow)s asks for %(path)s. %(fault)s\n"
                    "A condition on a field that is not there matches nothing, so the "
                    "workflow would drive no document at all and every one of them "
                    "would go through unapproved.",
                    workflow=workflow.display_name, path=path, fault=fault,
                ))

    @api.constrains('model_name', 'company_id', 'active', 'applies_to_domain')
    def _check_one_workflow_per_company(self):
        """One active workflow per set of documents per company: what is refused is two
        that cover the same model, company and domain, where nothing says which drives."""
        for workflow in self:
            if not workflow.active or not workflow.model_name:
                continue
            twin = self.search([
                ('model_name', '=', workflow.model_name),
                ('id', '!=', workflow.id),
                ('company_id', '=', workflow.company_id.id),
                ('applies_to_domain', '=', workflow.applies_to_domain),
            ], limit=1)
            if twin:
                # Named by id as well: a workflow takes its name from its model, so
                # the two read alike and the message looks like it is about this one.
                raise ValidationError(_(
                    "%(model)s is already driven for %(company)s by the workflow "
                    "%(other)s (#%(id)s), over the same documents.\n"
                    "Open that one and change it, archive it, give the two of them "
                    "different companies, or narrow Applies To so each covers its own "
                    "documents.",
                    model=self._model_label_for(workflow.model_name),
                    company=workflow.company_id.display_name or _("every company"),
                    other=twin.name, id=twin.id,
                ))

    @api.constrains('model_name', 'status_field_id', 'active')
    def _check_one_status_field_per_model(self):
        """Every flow over one model has to agree on where that model keeps its status,
        because the engine watches one field per model, not one per workflow."""
        for workflow in self:
            if not workflow.model_name or not workflow.status_field:
                continue
            twin = self.with_context(active_test=False).search([
                ('model_name', '=', workflow.model_name),
                ('id', '!=', workflow.id),
                ('status_field', '!=', False),
                ('status_field', '!=', workflow.status_field),
            ], limit=1)
            if twin:
                raise ValidationError(_(
                    "%(other)s already runs %(model)s on %(theirs)s, and this one "
                    "would run it on %(ours)s.\n"
                    "Every workflow over one model has to use the same stage field: "
                    "the approval watches that field as documents move, and a second "
                    "field would go unwatched. Change one of them.",
                    other=twin.name, model=self._model_label_for(workflow.model_name),
                    theirs=twin.status_field, ours=workflow.status_field,
                ))

    # --- Which documents the workflow drives ---------------------------------
    @api.model
    def _get_active_workflow(self, model_name, company=None):
        """A workflow over `model_name` in `company`, for callers with no document: the
        one that covers all of them, else the first of the narrower ones."""
        if not model_name:
            return self.browse()
        company = company if company is not None else self.env.company
        found = self.browse(self._workflow_ids_for(model_name, company.id))
        return found.filtered(lambda workflow: not workflow._applies_to())[:1] or found[:1]

    @api.model
    def _workflow_for(self, document):
        """The workflow driving `document`: the narrowest one that matches it, with the
        domain matched in memory against the document already in hand."""
        document.ensure_one()
        company = document.company_id if 'company_id' in document._fields else self.env.company
        candidates = self._workflow_ids_for(document._name, company.id)
        # sudo: matched on the document, not the reader. Applies To may name a field only
        # some roles may read, and raising there would leave the document ungoverned.
        subject = document.sudo()
        for workflow in self.browse(candidates):
            domain = workflow._applies_to()
            if not domain:
                return workflow
            try:
                if subject.filtered_domain(domain):
                    return workflow
            except Exception:
                _logger.warning(
                    "%s: the Applies To of the workflow %s cannot be read against %s "
                    "and is being ignored: %s",
                    MODULE, workflow.name, document._name,
                    workflow.sudo().applies_to_domain,
                )
        return self.browse()

    @api.model
    def _status_bar_setting(self):
        """What each model's form was told to show. Kept in a system parameter: a model may
        have several workflows and the form is one."""
        raw = self.env['ir.config_parameter'].sudo().get_param(STATUS_BAR_PARAMETER)
        try:
            setting = json.loads(raw or '{}')
        except Exception:
            _logger.warning(
                "%s: %s does not read as a setting and is being ignored: %r",
                MODULE, STATUS_BAR_PARAMETER, raw,
            )
            return {}
        return setting if isinstance(setting, dict) else {}

    @api.depends('model_name')
    def _compute_status_bar(self):
        setting = self._status_bar_setting()
        for workflow in self:
            said = setting.get(workflow.model_name)
            workflow.status_bar = said if said in ('document', 'flow') else 'auto'

    def _inverse_status_bar(self):
        """Write the form's setting for the model, and let the forms be drawn again."""
        setting = dict(self._status_bar_setting())
        for workflow in self:
            if not workflow.model_name:
                continue
            if workflow.status_bar in ('document', 'flow'):
                setting[workflow.model_name] = workflow.status_bar
            else:
                setting.pop(workflow.model_name, None)
        self.env['ir.config_parameter'].sudo().set_param(
            STATUS_BAR_PARAMETER, json.dumps(setting),
        )
        self.env.registry.clear_cache('templates')

    @api.model
    @tools.ormcache('key_model', cache='templates')
    def _keys_anything(self, key_model):
        """Whether any workflow keys its documents on records of `key_model`, so a form
        of it is worth drawing the button on."""
        return bool(self._keying_fields(key_model))

    @api.model
    @tools.ormcache('key_model', cache='templates')
    def _keying_fields(self, key_model):
        """Every (document model, field) whose link to `key_model` some Applies To is read
        against. What a Task's workflow is chosen by, without either model being named."""
        found = []
        for workflow in self.sudo().with_context(active_test=False).search(
                [('model_name', '!=', False)]):
            model = self.env.get(workflow.model_name)
            if model is None:
                continue
            named = _domain_field_names(workflow.applies_to_domain)
            for name in sorted(named):
                field = model._fields.get(name)
                if (field is not None and field.type == 'many2one'
                        and field.comodel_name == key_model
                        and (workflow.model_name, name) not in found):
                    found.append((workflow.model_name, name))
        return tuple(found)

    @api.model
    def _workflows_keyed_on(self, record):
        """Every workflow whose Applies To names `record` itself: the workflows driving
        the documents that point at it."""
        record.ensure_one()
        if not record.id:
            return self.browse()
        keys = dict(self._keying_fields(record._name))
        if not keys:
            return self.browse()
        found = self.browse()
        for workflow in self.sudo().with_context(active_test=False).search(
                [('model_name', 'in', list(keys))]):
            name = keys.get(workflow.model_name)
            if name and _domain_points_at(workflow._applies_to(), name, record.id):
                found |= workflow
        return found

    @api.model
    def _action_keyed_on(self, record):
        """The window on the workflows configured for the documents pointing at `record`,
        prefilled where the link leaves no doubt."""
        found = self._workflows_keyed_on(record)
        context = dict(self.env.context)
        keys = self._keying_fields(record._name)
        if len(keys) == 1:
            model_name, field_name = keys[0]
            context.update(
                default_model_name=model_name,
                default_applies_to_domain="[('%s', '=', %d)]" % (field_name, record.id),
            )
        return {
            'name': _("Approval Workflows"),
            'type': 'ir.actions.act_window',
            'res_model': 'approval.workflow',
            'view_mode': 'list,form',
            'domain': [('id', 'in', found.ids)],
            'context': context,
        }

    def _pinned_values(self):
        """What this workflow's Applies To pins its documents to, as {field: value}. Read from
        the same Applies To that chooses the workflow, so stages and documents agree."""
        self.ensure_one()
        return self._pinned_from(self.model_name, self._applies_to())

    @api.model
    def _pinned_from(self, model_name, domain):
        """The {field: value} a domain pins: its equality leaves naming a field of the model.
        Any other leaf narrows the documents without saying which status list they have."""
        model = self.env.get(model_name) if model_name else None
        if model is None:
            return {}
        pinned = {}
        for leaf in domain or []:
            if not isinstance(leaf, (list, tuple)) or len(leaf) != 3:
                continue
            name, operator, value = leaf
            if name not in model._fields or value in (False, None, []):
                continue
            if operator in ('=', '=='):
                pinned[name] = value
            elif operator == 'in' and isinstance(value, (list, tuple)) and len(value) == 1:
                pinned[name] = value[0]
        return pinned

    @api.model
    def _status_values_for_screen(self, model_name, field_name=None):
        """The statuses to offer on the screen a stage is edited on. The workflow is often
        unsaved, so the domain travels in the context rather than being read back."""
        domain = []
        raw = self.env.context.get('awf_applies_to')
        if raw:
            try:
                domain = safe_eval(raw) if isinstance(raw, str) else list(raw)
            except Exception:
                domain = []
        return self._status_values(
            model_name, field_name, self._pinned_from(model_name, domain),
        )

    def _applies_to(self):
        """This workflow's Applies To as a domain, empty where it covers everything. Read as
        the engine: which documents a workflow drives is settled the same for every reader,
        and the thresholds themselves are the approval administrators' business."""
        self.ensure_one()
        try:
            domain = safe_eval(self.sudo().applies_to_domain or '[]')
        except Exception:
            return []
        return list(domain or [])

    # --- What a change is noticed on ------------------------------------
    @api.depends('model_name')
    def _compute_available_recheck_field_ids(self):
        field_model = self.env['ir.model.fields'].sudo()
        cache = {}
        for workflow in self:
            name = workflow.model_name
            if not name or name not in self.env:
                workflow.available_recheck_field_ids = [Command.clear()]
                continue
            if name not in cache:
                cache[name] = field_model.search([
                    ('model', '=', name),
                    ('name', 'in', [
                        field.name for field in self.env[name]._fields.values()
                        if field.store and field.name not in ENGINE_FIELDS
                    ]),
                ]).ids
            workflow.available_recheck_field_ids = [Command.set(cache[name])]

    def _recheck_line_paths(self, model, name):
        """A one2many of the document's own lines, read as the values that make each
        line up rather than as a list of ids, so a product swapped inside one counts."""
        field = model._fields.get(name)
        if not field or field.type != 'one2many':
            return []
        line = self.env.get(field.comodel_name)
        return ['%s.%s' % (name, item) for item in RECHECK_LINE_FIELDS
                if line is not None and item in line._fields]

    def _derived_recheck_fields(self, model):
        """What to watch where the workflow names nothing: the document's own values,
        and its lines — a model named after it, never a document it merely leads to."""
        prefix = model._name + '.'
        return [name for name in RECHECK_DOCUMENT_FIELDS if name in model._fields] + [
            name for name, field in model._fields.items()
            if field.type == 'one2many'
            and (field.comodel_name or '').startswith(prefix)
        ]

    def _recheck_paths(self, model):
        """Every field path a change to an approved document is noticed on: Applies To, plus
        the material content the workflow names or, where it names none, the document's own."""
        self.ensure_one()
        paths = list(domain_paths(self._applies_to()))
        # Elevated: which fields the flow watches is its own bookkeeping, not something
        # the approver needs rights over ir.model.fields to be told.
        named = [item.name for item in self.sudo().recheck_field_ids
                 if item.model == self.model_name and item.name in model._fields]
        for name in (named or self._derived_recheck_fields(model)):
            paths.extend(self._recheck_line_paths(model, name) or [name])
        return list(dict.fromkeys(paths))

    @api.model
    @tools.ormcache()
    def _types_with_workflow(self):
        """The models somebody has configured a workflow for, so the gate costs nothing
        on the models nobody has. Dropped whenever a workflow is saved."""
        # One entry answers for every user, so it must not depend on whose company
        # rules filled it first: a narrower answer switches the gate off outright.
        return frozenset(
            self.sudo().with_context(active_test=True).search([]).mapped('model_name')
        )

    @api.model
    @tools.ormcache('model_name', 'company_id')
    def _workflow_ids_for(self, model_name, company_id):
        """The active workflows over `model_name`, narrowest first: a company's own
        before the open one, and within each the one that names its documents."""
        domain = [('model_name', '=', model_name), ('active', '=', True)]
        # sudo: whether a workflow drives a document is a fact about the document, not about
        # who is looking; a reader who cannot see the workflow would walk past the gate.
        found = self.sudo().search(
            domain + [('company_id', 'in', [company_id, False])]
            if company_id else domain + [('company_id', '=', False)])
        return tuple(found.sorted(
            key=lambda workflow: (
                # A company's own first, then the narrower of what is left.
                0 if company_id and workflow.company_id.id == company_id else 1,
                0 if workflow._applies_to() else 1,
                workflow.id,
            ),
        ).ids)

    # --- Stage helpers ---------------------------------------------------------
    def _ordered_stages(self):
        """This workflow's stages in flow order."""
        self.ensure_one()
        return self.stage_ids.sorted('sequence')

    def _stage_for_native(self, native_value):
        """The default stage standing for the model status ``native_value``."""
        self.ensure_one()
        if not native_value:
            return self.env['approval.workflow.stage']
        return self.stage_ids.filtered(
            lambda stage: stage.stage_kind == 'native'
            and stage.native_value == native_value,
        )[:1]

    # --- Loading the model's own stages ------------------------------------------
    def _native_stage_values(self):
        """One stage per status the document type has, in the model's own order."""
        self.ensure_one()
        model = self._document_model()
        if model is None:
            return []
        field = self._own_status_field()
        actions = self._document_state_actions(model._name, field)
        return [{
            'name': label,
            # stage_kind is not set: it follows the status.
            'native_value': value,
            'native_method': actions.get(value) or False,
            'sequence': number * SEQUENCE_STEP,
            'fold': fold,
        } for number, (value, label, fold) in enumerate(
            self._status_values(model._name, field, self._pinned_values()), start=1,
        )]

    def _native_transition_values(self, stages):
        """The default buttons of the model's own stages, each wired current -> next, so
        a status nothing reaches on its own never breaks the chain."""
        self.ensure_one()
        ordered = list(stages)
        labels = (self._native_action_labels(self.model_name, self._own_status_field())
                  if self.model_name else {})
        values = []
        for origin, target, method in self._native_transition_pairs(ordered):
            sequence = (len(values) + 1) * SEQUENCE_STEP
            if not origin.is_approval:
                values.append({
                    # What the document's own header calls this action, so the step
                    # reads as the button it runs.
                    'name': labels.get(method) or target.name,
                    'stage_id': origin.id,
                    'next_stage_id': target.id,
                    'trigger': 'manual',
                    'native_method': method,
                    'sequence': sequence,
                })
                continue
            # An approval stage is decided on rather than walked past, and the one way
            # out of it is Approve.
            values.append({
                'name': _("Approve"),
                'stage_id': origin.id,
                'next_stage_id': target.id,
                'trigger': 'approve',
                'native_method': method,
                'sequence': sequence,
            })
        return values

    def _native_transition_pairs(self, stages):
        """(from stage, to stage, model action) for each default button, in flow order:
        one way out of every stage, to the next one a document can really be put on."""
        self.ensure_one()
        ordered = list(stages)
        pairs = []
        for position, origin in enumerate(ordered):
            ahead = ordered[position + 1:]
            target = next((
                stage for stage in ahead
                if stage.stage_kind == 'custom' or (stage.native_method and not stage.fold)
            ), None) or next((stage for stage in ahead if stage.native_method), None)
            if target is None and origin.stage_kind == 'custom':
                # Nothing here reaches a status by being pressed, so leaving a custom
                # stage needs none: the document keeps the status it waited with.
                target = next((stage for stage in ahead if not stage.fold), None)
            if target is not None:
                pairs.append((origin, target, target.native_method or False))
        return pairs

    @api.model
    def _stage_key(self, name):
        """A stage name reduced to what makes two of them the same stage."""
        return ' '.join((name or '').split()).casefold()

    def action_load_default_stages(self):
        """Load the model's own statuses as default stages, keeping what is there: a
        stage of the same name standing for nothing is adopted rather than doubled."""
        for workflow in self:
            wanted = workflow._native_stage_values()
            if not wanted:
                continue
            taken = set(workflow.stage_ids.mapped('native_value'))
            # Hand-drawn stages that stand for nothing, by name; first one wins.
            loose = {}
            for stage in workflow.stage_ids:
                if not stage.native_value:
                    loose.setdefault(self._stage_key(stage.name), stage)
            adopted = workflow.env['approval.workflow.stage']
            missing = []
            for values in wanted:
                if values['native_value'] in taken:
                    continue
                twin = loose.pop(self._stage_key(values['name']), None)
                if twin is None:
                    missing.append(values)
                    continue
                twin.write({
                    'native_value': values['native_value'],
                    'native_method': values['native_method'],
                })
                adopted |= twin
            if missing:
                # Appended and then resequenced, so a status added later lands in the
                # model's own order rather than behind the custom stages.
                workflow.stage_ids = [(0, 0, values) for values in missing]
            if missing or adopted:
                workflow._resequence_stages()
            workflow._complete_adopted_actions(adopted)
            workflow._complete_native_actions(wanted)
        return True

    def _complete_native_actions(self, wanted):
        """Fill in the Reached By of the default stages that have none, which passes it
        on to the buttons this module drew. An action somebody chose is theirs."""
        self.ensure_one()
        actions = {
            values['native_value']: values['native_method']
            for values in wanted if values['native_method']
        }
        for stage in self.stage_ids:
            if stage.stage_kind == 'native' and not stage.native_method:
                stage.native_method = actions.get(stage.native_value) or False
        return True

    def _complete_adopted_actions(self, stages):
        """Give the buttons landing on an adopted stage the action it now stands for,
        but only where there is none: a Model Action somebody chose is left alone."""
        self.ensure_one()
        for transition in self.transition_ids:
            if transition.native_method or transition.next_stage_id not in stages:
                continue
            transition.native_method = transition.next_stage_id.native_method or False
        return True

    def load_default_transitions(self):
        """Give the default stages the buttons that carry a document between them, and
        the ways back with them. Only what is missing is added."""
        transition_model = self.env['approval.workflow.transition']
        for workflow in self:
            if not workflow.id:
                continue
            ordered = workflow._ordered_stages()
            wanted = workflow._native_transition_values(ordered)
            keep = {
                (values['stage_id'], values['next_stage_id'], values['trigger'])
                for values in wanted
            }
            # A way back is never stale: drawn per stage rather than as part of the
            # chain, so loading the defaults twice does not delete it.
            keep |= {
                (item.stage_id.id, item.next_stage_id.id, item.trigger)
                for item in workflow.transition_ids
                if item.trigger == 'reject'
            }
            # A button this module drew and nobody has re-pointed is the module's to
            # rewire; everything else is left alone.
            stale = workflow.transition_ids.filtered(
                lambda item: item.generated and (
                    item.stage_id.id, item.next_stage_id.id, item.trigger,
                ) not in keep,
            )
            if stale:
                stale.unlink()
            wired = {
                (item.stage_id.id, item.next_stage_id.id, item.trigger)
                for item in workflow.transition_ids
            }
            # A stage that already offers a way out keeps it, whoever drew it.
            busy = set(workflow.transition_ids.mapped('stage_id').ids)
            missing = [
                values for values in wanted
                if (values['stage_id'], values['next_stage_id'], values['trigger'])
                not in wired and values['stage_id'] not in busy
            ]
            # Not subject to `busy`: a stage that offers a way forward is exactly the
            # one that needs a way back.
            missing += [
                values for values in workflow._ways_back_from_approval_stages(ordered)
                if (values['stage_id'], values['next_stage_id'], values['trigger'])
                not in wired
            ]
            if missing:
                transition_model.create([
                    dict(values, workflow_id=workflow.id, generated=True)
                    for values in missing
                ])
        return True

    def action_load_defaults(self):
        """Load the document type's default stages and their buttons in one go."""
        self.action_load_default_stages()
        self.load_default_transitions()
        return True

    def _broken_action_transitions(self):
        """Buttons whose Model Action this document type has no method for."""
        broken = self.env['approval.workflow.transition']
        for workflow in self:
            model = workflow._document_model()
            if model is None:
                continue
            broken |= workflow.transition_ids.filtered(
                lambda item: item.native_method and (
                    item.native_method.startswith('_')
                    or not hasattr(model, item.native_method)
                ),
            )
        return broken

    def action_repair_native_methods(self):
        """Put right the Model Actions the document type does not offer, which would
        otherwise stop the workflow being saved and leave no way to correct it."""
        for transition in self._broken_action_transitions():
            transition.native_method = transition.next_stage_id.native_method or False
        return True

    def _resequence_stages(self):
        """Renumber the flow 10, 20, 30 ... keeping the order it is already in."""
        for workflow in self:
            for number, stage in enumerate(workflow._ordered_stages(), start=1):
                sequence = number * SEQUENCE_STEP
                if stage.sequence != sequence:
                    stage.sequence = sequence
        return True

    def _build_default_flow(self):
        """Give a workflow that has none a flow reproducing what it was configured to do.
        A model with more statuses than SEEDED_STATUS_LIMIT is left empty on purpose."""
        for workflow in self:
            if not workflow.stage_ids:
                statuses = workflow._native_stage_values()
                if len(statuses) > SEEDED_STATUS_LIMIT:
                    _logger.info(
                        "%s: %s has %d statuses in this database, more than the %d a "
                        "flow is seeded with; the workflow %s starts empty and its "
                        "stages are added by hand",
                        MODULE, workflow.model_name, len(statuses),
                        SEEDED_STATUS_LIMIT, workflow.name,
                    )
                    continue
                workflow.action_load_default_stages()
            orphans = workflow.approval_line_ids.filtered(lambda line: not line.stage_ids)
            if not orphans or not workflow.stage_ids:
                continue
            workflow._install_approval_stage(orphans)
        return True

    def _install_approval_stage(self, lines):
        """Insert one approval stage carrying `lines`, with its three buttons, in front
        of the last status the flow really reaches."""
        self.ensure_one()
        ordered = list(self._ordered_stages())
        native = [stage for stage in ordered
                  if stage.stage_kind == 'native' and not stage.fold]
        # A hint names the status the approval guards; otherwise the last status the
        # flow really reaches, or simply the last one it has.
        wanted = SEEDING_HINTS.get(self.model_name, {}).get('gate_before')
        anchor = next((stage for stage in native if stage.native_value == wanted), None)
        anchor = anchor or next(
            (stage for stage in reversed(native) if stage.native_method),
            native[-1] if native else self.env['approval.workflow.stage'])
        position = ordered.index(anchor) if anchor and anchor in ordered else len(ordered)
        # Every stage the document can still be standing on when somebody submits it
        # gets a Send for Approval button.
        before = ordered[:position]

        stage = self.env['approval.workflow.stage'].create({
            'workflow_id': self.id,
            'name': _("Pending for Approval"),
            'is_approval': True,
            # The levels come along in the same create: an approval stage may not exist
            # without one, and a one2many is written before the constraints run.
            'approval_line_ids': [(6, 0, lines.ids)],
            'sequence': (anchor.sequence if anchor else SEQUENCE_STEP * (len(ordered) + 1)) - 1,
        })
        self._resequence_stages()

        transitions = [{
            'workflow_id': self.id,
            'name': _("Send for Approval"),
            'stage_id': origin.id,
            'next_stage_id': stage.id,
            'trigger': 'manual',
            'sequence': 10,
        } for origin in before]
        if anchor:
            transitions.append({
                'workflow_id': self.id,
                'name': _("Approve"),
                'stage_id': stage.id,
                'next_stage_id': anchor.id,
                'trigger': 'approve',
                'native_method': anchor.native_method,
                'sequence': 20,
            })
        if transitions:
            self.env['approval.workflow.transition'].create(transitions)
        return stage

    # --- The workflow on the document's own form -------------------------------
    def _sync_document_ui(self):
        """Give every configured document type its form and its pending-documents menu,
        built here because they cannot be written for a type nobody has named yet."""
        # Elevated on purpose: what is built here is this module's own, and reading
        # the document's form as whoever saves a workflow depends on their access.
        this = self.sudo()
        this._drop_leftover_document_views()
        configured = this._ui_models()
        registry = self.env.registry
        for model_name in sorted(configured | this._built_for()):
            if model_name not in configured:
                # The one case that removes anything: the model is gone, or nobody
                # configures a workflow for it any more.
                this._drop_document_ui(model_name)
            elif 'approva_state' in registry[model_name]._fields:
                this._sync_document_ui_for(model_name)
            else:
                # The engine is owed to this model but the registry in hand has not
                # got it yet, so drawing the form now would name a field it lacks.
                _logger.info(
                    "%s: %s has no approval engine in this registry yet; its form is "
                    "drawn on the reload rather than now", MODULE, model_name,
                )
        return True

    def _sync_document_ui_for(self, model_name):
        """Build, or rebuild, the action and the menu owed to one document type. The
        form is not among them: it is drawn as it is rendered, by _get_view."""
        model = self.env[model_name]
        action = self._built('action', model_name, 'ir.actions.act_window', {
            'name': _("%s to approve", model._description),
            'res_model': model_name,
            'view_mode': 'list,form',
            # Waiting on this user, not merely waiting: approval_user_ids names the
            # approvers of the level the document stands on, nobody else.
            'domain': "[('approva_state', '=', 'pending'), "
                      "('approval_user_ids', 'in', [uid])]",
        })
        self._built('menu', model_name, 'ir.ui.menu', action and {
            'name': model._description,
            'parent_id': self.env.ref('%s.menu_approval_workflow_pending' % MODULE).id,
            'action': 'ir.actions.act_window,%s' % action.id,
            'group_ids': [Command.set(
                self.env.ref('%s.group_approval_menu' % MODULE).ids,
            )],
        })
        return True

    @api.model
    def _document_form_views(self, model_name):
        """The forms of `model_name` this database really puts in front of people, read
        from its menus, and answered as the root of each form's inheritance."""
        views = self.env['ir.ui.view'].sudo()
        wanted = views.browse()
        # default_view rather than get_view: this is asked while a form is being
        # composed, and composing a form asks this.
        wanted |= views.browse(views.default_view(model_name, 'form'))
        self.env['ir.ui.menu'].flush_model(['action'])
        self.env.cr.execute("""
            SELECT DISTINCT action.id
              FROM ir_ui_menu menu
              JOIN ir_act_window action
                ON menu.action = 'ir.actions.act_window,' || action.id
             WHERE action.res_model = %s AND menu.active
        """, (model_name,))
        actions = self.env['ir.actions.act_window'].sudo().browse(
            [row[0] for row in self.env.cr.fetchall()],
        ).exists()
        for action in actions:
            wanted |= action.view_id.filtered(lambda view: view.type == 'form')
            wanted |= action.view_ids.filtered(
                lambda row: row.view_mode == 'form',
            ).view_id
        roots = views.browse()
        for view in wanted.exists():
            while view.inherit_id and view.inherit_id.model == view.model:
                view = view.inherit_id
            roots |= view
        return roots

    def _drop_other_document_views(self, model_name, drawn):
        """Take away the forms this module drew on and no longer draws on. Its own
        records only, named after the base they were built on."""
        pattern = r'awf\_view%%\_%s' % model_name.replace('.', r'\_\_')
        for item in self.env['ir.model.data'].sudo().search([
            ('module', '=', MODULE), ('model', '=', 'ir.ui.view'),
            ('name', '=like', pattern),
        ]):
            kind = item.name.split('_', 2)[1]
            if kind not in drawn:
                self._built(kind, model_name, 'ir.ui.view', False, drop=True)
        return True

    def _drop_document_ui(self, model_name):
        """Take away what this module built for a model it no longer builds for: the
        menu first, then the action it opens, then the forms."""
        for kind, model in (('menu', 'ir.ui.menu'),
                            ('action', 'ir.actions.act_window')):
            self._built(kind, model_name, model, False, drop=True)
        self._drop_other_document_views(model_name, drawn=())
        return True

    @api.model
    def _ui_models(self):
        """The models a form, an action and a menu are owed to: one somebody configured
        a workflow for and which this database still has."""
        return set(self.sudo().with_context(active_test=False).search([])
                   .mapped('model_name')) & set(self._approval_models())

    @api.model
    def _built_for(self):
        """The models this module has already built something for."""
        return {
            item.name.split('_', 2)[2].replace('__', '.')
            for item in self.env['ir.model.data'].sudo().search([
                ('module', '=', MODULE), ('name', '=like', 'awf\\_%'),
            ])
        }

    @api.model
    def _built_key(self, kind, model_name):
        """The external id this module files its record of ``kind`` under."""
        # Doubled underscore for the dots, so a model whose own name carries one is
        # still read back as the model it is.
        return 'awf_%s_%s' % (kind, model_name.replace('.', '__'))

    @api.model
    def _built_data(self, kind, model_name):
        return self.env['ir.model.data'].sudo().search([
            ('module', '=', MODULE), ('name', '=', self._built_key(kind, model_name)),
        ], limit=1)

    @api.model
    def _built_record(self, kind, model_name, model):
        """The record of ``kind`` this module owns for a model, possibly empty."""
        data = self._built_data(kind, model_name)
        empty = self.env[model]
        return (empty.sudo().browse(data.res_id).exists() if data else empty)

    def _built(self, kind, model_name, model, values, drop=False):
        """Create, update or drop the record of `kind` this module owns for a model.
        Empty values are never a request to remove anything; `drop` asks for that."""
        key = self._built_key(kind, model_name)
        data = self._built_data(kind, model_name)
        record = self.env[model].sudo().browse(data.res_id).exists() if data else None
        if not values:
            if not drop:
                return record or None
            if record:
                record.unlink()
            data.unlink()
            return None
        if record:
            record.write(values)
            return record
        record = self.env[model].sudo().create(values)
        if data:
            # The external id outlived what it named, so point it at the new record
            # rather than filing a second one the unique index would refuse.
            data.write({'model': model, 'res_id': record.id, 'noupdate': True})
        else:
            self.env['ir.model.data'].sudo().create({
                'module': MODULE, 'name': key, 'model': model, 'res_id': record.id,
                # Built from the configuration, not loaded from a data file, so
                # noupdate is what keeps _process_end from deleting it after an update.
                'noupdate': True,
            })
        return record

    @api.model
    @tools.ormcache('model_name', cache='templates')
    def _document_form_view_ids(self, model_name):
        """``_document_form_views`` as ids, cheap enough to ask on every render."""
        return tuple(self._document_form_views(model_name).ids)

    @api.model
    @tools.ormcache(cache='templates')
    def _drawn_model_names(self):
        """The models a flow is drawn for: the ones somebody configured one for, not
        every model that carries the engine."""
        return tuple(sorted(self._ui_models()))

    @api.model
    def _flow_belongs_on(self, model_name, view):
        """Whether the flow is drawn on the form `view` is the composition of: the ones
        this database's menus open, judged by the root of the composition."""
        if not view or model_name not in self._drawn_model_names():
            return False
        root = view
        while root.inherit_id and root.inherit_id.model == root.model:
            root = root.inherit_id
        return root.id in self._document_form_view_ids(model_name)

    @api.model
    def _draw_flow_on(self, model_name, arch):
        """Put the flow on a form of `model_name`, in place: a header, the flow's own
        fields, and the document's own bar and buttons hidden where the flow took over."""
        header = arch.find('.//header')
        if header is None:
            sheet = arch.find('.//sheet')
            if sheet is None:
                # No header and no sheet either: guessing where a header would go is
                # how a form stops rendering.
                return False
            header = etree.Element('header')
            parent = sheet.getparent()
            parent.insert(list(parent).index(sheet), header)
        # Before the flow's own fields are added, so they are never what is hidden.
        field = self._model_status_field(model_name)
        driven = self._document_driven_actions(model_name)
        document_bar = self._document_owns_the_bar(model_name)
        for existing in arch.iter('header'):
            for node in existing.iter('field'):
                name = node.get('name')
                if not name or name in OWN_HEADER_FIELDS or document_bar:
                    continue
                if name == field or 'statusbar' in (node.get('widget') or ''):
                    _also_invisible(node, OWN_CONDITION)
            for node in existing.iter('button'):
                if node.get('name') in driven:
                    _also_invisible(node, NATIVE_BUTTON_CONDITION % node.get('name'))
        # A form keeping its own status control is told the approval in words beside it; one
        # whose bar the flow took over gets the flow's bar. Either way the moves are buttons.
        sources = ((HEADER_ARCH, DOCUMENT_STATUS_ARCH) if document_bar
                   else (HEADER_ARCH, FLOW_BAR_ARCH))
        for arch_source in sources:
            for node in _parse(arch_source):
                header.append(copy.deepcopy(node))
        self._draw_flow_buttons(model_name, header)
        main_group = arch.find('.//sheet/group')
        if main_group is not None:
            column = main_group.find('group')
            target = column if column is not None else main_group
            for node in _parse(MAIN_FIELDS_ARCH):
                target.append(copy.deepcopy(node))
        notebook = arch.find('.//sheet/notebook')
        if notebook is not None:
            for node in _parse(LEVELS_PAGE_ARCH):
                notebook.append(copy.deepcopy(node))
        return True

    @api.model
    @tools.ormcache('model_name', cache='templates')
    def _flow_button_specs(self, model_name):
        """Every button the active flows of `model_name` are configured with. All of them:
        which a document offers is asked per document and per user by each button's condition."""
        transitions = self.env['approval.workflow.transition'].sudo().search([
            ('workflow_id.model_name', '=', model_name),
            ('workflow_id.active', '=', True),
        ])
        return tuple(
            (transition.id, transition.name,
             BUTTON_CLASSES.get(transition.button_style) or BUTTON_CLASSES['primary'])
            for transition in transitions
        )

    @api.model
    def _draw_flow_buttons(self, model_name, header):
        """Put the flow's moves in `header`, each shown only while the flow offers that step.
        Ordinary buttons, so the client saves first and opens any wizard handed back."""
        for transition_id, name, button_class in self._flow_button_specs(model_name):
            button = etree.SubElement(header, 'button')
            button.set('name', 'action_approval_transition')
            button.set('type', 'object')
            button.set('string', name or _("Go"))
            button.set('class', button_class)
            button.set('context', "{'approval_transition_id': %d}" % transition_id)
            button.set(
                'invisible',
                'not approval_enabled or %d not in approval_transition_ids'
                % transition_id,
            )

    @api.model
    @tools.ormcache('model_name', cache='templates')
    def _document_owns_the_bar(self, model_name):
        """Whether the document keeps its own status bar and the flow draws none: what the
        model's workflows were configured to say, failing that what suits the document."""
        said = self._status_bar_setting().get(model_name)
        if said in ('document', 'flow'):
            return said == 'document'
        return self._bar_suits_the_document(model_name)

    @api.model
    def _bar_suits_the_document(self, model_name):
        """Which bar suits `model_name` when nobody has said. The flow's one list per model
        cannot stand in for a bar narrowed per record, so that kind keeps its own."""
        model = self.env.get(model_name)
        field = self._status_field_for(model_name)
        if model is None or not field:
            return False
        # A bar on another field altogether, such as a Task's project stages while the flow
        # runs on State: taking the header over would hide a working bar.
        if self._own_bars(model_name) - {field}:
            return True
        status = model._fields[field]
        # A selection is the same list on every record, so the flow's bar says
        # everything the document's own bar says, and the flow's own stages besides.
        if status.type != 'many2one':
            return False
        return _depends_on_the_record(model, getattr(status, 'domain', None))

    @api.model
    def _document_status_bars(self, arch, model_name):
        """Every status bar of the model's own header, by field, with how many there
        are: any field drawn by a statusbar widget, plus the one the flow runs on."""
        counts = {}
        field = self._model_status_field(model_name)
        for header in arch.iter('header'):
            for node in header.iter('field'):
                name = node.get('name')
                if not name or name in OWN_HEADER_FIELDS:
                    continue
                if name != field and 'statusbar' not in (node.get('widget') or ''):
                    continue
                counts[name] = counts.get(name, 0) + 1
        return counts

    @api.model
    def _document_driven_actions(self, model_name):
        """Every action of `model_name` that some configured flow runs from a button.
        Read from the buttons: only a button says the flow actually offers it."""
        transitions = self.env['approval.workflow.transition'].sudo().search([
            ('workflow_id.model_name', '=', model_name),
            ('workflow_id.active', '=', True),
            ('native_method', '!=', False),
        ])
        return set(transitions.mapped('native_method'))

    # --- Onchange / CRUD --------------------------------------------------------
    @api.onchange('model_name', 'status_field_id')
    def _onchange_model_load_stages(self):
        """Show the model's own stages as soon as the model, or its field, is picked.
        The stages only: a button needs ids, which an unsaved stage has not got."""
        if not self.model_name:
            return
        values = self._native_stage_values()
        wanted = {item['native_value'] for item in values}
        native = self.stage_ids.filtered(lambda stage: stage.stage_kind == 'native')
        stale = native.filtered(lambda stage: stage.native_value not in wanted)
        if native - stale:
            # Default stages of the field in use are already drawn, and replacing them
            # silently would throw away the user's work.
            return self._warn_about_the_one_already_there()
        designed = stale.filtered(
            lambda stage: stage.level_count or stage.transition_count,
        )
        if designed:
            return {'warning': {
                'title': _("The stages already drawn are for another field"),
                'message': _(
                    "%(stages)s stand for statuses %(field)s does not have, and they "
                    "carry approval levels or buttons of their own, so they have been "
                    "left exactly as they are.\n\n"
                    "Delete them on the Stages page once you have moved what they "
                    "carry, then press Load Default Stages & Buttons.",
                    stages=', '.join(designed.mapped('name')),
                    field=self.status_field_id.display_name or self.status_field,
                ),
            }}
        commands = [Command.delete(stage.id) for stage in stale]
        if values and len(values) > SEEDED_STATUS_LIMIT:
            if commands:
                self.stage_ids = commands
            return {'warning': {
                'title': _("This model has a great many statuses"),
                'message': _(
                    "%(model)s keeps its status in %(field)s, which has %(count)s "
                    "values in this database — more than a flow can usefully be "
                    "drawn from.\n\n"
                    "Pick another Stage Field if the model has one that suits "
                    "better, add the stages you need on the Stages page — each one "
                    "picks its status from the model's own — or press Load Default "
                    "Stages & Buttons to bring all of them in.",
                    model=self._model_label_for(self.model_name),
                    field=self.status_field_id.display_name or self.status_field,
                    count=len(values),
                ),
            }}
        commands += [Command.create(item) for item in values]
        if commands:
            self.stage_ids = commands
        return self._warn_about_the_one_already_there()

    @api.onchange('company_id', 'applies_to_domain')
    def _onchange_company_warn(self):
        return self._warn_about_the_one_already_there()

    def _warn_about_the_one_already_there(self):
        """Say a flow already covers these documents, while the choice is being made,
        rather than only once the whole form has been filled in."""
        twin = self.search([
            ('model_name', '=', self.model_name),
            ('id', '!=', self._origin.id),
            ('company_id', '=', self.company_id.id),
            ('applies_to_domain', '=', self.applies_to_domain),
        ], limit=1) if self.model_name else self.browse()
        if not twin:
            return None
        return {'warning': {
            'title': _("There is already a flow for this"),
            'message': _(
                "%(model)s is already driven for %(company)s by %(other)s (#%(id)s), "
                "over the same documents.\n\n"
                "Open that workflow and change it instead — saving this one will be "
                "refused, unless you archive the other, give the two of them different "
                "companies, or narrow Applies To so each covers its own documents.",
                model=self._model_label_for(self.model_name),
                company=self.company_id.display_name or _("every company"),
                other=twin.name, id=twin.id,
            ),
        }}

    @api.model
    def _brings_stages(self, vals):
        """Whether a save puts stages on the workflow that were not there before. A
        rename or a reordering is not one."""
        return any(
            isinstance(command, (list, tuple))
            and command[0] in (Command.CREATE, Command.LINK, Command.SET)
            for command in vals.get('stage_ids') or ()
        )

    @api.model_create_multi
    def create(self, vals_list):
        workflows = super(ApprovalWorkflow, self.with_context(
            awf_defer_wiring=True,
        )).create(vals_list)
        # A workflow created without a flow still has to work, so it gets the default.
        workflows.filtered(lambda workflow: not workflow.stage_ids)._build_default_flow()
        workflows._load_defaults_for_model()
        workflows._wire_new_approval_stages()
        workflows._after_configuration_change()
        # The seeding has had its chance to give these levels a stage; ask now.
        workflows = workflows.with_context(awf_defer_wiring=False)
        workflows._check_levels_were_given_a_stage()
        # Handed back without the flag: it belongs to this save, and anything done with
        # these records afterwards has to be wired and checked like any other change.
        return workflows

    def write(self, vals):
        # The flag tells the levels being written not to wire anything themselves:
        # the pass below runs once the whole save is in.
        if vals.get('model_name') and 'unavailable_type' not in vals:
            # Given a model by hand, it is no longer waiting for the one it lost.
            vals = dict(vals, unavailable_type=False)
        if 'active' in vals and not vals['active']:
            # Before the save: once archived, no document names the workflow any more.
            self.filtered('active')._release_waiting_documents()
        res = super(ApprovalWorkflow, self.with_context(awf_defer_wiring=True)).write(vals)
        if (vals.get('model_name') or vals.get('status_field_id')
                or self._brings_stages(vals)):
            # The model and its status field say which stages and buttons the workflow
            # is made of, so one given either is drawn from it.
            self.filtered(lambda workflow: not workflow.stage_ids)._build_default_flow()
            self._load_defaults_for_model()
        # After the whole save, so a stage that has its own way out is left alone.
        self._wire_new_approval_stages()
        self._after_configuration_change()
        self._check_levels_were_given_a_stage()
        return res

    def _check_levels_were_given_a_stage(self):
        """Asked once a workflow's own save is over, when the levels it deferred have been
        given the stage the seeding builds for them. Read again rather than off the cache:
        that stage took the levels from its own side, which leaves theirs behind."""
        if self.env.context.get('awf_defer_wiring'):
            # A save inside the seeding's own: the outer one asks once it is finished.
            return True
        self.invalidate_recordset(['approval_line_ids'])
        lines = self.approval_line_ids.with_context(awf_defer_wiring=False)
        lines.invalidate_recordset(['stage_ids'])
        lines._check_the_level_holds_a_stage()
        return True

    def unlink(self):
        """Delete workflows, then let the database catch up with what is left. The pass
        runs on nothing, not on self: these rows are gone."""
        self._release_waiting_documents()
        # Read while the rows are still here: self is empty once they are deleted.
        driven = {workflow.model_name for workflow in self if workflow.model_name}
        res = super().unlink()
        self._drop_engine_fields(driven)
        self.browse()._after_configuration_change()
        return res

    def _drop_engine_fields(self, model_names):
        """Take the engine off a model the last workflow for it has left. Only where nothing
        ever happened there: a model carrying real approvals keeps them."""
        registry = self.env.registry
        orphaned, in_use = [], {}
        for name in model_names:
            if self.with_context(active_test=False).search_count(
                    [('model_name', '=', name)]):
                continue                      # another workflow still drives it
            if is_approval_model(registry, name):
                continue                      # it earns the engine on its own
            carried = self._engine_data_carried(name)
            if carried:
                in_use[name] = carried
            else:
                orphaned.append(name)
        for name, carried in in_use.items():
            _logger.info(
                "%s: leaving the engine's fields on %s, which still carries %s "
                "approval values; remove them by hand once they are not wanted",
                MODULE, name, carried,
            )
        if not orphaned:
            return True
        fields = self.env['ir.model.fields'].sudo().search([
            ('name', 'in', engine_field_names(self.env)),
            ('model', 'in', orphaned),
        ])
        if fields:
            _logger.info("%s: removing the engine's fields from %s",
                         MODULE, ', '.join(sorted(orphaned)))
            # Unlinking the field drops its column with it, so the table is left as
            # the engine found it rather than carrying a column nothing reads.
            fields.with_context(**{MODULE_UNINSTALL_FLAG: True}).unlink()
        return True

    def _engine_data_carried(self, model_name):
        """How much of an approval this model still holds: documents past Draft, and
        the steps recorded against them. Zero means nothing ever ran here."""
        model = self.env.get(model_name)
        if model is None:
            # The model is gone, so nothing can be read to judge it by. Left alone.
            return -1
        carried = self.env['approval.record'].sudo().search_count(
            [('res_model', '=', model_name)])
        tests = (
            ("approva_state", "approva_state IS NOT NULL AND approva_state <> 'draft'"),
            ("level_val", "level_val IS NOT NULL AND level_val <> 0"),
            ("approval_custom_stage_id", "approval_custom_stage_id IS NOT NULL"),
            ("approval_parked_state", "approval_parked_state IS NOT NULL"),
        )
        self.env.cr.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s",
            (model._table,),
        )
        present = {row[0] for row in self.env.cr.fetchall()}
        for column, where in tests:
            if column not in present:
                continue
            self.env.cr.execute(
                SQL("SELECT count(*) FROM %s WHERE %s",
                    SQL.identifier(model._table), SQL(where)),
            )
            carried += self.env.cr.fetchone()[0]
        return carried

    def _release_waiting_documents(self):
        """Let go of the documents still waiting on a workflow that is leaving, which would
        otherwise keep its approvers and to-dos for ever. Only those actually waiting."""
        for workflow in self:
            model = self.env.get(workflow.model_name) if workflow.model_name else None
            if model is None or 'approva_state' not in model._fields:
                continue
            # By value rather than "not draft": the column is empty on every document
            # that predates the engine, and a != test matches those too.
            waiting = model.sudo().with_context(active_test=False).search([
                ('approva_state', '=', 'pending'),
            ]).filtered(lambda doc: doc.approval_workflow_id == workflow)
            if not waiting:
                continue
            _logger.info(
                "%s: %s is leaving; releasing %s %s still waiting on it",
                MODULE, workflow.display_name, len(waiting), model._description,
            )
            waiting._approval_reset()
        return True

    def _register_hook(self):
        """What has to be done once the registry is whole, on every load of it. Each
        part inside its own savepoint: neither is worth a server that will not start."""
        super()._register_hook()
        for step in (self._build_engine_columns, self._follow_the_installed_modules):
            try:
                with self.env.cr.savepoint():
                    step()
            except Exception:
                _logger.exception("%s: %s failed", MODULE, step.__name__)

    def _follow_the_installed_modules(self):
        """Leave nothing of a module behind but the configuration somebody wrote: the
        workflows follow their models, and the history is set aside, never deleted."""
        moved = self._sync_installed_types()
        self._set_aside_documents_that_have_gone()
        # A type that moved has already redrawn the forms on its way through write();
        # anything else that has drifted apart, either way round, has not.
        if not moved and (self._built_for() ^ self._ui_models()
                          or self._leftover_document_views()):
            self._sync_document_ui()
        return True

    @api.model
    def _leftover_document_views(self):
        """Whether a form this module used to write into the database is still there."""
        return bool(self.env['ir.model.data'].sudo().search_count([
            ('module', '=', MODULE), ('model', '=', 'ir.ui.view'),
            ('name', '=like', r'awf\_view%'),
        ]))

    @api.model
    def _drop_leftover_document_views(self):
        """Take away every form this module ever wrote into the database: the flow is
        drawn as the form is rendered now, so a stored one is it applied twice."""
        items = self.env['ir.model.data'].sudo().search([
            ('module', '=', MODULE), ('model', '=', 'ir.ui.view'),
            ('name', '=like', r'awf\_view%'),
        ])
        if not items:
            return False
        views = self.env['ir.ui.view'].sudo().browse(items.mapped('res_id')).exists()
        _logger.info(
            "%s: removing %s form(s) it used to write into the database; the flow is "
            "drawn as the form is rendered now", MODULE, len(views),
        )
        items.unlink()
        views.unlink()
        return True

    def _build_engine_columns(self):
        """Make sure the engine's own columns exist on every model it was given to, one
        look at the tables here, where the registry is complete and a cursor at hand."""
        registry = self.env.registry
        # By the same test the engine was handed out on, so a model that carries the
        # fields only through a delegation is not looked for a column of its own.
        tables = {
            registry[name]._table: name for name in approval_models(registry)
            if 'approva_state' in registry[name]._fields
        }
        if not tables:
            return True
        self.env.cr.execute(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'approva_state' "
            "AND table_name IN %s", (tuple(tables),),
        )
        missing = [
            tables[table]
            for table in set(tables) - {row[0] for row in self.env.cr.fetchall()}
        ]
        if not missing:
            return True
        _logger.info("%s: building the approval columns of %s", MODULE, ', '.join(missing))
        try:
            registry.init_models(self.env.cr, missing, {'models_to_check': True})
        except Exception:
            _logger.exception("%s: cannot build the approval columns of %s",
                              MODULE, ', '.join(missing))
        return True

    def _after_configuration_change(self):
        """What has to follow the configuration: the cached lookups and the forms. Both
        caches, since the readings and the forms live in the template one."""
        self.env.registry.clear_cache()
        self.env.registry.clear_cache('templates')
        self._reread_applies_to_fields()
        self._attach_engine_to_new_models()
        self._sync_document_ui()
        return True

    @api.model
    def _reread_applies_to_fields(self):
        """Keep the registry's note of what Applies To is read against in step, and reload where
        it changed. Through the ORM: the prompting change is uncommitted, so a second cursor would miss it."""
        registry = self.env.registry
        before = getattr(registry, '_awf_applies_to', None)
        rows = self.sudo().with_context(active_test=False).search_read(
            [('model_name', '!=', False), ('applies_to_domain', '!=', False)],
            ['model_name', 'applies_to_domain'],
        )
        found = {}
        for row in rows:
            found.setdefault(row['model_name'], set()).update(
                _domain_field_names(row['applies_to_domain']),
            )
        after = {name: frozenset(names) for name, names in found.items()}
        registry._awf_applies_to = after
        # The same reading the key models are worked out from, so a record newly keyed
        # on gets its button and one no longer keyed on loses it.
        domains_before = getattr(registry, '_awf_domains', None)
        domains_after = {}
        for row in rows:
            domains_after[row['model_name']] = '%s %s' % (
                domains_after.get(row['model_name'], ''), row['applies_to_domain'])
        registry._awf_domains = domains_after
        if ((before is not None and before != after)
                or (domains_before is not None and domains_before != domains_after)):
            _logger.info(
                "%s: Applies To is now read against different fields; asking for the "
                "registry to be loaded again so documents watch them", MODULE,
            )
            registry.registry_invalidated = True
        return True

    def _attach_engine_to_new_models(self):
        """Ask for the registry to be loaded again where a model still lacks the engine,
        which is the only moment one can be given it. Only when really missing."""
        registry = self.env.registry
        missing = sorted({
            workflow.model_name for workflow in self
            if workflow.model_name and workflow.model_name in self.env
            and 'approva_state' not in registry[workflow.model_name]._fields
        })
        if not missing:
            return False
        _logger.info(
            "%s: %s %s no approval engine yet; asking for the registry to be loaded "
            "again so the columns are built",
            MODULE, ', '.join(missing), "has" if len(missing) == 1 else "have",
        )
        registry.registry_invalidated = True
        return True

    def _wire_new_approval_stages(self):
        """An approval stage is given the buttons that make it reachable and passable:
        a way in, an Approve out, and a way back, the moment it becomes one."""
        transition_model = self.env['approval.workflow.transition']
        for workflow in self:
            ordered = list(workflow._ordered_stages())
            naked = workflow.stage_ids.filtered(
                lambda stage: stage.is_approval and not stage.transition_ids,
            )
            missing = [
                values for values in workflow._native_transition_values(ordered)
                if values['stage_id'] in naked.ids
            ] if naked else []
            missing += workflow._ways_into_approval_stages(ordered)
            missing += workflow._ways_back_from_approval_stages(ordered)
            if missing:
                transition_model.create([
                    dict(values, workflow_id=workflow.id, generated=True)
                    for values in missing
                ])
        return True

    def _ways_into_approval_stages(self, ordered):
        """Send for Approval, for an approval stage nothing in the flow leads to, so
        every stage in front of it is given the way in. Only where there is none."""
        self.ensure_one()
        reached = set(self.transition_ids.mapped('next_stage_id').ids)
        values = []
        for position, stage in enumerate(ordered):
            # _applies_to, not is_approval: a stage with no level stops nobody.
            if not stage._applies_to() or stage.id in reached:
                continue
            for origin in ordered[:position]:
                if origin.fold or origin.transition_ids.filtered(
                    lambda item: item.next_stage_id.is_approval,
                ):
                    continue
                values.append({
                    'name': _("Send for Approval"),
                    'stage_id': origin.id,
                    'next_stage_id': stage.id,
                    'trigger': 'manual',
                    # Behind whatever the stage already offers, so the flow's own way
                    # forward stays the first button on the document.
                    'sequence': max(
                        origin.transition_ids.mapped('sequence'), default=0,
                    ) + SEQUENCE_STEP,
                })
        return values

    def _ways_back_from_approval_stages(self, ordered):
        """Send Back, for an approval stage an approver could only ever say yes at, to
        the nearest stage before it a document can stand on. Only where there is none."""
        self.ensure_one()
        values = []
        for position, stage in enumerate(ordered):
            if not stage._applies_to() or stage._transitions_of_kind('reject'):
                continue
            # A hint names the status a document is sent back to; otherwise the nearest
            # stage before it a document can stand on.
            wanted = SEEDING_HINTS.get(self.model_name, {}).get('send_back_to')
            target = next((
                item for item in ordered
                if wanted and item.native_value == wanted and not item._applies_to()
            ), None) or next((
                item for item in reversed(ordered[:position])
                if not item.fold and not item._applies_to()
            ), None)
            if target is None:
                continue
            # A document waiting on a custom stage still holds the status it came
            # with, so nothing has to run; one on a native status really has to move.
            method = False
            if stage.stage_kind == 'native':
                method = target.native_method
                if not method:
                    continue
            values.append({
                'name': _("Send Back"),
                'stage_id': stage.id,
                'next_stage_id': target.id,
                'trigger': 'reject',
                'native_method': method,
                'button_style': 'danger',
                # Behind every forward step of the flow, so yes is the first thing an
                # approver reads. Counted off the flow, not off what the stage has.
                'sequence': (len(ordered) + 1) * SEQUENCE_STEP,
            })
        return values

    def _load_defaults_for_model(self):
        """Draw what the model says, for a workflow that has nothing yet. Only the
        buttons: the stages are put on screen by the onchange and saved with the rest."""
        blank = self.filtered(
            lambda workflow: workflow.model_name and workflow.stage_ids
            and not workflow.transition_ids,
        )
        blank.load_default_transitions()
        return True


class ApprovalWorkflowLine(models.Model):
    """One approval level: who approves, in which order, and on which stages. A stage
    that is given a level becomes an approval stage by that fact alone."""

    _name = 'approval.workflow.line'
    _description = 'Approval Workflow Level'
    _order = 'workflow_id, level, id'

    workflow_id = fields.Many2one(
        'approval.workflow', string="Workflow", required=True, ondelete='cascade',
        copy=False, index=True,
    )
    stage_ids = fields.Many2many(
        'approval.workflow.stage', 'approval_workflow_line_stage_rel',
        'line_id', 'stage_id', string="Stages",
        help="The stages this level holds up. Pick one or several; each of them stops "
             "its documents until this level has approved.",
    )
    job_id = fields.Many2one(
        'hr.job', string="Job Position",
        domain="[('employee_ids.user_id.active', '=', True)]",
    )
    level = fields.Selection(APPROVAL_LEVELS, string="Approval Level", required=True)
    user_ids = fields.Many2many(
        'res.users', 'approval_workflow_line_user_rel', 'line_id', 'user_id',
        string="Approval Users",
    )
    allowed_approver_ids = fields.Many2many(
        'res.users', string="Users Who May Approve",
        compute='_compute_allowed_approvers',
        help="The users this level may name: the ones allowed to read the model this "
             "workflow drives. Somebody who cannot open the document cannot approve it.",
    )
    allowed_job_ids = fields.Many2many(
        'hr.job', string="Positions Which May Approve",
        compute='_compute_allowed_approvers',
        help="The job positions this level may name: the ones at least one of the "
             "model's readers holds.",
    )
    approve_by = fields.Selection(
        [('job_position', 'Job Position'), ('user', 'Users')], string="Approve By",
        help="Left empty, the stage's — then the workflow's — setting applies.",
    )
    effective_approve_by = fields.Selection(
        [('job_position', 'Job Position'), ('user', 'Users')],
        string="Resolved Approve By", compute='_compute_effective_approve_by',
        help="What Approve By resolves to once the stage's and the workflow's settings "
             "have been taken into account.",
    )
    decided_by = fields.Selection(
        DECIDED_BY, string="Decided By",
        help="How many of the approvers above this level waits for. Left empty, the "
             "stage's — then the workflow's — setting applies.",
    )
    effective_decided_by = fields.Selection(
        DECIDED_BY, string="Resolved Decided By", compute='_compute_effective_decided_by',
        help="What Decided By resolves to once the stage's and the workflow's settings "
             "have been taken into account.",
    )

    @api.depends('approve_by', 'stage_ids.approve_by', 'stage_ids.workflow_id.approve_by',
                 'workflow_id.approve_by')
    def _compute_effective_approve_by(self):
        for line in self:
            line.effective_approve_by = line._effective_approve_by()

    def _effective_approve_by(self):
        self.ensure_one()
        if self.approve_by:
            return self.approve_by
        if self.stage_ids:
            return self.stage_ids[:1]._effective_approve_by()
        return self.workflow_id.approve_by

    @api.depends('decided_by', 'stage_ids.decided_by', 'stage_ids.workflow_id.decided_by',
                 'workflow_id.decided_by')
    def _compute_effective_decided_by(self):
        for line in self:
            line.effective_decided_by = line._effective_decided_by()

    def _effective_decided_by(self):
        self.ensure_one()
        if self.decided_by:
            return self.decided_by
        if self.stage_ids:
            return self.stage_ids[:1]._effective_decided_by()
        return self.workflow_id.decided_by or 'any'

    # --- Constraints ---------------------------------------------------------
    @api.constrains('approve_by', 'job_id', 'user_ids', 'stage_ids', 'workflow_id')
    def _check_the_level_names_somebody(self):
        """A level has to say who approves it, while it is being written. Not the same
        as a job position nobody holds today, which the engine reports at the stage."""
        for line in self:
            resolved = line._effective_approve_by()
            if resolved == 'user' and not line.user_ids:
                raise ValidationError(_(
                    "The %(level)s level of %(workflow)s approves by user and names "
                    "nobody.\nPick the users who approve there, or set Approve By to "
                    "Job Position and name one.",
                    level=dict(self._fields['level'].selection).get(
                        line.level, line.level,
                    ),
                    workflow=line.workflow_id.display_name or _("this workflow"),
                ))
            if resolved == 'job_position' and not line.job_id:
                raise ValidationError(_(
                    "The %(level)s level of %(workflow)s approves by job position and "
                    "names none.\nPick the job position that approves there, or set "
                    "Approve By to Users and name them.",
                    level=dict(self._fields['level'].selection).get(
                        line.level, line.level,
                    ),
                    workflow=line.workflow_id.display_name or _("this workflow"),
                ))

    def _check_the_level_holds_a_stage(self):
        """A level on no stage holds nothing up: an approver is named, no document ever waits
        for them, and without this nobody is told. Asked at the end of a save and never during
        one: a level is created before it is linked, and the seeding builds its stage after."""
        if self.env.context.get('awf_defer_wiring'):
            return
        bare = self.filtered(lambda line: not line.stage_ids)
        if not bare:
            return
        # A stage takes its levels from its own side, which leaves the cache on theirs
        # behind. Read the relation again before holding a level to account for it.
        bare.invalidate_recordset(['stage_ids'])
        for line in bare:
            if line.stage_ids:
                continue
            raise ValidationError(_(
                "The %(level)s level of %(workflow)s holds up no stage, so no document "
                "would ever wait for it and every one of them would go through "
                "unapproved.\nPick the stages this level approves at.",
                level=dict(self._fields['level'].selection).get(line.level, line.level),
                workflow=line.workflow_id.display_name or _("this workflow"),
            ))

    @api.constrains('stage_ids', 'level')
    def _check_level_once_per_stage(self):
        """No stage may ask the same level twice — it would never be asked once."""
        for line in self:
            for stage in line.stage_ids:
                twin = stage.approval_line_ids.filtered(
                    lambda other: other != line and other.level == line.level,
                )
                if twin:
                    raise ValidationError(_(
                        "%(stage)s already asks the %(level)s level. A stage cannot "
                        "carry the same level twice.",
                        stage=stage.name,
                        level=dict(self._fields['level'].selection).get(
                            line.level, line.level,
                        ),
                    ))

    @api.constrains('stage_ids', 'level', 'user_ids', 'job_id', 'approve_by',
                    'workflow_id')
    def _check_person_once_per_stage(self):
        """Nobody decides twice in the same chain: a level's people are refused at the other
        levels of its stages. Two job positions name roles, so one holder decides once as each."""
        labels = dict(self._fields['level'].selection)
        resolved = {}

        def approvers(line):
            if line.id not in resolved:
                resolved[line.id] = line._approvers()
            return resolved[line.id]

        for line in self:
            for other in line.workflow_id.approval_line_ids:
                if other == line or other.level == line.level:
                    continue
                shared = line.stage_ids & other.stage_ids
                if not shared:
                    continue
                if (line._effective_approve_by() == 'job_position'
                        and other._effective_approve_by() == 'job_position'
                        and line.job_id != other.job_id):
                    continue
                both = approvers(line) & approvers(other)
                if both:
                    raise ValidationError(_(
                        "%(who)s approves both the %(one)s and the %(two)s level of "
                        "%(stage)s.\nOne person decides once: name somebody else at "
                        "one of those levels.",
                        who=", ".join(both.mapped('name')),
                        one=labels.get(line.level, line.level),
                        two=labels.get(other.level, other.level),
                        stage=", ".join(shared.mapped('name')),
                    ))

    # --- Helpers -------------------------------------------------------------
    @api.model
    def _stages_from_vals(self, vals):
        """The stages a write is about to set, read straight out of its commands."""
        value = vals.get('stage_ids')
        stage_model = self.env['approval.workflow.stage']
        if not value:
            return stage_model
        ids = []
        for command in value:
            if isinstance(command, int):
                # A bare list of ids, which the ORM accepts for a many2many.
                ids.append(command)
            elif isinstance(command, (list, tuple)) and command:
                if command[0] == Command.SET:
                    ids.extend(command[2] or [])
                elif command[0] == Command.LINK:
                    ids.append(command[1])
        # A stage being created in the same write has no id to be read back from, so
        # it is simply not among these.
        return stage_model.browse([item for item in ids if item]).exists()

    def _approvers(self, document=None, stage=None):
        """Users allowed to decide on this level, resolved through jobs or users, and
        narrowed to the document's own company where there is one."""
        self.ensure_one()
        # Archived on purpose and not by the active flag alone: a caller reading with
        # active_test off must not be handed somebody who can no longer sign in.
        users = self._named_approvers(document).filtered('active')
        users -= self._self_approvers(document, stage)
        users -= self._already_decided(document, stage)
        if document is None or not document:
            return users
        # Asked of the document, not the model, so a record rule answers too: naming someone
        # who cannot open it would park the document where nobody can decide.
        return users.filtered(lambda user: document.with_user(user).has_access('read'))

    # --- Who this level may name ----------------------------------------------
    @api.depends('workflow_id.model_name', 'stage_ids.workflow_id.model_name')
    def _compute_allowed_approvers(self):
        """Narrow both pickers to whoever could actually approve, worked out from the
        workflow's own model, so it follows every module without naming one."""
        cache = {}
        for line in self:
            model_name = (line.workflow_id.model_name
                          or line.stage_ids[:1].workflow_id.model_name)
            if model_name not in cache:
                cache[model_name] = self._model_readers(model_name)
            users, jobs = cache[model_name]
            line.allowed_approver_ids = users
            line.allowed_job_ids = jobs

    @api.model
    def _model_readers(self, model_name):
        """The internal users who may work in the app owning `model_name`, and the jobs they
        hold. Read access answers where no app resolves, so the picker narrows rather than empties."""
        def unnarrowed():
            """Both pickers whole, for when neither an app nor an access list answers."""
            return (
                self.env['res.users'].search(
                    [('share', '=', False), ('active', '=', True)],
                ),
                self.env['hr.job'].search([]),
            )

        if not model_name or model_name not in self.env:
            return unnarrowed()

        model = self.env['ir.model'].sudo().search(
            [('model', '=', model_name)], limit=1,
        )
        xmlid = model.get_external_id().get(model.id) or ''
        module = self.env['ir.module.module'].sudo().search(
            [('name', '=', xmlid.split('.')[0])], limit=1,
        )
        # The privilege sits on a parent of the module's own category as often as on it,
        # so every ancestor counts.
        categories = self.env['ir.module.category'].browse()
        category = module.category_id
        while category:
            categories |= category
            category = category.parent_id
        groups = self.env['res.groups.privilege'].sudo().search(
            [('category_id', 'in', categories.ids)],
        ).group_ids

        if not groups:
            # No app to ask about: fall back to read access on the model itself.
            acls = self.env['ir.model.access'].sudo().search([
                ('model_id.model', '=', model_name),
                ('perm_read', '=', True),
            ])
            if not acls or any(not acl.group_id for acl in acls):
                return unnarrowed()
            groups = acls.group_id

        # all_group_ids carries the implied groups too, so Sales / Administrator is
        # found where the privilege names Sales / User.
        users = self.env['res.users'].search([
            ('share', '=', False), ('active', '=', True),
            ('all_group_ids', 'in', groups.ids),
        ])
        jobs = self.env['hr.employee'].sudo().search(
            [('user_id', 'in', users.ids)],
        ).job_id
        return users, jobs

    def _approval_company(self, document):
        """The company a job position should be resolved in, or an empty recordset."""
        self.ensure_one()
        if document is not None and document and 'company_id' in document._fields:
            company = document.company_id
            if company:
                return company
        return self.workflow_id.company_id

    def _already_decided(self, document, stage=None):
        """Whoever has already approved this document at this stage, their own level
        included: nobody is asked the same question twice, whichever level put it to them.
        A refusal is not counted — it ended the round, and the next one starts over.
        The constraint says so when saved, this when the decision is taken."""
        self.ensure_one()
        empty = self.env['res.users']
        if document is None or not document or not document.id:
            return empty
        stages = stage if stage is not None else self.stage_ids
        if not stages:
            return empty
        return self.env['approval.record'].sudo().search([
            ('res_model', '=', document._name),
            ('res_id', '=', document.id),
            ('stage_id', 'in', stages.ids),
            ('status', '=', 'approved'),
            ('is_cancelled', '=', False),
        ]).approved_user_id

    def _remaining_approvers(self, document, stage):
        """Who this level is still waiting on, once somebody has decided. Any One Approver
        is done with the first decision; Every Approver waits for each of the rest."""
        self.ensure_one()
        if self._effective_decided_by() != 'all':
            return self.env['res.users']
        return self._approvers(document, stage)

    def _named_approvers(self, document=None, stand_in=True):
        """The users this level names, through its job or by hand, before any narrowing.
        Whoever is away is replaced by their delegate, unless asked for the names as
        written. Who is asked is settled from here; what takes them out is settled above."""
        self.ensure_one()
        users = self.env['res.users']
        if self._effective_approve_by() == 'user':
            users = self.user_ids
        elif self.job_id:
            domain = [('job_id', '=', self.job_id.id)]
            company = self._approval_company(document)
            if company:
                domain.append(('company_id', 'in', company.ids))
            users = self.env['hr.employee'].sudo().search(domain).user_id
        return users._approval_stand_ins() if stand_in else users

    def _standing_in_for(self, user, document=None):
        """Whose place this user is taking at this level, if anybody's. What the history
        is stamped with, so a decision taken by a delegate reads as one."""
        self.ensure_one()
        return self._named_approvers(document, stand_in=False).filtered(
            lambda other: other != user and other._approval_stand_in() == user,
        )[:1]

    def _no_approver_message(self, document, stage):
        """Why this level has nobody left to ask. Where everyone it names raised or sent
        the document, that is the rule doing its job and the message says so."""
        self.ensure_one()
        level = dict(self._fields['level'].selection).get(self.level, self.level)
        named = self._named_approvers(document)
        if named and named <= self._self_approvers(document, stage):
            return _(
                "The %(level)s level of %(stage)s is approved only by %(named)s, who "
                "raised or sent %(document)s. That stage does not let anyone approve "
                "what they put up themselves.\n"
                "Ask somebody else to send it, or name another approver at that level.",
                level=level, stage=stage.name,
                named=', '.join(named.mapped('name')),
                document=document.display_name,
            )
        return _(
            "The %(level)s level of %(stage)s has no approver.\n"
            "Check the Approval Workflow configuration.",
            level=level, stage=stage.name,
        )

    def _self_approvers(self, document, stage=None):
        """The users a stage refuses a decision from: whoever raised the document and whoever
        sent it. Sending one for approval is standing behind it, the same as writing it."""
        self.ensure_one()
        empty = self.env['res.users']
        if document is None or not document:
            return empty
        stages = stage if stage is not None else self.stage_ids
        if not stages.filtered('block_self_approval'):
            return empty
        return document.create_uid | document.approval_submitted_uid

    # --- CRUD ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        # A level created from the Stages page names its stages and nothing else, so
        # the workflow is implied by them and filled in here.
        for vals in vals_list:
            if not vals.get('workflow_id'):
                stages = self._stages_from_vals(vals)
                if stages:
                    vals['workflow_id'] = stages[0].workflow_id.id
        lines = super().create(vals_list)
        lines.stage_ids._promote_to_approval()
        lines._wire_stages()
        lines._resync_waiting_documents()
        lines._check_levels_once_linked()
        return lines

    def write(self, vals):
        if vals.get('stage_ids') and not vals.get('workflow_id'):
            stages = self._stages_from_vals(vals)
            if stages:
                vals = dict(vals, workflow_id=stages[0].workflow_id.id)
        res = super().write(vals)
        if 'stage_ids' in vals:
            self.stage_ids._promote_to_approval()
            self._wire_stages()
            self._check_levels_once_linked()
        if APPROVER_FIELDS & set(vals):
            self._resync_waiting_documents()
        return res

    def _check_levels_once_linked(self):
        """Hold a level to having a stage, once whoever is saving it has had the chance to
        give it one. A stage creates its levels before it links them, and says so."""
        if self.env.context.get('awf_linking_levels'):
            return True
        self._check_the_level_holds_a_stage()
        return True

    def _resync_waiting_documents(self):
        """Documents already waiting still name the approvers they were given at submission.
        Say who approves again, so a change to the level reaches them."""
        for line in self:
            workflow = line.workflow_id
            model = self.env.get(workflow.model_name or '')
            if model is None or 'approva_state' not in model._fields:
                continue
            waiting = model.sudo().search([
                ('approva_state', '=', 'pending'),
                ('level_val', '=', int(line.level)),
            ])
            for document in waiting:
                stage = document.approval_stage_id
                if document.approval_workflow_id != workflow or stage not in line.stage_ids:
                    continue
                approvers = line._approvers(document, stage)
                # Read past the active flag: an approver archived since is still on the
                # document, and leaving them there is what makes it look decidable.
                held = document.sudo().with_context(
                    active_test=False,
                ).approval_user_ids
                if set(approvers.ids) == set(held.ids):
                    continue
                # Written past the active flag as well: a Set command only unlinks what it
                # can see, and an archived approver would quietly stay on the document.
                document.sudo().with_context(
                    active_test=False,
                ).approval_user_ids = [(6, 0, approvers.ids)]
                document._approval_close_activities()
                document._approval_schedule_activities(stage)
                document._approval_report_approvers(stage, line, held - approvers,
                                                    approvers)
        return True

    def _wire_stages(self):
        """Give the stages this level guards their Approve, if they have none. Skipped
        while a workflow is being saved, which runs its own pass once everything is in."""
        if self.env.context.get('awf_defer_wiring'):
            return True
        return self.stage_ids.workflow_id._wire_new_approval_stages()
