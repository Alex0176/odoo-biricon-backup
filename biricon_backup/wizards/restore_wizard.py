# SPDX-License-Identifier: AGPL-3.0-or-later
import os
import re
from datetime import datetime, time

import pytz

from odoo import _, api, fields, models, tools
from odoo.exceptions import UserError
from odoo.modules.neutralize import get_installed_modules, get_neutralization_queries

from ..lib import bb_restore
from ..models import common


class BackupRestoreWizard(models.TransientModel):
    _name = "biricon.backup.restore.wizard"
    _description = "Restore a Backup"

    repository_id = fields.Many2one("biricon.backup.repository", required=True)
    select_by = fields.Selection([("neueste", "Latest state"), ("datum", "State at a date"),
                                  ("snapshot", "A specific snapshot")], default="neueste", required=True)
    date = fields.Date(default=fields.Date.context_today)
    snapshot_id = fields.Many2one("biricon.backup.snapshot",
                                  domain="[('repository_id', '=', repository_id), ('state', '=', 'aktiv')]")
    chosen_id = fields.Many2one("biricon.backup.snapshot", compute="_compute_chosen", string="Will Restore")
    chosen_stand = fields.Datetime(related="chosen_id.stand", string="State of")
    chosen_size = fields.Char(related="chosen_id.size_display", string="Size")
    mode = fields.Selection(
        [("test", "New database as neutralised test copy"),
         ("umzug", "New database WITHOUT neutralisation (move)")],
        default="test", required=True)
    new_db = fields.Char(string="Name of the New Database", required=True,
                         default=lambda self: "%s_test_%s" % (
                             self.env.cr.dbname[:40], fields.Date.today().strftime("%Y%m%d")))
    confirm_db = fields.Char(string="Type the Database Name Again")
    with_filestore = fields.Boolean(string="Filestore", default=True)
    with_addons = fields.Boolean(string="Addons and Configuration (into a separate folder)", default=False)
    space_info = fields.Char(compute="_compute_space_info")
    second_site_state = fields.Selection(related="repository_id.second_site_state")
    from_second_site = fields.Boolean(
        string="Read from the Second Site",
        help="Fetch the data from the second storage site of the Biricon Cloud instead of the main "
             "one, e.g. when the main site is not available. Only snapshots that are complete there "
             "can be restored.")

    @api.depends("repository_id", "select_by", "date", "snapshot_id")
    def _compute_chosen(self):
        Snapshot = self.env["biricon.backup.snapshot"]
        for r in self:
            basis = [("repository_id", "=", r.repository_id.id), ("state", "=", "aktiv")]
            if r.select_by == "snapshot":
                r.chosen_id = r.snapshot_id
            elif r.select_by == "datum" and r.date:
                # youngest snapshot at or before the end of that day in the user's time zone
                tz = pytz.timezone(self.env.user.tz or "UTC")
                ende = tz.localize(datetime.combine(r.date, time.max)).astimezone(pytz.utc).replace(tzinfo=None)
                r.chosen_id = Snapshot.search(basis + [("stand", "<=", ende)], order="stand desc", limit=1)
            else:
                r.chosen_id = Snapshot.search(basis, order="stand desc", limit=1)

    @api.depends("chosen_id")
    def _compute_space_info(self):
        import shutil
        for r in self:
            try:
                frei = shutil.disk_usage(tools.config["data_dir"]).free
            except OSError:
                frei = 0
            r.space_info = _("Needs about %(need)s of free space; %(free)s are free in the data directory.",
                             need=tools.human_size((r.chosen_id.bytes_logical or 0) * 1.3),
                             free=tools.human_size(frei)) if r.chosen_id else ""

    def action_refresh(self):
        self.ensure_one()
        self.repository_id.action_refresh_snapshots()
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new", "name": _("Restore")}

    def action_restore(self):
        """Start the restore as its own process. Never touches the running database."""
        self.ensure_one()
        if not self.env.is_system():
            raise UserError(_("Only administrators may restore."))
        snap = self.chosen_id
        if not snap:
            raise UserError(_("There is no snapshot for this choice."))
        name = (self.new_db or "").strip()
        if not bb_restore.RE_DB.match(name) or not re.match(r"^[a-z0-9_][a-z0-9_.-]*$", name):
            raise UserError(_("The database name may only contain lower-case letters, digits, '_', '-' and '.'."))
        if name == self.env.cr.dbname:
            raise UserError(_("A restore never overwrites the running database. Choose a new name."))
        self.env.cr.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
        if self.env.cr.fetchone():
            raise UserError(_("A database with this name exists already. A restore never overwrites."))
        if self.mode == "umzug" and (self.confirm_db or "").strip() != name:
            raise UserError(_(
                "Without neutralisation the copy sends mails, runs scheduled actions and charges "
                "payment providers like the original. Type the database name again to confirm."))
        fs_ziel = tools.config.filestore(name)
        if os.path.isdir(fs_ziel) and os.listdir(fs_ziel):
            raise UserError(_("A filestore folder for this database name exists already."))
        repo = self.repository_id
        Run = self.env["biricon.backup.run"]
        if Run.search_count([("repository_id", "=", repo.id), ("kind", "=", "restore"),
                             ("state", "in", ("wartend", "laeuft"))]):
            raise UserError(_("A restore from this repository is still running."))
        run = Run.create({"repository_id": repo.id, "kind": "restore", "state": "wartend",
                          "started": fields.Datetime.now(), "restore_db": name})
        teile = ["db"] + (["filestore"] if self.with_filestore else []) \
            + (["addons", "konfig"] if self.with_addons else [])
        # same limits as a backup of this repository (priority, pause under load)
        grenzen = repo.plan_ids[:1]._grenzen() if repo.plan_ids else {
            "max_pause_min": common.parameter(self.env, "max_pause_min", 20, float)}
        grenzen.update({"bandbreite_kib_s": 0, "reserve_prozent": 0, "reserve_mb": 0, "max_stunden": 12})
        job = {
            "art": "restore", "db": self.env.cr.dbname, "repo_id": repo.repo_uid,
            "plan_id": "restore-%s" % repo.repo_uid, "zustand_dir": common.zustand_dir(self.env),
            "ziel": dict(repo.destination_id._beschreibung(repo),
                         **({"standort": "zweit"} if self.from_second_site
                            and repo.destination_id.type == "cloud" else {})),
            "schluessel": repo._schluessel_dateien(),
            "grenzen": grenzen,
            "bericht": {"senden": False},
            "wiederherstellung": {
                "snapshot": snap.snapshot_uid, "neue_db": name, "filestore_dir": fs_ziel,
                "ziel_dir": os.path.join(common.zustand_dir(self.env), "restore", name)
                if self.with_addons else None,
                "test": self.mode == "test", "teile": teile,
                # the neutralisation of every installed module, run before any Odoo loads the copy
                "neutralize_sql": list(get_neutralization_queries(get_installed_modules(self.env.cr)))
                if self.mode == "test" else [],
            },
        }
        run._starten(job, repo.destination_id._job_geheimnis())
        return {"type": "ir.actions.act_window", "res_model": "biricon.backup.run", "res_id": run.id,
                "view_mode": "form", "name": _("Restore")}
