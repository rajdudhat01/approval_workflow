# -*- coding: utf-8 -*-
from odoo import models

from .approval_workflow_mixin import SCHEDULER_CONTEXT

# The replenishment scheduler raises manufacturing orders and confirms them in one run.
# These overrides leave the gated ones in draft instead, so confirming stays a decision.


class StockRule(models.Model):
    _inherit = 'stock.rule'

    def _should_auto_confirm_procurement_mo(self, p):
        if hasattr(p, '_approval_gated') and p._approval_gated():
            return False
        return super()._should_auto_confirm_procurement_mo(p)

    def _run_manufacture(self, procurements):
        return super(
            StockRule, self.with_context(**{SCHEDULER_CONTEXT: True}),
        )._run_manufacture(procurements)


class StockOrderpoint(models.Model):
    """_post_process_scheduler confirms the orders it raised outright with no hook to
    filter them by, so the context flags the confirm as the scheduler's."""

    _inherit = 'stock.warehouse.orderpoint'

    def _post_process_scheduler(self):
        return super(
            StockOrderpoint, self.with_context(**{SCHEDULER_CONTEXT: True}),
        )._post_process_scheduler()


class MrpProduction(models.Model):
    _inherit = 'mrp.production'

    def action_confirm(self):
        if self.env.context.get(SCHEDULER_CONTEXT):
            todo = self.filtered(lambda production: not production._approval_gated())
            return super(MrpProduction, todo).action_confirm() if todo else True
        return super().action_confirm()
