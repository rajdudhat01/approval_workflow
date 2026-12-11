# -*- coding: utf-8 -*-
import logging
import re
import secrets

from lxml import etree
from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.safe_eval import safe_eval

_logger = logging.getLogger(__name__)

MODULE = 'anansi_approval_workflow'
MIXIN = 'approval.workflow.mixin'
# Given to whatever a workflow's Applies To keys its documents on, so the workflows
# for a Project's Tasks can be reached from the Project itself.
KEY_MIXIN = 'approval.workflow.key.mixin'
CHILD_MIXIN = 'approval.workflow.child.mixin'

# Nothing is excluded in code: Sales Orders run on this engine like every other
# document. Narrowing is configuration, through EXCLUSION_PARAMETER below.
EXCLUDED_MODELS = ()

# Where a database says which of its models are not documents anybody approves. It
# narrows what the drop-down offers, never what the engine is given to.
EXCLUSION_PARAMETER = 'anansi_approval_workflow.excluded_models'

# Odoo keeps the framework's own models under these prefixes, where a `state` is a
# technical flag rather than a document status anybody approves.
TECHNICAL_PREFIXES = ('ir.', 'base.', 'bus.', 'mail.', 'res.lang', 'res.currency')

APPROVAL_STATES = [
    ('draft', 'Draft'),
    ('pending', 'Pending for Approval'),
    ('approved', 'Approved'),
]

# Where the engine keeps a document's approval: whoever can write these can place a
# document past its own approval stage, so they are the engine's to set.
ENGINE_FIELDS = (
    'approva_state',
    'level_val',
    'approval_custom_stage_id',
    'approval_parked_state',
    'approval_user_ids',
    'approval_submitted_uid',
)

# The one engine field an approval administrator fills in by hand: check_user offers
# them the approvers of a document. The verdict is never theirs to write.
MANAGER_FIELDS = ('approval_user_ids',)

ENGINE_INITIAL_VALUES = {
    'approva_state': ('draft', False),
    'level_val': (0, False),
    'approval_custom_stage_id': (False,),
    'approval_parked_state': (False, ''),
    'approval_submitted_uid': (False,),
}

# Context flag the engine sets on its own writes, and the value proving it is the
# engine's: only this process can produce it, and it never leaves the server.
ENGINE_CONTEXT = 'approval_engine'
ENGINE_TOKEN = secrets.token_urlsafe(24)

# Documents whose Applies To values are being compared around a write, so the writes
# that write makes on their lines do not compare them a second time.
WATCH_CONTEXT = 'approval_watching'

# Asks for the document's form as its own modules wrote it, with no flow drawn on it.
# Part of the view cache key, since the two readings are two different forms.
RAW_VIEW = 'awf_raw_view'

# What a stage of the flow's own is called in the document's status control: a key no
# selection value can be. The browser knows the same string.
STAGE_KEY = 'awf-stage-'

# Marks a scheduler raising and confirming in one run, so the module's own overrides
# can leave gated documents alone. A label, never a licence past the gate.
SCHEDULER_CONTEXT = 'approval_scheduler_confirm'

# The document a transition is being applied to while its model action runs, so the
# gate can tell it from the ones dragged along. Paired with the engine's token.
ACTING_CONTEXT = 'awf_acting_document'

# Documents already carried along by another document's action in this transaction,
# kept on the cursor because a cursor is one transaction and is cleared with it.
CARRIED_ALONG = '_awf_carried_along'


def carried_along(cr):
    """The (model, id) pairs some other document's action has already moved. Once let
    past as collateral a document is past, for the rest of the transaction."""
    seen = getattr(cr, CARRIED_ALONG, None)
    if seen is None:
        seen = set()
        setattr(cr, CARRIED_ALONG, seen)
        cr.postcommit.add(seen.clear)
        cr.postrollback.add(seen.clear)
    return seen

# Where a document's current approvers are kept, one table per document type.
USER_RELATION = 'awf_%s_user_rel'

# What the engine gives a document type that carries no chatter of its own: the thread
# for what has happened, the activities for what somebody still has to do.
CHATTER_MIXINS = ('mail.thread', 'mail.activity.mixin')



def declared_fields(model_cls, _seen=None):
    """Every field declared anywhere in a model class's ancestry, asked of the classes
    because _fields is not set up until the registry is full."""
    seen = _seen if _seen is not None else set()
    if id(model_cls) in seen:
        return
    seen.add(id(model_cls))
    for base in getattr(model_cls, '_base_classes__', ()):
        yield from getattr(base, '_field_definitions', ())
        yield from declared_fields(base, seen)


def _declares(model_cls, field_name):
    return any(field.name == field_name for field in declared_fields(model_cls))


def status_fields(registry, fields):
    """Which of `fields` could carry a document through a flow, in the order given:
    Odoo's own `state`, or a stored Many2one to a model that declares `fold`."""
    names = []
    for field in fields:
        # Never the engine's own: a status of this module's, not the document's.
        if (field.name in names or field.name in ENGINE_FIELDS
                or getattr(field, 'store', True) is False):
            continue
        if field.type == 'selection' and field.name == 'state':
            names.append(field.name)
        elif field.type == 'many2one':
            comodel = registry.get(field.comodel_name)
            if comodel is not None and _declares(comodel, 'fold'):
                names.append(field.name)
    return names


def can_hold_a_flow(registry, name):
    """Whether `name` is a model a document could exist in at all: records that last,
    in a table of their own, and not one of the framework's own."""
    model = registry.get(name)
    if model is None or model._abstract or model._transient or not model._auto:
        return False
    if name.startswith(TECHNICAL_PREFIXES):
        return False
    # A delegated model lives in its parent's row; approving both approves the same
    # document twice. Judged by the parent being a document in its own right.
    return not any(
        is_approval_model(registry, parent) for parent in model._inherits
    )


def offer_models(registry):
    """Every model of `registry` that may be offered in the Model drop-down: every one
    that can hold a flow, whether or not it looks like a document."""
    return [name for name in registry.models if can_hold_a_flow(registry, name)]


def engine_field_names(env):
    """Every field the engine gives a model, read off the mixin rather than listed by hand.
    display_name is left out: the mixin only restates one the model already has of its own."""
    return [
        name for name in env[MIXIN]._fields
        if name not in models.MAGIC_COLUMNS and name not in ('id', 'display_name')
    ]


def is_approval_model(registry, name):
    """Whether the workflow can drive `name` without being asked: a model that looks
    like a document, with a status and a chatter. Never judged by its name."""
    if name in EXCLUDED_MODELS or not can_hold_a_flow(registry, name):
        return False
    return bool(has_chatter(registry, name)
                and status_fields(registry, declared_fields(model_of(registry, name))))


def has_chatter(registry, name):
    """Whether `name` really carries a chatter, read off the declared
    `message_follower_ids` and never off the one this module gave the model itself."""
    if name in chatter_given(registry):
        return False
    return _declares(model_of(registry, name), 'message_follower_ids')


def flow_is_drawn_on(arch):
    """Whether the flow's own status bar is on this form, read off the arch itself
    rather than from the configuration."""
    return any(
        node.get('name') == 'approval_stage_id'
        for header in arch.iter('header')
        for node in header.iter('field')
    )


def chatter_given(registry):
    """The models of this registry the engine handed a chatter to. Kept on the registry
    because it is true of one database and not of the next."""
    given = getattr(registry, '_awf_chatter_given', None)
    if given is None:
        given = registry._awf_chatter_given = set()
    return given


def model_of(registry, name):
    return registry[name]


def configured_model_names(registry):
    """The models this database has a workflow saved for, read on a cursor of its own
    before the registry is. A failure here is logged, never a server that will not start."""
    from odoo.sql_db import db_connect  # noqa: PLC0415

    cached = getattr(registry, '_awf_configured', None)
    if cached is not None:
        return cached
    names = frozenset()
    try:
        with db_connect(registry.db_name).cursor() as cr:
            cr.execute("SET LOCAL lock_timeout = '2s'")
            cr.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = 'approval_workflow'",
            )
            if cr.fetchone():
                cr.execute(
                    "SELECT DISTINCT model_name FROM approval_workflow "
                    "WHERE model_name IS NOT NULL",
                )
                names = frozenset(row[0] for row in cr.fetchall())
    except Exception as error:
        _logger.warning(
            "%s: cannot read which models have a workflow (%s); only the models that "
            "look like documents are being given the engine on this load", MODULE, error,
        )
    registry._awf_configured = names
    return names


def _domain_field_names(domain):
    """The fields an Applies To domain is read against: its quoted words, each cut at the
    first dot. The caller drops whatever is not a field, which takes the values back out."""
    return {
        word.split('.')[0]
        for word in re.findall(r"""['"]([^'"]+)['"]""", domain or '')
        if word
    }


def domain_paths(domain, prefix=''):
    """Every field path an evaluated Applies To domain reads, in full: `amount_untaxed`,
    `order_line.product_qty`, and the paths inside an `any` / `not any` leaf."""
    paths = []
    for leaf in domain or ():
        if not isinstance(leaf, (list, tuple)) or len(leaf) != 3:
            continue
        path, operator, value = leaf
        if not isinstance(path, str):
            continue
        path = prefix + path
        if operator in ('any', 'not any') and isinstance(value, (list, tuple)):
            paths.extend(domain_paths(value, path + '.'))
        elif path not in paths:
            paths.append(path)
    return paths


def applies_to_fields(registry):
    """Which fields each model's Applies To is read against, on a cursor of its own before
    the registry. It lets a document rework its workflow the moment one of them changes."""
    from odoo.sql_db import db_connect  # noqa: PLC0415

    cached = getattr(registry, '_awf_applies_to', None)
    if cached is not None:
        return cached
    found = {}
    try:
        with db_connect(registry.db_name).cursor() as cr:
            cr.execute("SET LOCAL lock_timeout = '2s'")
            cr.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = 'approval_workflow'",
            )
            if cr.fetchone():
                cr.execute(
                    "SELECT model_name, applies_to_domain FROM approval_workflow "
                    "WHERE model_name IS NOT NULL AND applies_to_domain IS NOT NULL",
                )
                for model_name, domain in cr.fetchall():
                    found.setdefault(model_name, set()).update(_domain_field_names(domain))
    except Exception as error:
        _logger.warning(
            "%s: cannot read what the Applies To domains are read against (%s); a "
            "document will work its workflow out when it is reloaded rather than as "
            "the fields it is chosen by change", MODULE, error,
        )
    result = {name: frozenset(names) for name, names in found.items()}
    registry._awf_applies_to = result
    return result


def approval_models(registry):
    """Every model of `registry` that has the engine, or would be given it: the ones
    that look like documents, plus the ones somebody has drawn a flow for."""
    configured = configured_model_names(registry)
    return [
        name for name in registry.models
        if is_approval_model(registry, name)
        or (name in configured and name not in EXCLUDED_MODELS
            and can_hold_a_flow(registry, name))
    ]


def key_model_names(registry):
    """The models some Applies To keys its documents on. Worked out against the registry in
    hand, so a model not loaded yet simply is not one yet; the next load asks again."""
    names = set()
    for model_name, domain in configured_domains(registry).items():
        model = registry.models.get(model_name)
        if model is None:
            continue
        wanted = _domain_field_names(domain)
        for field in declared_fields(registry[model_name]):
            if field.name in wanted and field.type == 'many2one' and field.comodel_name:
                names.add(field.comodel_name)
    return names


def configured_domains(registry):
    """Every model's Applies To domains as one string per model, read on a cursor of its
    own before the registry is, exactly as the model names are."""
    from odoo.sql_db import db_connect  # noqa: PLC0415

    cached = getattr(registry, '_awf_domains', None)
    if cached is not None:
        return cached
    found = {}
    try:
        with db_connect(registry.db_name).cursor() as cr:
            cr.execute("SET LOCAL lock_timeout = '2s'")
            cr.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = 'approval_workflow'",
            )
            if cr.fetchone():
                cr.execute(
                    "SELECT model_name, applies_to_domain FROM approval_workflow "
                    "WHERE model_name IS NOT NULL AND applies_to_domain IS NOT NULL",
                )
                for model_name, domain in cr.fetchall():
                    found[model_name] = '%s %s' % (found.get(model_name, ''), domain)
    except Exception as error:
        _logger.warning(
            "%s: cannot read the Applies To domains (%s); the records they key on are "
            "not being given the approval button", MODULE, error,
        )
    registry._awf_domains = found
    return found


# One definition class per model, built once per process and reused by every database.
_definitions = {}
_key_definitions = {}


def _keep_module_honest(model_cls, definition):
    """Let `_module` go on naming the module that really extended the model last, or
    the module defining it never gets an external id and its security file fails."""
    for base in model_cls._base_classes__:
        module = base.__dict__.get('_module')
        if base is not definition and module:
            model_cls._module = module
            return


def inject_approval_models(registry, names):
    """Give the approval-capable models among `names` the engine, as a hand-written
    `_inherit` would, but decided per database. Returns the names it extended."""
    from odoo.orm.model_classes import add_to_registry  # noqa: PLC0415

    configured = configured_model_names(registry)
    extended = []
    for name in sorted(names):
        wanted = is_approval_model(registry, name) or (
            name in configured and name not in EXCLUDED_MODELS
            and can_hold_a_flow(registry, name)
        )
        if not wanted:
            continue
        # Asked before the model is extended: afterwards the class carries a chatter
        # either way, and the two cases could not be told apart.
        chatter = has_chatter(registry, name)
        definition = _definitions.get((name, chatter))
        if definition is None:
            definition = _definitions[(name, chatter)] = type('ApprovalDocument', (models.Model,), {
                # _register keeps it out of MetaModel's per-module list: it is added
                # to a registry by the call below, never by module load.
                '_register': False,
                '_name': name,
                # A chatter as well where the model has none of its own: the flow's
                # decisions are written there and nowhere else.
                '_inherit': [name, MIXIN] if chatter else [name, MIXIN, *CHATTER_MIXINS],
                '_module': MODULE,
                # A relation table of its own: the name Odoo derives may already be
                # in use by the model, and two fields cannot share a table.
                'approval_user_ids': fields.Many2many(
                    'res.users', relation=USER_RELATION % name.replace('.', '_'),
                    column1='doc_id', column2='user_id',
                    string="Approval Users", copy=False,
                ),
            })
        if definition not in getattr(registry[name], '_base_classes__', ()):
            try:
                introduced = dict(registry[name]._inherit_module)
                add_to_registry(registry, definition)
                # Put back what extending displaced: every parent but the one added
                # here is still owed to whoever really brought it.
                registry[name]._inherit_module.update(introduced, **{MIXIN: MODULE})
                if not chatter:
                    chatter_given(registry).add(name)
                extended.append(name)
            except Exception:
                _logger.exception("%s: cannot give %s the approval workflow", MODULE, name)
                continue
        # Every load, not only ours: the module just read in may be the model's
        # newest extender, and it is that module the reflection has to credit.
        _keep_module_honest(registry[name], definition)
    return extended + inject_key_models(registry, names) + inject_child_models(registry)


def inject_key_models(registry, names):
    """Give the models a workflow keys its documents on the key mixin, so each of their
    records can reach the workflows configured for its documents."""
    from odoo.orm.model_classes import add_to_registry  # noqa: PLC0415

    keys = key_model_names(registry)
    extended = []
    for name in sorted(set(names) & keys):
        if KEY_MIXIN not in registry.models or name not in registry.models:
            continue
        definition = _key_definitions.get(name)
        if definition is None:
            definition = _key_definitions[name] = type('ApprovalKey', (models.Model,), {
                '_register': False,
                '_name': name,
                '_inherit': [name, KEY_MIXIN],
                '_module': MODULE,
            })
        if definition not in getattr(registry[name], '_base_classes__', ()):
            try:
                introduced = dict(registry[name]._inherit_module)
                add_to_registry(registry, definition)
                registry[name]._inherit_module.update(introduced, **{KEY_MIXIN: MODULE})
                extended.append(name)
            except Exception:
                _logger.exception(
                    "%s: cannot give %s the approval workflow button", MODULE, name)
                continue
        _keep_module_honest(registry[name], definition)
    return extended


_child_definitions = {}


def child_links(registry):
    """For every line model of a document a workflow drives, the documents it belongs to.
    Only lines tied back by a plain Many2one, as Order Lines are."""
    links = {}
    for parent in configured_model_names(registry):
        if parent in EXCLUDED_MODELS or parent not in registry.models:
            continue
        for field in declared_fields(registry[parent]):
            if field.type != 'one2many' or getattr(field, 'compute', None):
                continue
            comodel = getattr(field, 'comodel_name', None)
            inverse = getattr(field, 'inverse_name', None)
            if not comodel or not inverse or comodel not in registry.models:
                continue
            back = next(
                (item for item in declared_fields(registry[comodel]) if item.name == inverse),
                None,
            )
            if back is None or back.type != 'many2one' or back.comodel_name != parent:
                continue
            links.setdefault(comodel, set()).add((parent, inverse))
    return links


def inject_child_models(registry):
    """Give those line models the watcher that compares their document's Applies To
    values around a change made to the lines directly."""
    from odoo.orm.model_classes import add_to_registry  # noqa: PLC0415

    if CHILD_MIXIN not in registry.models:
        return []
    links = child_links(registry)
    registry._awf_child_links = links
    extended = []
    for name in sorted(links):
        definition = _child_definitions.get(name)
        if definition is None:
            definition = _child_definitions[name] = type('ApprovalChild', (models.Model,), {
                '_register': False,
                '_name': name,
                '_inherit': [name, CHILD_MIXIN],
                '_module': MODULE,
            })
        if definition not in getattr(registry[name], '_base_classes__', ()):
            try:
                introduced = dict(registry[name]._inherit_module)
                add_to_registry(registry, definition)
                registry[name]._inherit_module.update(introduced, **{CHILD_MIXIN: MODULE})
                extended.append(name)
            except Exception:
                _logger.exception("%s: cannot watch the lines of %s", MODULE, name)
                continue
        _keep_module_honest(registry[name], definition)
    return extended


class ApprovalWorkflowMixin(models.AbstractModel):
    """The stage engine every ERP document runs on, with the flow itself kept as
    configuration on approval.workflow."""

    _name = MIXIN
    _description = 'Approval Workflow Mixin'

    approva_state = fields.Selection(
        APPROVAL_STATES, string="Approval Status", tracking=True, copy=False,
        default='draft',
    )
    user_approve_boolean = fields.Boolean(
        string="User Approved", compute='_compute_user_approve',
    )
    approval_user_ids = fields.Many2many(
        'res.users', column1='doc_id', column2='user_id',
        string="Approval Users", copy=False,
    )
    approval_submitted_uid = fields.Many2one(
        'res.users', string="Sent For Approval By", copy=False, readonly=True,
        help="Who last sent this document for approval. Barred from approving it "
             "where the stage says the requester cannot.",
    )
    approval_level_ids = fields.One2many(
        'approval.record', string="Approval Levels", compute='_compute_approval_level_ids',
    )
    level_val = fields.Integer(string="Level value", copy=False)
    check_user = fields.Boolean(string="Check", compute='_compute_check_user')
    approval_enabled = fields.Boolean(
        string="Approval Required", compute='_compute_approval_enabled',
        help="An active approval workflow is configured for this document type.",
    )
    approval_workflow_id = fields.Many2one(
        'approval.workflow', string="Workflow", compute='_compute_approval_workflow_id',
    )
    approval_workflow_ref = fields.Integer(
        string="Workflow Id", compute='_compute_approval_workflow_id',
        # The flow bar narrows its stages on this rather than on the workflow itself,
        # so the screen never has to read the configuration to draw the document.
    )
    # Named for the custom stages it once held; it now holds whichever stage the flow
    # placed the document on. The name is kept so no database has to be rewritten.
    approval_custom_stage_id = fields.Many2one(
        'approval.workflow.stage', string="Parked On", copy=False, index='btree_not_null',
        ondelete='set null',
        help="The stage the flow placed this document on. Empty for a document the "
             "workflow has never moved, which then simply shows its own status.",
    )
    approval_parked_state = fields.Char(
        string="Parked At", copy=False,
        help="The document's own status at the moment it was placed there. The placing "
             "holds only while the status has not moved underneath it.",
    )
    approval_stage_id = fields.Many2one(
        'approval.workflow.stage', string="Stage", compute='_compute_approval_stage_id',
        help="Where the document stands in the configured flow: its own status, or the "
             "stage it is parked on.",
    )
    approval_native_actions = fields.Json(
        string="Actions The Flow Drives", compute='_compute_approval_native_actions',
        help="The model's own actions the flow offers on the stage this document "
             "stands on. The document's own header button for each of them is hidden.",
    )
    approval_status_label = fields.Char(
        string="Approval", compute='_compute_approval_status_label',
        help="The approval in words, for a document that keeps its own status bar: "
             "where the flow stands and what it is waiting for. Empty while the "
             "document's own bar already says it.",
    )
    approval_transition_ids = fields.Many2many(
        'approval.workflow.transition', string="Available Steps",
        compute='_compute_approval_transition_ids',
        help="The buttons of the configured flow the acting user may press on this "
             "document as it stands. Every one of the flow's header buttons is shown "
             "only while it is one of these.",
    )
    approval_status_options = fields.Json(
        string="Statuses The Flow Knows", compute='_compute_approval_status_options',
        help="Every stage of the configured flow as a row of the document's own status "
             "control — the model's own statuses and the flow's own stages together, in "
             "flow order — with the field they belong to and the button that leads to "
             "each. What that control offers while a flow drives the document, in place "
             "of the list it was written with. Empty where no flow drives it.",
    )

    # --- The form ------------------------------------------------------
    @api.model
    def _get_view_cache_key(self, view_id=None, view_type='form', **options):
        """The key Odoo caches a composed view under, told about RAW_VIEW: two different
        forms come back for one view id, and one key would hand out either for both."""
        return super()._get_view_cache_key(view_id, view_type, **options) + (
            bool(self.env.context.get(RAW_VIEW)),
        )

    @api.model
    def _get_view(self, view_id=None, view_type='form', **options):
        """The document's form with the flow on it: header, bar, buttons, chatter.
        Drawn as the form is rendered, and written into no view anywhere."""
        arch, view = super()._get_view(view_id, view_type, **options)
        if view_type != 'form' or self.env.context.get(RAW_VIEW):
            return arch, view
        workflows = self.env['approval.workflow'].sudo()
        try:
            if workflows._flow_belongs_on(self._name, view):
                workflows._draw_flow_on(self._name, arch)
                self._approval_draw_chatter(arch)
        except Exception:
            # A form is worth more than the flow on it: whatever could not be read,
            # the document still has to open.
            _logger.exception(
                "%s: cannot draw the flow on the form of %s", MODULE, self._name,
            )
        return arch, view

    @api.model
    def _approval_draw_chatter(self, arch):
        """Give `arch` a chatter, if the document really is a thread, the form shows
        none, the flow is on it, and there is a sheet of its own to put it after."""
        if 'message_follower_ids' not in self._fields:
            return False
        if arch.find('.//chatter') is not None:
            return False
        if not flow_is_drawn_on(arch):
            return False
        sheet = arch.find('sheet')
        if sheet is None:
            return False
        arch.insert(list(arch).index(sheet) + 1, etree.Element('chatter'))
        return True

    # --- The document's own status --------------------------------------
    @api.model
    def _approval_status_candidates(self):
        """Every field of this model that could be the status a flow runs on."""
        return status_fields(self.env.registry, self._fields.values())

    @api.model
    def _approval_status_field(self):
        """The one it really keeps it in: the configured field, else the model's form.
        Asked of the workflow, because which field a flow runs on is now a choice."""
        return self.env['approval.workflow']._model_status_field(self._name)

    @api.model
    def _approval_status_key(self, value):
        """A status as the flow writes it down: a selection value, or a stage's name.
        Never a stage's id, which says which copy of a status rather than which one."""
        field = self._approval_status_field()
        if not field:
            return False
        if self._fields[field].type != 'many2one':
            if isinstance(value, models.BaseModel):
                value = value.id
            return str(value) if value else False
        if not isinstance(value, models.BaseModel):
            try:
                value = self.env[self._fields[field].comodel_name].browse(int(value))
            except (TypeError, ValueError):
                return False
        if not value:
            return False
        key = self.env['approval.workflow']._stage_key(value.sudo().display_name)
        return key or False

    def _approval_status(self):
        """Where this document's own status stands, as the flow writes it down."""
        self.ensure_one()
        field = self._approval_status_field()
        return self._approval_status_key(self[field]) if field else False

    def _approval_status_record(self, key):
        """The record to put this document on for it to hold the status `key`: by name,
        and only among the stages the document itself says are its own."""
        self.ensure_one()
        field = self._fields[self._approval_status_field()]
        comodel = self.env[field.comodel_name].sudo()
        workflow = self.env['approval.workflow']
        domain = self._approval_status_domain(field)
        named = comodel.search(domain).filtered(
            lambda rec: workflow._stage_key(rec.display_name) == key,
        )[:1]
        if named or not domain:
            return named
        # Named if it can be: asking a workflow that is not there for the stage's
        # name would raise out of the explanation rather than give it.
        flow = self._approval_flow()
        stage = (flow._stage_for_native(key) if flow
                 else self.env['approval.workflow.stage'])
        raise ValidationError(_(
            "%(document)s cannot be moved to %(stage)s: it has no %(field)s of that "
            "name.\n"
            "Add it where this document takes its %(field)s from, or take the stage "
            "out of the %(workflow)s workflow.",
            document=self.display_name,
            stage=stage.name or key,
            field=field.string or field.name,
            workflow=self._approval_flow().display_name,
        ))

    def _approval_status_domain(self, field):
        """Which of a stage model's records are this document's, read from the domain
        its own field offers them with. A domain that cannot be read is no domain."""
        self.ensure_one()
        domain = field.domain
        if callable(domain):
            try:
                domain = domain(self)
            except Exception:
                return []
        if isinstance(domain, str):
            values = {}
            for name in set(re.findall(r'[A-Za-z_]\w*', domain)) & set(self._fields):
                try:
                    value = self[name]
                except Exception:
                    continue
                if isinstance(value, models.BaseModel):
                    value = (value.id if self._fields[name].type == 'many2one'
                             else value.ids)
                values[name] = value
            try:
                domain = safe_eval(domain, dict(values, uid=self.env.uid))
            except Exception:
                return []
        return list(domain or [])

    def _approval_engine_call(self):
        """Whether this call is one the engine itself made. Proved by a token only this
        process can produce, so a context a client sent never answers yes."""
        return self.env.context.get(ENGINE_CONTEXT) == ENGINE_TOKEN

    @api.model
    def _approval_engine_context(self, **extra):
        """The context the engine marks its own calls with."""
        return dict(extra, **{ENGINE_CONTEXT: ENGINE_TOKEN})

    def _approval_acting(self, stage):
        """This document as a model action is run on it, told which stage it is going
        to and which document is the one somebody pressed a button on."""
        return self.with_context(**{
            'awf_target_stage': stage.id,
            ACTING_CONTEXT: (ENGINE_TOKEN, '%s,%s' % (self._name, self.id)),
        })

    def action_approval_set_status(self):
        """Put the document into the status the flow is moving it into: the Reached By
        of a document type whose own status bar is clickable."""
        self.ensure_one()
        stage = self.env['approval.workflow.stage'].browse(
            self.env.context.get('awf_target_stage') or 0,
        )
        field = self._approval_status_field()
        if not field or not stage.native_value:
            return True
        value = stage.native_value
        if self._fields[field].type == 'many2one':
            record = self._approval_status_record(value)
            if not record:
                # The document says nothing about which records are its own, so the
                # flow still moves and it waits with the status it had.
                return True
            value = record.id
        return self.write({field: value})

    # --- CRUD ----------------------------------------------------------
    @api.model
    def _approval_guard_fields(self, vals):
        """Refuse a hand-written change to the fields the approval is kept in. An approval
        administrator picks who approves; whether it was approved is the flow's to say."""
        if self.env.su or self._approval_engine_call():
            return
        touched = [name for name in ENGINE_FIELDS if name in vals]
        if touched and self.env.user.has_group(
                'anansi_approval_workflow.group_approval_manager'):
            touched = [name for name in touched if name not in MANAGER_FIELDS]
        if not touched:
            return
        labels = ', '.join(sorted(
            self._fields[name].string or name for name in touched
        ))
        raise AccessError(_(
            "%(fields)s is kept by the approval workflow and cannot be set by hand.\n"
            "Use the buttons on the document to move it through its flow.",
            fields=labels,
        ))

    @api.model
    def _approval_drop_initial_values(self, vals):
        """Drop engine fields that only carry the value a new document starts with."""
        vals = dict(vals)
        for name, initial in ENGINE_INITIAL_VALUES.items():
            if name in vals and vals[name] in initial:
                del vals[name]
        if 'approval_user_ids' in vals and not any(
            command[0] == 4 or (command[0] == 6 and command[2])
            for command in vals['approval_user_ids'] or []
        ):
            del vals['approval_user_ids']
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        vals_list = [self._approval_drop_initial_values(vals) for vals in vals_list]
        for vals in vals_list:
            self._approval_guard_fields(vals)
        records = super().create(vals_list)
        # Arriving in a status is gated whichever way it is arrived at. Creating is a
        # way in too, and the only one the gate on write() cannot see.
        if records and records._approval_watched() and not records._approval_automatic():
            records._approval_fix_created_status()
        return records

    def _approval_fix_created_status(self):
        """Put back a document created past an approval it never cleared: it starts its flow
        again and goes up for approval, rather than being refused and losing the import."""
        for rec in self:
            workflow = rec._approval_flow()
            field = rec._approval_status_field()
            if not workflow or not field:
                continue
            status = rec._approval_status()
            # A flow running beside the document's status, rather than on it, says
            # nothing about where a status puts the document.
            if not workflow._stage_for_native(status):
                continue
            start = workflow._ordered_stages()[:1]
            if not start or not start.native_value or start.native_value == status:
                continue
            blocking = rec._approval_blocking_stages(status)
            if not blocking:
                continue
            given = workflow._stage_for_native(status)
            rec.with_context(**rec._approval_engine_context()).write({
                field: start.native_value,
            })
            rec._approval_log_created_back(given, start, blocking)
        return True

    def _approval_log_created_back(self, given, start, blocking):
        """Say so on the document: an import quietly corrected misleads whoever ran it
        as surely as one that quietly skips the approval."""
        self.ensure_one()
        if not hasattr(self, 'message_post'):
            return
        self.sudo().message_post(body=_(
            "Created as %(given)s, which is past %(stages)s. Put back to %(start)s: a "
            "document cannot be created past an approval it has not been given.",
            given=given.name, start=start.name,
            stages=', '.join(blocking.mapped('name')),
        ))

    def write(self, vals):
        """Gate the document's own status, whichever road the change came in by.
        A move no further forward than where it stands sends it back to the start."""
        self._approval_guard_fields(vals)
        material = bool(set(vals) - set(ENGINE_FIELDS))
        watch = self._approval_watch_start() if material else {}
        # Read before the change, so only a breach this change opens is refused and one
        # the document already stood in is left alone.
        breached = self._approval_breaches() if material else set()
        rewind = self.browse()
        field = self._approval_status_field() if self._approval_watched() else False
        status = self._approval_status_key(vals.get(field)) if field in vals else False
        if status:
            # Only where the status really changes: saving a form sends every field, and writing
            # a document its own status back is not a move anywhere.
            moved = self.filtered(lambda rec: rec._approval_status() != status)
            carried = moved.filtered(lambda rec: rec._approval_moves_on(status))
            carried._check_approval(target_state=status)
            rewind = (moved - carried).filtered(
                lambda rec: rec.approva_state != 'draft'
                and rec._approval_steps_back(status),
            )
        # A document whose Applies To fields change can land under another workflow,
        # and an approval given under the one it is leaving does not come with it.
        before = (
            {rec.id: rec.approval_workflow_id.id for rec in self}
            if any(name in vals for name in self._approval_workflow_depends()) else {}
        )
        if watch:
            watching = tuple(self.env.context.get(WATCH_CONTEXT) or ()) + tuple(
                (self._name, rec_id) for rec_id in watch
            )
            res = super(ApprovalWorkflowMixin, self.with_context(
                **{WATCH_CONTEXT: watching})).write(vals)
        else:
            res = super().write(vals)
        if before:
            # Read again rather than relied upon: the document has to work its workflow
            # out afresh here even on a registry whose depends predate this domain.
            self.invalidate_recordset(['approval_workflow_id'])
            rewind |= self.filtered(
                lambda rec: rec.approval_workflow_id.id != before.get(rec.id)
                and (rec.approva_state not in (False, 'draft')
                     or rec.approval_custom_stage_id or rec.level_val
                     or rec.approval_user_ids),
            )
        if rewind:
            rewind._approval_reset()
        if watch:
            self._approval_watch_finish(watch, already_reset=rewind)
        self._approval_refuse_new_breach(breached, watch)
        if 'approval_user_ids' in vals and not self._approval_engine_call():
            self._approval_guard_hand_picked()
        return res

    def _approval_cannot_open(self, users):
        """Which of ``users`` cannot so much as read this document: being able to decide starts
        with being able to see what is being decided."""
        self.ensure_one()
        blind = self.env['res.users']
        for user in users:
            try:
                self.with_user(user).check_access('read')
            except AccessError:
                blind |= user
        return blind

    def _approval_guard_hand_picked(self):
        """An approver list set by hand is still subject to the stage's own rule: it is the
        document's rule, not a default the engine applies only when it fills the list itself."""
        for rec in self:
            blind = rec._approval_cannot_open(rec.approval_user_ids)
            if blind:
                raise ValidationError(_(
                    "%(users)s cannot open %(document)s, so naming them an approver "
                    "would leave it waiting on a decision they can never take.\n"
                    "Give them access to it, or name somebody else.",
                    users=', '.join(blind.mapped('name')),
                    document=rec.display_name,
                ))
            stage = rec.approval_stage_id
            if not stage or not stage.is_approval:
                continue
            line = stage._line_for_level(rec.level_val or 1) or stage._first_line()
            if not line:
                continue
            barred = line._self_approvers(rec, stage) & rec.approval_user_ids
            if barred:
                raise ValidationError(_(
                    "%(users)s raised or sent %(document)s, and %(stage)s does not let "
                    "them approve it.\nTake them off the approvers, or turn off "
                    "Requester Cannot Approve on the stage.",
                    users=', '.join(barred.mapped('name')),
                    document=rec.display_name, stage=stage.name,
                ))
        return True

    # --- Changed into a workflow it has already gone past ----------------
    def _approval_stages_passed(self):
        """The approval stages the document's own status stands past, whether or not it
        was ever given them."""
        self.ensure_one()
        empty = self.env['approval.workflow.stage']
        workflow = self._approval_flow()
        if not workflow or self._approval_gate_skipped():
            return empty
        stage = workflow._stage_for_native(self._approval_status())
        ordered = list(workflow._ordered_stages())
        # A status the flow has no place in its order for — an abandonment, or one kept
        # off the document's own bar — is not somewhere an approval was gone by.
        if not stage or stage.fold or stage not in ordered:
            return empty
        return empty.browse([
            item.id for item in ordered[:ordered.index(stage)] if item._applies_to()
        ])

    def _approval_breach(self):
        """The approval stages this document stands past without having been given them. Asked
        of a document holding no approval; one that holds one is answered by the watch instead."""
        self.ensure_one()
        if not self.approval_enabled or self.approva_state not in (False, 'draft'):
            return self.env['approval.workflow.stage']
        return self._approval_stages_passed() - self._approval_satisfied_stages()

    def _approval_breaches(self):
        """Which of these documents already stand past an approval they never had."""
        if self._approval_engine_call() or not self.ids:
            return set()
        return {rec.id for rec in self if rec._approval_breach()}

    def _approval_refuse_new_breach(self, breached, watch):
        """Refuse a change that carries a document under a workflow whose approval it
        has already gone past: outside the flow when it went by is not approved."""
        if self._approval_engine_call():
            return True
        asking = self - self.browse(list(watch or ()))
        # Read afresh rather than off the cache: which workflow a document falls under is
        # computed, and on some models the change just made has not reached it yet.
        asking.invalidate_recordset(['approval_workflow_id', 'approval_enabled'])
        for rec in asking:
            if rec.id in breached:
                continue
            blocking = rec._approval_breach()
            if blocking:
                raise ValidationError(_(
                    "%(document)s now has to pass %(stages)s, which it has already "
                    "gone by unapproved. Undo the change, or have it approved first.",
                    document=rec.display_name,
                    stages=', '.join(blocking.mapped('name')),
                ))
        return True

    # --- Re-approval when the Applies To values change -------------------
    def _approval_change_window(self):
        """Whether a change to the Applies To values affects the approval: while it waits, or
        stands where Approve led it. Once the flow has moved it further, never."""
        self.ensure_one()
        if self.approva_state not in ('pending', 'approved'):
            return False
        stage = self.approval_stage_id
        if not stage:
            return False
        if stage.is_approval:
            return True
        approval_stages = stage.workflow_id.sudo().stage_ids.filtered('is_approval')
        reached_by_approval = self.env['approval.workflow.stage'].union(*(
            item._transitions_of_kind('approve').next_stage_id for item in approval_stages
        ))
        return stage in reached_by_approval

    @api.model
    def _approval_plain(self, value):
        if isinstance(value, models.BaseModel):
            return tuple(sorted(value.ids))
        if isinstance(value, float):
            return round(value, 6)
        return value

    def _approval_condition_values(self, workflow):
        """The values this document holds for every watched field path: a plain value for its
        own fields, one per line for a path through its lines, so a line edit counts."""
        self.ensure_one()
        rec = self.sudo()
        values = {}
        for path in workflow._recheck_paths(self):
            names = path.split('.')
            try:
                if len(names) == 1:
                    values[path] = self._approval_plain(rec[names[0]])
                else:
                    holders = rec.mapped('.'.join(names[:-1]))
                    values[path] = tuple(sorted(
                        ((holder.id, self._approval_plain(holder[names[-1]]))
                         for holder in holders),
                        key=lambda item: item[0],
                    ))
            except Exception:
                continue
        return values

    def _approval_watch_start(self):
        """Before a change: the workflow and the Applies To values of every document
        here whose approval the change could affect."""
        if self._approval_engine_call() or not self.ids:
            return {}
        watch = {}
        for rec in self:
            if not rec.id or not rec._approval_change_window():
                continue
            workflow = rec._approval_flow()
            if workflow:
                watch[rec.id] = (workflow, rec._approval_condition_values(workflow))
        return watch

    def _approval_path_label(self, path):
        labels = []
        model = self
        for name in path.split('.'):
            field = model._fields.get(name)
            if field is None:
                return path
            labels.append(field.string or name)
            if field.relational:
                model = self.env[field.comodel_name]
        return ' › '.join(labels)

    def _approval_describe_change(self, path, old, new):
        label = self._approval_path_label(path)
        if '.' in path or isinstance(old, tuple) or isinstance(new, tuple):
            return label
        if isinstance(old, (int, float)) and isinstance(new, (int, float)) \
                and not isinstance(old, bool) and not isinstance(new, bool):
            return "%s (%s → %s)" % (label, '{:,.2f}'.format(old), '{:,.2f}'.format(new))
        return "%s (%s → %s)" % (label, old, new)

    def _approval_watch_finish(self, watch, already_reset=None):
        """After a change: a document that moved and still meets its workflow goes up for
        approval again; one that no longer meets it has its approval cleared."""
        already_reset = already_reset or self.browse()
        to_reset = self.browse()
        notes = []
        for rec in self.browse(list(watch)).exists():
            workflow, before = watch[rec.id]
            after = rec._approval_condition_values(workflow)
            changed = [path for path in before if before[path] != after.get(path)]
            if not changed:
                continue
            rec.invalidate_recordset(['approval_workflow_id'])
            still_applies = self.env['approval.workflow']._workflow_for(rec) == workflow
            approved = rec.approva_state == 'approved' or rec.approval_level_ids.filtered(
                lambda line: not line.is_cancelled and line.approval_status,
            )
            if still_applies and not approved:
                continue
            changes = ', '.join(
                rec._approval_describe_change(path, before[path], after.get(path))
                for path in changed
            )
            # Resetting only answers while the document still waits. Once the approval carried it
            # onward, clearing it would leave it where it was never cleared to be: refuse instead.
            passed = rec._approval_stages_passed() if still_applies else None
            if passed:
                raise ValidationError(_(
                    "%(changes)s changed on %(document)s, which the approval it was "
                    "given has already carried past %(stages)s. Undo the change, or "
                    "take the document back before changing it.",
                    changes=changes, document=rec.display_name,
                    stages=', '.join(passed.mapped('name')),
                ))
            if rec not in already_reset:
                to_reset |= rec
            if still_applies:
                body = _(
                    "%(changes)s changed after approval. The approval has been reset: "
                    "send %(document)s for approval again.",
                    changes=changes, document=rec.display_name,
                )
            else:
                body = _(
                    "%(changes)s changed and %(document)s no longer meets the conditions "
                    "of the %(workflow)s workflow. Its approval has been cleared; no "
                    "approval is needed.",
                    changes=changes, document=rec.display_name, workflow=workflow.name,
                )
            notes.append((rec, body))
        if to_reset:
            to_reset._approval_reset()
        for rec, body in notes:
            if hasattr(rec, 'message_post'):
                rec.sudo().message_post(body=body)
        return True

    def _compute_field_value(self, field):
        """Gate the status even where the model works it out instead of writing it, as
        a Transfer does. Asked as a standing rule, not as the forward move write reads."""
        super()._compute_field_value(field)
        if not self._approval_watched() or field.name != self._approval_status_field():
            return
        for rec in self.filtered('approval_enabled'):
            status = rec._approval_status()
            target = rec._approval_flow()._stage_for_native(status)
            if target and not target.fold:
                rec._check_approval(target_state=status)

    # --- Compute -------------------------------------------------------
    @api.depends_context('uid')
    @api.depends('approva_state', 'approval_user_ids')
    def _compute_user_approve(self):
        for rec in self:
            rec.user_approve_boolean = self.env.user in rec.approval_user_ids

    @api.depends_context('uid')
    def _compute_check_user(self):
        """Whether the current user may hand-pick the approvers of a document."""
        is_manager = self.env.su or self.env.user.has_group(
            'anansi_approval_workflow.group_approval_manager',
        )
        for rec in self:
            rec.check_user = is_manager

    @api.depends('approva_state', 'level_val', 'approval_custom_stage_id')
    def _compute_approval_level_ids(self):
        empty = self.env['approval.record']
        # A record being created has no database id yet, so it has no history either.
        saved = self.filtered('id')
        by_res_id = {}
        if saved:
            records = empty.search([
                ('res_model', '=', self._name),
                ('res_id', 'in', saved.ids),
                # A step set aside belongs to a document this database cannot reach
                # any more, so it stays in the history and out of the engine.
                ('orphan_state', '=', False),
            ])
            for record in records:
                by_res_id[record.res_id] = by_res_id.get(record.res_id, empty) | record
        for rec in self:
            rec.approval_level_ids = by_res_id.get(rec.id, empty)

    @api.model
    def _approval_workflow_depends(self):
        """The fields this model's Applies To is read against, so picking a Project reworks the
        workflow without a reload. Own fields only, first path segment only."""
        return tuple(sorted(
            name for name in applies_to_fields(self.env.registry).get(self._name, ())
            if name in self._fields
        ))

    @api.depends(lambda self: self._approval_workflow_depends())
    @api.depends_context('company')
    def _compute_approval_workflow_id(self):
        """The workflow that drives this document: the narrowest one that matches it.
        Asked per record, off a shortlist cached per (model, company)."""
        workflow_model = self.env['approval.workflow']
        for rec in self:
            workflow = workflow_model._workflow_for(rec)
            rec.approval_workflow_id = workflow
            rec.approval_workflow_ref = workflow.id

    def _approval_flow(self):
        """The workflow driving this document, read as the engine. Which flow governs a
        document is settled the same for every reader; the configuration is not theirs."""
        return self.approval_workflow_id.sudo()

    @api.depends('approval_workflow_id')
    def _compute_approval_enabled(self):
        for rec in self:
            workflow = rec._approval_flow()
            rec.approval_enabled = bool(workflow and workflow.stage_ids)

    @api.depends(lambda self: tuple(self._approval_status_candidates()) + (
        'approval_custom_stage_id', 'approval_parked_state', 'approval_workflow_id',
    ))
    def _compute_approval_stage_id(self):
        """Where the flow last placed the document, else its own status. The placing
        counts only while the document has not moved natively underneath it."""
        for rec in self:
            workflow = rec._approval_flow()
            if not workflow:
                rec.approval_stage_id = False
                continue
            parked = rec.approval_custom_stage_id
            status = rec._approval_status()
            # A stage standing for a status of the document's own holds it only while it really
            # has that status: an action that did not deliver it leaves the document where it was.
            if (parked and parked.workflow_id == workflow
                    and rec.approval_parked_state == status
                    and (not parked.native_value or parked.native_value == status)):
                rec.approval_stage_id = parked
            else:
                rec.approval_stage_id = (
                    workflow._stage_for_native(status) or rec._approval_first_stage()
                )

    def _approval_first_stage(self):
        """Where a document stands before the flow ever placed it: nowhere while the flow runs
        on a status of its own, the flow's own first stage where it does not."""
        self.ensure_one()
        workflow = self._approval_flow()
        if not workflow:
            return self.env['approval.workflow.stage']
        if self._approval_status_field() and any(workflow.stage_ids.mapped('native_value')):
            return self.env['approval.workflow.stage']
        return workflow._ordered_stages()[:1]

    @api.depends('approval_stage_id', 'approval_enabled')
    def _compute_approval_native_actions(self):
        """Which of the model's own actions this stage's buttons already run. Per stage
        rather than per user, so the answer does not change under a non-approver."""
        for rec in self:
            rec.approval_native_actions = sorted({
                method
                for method in rec.approval_stage_id.transition_ids.mapped('native_method')
                if method
            }) if rec.approval_enabled else []

    @api.depends_context('uid')
    @api.depends('approval_stage_id', 'approva_state', 'approval_user_ids')
    def _compute_approval_transition_ids(self):
        """The moves the flow offers here and now, which is what every one of the
        header's buttons is drawn against."""
        for rec in self:
            rec.approval_transition_ids = rec._approval_available_transitions()

    @api.depends_context('uid')
    @api.depends('approval_enabled', 'approval_workflow_id', 'approval_stage_id',
                 'approva_state', 'approval_user_ids')
    def _compute_approval_status_options(self):
        for rec in self:
            rec.approval_status_options = rec._approval_flow_statuses()

    def _approval_flow_statuses(self):
        """Every stage of the flow as a row of the document's own status control, in flow order,
        each with the button leading there. Empty for a many2one, which reads its own list."""
        self.ensure_one()
        workflow = self._approval_flow()
        name = self._approval_status_field()
        field = self._fields.get(name) if name else None
        if not self.approval_enabled or not workflow or field is None:
            return {}
        if field.type != 'selection':
            return {}
        known = dict(field._description_selection(self.env))
        # The move that leads to each stage, among the ones the flow offers this user
        # right now. A stage with none is on the list and cannot be picked.
        leading_to = {}
        for transition in self._approval_available_transitions():
            leading_to.setdefault(transition.next_stage_id.id, transition.id)
        standing_on = self.approval_stage_id
        rows, seen, current = [], set(), False
        for stage in workflow._ordered_stages():
            native = stage.native_value
            if native and (native not in known or native in seen):
                continue
            if native:
                seen.add(native)
            key = native or '%s%s' % (STAGE_KEY, stage.id)
            if not native and stage == standing_on:
                # Where the flow parked the document on a stage of its own, that is what the control
                # says: its own status is somewhere it was left behind.
                current = key
            rows.append({
                'value': key,
                'label': known[native] if native else stage.name,
                'transition': leading_to.get(stage.id) or False,
                'blocked': self._approval_status_refusal(native) if native else False,
            })
        if not rows:
            return {}
        # Wherever the document stands is on the list even where the flow has no stage
        # for it: a control that cannot say where the record is says nothing at all.
        status = self[name]
        if status and status not in seen:
            rows.append({'value': status,
                         'label': known.get(status, status),
                         'transition': False})
        return {'field': name, 'current': current, 'values': rows}

    def _approval_status_refusal(self, status):
        """Why the engine would refuse to put this document into `status`, or False where it
        would not. Asked as the write asks it, so the control offers what a save accepts."""
        self.ensure_one()
        if not self._approval_moves_on(status) or self._approval_gate_skipped():
            return False
        blocking = self._approval_blocking_stages(status)
        if not blocking:
            return False
        return _(
            "%(document)s still has to pass %(stages)s.",
            document=self.display_name,
            stages=', '.join(blocking.mapped('name')),
        )

    @api.depends('approval_enabled', 'approval_stage_id', 'approva_state')
    def _compute_approval_status_label(self):
        """The approval in one line, for a document whose own status bar stayed on its form.
        Empty whenever that bar already says the whole of it."""
        states = dict(self._fields['approva_state']._description_selection(self.env))
        for rec in self:
            stage = rec.approval_stage_id
            # A stage of the flow's own is somewhere the document's bar cannot show.
            say_stage = bool(stage) and stage.stage_kind != 'native'
            say_state = rec.approva_state not in (False, 'draft')
            if not rec.approval_enabled or not (say_stage or say_state):
                rec.approval_status_label = False
                continue
            parts = []
            for part in (stage.name if say_stage else None,
                         states.get(rec.approva_state) if say_state else None):
                # A stage named after the state it puts the document in would otherwise
                # read "Approved \u00b7 Approved".
                if part and part.strip().lower() not in [p.strip().lower() for p in parts]:
                    parts.append(part)
            rec.approval_status_label = ' \u00b7 '.join(parts)

    # --- Hooks ---------------------------------------------------------
    def _approval_gated(self, target_state=None):
        """Whether an approval still stands between this document and `target_state`:
        what _check_approval answers, asked without raising."""
        self.ensure_one()
        if not self.approval_enabled:
            return False
        return bool(self._approval_blocking_stages(target_state))

    def _approval_watched(self):
        """Whether a status moving on this model is the gate's business at all. One
        frozenset lookup, because for nearly every model the answer is no."""
        return not self._approval_engine_call() and (
            self._name in self.env['approval.workflow']._types_with_workflow()
        )

    @api.model
    def _approval_automatic(self):
        """Whether the documents moving now are the module loader's. A cron is deliberately not
        here: the server acting is not an approver, and is refused like anybody else."""
        return bool(self.env.registry._init)

    def _approval_gate_skipped(self):
        """Whether this move past the gate is not a person's to make: the loader, or a document
        carried along by another's action. All but the loader must prove they are the engine."""
        self.ensure_one()
        if self._approval_automatic():
            return True
        me = '%s,%s' % (self._name, self.id)
        seen = carried_along(self.env.cr)
        if me in seen:
            return True
        acting = self.env.context.get(ACTING_CONTEXT)
        if not (isinstance(acting, tuple) and len(acting) == 2
                and acting[0] == ENGINE_TOKEN):
            return False
        if acting[1] != me:
            seen.add(me)
            return True
        return False

    def _approval_moves_on(self, state):
        """Whether landing on `state` carries the document further through its flow.
        A folded stage, or one no further along, is a step back rather than a move."""
        self.ensure_one()
        if not self.approval_enabled:
            return False
        workflow = self._approval_flow()
        ordered = list(workflow._ordered_stages())
        target = workflow._stage_for_native(state)
        if not target or target.fold or target not in ordered:
            return False
        current = self.approval_stage_id
        return ordered.index(target) > (
            ordered.index(current) if current in ordered else -1
        )

    def _approval_steps_back(self, state):
        """Whether landing on `state` takes the document back through its flow, which undoes an
        approval. A status the flow has no step for is off its map, and the approval stands."""
        self.ensure_one()
        if not self.approval_enabled:
            return False
        workflow = self._approval_flow()
        ordered = list(workflow._ordered_stages())
        target = workflow._stage_for_native(state)
        if not target or target not in ordered:
            return False
        if target.fold:
            # A way out stands aside from the order, not at a place in it.
            return target._is_abandonment()
        current = self.approval_stage_id
        return ordered.index(target) <= (
            ordered.index(current) if current in ordered else -1
        )

    # --- Position in the flow -------------------------------------------
    def _approval_available_transitions(self):
        """The buttons the configured flow offers on this document, for this user."""
        self.ensure_one()
        if not self.approval_enabled:
            return self.env['approval.workflow.transition']
        stage = self.approval_stage_id
        if not stage:
            return self.env['approval.workflow.transition']
        return stage.transition_ids.sorted('sequence').filtered(
            lambda item: item._is_available(self),
        )

    def _approval_satisfied_stages(self):
        """Approval stages this document has already been through: a stage is satisfied
        once every one of its levels carries a live approval."""
        self.ensure_one()
        stages = self.env['approval.workflow.stage']
        approved = self.approval_level_ids.filtered(
            lambda step: step.status == 'approved' and not step.is_cancelled,
        )
        for stage in self._approval_flow().stage_ids.filtered('is_approval'):
            wanted = stage._levels()
            if not wanted:
                # A stage marked for approval and given no level: nothing to clear.
                stages |= stage
                continue
            done = approved.filtered(lambda step: step.stage_id == stage)
            if set(done.mapped('level')) >= set(wanted.mapped('level')):
                stages |= stage
        # The other half of the answer: a document that finished its approval keeps it
        # whatever the stage looks like now, even after a level is added to it.
        if self.approva_state == 'approved' and self.approval_custom_stage_id.is_approval:
            stages |= self.approval_custom_stage_id
        return stages

    def _approval_blocking_stages(self, target_state=None, target_stage=None):
        """Approval stages not cleared on the way to `target_state`, read as a standing rule
        rather than one step. Stages already approved never block."""
        self.ensure_one()
        workflow = self._approval_flow()
        empty = self.env['approval.workflow.stage']
        if not workflow:
            return empty
        ordered = list(workflow._ordered_stages())
        target = target_stage or (
            workflow._stage_for_native(target_state) if target_state else empty)
        end = ordered.index(target) if target and target in ordered else len(ordered)
        behind = empty.browse([
            stage.id for stage in ordered[:end] if stage._applies_to()
        ])
        return behind - self._approval_satisfied_stages()

    def _approval_skips_a_stage(self, stage):
        """Whether landing on `stage` would carry the document around an approval it has not
        been given. Asked as the write asks it, so a button is offered where it would be accepted."""
        self.ensure_one()
        workflow = self._approval_flow()
        if not workflow or not stage or stage.fold or self._approval_gate_skipped():
            return False
        ordered = list(workflow._ordered_stages())
        if stage not in ordered:
            return False
        current = self.approval_stage_id
        # A step back, or one no further along, is not a way past anything.
        if ordered.index(stage) <= (
                ordered.index(current) if current in ordered else -1):
            return False
        return bool(self._approval_blocking_stages(target_stage=stage))

    # --- Buttons -------------------------------------------------------
    def action_approval_transition(self, transition_id=None):
        """Press one of the configured buttons. Entry point of the whole engine."""
        self.ensure_one()
        transition_id = transition_id or self.env.context.get('approval_transition_id')
        transition = self.env['approval.workflow.transition'].browse(
            int(transition_id or 0),
        ).exists()
        if not transition or transition not in self._approval_available_transitions():
            raise ValidationError(_(
                "That step is not available on %s any more. Reload the document to see "
                "where it stands.", self.display_name,
            ))
        if transition.trigger in ('approve', 'reject'):
            return self._approval_wizard_action(
                _("Approve %s", self._description) if transition.trigger == 'approve'
                else _("Send %s Back", self._description),
                {'default_decision': transition.trigger,
                 'default_transition_id': transition.id},
            )
        return self._approval_apply_transition(transition)

    def action_send_for_approval(self):
        """Move the document to the first approval stage its flow offers."""
        for rec in self:
            transition = rec._approval_available_transitions().filtered(
                lambda item: item.trigger == 'manual' and item.next_stage_id.is_approval,
            )[:1]
            if not transition:
                raise ValidationError(_(
                    "No step out of %(stage)s leads to an approval on %(document)s.\n"
                    "Check the buttons of the %(workflow)s workflow.",
                    stage=rec.approval_stage_id.name or _("the current stage"),
                    document=rec.display_name,
                    workflow=rec._approval_flow().display_name or _("configured"),
                ))
            rec._approval_apply_transition(transition)
        return True

    def action_approve(self):
        """Open the note wizard that records the approval."""
        self.ensure_one()
        transition = self._approval_available_transitions().filtered(
            lambda item: item.trigger == 'approve',
        )[:1]
        if transition:
            return self.action_approval_transition(transition.id)
        # No Approve button was offered. If the stage has one the user's groups bar,
        # that is the answer; a stage with none at all falls through below.
        self.approval_stage_id._transitions_of_kind('approve')._check_any_allows(
            self.env.user,
        )
        # A stage may carry an approval without a button out of it: the document then
        # stops there once approved, and the decision is still recorded.
        return self._approval_wizard_action(
            _("Approve %s", self._description), {'default_decision': 'approve'},
        )

    def _approval_wizard_action(self, name, extra_context):
        self.ensure_one()
        view_id = self.env.ref('anansi_approval_workflow.wiz_update_approval_line_form')
        context = dict(
            self.env.context,
            default_res_model=self._name,
            default_res_id=self.id,
            **extra_context,
        )
        return {
            'name': name,
            'type': 'ir.actions.act_window',
            'res_model': 'approval.update.lines',
            'view_mode': 'form',
            'view_id': view_id.id,
            # Spelled out so the dictionary stands on its own: a caller outside the
            # call_button route gets no views filled in for it.
            'views': [(view_id.id, 'form')],
            'target': 'new',
            'context': context,
        }

    # --- Workflow ------------------------------------------------------
    def _approval_apply_transition(self, transition):
        """Run a transition: the model's own action first, then land on the next stage.
        An action that answers with something of its own is handed back."""
        self.ensure_one()
        method = transition.native_method
        answer = None
        if method:
            if method.startswith('_') or not hasattr(self, method):
                raise ValidationError(_(
                    "The button %(button)s is set to run %(method)s, which %(model)s "
                    "does not offer.",
                    button=transition.name, method=method, model=self._description,
                ))
            answer = getattr(self._approval_acting(transition.next_stage_id), method)()
        self._approval_enter_stage(transition.next_stage_id)
        return answer if isinstance(answer, dict) else True

    def _approval_auto_confirm(self):
        """After the final approval, press Confirm With where it is set to Automatic. A press
        that fails or asks for more input undoes itself: the approval stands, the button waits."""
        self.ensure_one()
        workflow = self._approval_flow()
        if not workflow or workflow.after_approval != 'automatic':
            return False
        self.invalidate_recordset(['approval_stage_id', 'approva_state'])
        if self.approva_state != 'approved':
            return False
        button = workflow.confirm_transition_id
        reason = None
        if not button:
            reason = _("no button is set in Confirm With")
        elif button.stage_id != self.approval_stage_id:
            reason = _("%(button)s does not leave %(stage)s",
                       button=button.name, stage=self.approval_stage_id.name)
        else:
            try:
                with self.env.cr.savepoint():
                    answer = self._approval_apply_transition(button)
                    if isinstance(answer, dict) and answer.get('type') != 'ir.actions.act_window_close':
                        raise UserError(_("%s asks for more input", button.name))
            except Exception as error:
                self.env.invalidate_all(flush=False)
                reason = ' '.join(str(error).split()) or type(error).__name__
        if hasattr(self, 'message_post'):
            if reason:
                body = _(
                    "%(document)s is approved but could not be confirmed automatically: "
                    "%(reason)s. Press %(button)s to confirm it.",
                    document=self.display_name, reason=reason,
                    button=button.name if button else _("the next button"),
                )
            else:
                body = _(
                    "%(document)s was confirmed automatically after its final approval "
                    "(%(button)s).", document=self.display_name, button=button.name,
                )
            self.sudo().message_post(body=body)
        return not reason

    def _approval_send_back(self, transition, values, note):
        """Refuse the approval and take the document back to where the flow says: void
        the round, move it back, and only then write the refusal down."""
        self.ensure_one()
        self._approval_reset()
        if transition:
            self._approval_apply_transition(transition)
        record = self.env['approval.record'].sudo().create(values)
        self.invalidate_recordset(['approval_level_ids'])
        self._approval_log_decision(
            note, refused=True, tell_requester=True,
            standing_in_for=record.delegated_for_id,
        )
        return record

    def _approval_enter_stage(self, stage, _seen=None):
        """Put the document on `stage` and open its first approval level, if any. A
        stage with nobody to wait for is walked past; `_seen` stops a circular flow."""
        self.ensure_one()
        if stage.is_approval and not stage._applies_to():
            return self._approval_walk_past(stage, _seen)
        vals = {
            # Every stage, not only the custom ones: a default stage the document
            # cannot be put into still has to hold it while its approvers decide.
            'approval_custom_stage_id': stage.id,
            # Read after the native action has run, so it is the status the document
            # really ends up holding while it waits here.
            'approval_parked_state': self._approval_status(),
        }
        if stage.is_approval:
            if self.approva_state != 'pending':
                # Sent for approval now rather than carried between levels: the sender stands behind
                # it as much as the author. Written before the approvers, which leaves them out.
                self.with_context(**self._approval_engine_context()).write(
                    {'approval_submitted_uid': self.env.uid},
                )
            line = stage._first_line()
            if not line:
                raise ValidationError(_(
                    "The approval stage %s has no approval level.", stage.name,
                ))
            # Every level, not only the first: refuse now rather than park the document where
            # nobody can decide, which after an approval there is no clean way back from.
            for item in stage._levels().sorted(
                    lambda rec: int(rec.level or 0)):
                if not item._approvers(self, stage):
                    raise ValidationError(item._no_approver_message(self, stage))
            approvers = line._approvers(self, stage)
            vals.update({
                'approva_state': 'pending',
                'level_val': int(line.level),
                'approval_user_ids': [(6, 0, approvers.ids)],
            })
        # A plain write on purpose: moving a document along needs the same write
        # access as any other change to it. The flag only says the engine is writing.
        self.with_context(**self._approval_engine_context()).write(vals)
        self._approval_log_stage(stage)
        if stage.is_approval:
            self._approval_schedule_activities(stage)
        else:
            self._approval_close_activities()
        return True

    def _approval_walk_past(self, stage, _seen=None):
        """Carry the document through an approval stage that has nothing to ask it, by
        its own Approve button, so the flow is walked rather than jumped over."""
        self.ensure_one()
        seen = set(_seen or ())
        if stage.id in seen:
            raise ValidationError(_(
                "The stages %s lead round in a circle and none of them asks this "
                "document for an approval.\nCheck the buttons of the %s workflow.",
                stage.name, self._approval_flow().display_name,
            ))
        seen.add(stage.id)
        onward = stage._transitions_of_kind('approve').sorted('sequence')[:1]
        if not onward:
            return self._approval_land_on(stage)
        self._approval_log_skipped(stage)
        method = onward.native_method
        if method and not method.startswith('_') and hasattr(self, method):
            getattr(self._approval_acting(onward.next_stage_id), method)()
        return self._approval_enter_stage(onward.next_stage_id, _seen=seen)

    def _approval_land_on(self, stage):
        """Park the document on ``stage`` without asking anybody anything."""
        self.ensure_one()
        self.with_context(**self._approval_engine_context()).write({
            'approval_custom_stage_id': stage.id,
            'approval_parked_state': self._approval_status(),
        })
        self._approval_log_stage(stage)
        self._approval_close_activities()
        return True

    def _approval_log_skipped(self, stage):
        self.ensure_one()
        if not hasattr(self, 'message_post'):
            return
        self.sudo().message_post(body=_(
            "%s asks for no approval on this document and was passed through.",
            stage.name,
        ))

    def _approval_open_next_level(self, stage):
        """Hand the document to the level above, or mark the stage approved. Returns
        the level now waited on, empty when the stage is done with."""
        self.ensure_one()
        current = stage._line_for_level(self.level_val or 0)
        remaining = current._remaining_approvers(self, stage) if current else None
        if remaining:
            # Decided By is Every Approver and some of them have yet to: the document stays
            # on this level, now waiting only on those who have not decided.
            self.sudo().write({'approval_user_ids': [(6, 0, remaining.ids)]})
            self._approval_close_activities()
            self._approval_schedule_activities(stage)
            return current
        line = stage._next_line(self.level_val or 0)
        if not line:
            self.sudo().write({'approva_state': 'approved'})
            self._approval_close_activities()
            return line
        # An empty level advances rather than being refused, which would roll back an
        # approval that was legitimately given.
        approvers = line._approvers(self, stage)
        if not approvers and hasattr(self, 'message_post'):
            # Said out loud: a level nobody is left to decide stops the document here,
            # and whoever is waiting on it should hear that rather than guess.
            self.sudo().message_post(body=_(
                "Nobody is left to approve the %(level)s level of %(stage)s. Name an "
                "approver who has not already decided on this document.",
                level=dict(line._fields['level'].selection).get(line.level, line.level),
                stage=stage.name,
            ))
        self.sudo().write({
            'approva_state': 'pending',
            'level_val': int(line.level),
            'approval_user_ids': [(6, 0, approvers.ids)],
        })
        self._approval_close_activities()
        self._approval_schedule_activities(stage)
        return line

    def _approval_reset(self):
        """Send the document back to the start of the flow, keeping the steps already
        recorded and flagging them, so what they cleared stops counting."""
        for rec in self:
            # The steps are history, which ordinary users may only read, hence sudo
            # there and a plain write on the document itself.
            rec.approval_level_ids.filtered(lambda line: not line.is_cancelled).sudo().write({
                'is_cancelled': True,
            })
            rec.with_context(**rec._approval_engine_context()).write({
                'approva_state': 'draft',
                'level_val': 0,
                'approval_user_ids': [(5, 0, 0)],
                'approval_custom_stage_id': False,
                'approval_parked_state': False,
                'approval_submitted_uid': False,
            })
            rec._approval_close_activities()
            rec.invalidate_recordset(['approval_level_ids'])
        return True

    def action_approval_reset(self):
        """Clear this document's approval and send it back to the start of its flow.
        For an administrator only, checked here rather than on the button."""
        if not (self.env.su or self.env.user.has_group(
                '%s.group_approval_manager' % MODULE)):
            raise AccessError(_(
                "Only an approval administrator can clear the approval of a document.",
            ))
        self._approval_reset()
        return True

    def _check_approval(self, action_label=None, target_state=None):
        """Refuse `action_label` while an approval stage still stands in the way. Inert
        until a workflow is configured, so installing the module blocks nothing."""
        action_label = action_label or _("move the document on")
        for rec in self:
            if not rec.approval_enabled or rec._approval_gate_skipped():
                continue
            blocking = rec._approval_blocking_stages(target_state)
            if blocking:
                raise ValidationError(_(
                    "%(document)s still has to pass %(stages)s. You cannot %(action)s.",
                    document=rec.display_name,
                    stages=', '.join(blocking.mapped('name')),
                    action=action_label,
                ))
        return True

    # --- Chatter and activities ------------------------------------------
    def _approval_log_stage(self, stage):
        self.ensure_one()
        if not hasattr(self, 'message_post'):
            return
        self.sudo().message_post(body=_("Moved to %s.", stage.name))

    def _approval_requester(self):
        """Whoever raised the document: the user a stage bars from approving its own."""
        self.ensure_one()
        return self.create_uid

    def _approval_log_decision(self, note, refused=False, tell_requester=False,
                               standing_in_for=None):
        """Record the decision where people read it, and tell whoever raised the
        document once the round is settled: a note notifies nobody by itself."""
        self.ensure_one()
        if not hasattr(self, 'message_post'):
            return
        for_whom = standing_in_for
        if for_whom:
            body = (
                _("Sent back by %(user)s, standing in for %(approver)s.",
                  user=self.env.user.display_name, approver=for_whom.display_name)
                if refused else
                _("Approved by %(user)s, standing in for %(approver)s.",
                  user=self.env.user.display_name, approver=for_whom.display_name)
            )
        else:
            body = (
                _("Sent back by %s.", self.env.user.display_name) if refused
                else _("Approved by %s.", self.env.user.display_name)
            )
        if note:
            # Markup, so the line break is one: %-formatting a plain string leaves
            # message_post nothing to tell markup from text.
            body = Markup('%s<br/>%s') % (body, _("Note: %s", note))
        message = self.sudo().message_post(body=body)
        told = self._approval_requester().partner_id if tell_requester else None
        if told and told != self.env.user.partner_id:
            self._approval_notify_requester(message, told)

    def _approval_report_approvers(self, stage, line, gone, left):
        """Say what became of the people a waiting document was asked of. Whoever dropped
        out is named; a level left with nobody is called out rather than left to sit."""
        self.ensure_one()
        if not hasattr(self, 'message_post') or not gone:
            return
        level = dict(line._fields['level'].selection).get(line.level, line.level)
        if left:
            self.sudo().message_post(body=_(
                "%(gone)s can no longer approve this document. The %(level)s level of "
                "%(stage)s is now with %(left)s.",
                gone=', '.join(gone.mapped('name')), level=level, stage=stage.name,
                left=', '.join(left.mapped('name')),
            ))
            return
        message = self.sudo().message_post(body=_(
            "%(gone)s can no longer approve this document, and nobody else is named at "
            "the %(level)s level of %(stage)s. It is waiting for an approval that "
            "cannot be given.\n"
            "Name an approver at that level, or clear the approval.",
            gone=', '.join(gone.mapped('name')), level=level, stage=stage.name,
        ))
        self._approval_tell_watchers(message)

    def _approval_tell_watchers(self, message):
        """Put a stuck document in front of the people who can do something about it:
        whoever raised it, and the administrators who may name another approver."""
        partners = self._approval_requester().partner_id
        partners |= self.env.ref(
            '%s.group_approval_manager' % MODULE,
        ).sudo().all_user_ids.partner_id
        for partner in partners - self.env.user.partner_id:
            self.env['mail.notification'].sudo().create({
                'mail_message_id': message.id,
                'res_partner_id': partner.id,
                'notification_type': 'inbox',
                'notification_status': 'sent',
            })

    def _approval_notify_requester(self, message, partner):
        """Put the outcome in front of whoever raised the document: an inbox notice always, an
        email where the workflow asks. Never the followers, so the customer is not told."""
        self.env['mail.notification'].sudo().create({
            'mail_message_id': message.id,
            'res_partner_id': partner.id,
            'notification_type': 'inbox',
            'notification_status': 'sent',
        })
        if not self._approval_flow().email_notification:
            return
        self.env['mail.mail'].sudo().create({
            'subject': _("%s: approval update", self.display_name),
            'body_html': message.body,
            'recipient_ids': [(6, 0, partner.ids)],
            'model': self._name,
            'res_id': self.id,
            'auto_delete': True,
        })

    def _approval_activity_type(self):
        """The activity type this module schedules its to-dos with: its own, so the
        engine can find them again to close them whatever the language."""
        return self.env.ref(
            'anansi_approval_workflow.mail_activity_type_approval',
            raise_if_not_found=False,
        )

    def _approval_schedule_activities(self, stage):
        """Put a to-do on the desk of everyone the document is waiting on."""
        self.ensure_one()
        if not stage.schedule_activity:
            return
        activity_type = self._approval_activity_type()
        if not activity_type:
            return
        if not hasattr(self, 'activity_schedule'):
            return self._approval_to_do_by_hand(stage, activity_type)
        for user in self.approval_user_ids:
            self.sudo().activity_schedule(
                # By xmlid: activity_schedule takes the reference, not the id.
                'anansi_approval_workflow.mail_activity_type_approval',
                user_id=user.id,
                summary=_("Approval: %s", stage.name),
                note=_("%s is waiting for your approval.", self.display_name),
            )

    def _approval_to_do_by_hand(self, stage, activity_type):
        """The to-do for a document type Odoo gave a chatter but no activities, a payslip
        say. Written by model and id, which is all a to-do needs, and said in the inbox as
        well: such a form has no activity bar to show it on."""
        self.ensure_one()
        approvers = self.approval_user_ids
        if not approvers:
            return
        self.env['mail.activity'].sudo().create([{
            'res_model_id': self.env['ir.model']._get_id(self._name),
            'res_model': self._name,
            'res_id': self.id,
            'activity_type_id': activity_type.id,
            'user_id': user.id,
            'summary': _("Approval: %s", stage.name),
            'note': _("%s is waiting for your approval.", self.display_name),
        } for user in approvers])
        if not hasattr(self, 'message_post'):
            return
        message = self.sudo().message_post(body=_(
            "%(document)s is waiting for the approval of %(who)s.",
            document=self.display_name, who=', '.join(approvers.mapped('name')),
        ))
        for partner in approvers.partner_id - self.env.user.partner_id:
            self.env['mail.notification'].sudo().create({
                'mail_message_id': message.id,
                'res_partner_id': partner.id,
                'notification_type': 'inbox',
                'notification_status': 'sent',
            })

    def _approval_close_activities(self):
        """Clear the to-dos this module put there, whatever the outcome was."""
        self.ensure_one()
        activity_type = self._approval_activity_type()
        if not activity_type:
            return
        if hasattr(self, 'activity_ids'):
            stale = self.sudo().activity_ids.filtered(
                lambda activity: activity.activity_type_id == activity_type,
            )
        else:
            # Put there by model and id, so they are found back the same way.
            stale = self.env['mail.activity'].sudo().search([
                ('res_model', '=', self._name), ('res_id', '=', self.id),
                ('activity_type_id', '=', activity_type.id),
            ])
        stale.unlink()


# The button the key record's form carries: a way into the workflows configured for the
# documents that point at it. Drawn as the form is rendered, stored in no view.
KEY_BUTTON_ARCH = """
<data>
    <button name="action_approval_workflows" type="object" class="oe_stat_button"
            icon="fa-check-square-o"
            groups="anansi_approval_workflow.group_approval_manager"
            invisible="not approval_workflow_count">
        <field name="approval_workflow_count" widget="statinfo" string="Approvals"/>
    </button>
</data>
"""


class ApprovalWorkflowKeyMixin(models.AbstractModel):
    """Given to whatever a workflow's Applies To keys its documents on, so those workflows
    can be reached from the record that chooses them. It holds nothing of its own."""

    _name = KEY_MIXIN
    _description = 'Approval Workflow Key Mixin'

    approval_workflow_ids = fields.Many2many(
        'approval.workflow', string="Approval Workflows",
        compute='_compute_approval_workflow_ids',
        help="The workflows whose Applies To names this record, driving the documents "
             "that point at it.",
    )
    approval_workflow_count = fields.Integer(
        string="Approval Workflow Count", compute='_compute_approval_workflow_ids',
    )

    def _compute_approval_workflow_ids(self):
        workflows = self.env['approval.workflow'].sudo()
        for rec in self:
            found = workflows._workflows_keyed_on(rec)
            rec.approval_workflow_ids = found
            rec.approval_workflow_count = len(found)

    def action_approval_workflows(self):
        """Open the workflows configured for the documents that point at this record."""
        self.ensure_one()
        return self.env['approval.workflow']._action_keyed_on(self)

    @api.model
    def _get_view(self, view_id=None, view_type='form', **options):
        """The record's form with the way into its documents' workflows on it."""
        arch, view = super()._get_view(view_id, view_type, **options)
        if view_type != 'form' or self.env.context.get(RAW_VIEW):
            return arch, view
        try:
            box = arch.find(".//div[@name='button_box']")
            if box is not None and self.env['approval.workflow'].sudo()._keys_anything(
                    self._name):
                for node in etree.fromstring(KEY_BUTTON_ARCH):
                    box.append(node)
        except Exception:
            # A form is worth more than a button on it.
            _logger.exception(
                "%s: cannot draw the approval button on the form of %s", MODULE, self._name,
            )
        return arch, view


class ApprovalWorkflowChildMixin(models.AbstractModel):
    """Given to the lines of a document a workflow drives, so a change made straight to the
    lines is compared against the document's Applies To exactly as one made through it."""

    _name = CHILD_MIXIN
    _description = 'Approval Workflow Line Watcher'

    def _approval_documents(self, vals_list=None):
        """The documents these lines belong to, or will belong to once created."""
        links = getattr(self.env.registry, '_awf_child_links', {}).get(self._name, ())
        documents = []
        for parent, inverse in links:
            if parent not in self.env:
                continue
            if vals_list is None:
                ids = self.sudo().mapped(inverse).ids
            else:
                ids = [vals[inverse] for vals in vals_list if vals.get(inverse)]
            records = self.env[parent].browse(set(ids))
            if records and hasattr(records, '_approval_watch_start'):
                documents.append(records)
        return documents

    def _approval_watch_documents(self, documents):
        watching = set(self.env.context.get(WATCH_CONTEXT) or ())
        watches = []
        for records in documents:
            records = records.filtered(lambda rec: (rec._name, rec.id) not in watching)
            watch = records._approval_watch_start() if records else {}
            if watch:
                watches.append((records, watch))
        return watches

    @api.model_create_multi
    def create(self, vals_list):
        watches = self._approval_watch_documents(self._approval_documents(vals_list))
        lines = super().create(vals_list)
        for records, watch in watches:
            records._approval_watch_finish(watch)
        return lines

    def write(self, vals):
        documents = self._approval_documents()
        watches = self._approval_watch_documents(documents)
        res = super().write(vals)
        for records, watch in watches:
            records._approval_watch_finish(watch)
        return res

    def unlink(self):
        watches = self._approval_watch_documents(self._approval_documents())
        res = super().unlink()
        for records, watch in watches:
            records._approval_watch_finish(watch)
        return res
