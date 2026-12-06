# SPDX-License-Identifier: AGPL-3.0-or-later
"""19.0.2.0.0 -> 19.0.2.1.0: remove the files of a field that no longer exists."""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    env["ir.attachment"].search([("res_model", "=", "biricon.backup.run"),
                                 ("res_field", "=", "probe_pdf")]).unlink()
