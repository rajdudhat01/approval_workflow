# -*- coding: utf-8 -*-
"""Turn Requester Cannot Approve on for the approval stages that already exist: it had
no default, so they are off because nothing ever chose, not because anybody decided.
"""
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    cr.execute("""
        UPDATE approval_workflow_stage
           SET block_self_approval = TRUE
         WHERE is_approval IS TRUE
           AND block_self_approval IS NOT TRUE
     RETURNING id, name ->> 'en_US'
    """)
    touched = cr.fetchall()
    _logger.info(
        "anansi_approval_workflow: Requester Cannot Approve turned on for %s approval "
        "stage(s): %s. Switch a stage back off where the requester really may approve.",
        len(touched),
        ', '.join('%s (#%s)' % (name or '?', sid) for sid, name in touched) or 'none',
    )
