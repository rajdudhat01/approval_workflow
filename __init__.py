# -*- coding: utf-8 -*-
from . import models
from . import wizard

from .models.approval_workflow_mixin import MIXIN, MODULE, inject_approval_models


def patch_registry():
    """Wrap Registry.load so every database gives the engine to its own
    approval-capable documents as each module is read in."""
    from odoo.orm import registry  # noqa: PLC0415

    if getattr(registry.Registry.load, '_awf_patched', False):
        return

    original = registry.Registry.load

    def load(self, module):
        names = original(self, module)
        if MIXIN in self.models:
            names.extend(inject_approval_models(
                self, list(self.models) if module.name == MODULE else names,
            ))
        return names

    load._awf_patched = True
    registry.Registry.load = load


def post_init_hook(env):
    env['approval.workflow']._sync_document_ui()
