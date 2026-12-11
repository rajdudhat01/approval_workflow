# -*- coding: utf-8 -*-
{
    'name': 'Approval Workflow',
    'version': '19.0.3.69.0',
    'category': 'Extra Tools/Approvals',
    'summary': 'Design the stage flow and the approvals of any Odoo model',
    'author': 'Anansi Techsol',
    'website': 'http://anansi.in/',
    'license': 'LGPL-3',
    'depends': [
        'mail',
        'hr',
        'stock',
        'mrp',
    ],
    'data': [
        'security/security_groups.xml',
        'security/ir.model.access.csv',
        'security/approval_record_rules.xml',
        'data/approval_activity_type.xml',
        'data/approval_workflow_data.xml',
        'data/approval_delegation_cron.xml',
        'wizard/approval_update_lines_views.xml',
        'views/approval_workflow_views.xml',
        'views/approval_record_views.xml',
        'views/res_users_views.xml',
        'views/approval_workflow_menu.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'anansi_approval_workflow/static/src/js/approval_status_options.js',
        ],
    },
    'post_load': 'patch_registry',
    'post_init_hook': 'post_init_hook',
    'installable': True,
    'application': True,
    'auto_install': False,
}
