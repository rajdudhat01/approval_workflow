# -*- coding: utf-8 -*-
import logging

from odoo import models

from .approval_workflow_mixin import MODULE

_logger = logging.getLogger(__name__)


class IrModel(models.Model):
    """Unlink is the one moment the database knows a document type has really gone.
    The approval history of the removed models is set aside there, kept but out of reach."""

    _inherit = 'ir.model'

    def unlink(self):
        # Never the reason an uninstall fails: a failure here costs the flag and
        # nothing else, since not deleting the history needs no action.
        try:
            self._awf_set_aside_history()
        except Exception:
            _logger.exception("%s: cannot set aside the approval history of %s",
                              MODULE, ', '.join(sorted(filter(None, self.mapped('model')))))
        return super().unlink()

    def _awf_set_aside_history(self):
        names = [name for name in self.mapped('model') if name]
        if not names or 'approval.record' not in self.env:
            return
        records = self.env['approval.record'].sudo().search([
            ('res_model', 'in', names),
            ('orphan_state', '!=', 'uninstalled'),
        ])
        if not records:
            return
        _logger.info(
            "%s: %d approval step(s) taken on %s are kept and set aside; the model is "
            "being removed and its table dropped",
            MODULE, len(records), ', '.join(sorted(set(records.mapped('res_model')))),
        )
        records.write({'orphan_state': 'uninstalled'})
