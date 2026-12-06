# SPDX-License-Identifier: AGPL-3.0-or-later
from odoo import _, api, fields, models, tools


class BackupSnapshot(models.Model):
    _name = "biricon.backup.snapshot"
    _description = "Backup Snapshot"
    _order = "stand desc"
    _rec_name = "snapshot_uid"

    repository_id = fields.Many2one("biricon.backup.repository", required=True, ondelete="cascade", index=True)
    snapshot_uid = fields.Char(string="Snapshot", required=True, readonly=True, index=True)
    stand = fields.Datetime(string="State of", readonly=True, index=True,
                            help="Instant of the database snapshot (UTC in the repository).")
    kind = fields.Selection([("voll", "Full"), ("differenz", "Difference")], readonly=True)
    bytes_logical = fields.Float(string="Size (bytes)", readonly=True, digits=(20, 0))
    bytes_new = fields.Float(string="Newly Stored (bytes)", readonly=True, digits=(20, 0))
    size_display = fields.Char(string="Size", compute="_compute_display")
    new_display = fields.Char(string="Newly Stored", compute="_compute_display")
    state = fields.Selection([("aktiv", "Active"), ("loeschung_vorgemerkt", "Marked for Deletion"),
                              ("geloescht", "Deleted")], default="aktiv", readonly=True)
    verified_on = fields.Datetime(readonly=True)
    verify_level = fields.Selection([("vorhanden", "Present"), ("unversehrt", "Intact"),
                                     ("inhalt", "Content")], readonly=True)
    verify_result = fields.Selection([("ok", "OK"), ("fehler", "Failed")], readonly=True)
    receipt = fields.Text(string="Cloud Receipt", readonly=True,
                          help="Signed confirmation of the Biricon Cloud that the snapshot is complete.")
    run_id = fields.Many2one("biricon.backup.run", readonly=True, ondelete="set null")
    immutable_until = fields.Datetime(
        string="Immutable Until", readonly=True,
        help="Until then the Biricon Cloud lets nobody delete this snapshot.")

    _snapshot_uniq = models.Constraint("unique (repository_id, snapshot_uid)", "Snapshot exists already.")

    @api.depends("bytes_logical", "bytes_new")
    def _compute_display(self):
        for r in self:
            r.size_display = tools.human_size(r.bytes_logical) if r.bytes_logical else ""
            r.new_display = tools.human_size(r.bytes_new) if r.bytes_new else ""

    def action_restore(self):
        self.ensure_one()
        return {"type": "ir.actions.act_window", "name": _("Restore"),
                "res_model": "biricon.backup.restore.wizard", "view_mode": "form", "target": "new",
                "context": {"default_repository_id": self.repository_id.id,
                            "default_select_by": "snapshot", "default_snapshot_id": self.id}}
