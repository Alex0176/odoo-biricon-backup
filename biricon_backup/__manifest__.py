# SPDX-License-Identifier: AGPL-3.0-or-later
{
    "name": "Biricon Backup",
    "summary": "Encrypted, deduplicated backups of database, filestore, addons and "
               "configuration that never block the running instance",
    "version": "19.0.2.3.0",
    "category": "Administration",
    "author": "Biricon IT Services GmbH",
    "website": "https://www.biricon.eu",
    "license": "AGPL-3",
    "depends": ["base", "mail"],
    "external_dependencies": {"python": ["cryptography"]},
    "data": [
        "security/security.xml",
        "security/ir.model.access.csv",
        "data/parameter.xml",
        "data/cron.xml",
        "wizards/setup_wizard_views.xml",
        "wizards/restore_wizard_views.xml",
        "wizards/key_wizard_views.xml",
        "wizards/cloud_wizard_views.xml",
        "wizards/command_wizard_views.xml",
        "views/destination_views.xml",
        "views/repository_views.xml",
        "views/plan_views.xml",
        "views/run_views.xml",
        "views/snapshot_views.xml",
        "views/cloud_test_views.xml",
        "views/cloud_views.xml",
        "views/menu.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "biricon_backup/static/src/systray/*",
        ],
    },
    "installable": True,
    "application": True,
}
