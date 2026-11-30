# -*- coding: utf-8 -*-
"""The Model drop-down now offers every model this database has, not only the documents.
The seeded exclusion list goes, unless an administrator has edited it since.
"""
import logging

from odoo import SUPERUSER_ID, api

from odoo.addons.anansi_approval_workflow.models.approval_workflow_mixin import (
    EXCLUSION_PARAMETER,
)

_logger = logging.getLogger(__name__)

# What 19.0.1.2.0 wrote there, in the one form it wrote it.
SEEDED = (
    'fetchmail.server,\niap.account,\ngamification.*,\nrecruitment.request,\n'
    'hr.gate.pass,\nanansi.payment.approval'
)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    param = env['ir.config_parameter'].sudo()
    current = param.get_param(EXCLUSION_PARAMETER, '')
    if not current:
        return
    if _same_list(current, SEEDED):
        param.set_param(EXCLUSION_PARAMETER, '')
        _logger.info(
            "%s: the seeded exclusion list is cleared; every model this database has is "
            "now offered. Put names back in %s to narrow it.", __name__, EXCLUSION_PARAMETER,
        )
    else:
        _logger.info(
            "%s: %s has been edited here and is left exactly as it is: %s",
            __name__, EXCLUSION_PARAMETER, current,
        )


def _same_list(one, other):
    """Whether two lists name the same models, whatever the spacing between them."""
    import re  # noqa: PLC0415
    split = lambda text: sorted(n for n in re.split(r'[,\s]+', text or '') if n)
    return split(one) == split(other)
