# SPDX-License-Identifier: AGPL-3.0-or-later
import json
import logging

from odoo import _, api, fields, models, tools
from odoo.exceptions import UserError

from ..lib import bb_lauf as L
from ..lib import bb_proto as P
from ..lib import bb_repo as R
from . import common

_logger = logging.getLogger(__name__)


def _zeit(text):
    try:
        return fields.Datetime.to_datetime(text.replace("T", " ").rstrip("Z")) if text else False
    except (AttributeError, ValueError):
        return False


class BackupRepository(models.Model):
    _name = "biricon.backup.repository"
    _description = "Backup Repository"
    _inherit = ["mail.thread"]
    _order = "name"

    name = fields.Char(required=True)
    repo_uid = fields.Char(string="Repository ID", readonly=True, copy=False, index=True)
    destination_id = fields.Many2one("biricon.backup.destination", string="Target", required=True,
                                     ondelete="restrict")
    destination_type = fields.Selection(related="destination_id.type", string="Target Type")
    state = fields.Selection([("neu", "New"), ("bereit", "Ready"), ("gesperrt", "Locked")],
                             default="neu", readonly=True, copy=False)
    key_fingerprint = fields.Char(readonly=True, copy=False)
    recovery_confirmed = fields.Boolean(
        string="Recovery Key Confirmed", readonly=True, copy=False,
        help="The recovery key was shown once and confirmed by typing it. Without that no plan runs.")
    recovery_checked_on = fields.Date(string="Recovery Key Last Checked", readonly=True, copy=False)
    passphrase_slot = fields.Boolean(string="Passphrase Set", readonly=True, copy=False)
    compression = fields.Selection([("zlib", "zlib"), ("zstd", "zstd"), ("keine", "None")],
                                   default="zlib", readonly=True)
    chunk_count = fields.Integer(readonly=True, copy=False)
    stored_bytes = fields.Float(string="Stored (bytes)", readonly=True, copy=False, digits=(20, 0))
    stored_display = fields.Char(string="Stored", compute="_compute_stored_display")
    snapshot_ids = fields.One2many("biricon.backup.snapshot", "repository_id")
    snapshot_count = fields.Integer(compute="_compute_snapshot_count")
    last_snapshot_id = fields.Many2one("biricon.backup.snapshot", readonly=True, copy=False)
    plan_ids = fields.One2many("biricon.backup.plan", "repository_id")
    # what the Biricon Cloud tells about this repository (protocol extension E8)
    immutable_days = fields.Integer(
        string="Immutable for (days)", readonly=True, copy=False,
        help="For this long after it was received nobody can delete a snapshot on the server - "
             "not the retention, not a deletion request, not an administrator.")
    immutable_until = fields.Datetime(string="Newest Snapshot Immutable Until", readonly=True, copy=False)
    second_site_state = fields.Selection(
        [("keiner", "None"), ("ok", "Up to date"), ("rueckstand", "Behind"), ("fehler", "Error"),
         ("unbekannt", "Unknown")], string="Second Site", default="keiner", readonly=True, copy=False)
    second_site_synced = fields.Datetime(string="Second Site Synchronised", readonly=True, copy=False)
    second_site_lag = fields.Integer(string="Snapshots Not Yet at the Second Site", readonly=True, copy=False)
    status_checked = fields.Datetime(string="Status Read", readonly=True, copy=False)

    _repo_uid_uniq = models.Constraint("unique (repo_uid)", "The repository ID must be unique.")

    @api.depends("stored_bytes")
    def _compute_stored_display(self):
        for r in self:
            r.stored_display = tools.human_size(r.stored_bytes) if r.stored_bytes else ""

    @api.depends("snapshot_ids")
    def _compute_snapshot_count(self):
        for r in self:
            r.snapshot_count = len(r.snapshot_ids)

    def _schluessel_dateien(self):
        self.ensure_one()
        common.instanz_seed(self.env)       # every envelope is signed: make sure the key exists
        return {"mk_datei": common.repo_datei(self.env, self.repo_uid),
                "instanz_datei": common.instanz_datei(self.env)}

    def _oeffnen(self, zweck="lesen", standort=None):
        """Open the repository inside Odoo (short, user triggered calls only)."""
        self.ensure_one()
        from ..lib import bb_crypto as C
        ziel = self.destination_id._ziel(self, zweck, standort)
        try:
            return R.Repo.oeffnen(ziel, mk=C.mk_datei_lesen(common.repo_datei(self.env, self.repo_uid)))
        except Exception:
            ziel.schliessen()
            raise

    def action_refresh_snapshots(self):
        """Read the snapshot list from the target into the cache table."""
        Snapshot = self.env["biricon.backup.snapshot"]
        for r in self:
            try:
                repo = r._oeffnen()
                try:
                    liste = repo.snapshots()
                    status = repo.ziel.status() if hasattr(repo.ziel, "status") else None
                finally:
                    repo.ziel.schliessen()
            except P.BackupFehler as e:
                raise UserError(_("The snapshot list could not be read: %s", L.bereinigen(e)))
            bekannt = {s.snapshot_uid: s for s in r.snapshot_ids}
            for s in liste:
                werte = {"repository_id": r.id, "snapshot_uid": s["snapshot"],
                         "stand": fields.Datetime.to_datetime(s["stand"].replace("T", " ").rstrip("Z")),
                         "kind": s.get("art") or "voll", "bytes_logical": s.get("bytes_logisch") or 0,
                         "state": "aktiv", "immutable_until": _zeit(s.get("unveraenderlich_bis"))}
                if s["snapshot"] in bekannt:
                    bekannt.pop(s["snapshot"]).write(werte)
                else:
                    Snapshot.create(werte)
            for rest in bekannt.values():
                rest.state = "geloescht"
            if status:
                u, z = status.get("unveraenderlich") or {}, status.get("zweitstandort") or {}
                r.write({
                    "immutable_days": int(u.get("tage") or 0),
                    "immutable_until": _zeit(u.get("juengster_bis")),
                    "second_site_state": (z.get("zustand") if z.get("zustand") in (
                        "ok", "rueckstand", "fehler", "unbekannt") else "unbekannt")
                    if z.get("vorhanden") else "keiner",
                    "second_site_synced": _zeit(z.get("abgeglichen")),
                    "second_site_lag": int(z.get("rueckstand_snapshots") or 0),
                    "status_checked": fields.Datetime.now()})
            r.last_snapshot_id = Snapshot.search(
                [("repository_id", "=", r.id), ("state", "=", "aktiv")], order="stand desc", limit=1)
        return True

    def action_open_snapshots(self):
        self.ensure_one()
        bereich = [("repository_id", "=", self.id)]
        return {"type": "ir.actions.act_window", "name": _("Snapshots"),
                "res_model": "biricon.backup.snapshot", "view_mode": "list,form", "domain": bereich}

    def action_restore(self):
        self.ensure_one()
        return {"type": "ir.actions.act_window", "name": _("Restore"),
                "res_model": "biricon.backup.restore.wizard", "view_mode": "form", "target": "new",
                "context": {"default_repository_id": self.id}}

    def action_key(self):
        self.ensure_one()
        return {"type": "ir.actions.act_window", "name": _("Keys"),
                "res_model": "biricon.backup.key.wizard", "view_mode": "form", "target": "new",
                "context": {"default_repository_id": self.id}}

    def action_emergency_kit(self):
        self.ensure_one()
        return {"type": "ir.actions.act_url", "target": "self",
                "url": "/biricon_backup/ui/notfallpaket/%d" % self.id}

    def action_restore_script(self):
        return {"type": "ir.actions.act_url", "target": "self", "url": "/biricon_backup/ui/restore_script"}

    def _notfall_config(self):
        """What the emergency kit tells: where the repository is. Never keys."""
        self.ensure_one()
        d = self.destination_id
        beschr = d._beschreibung(self)
        return json.dumps({"repo_id": self.repo_uid, "name": self.name, "ziel": beschr,
                           "schluessel_fingerabdruck": self.key_fingerprint,
                           "modul_version": P.VERSION}, indent=2, sort_keys=True)
