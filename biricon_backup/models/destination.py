# SPDX-License-Identifier: AGPL-3.0-or-later
import logging

from odoo import _, api, fields, models, tools
from odoo.exceptions import UserError

from ..lib import bb_crypto as C
from ..lib import bb_lauf as L
from ..lib import bb_proto as P
from ..lib.ziele import lokal as lokal_ziel
from ..lib.ziele import sftp as sftp_ziel
from ..lib.ziele import smb as smb_ziel
from . import common

_logger = logging.getLogger(__name__)


class BackupDestination(models.Model):
    _name = "biricon.backup.destination"
    _description = "Backup Target"
    _order = "name"

    name = fields.Char(required=True)
    type = fields.Selection(
        [("lokal", "Local path (also mounted NFS / SMB share)"),
         ("sftp", "SFTP"),
         ("ftp", "FTP / FTPS"),
         ("smb", "SMB share (direct)"),
         ("cloud", "Biricon Cloud")],
        required=True, default="lokal")
    share = fields.Char(string="Share", help="Name of the SMB share, without server and slashes.")
    tls = fields.Boolean(
        string="Encrypted Connection (FTPS)", default=True,
        help="Explicit TLS with a verified certificate. Without it the login travels in clear text; "
             "the backup data itself is encrypted either way.")
    location = fields.Selection(
        [("vor_ort", "On site (same building as the server)"), ("ausser_haus", "Off-site")],
        string="Location", default="vor_ort", required=True,
        help="Used for the 3-2-1 overview of the plans: at least one copy should be off-site.")
    is_offsite = fields.Boolean(compute="_compute_medium")
    medium_key = fields.Char(compute="_compute_medium",
                             help="Two targets with the same key count as one storage medium.")
    path = fields.Char(help="Absolute path. For a mounted share: the folder inside the mount point.")
    host = fields.Char()
    port = fields.Integer(default=22)
    user = fields.Char(string="User Name")
    secret_enc = fields.Char(string="Stored Secret", groups="base.group_system", copy=False)
    secret = fields.Char(
        string="Password / Private Key", compute="_compute_secret", inverse="_inverse_secret",
        groups="base.group_system",
        help="Stored encrypted with a key file outside the database. Leave empty to keep the stored value.")
    secret_set = fields.Boolean(compute="_compute_secret_set", compute_sudo=True)
    key_auth = fields.Boolean(string="Secret is a Private Key")
    host_key = fields.Char(
        string="Host Key Fingerprint",
        help="Fingerprint of the SFTP server (SHA256:...). It is fixed at setup; "
             "a changed key is never accepted automatically.")
    append_only = fields.Boolean(
        string="Append Only", help="The target does not allow deleting. Retention is then not applied by this module.")
    allow_same_disk = fields.Boolean(
        string="Allow Same Disk",
        help="A backup on the disk of the instance is no backup and eats its space. Tick only if you know why.")
    state = fields.Selection([("neu", "New"), ("ok", "Reachable"), ("fehler", "Error")],
                             default="neu", readonly=True, copy=False)
    last_check = fields.Datetime(readonly=True, copy=False)
    last_error = fields.Char(readonly=True, copy=False)
    free_bytes = fields.Float(string="Free Space (bytes)", readonly=True, copy=False, digits=(20, 0))
    free_display = fields.Char(string="Free Space", compute="_compute_free_display")
    sftp_available = fields.Boolean(compute="_compute_sftp_available")
    smb_available = fields.Boolean(compute="_compute_sftp_available")
    repository_ids = fields.One2many("biricon.backup.repository", "destination_id")

    @api.depends("free_bytes")
    def _compute_free_display(self):
        for r in self:
            r.free_display = tools.human_size(r.free_bytes) if r.free_bytes else ""

    def _compute_sftp_available(self):
        for r in self:
            r.sftp_available = sftp_ziel.VORHANDEN
            r.smb_available = smb_ziel.VORHANDEN

    @api.depends("type", "location", "host", "path", "share")
    def _compute_medium(self):
        import os
        for r in self:
            r.is_offsite = r.type == "cloud" or r.location == "ausser_haus"
            if r.type == "cloud":
                r.medium_key = "cloud"
            elif r.type == "lokal":
                geraet = ""
                pfad = r.path or ""
                while pfad and not os.path.exists(pfad):
                    pfad = os.path.dirname(pfad.rstrip("/"))
                try:
                    geraet = str(os.stat(pfad).st_dev) if pfad else ""
                except OSError:
                    pass
                r.medium_key = "lokal:%s" % (geraet or r.path)
            else:
                r.medium_key = "%s:%s:%s" % (r.type, (r.host or "").lower(), r.share or "")

    @api.onchange("type")
    def _onchange_type(self):
        for r in self:
            r.port = {"sftp": 22, "ftp": 21, "smb": 445}.get(r.type, r.port)
            if r.type in ("sftp", "ftp", "cloud"):
                r.location = "ausser_haus"

    def _compute_secret(self):
        for r in self:
            r.secret = False        # never shown again

    def _inverse_secret(self):
        for r in self:
            if r.secret:
                r.sudo().secret_enc = C.geheim_verschluesseln(common.ruhe_schluessel(self.env), r.secret)

    @api.depends("secret_enc")
    def _compute_secret_set(self):
        for r in self:
            r.secret_set = bool(r.sudo().secret_enc)

    @api.constrains("type", "path")
    def _check_path(self):
        for r in self:
            if r.type == "lokal":
                if not r.path or not r.path.startswith("/"):
                    raise UserError(_("A local target needs an absolute path."))
                bedenken = lokal_ziel.pfad_bedenken(
                    r.path, tools.config["data_dir"], tools.config["addons_path"])
                if "unter_data_dir" in bedenken:
                    raise UserError(_("The target must not be inside the Odoo data directory."))
                if "unter_addons" in bedenken:
                    raise UserError(_("The target must not be inside an addons path."))
                if "gleiches_geraet" in bedenken and not r.allow_same_disk:
                    raise UserError(_(
                        "The target is on the same disk as the Odoo data directory. A backup on the "
                        "same disk is lost together with the instance. Choose another disk or a "
                        "mounted share, or tick 'Allow Same Disk' on purpose."))
            if r.type in ("sftp", "ftp") and r.path and not r.path.startswith("/"):
                raise UserError(_("The remote path must be absolute."))
            if r.type == "smb" and not (r.share or "").strip("\\/ "):
                raise UserError(_("An SMB target needs the name of the share."))

    # -- library

    def _geheimnis(self):
        self.ensure_one()
        enc = self.sudo().secret_enc
        if not enc:
            return None
        return C.geheim_entschluesseln(common.ruhe_schluessel(self.env), enc)

    def _beschreibung(self, repository=None):
        """Target description for a job file. Contains no secret."""
        self.ensure_one()
        if self.type == "lokal":
            return {"art": "lokal", "pfad": self.path, "nur_anhaengen": self.append_only}
        if self.type == "sftp":
            return {"art": "sftp", "host": self.host, "port": self.port or 22,
                    "benutzer": self.user or "", "pfad": self.path, "host_key": self.host_key,
                    "mit_schluessel": self.key_auth}
        if self.type == "ftp":
            return {"art": "ftp", "host": self.host, "port": self.port or 21, "benutzer": self.user or "",
                    "pfad": self.path, "tls": self.tls, "nur_anhaengen": self.append_only}
        if self.type == "smb":
            return {"art": "smb", "host": self.host, "port": self.port or 445,
                    "benutzer": self.user or "", "freigabe": (self.share or "").strip("\\/ "),
                    "pfad": self.path or "", "nur_anhaengen": self.append_only}
        konto = self.env["biricon.backup.cloud.account"].sudo()._konto()
        return {"art": "cloud", "url": konto.server_url, "server_id": konto.server_id or None,
                "instanz_id": konto.instance_uid or None,
                "repo_id": repository.repo_uid if repository else None}

    def _ziel(self, repository=None, zweck="sichern", standort=None):
        """Open the target inside Odoo - only for short, user triggered calls."""
        self.ensure_one()
        import os
        beschr = self._beschreibung(repository)
        if standort and self.type == "cloud":
            beschr["standort"] = standort
        alt = os.environ.get("BBACKUP_ZIEL_GEHEIMNIS")
        try:
            if self.type in ("sftp", "ftp", "smb"):
                os.environ["BBACKUP_ZIEL_GEHEIMNIS"] = self._geheimnis() or ""
            seed = common.instanz_seed(self.env) if self.type == "cloud" else None
            return L.ziel_oeffnen(beschr, zweck, seed, warten=lambda s: None)
        finally:
            if alt is None:
                os.environ.pop("BBACKUP_ZIEL_GEHEIMNIS", None)
            else:
                os.environ["BBACKUP_ZIEL_GEHEIMNIS"] = alt

    def action_fetch_host_key(self):
        self.ensure_one()
        if not sftp_ziel.VORHANDEN:
            raise UserError(_("SFTP is not available: the Python package 'paramiko' is not installed."))
        try:
            art, fp = sftp_ziel.host_schluessel_holen(self.host, self.port or 22)
        except P.BackupFehler as e:
            raise UserError(_("The SFTP server could not be reached: %s", e))
        self.host_key = fp
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": _("Host key stored"), "sticky": True, "type": "warning",
                           "message": _("%(art)s %(fp)s - compare it with the fingerprint your "
                                        "provider publishes.", art=art, fp=fp)}}

    def _job_geheimnis(self):
        """Secret handed to the backup process through its environment."""
        self.ensure_one()
        return self._geheimnis() if self.type in ("sftp", "ftp", "smb") else None

    def action_check(self):
        """Reachability and write test."""
        for r in self:
            werte = {"last_check": fields.Datetime.now()}
            try:
                if r.type == "smb" and not smb_ziel.VORHANDEN:
                    raise P.Endgueltig(smb_ziel.MELDUNG)
                if r.type == "cloud":
                    konto = self.env["biricon.backup.cloud.account"].sudo()._konto()
                    konto._client(timeout=10).info()
                    werte.update(state="ok", last_error=False)
                else:
                    ziel = r._ziel()
                    try:
                        info = ziel.pruefen()
                    finally:
                        ziel.schliessen()
                    werte.update(state="ok", last_error=False, free_bytes=info.get("frei_bytes") or 0)
            except P.BackupFehler as e:
                werte.update(state="fehler", last_error=L.bereinigen(e))
            r.write(werte)
        return True
