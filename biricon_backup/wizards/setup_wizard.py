# SPDX-License-Identifier: AGPL-3.0-or-later
import logging
import os

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..lib import bb_crypto as C
from ..lib import bb_lauf as L
from ..lib import bb_proto as P
from ..lib import bb_repo as R
from ..models import common

_logger = logging.getLogger(__name__)


class BackupSetupWizard(models.TransientModel):
    _name = "biricon.backup.setup.wizard"
    _description = "Set Up a Backup Repository"

    step = fields.Selection([("ziel", "Target"), ("schluessel", "Recovery Key"), ("fertig", "Done")],
                            default="ziel", readonly=True)
    destination_id = fields.Many2one("biricon.backup.destination", string="Target", required=True)
    destination_state = fields.Selection(related="destination_id.state", string="Target Status")
    destination_error = fields.Char(related="destination_id.last_error", string="Target Error")
    name = fields.Char(string="Repository Name", required=True, default=lambda self: self.env.cr.dbname)
    compression = fields.Selection([("zlib", "zlib"), ("keine", "None")], default="zlib", required=True)
    passphrase = fields.Char(help="Optional second way to open the repository without the key file.")
    passphrase2 = fields.Char(string="Repeat Passphrase")
    create_plan = fields.Boolean(string="Create a Daily Plan", default=True)
    repository_id = fields.Many2one("biricon.backup.repository", readonly=True)
    recovery_enc = fields.Char(string="Recovery Key (encrypted)", readonly=True)
    recovery_key = fields.Char(compute="_compute_recovery_key")
    confirm_input = fields.Char(
        string="Last Two Groups", help="Type the last two groups of the recovery key from your printout.")
    createdb_ok = fields.Boolean(string="May Create Databases", compute="_compute_checks")
    pg_dump_info = fields.Char(string="pg_dump", compute="_compute_checks")

    @api.depends("recovery_enc")
    def _compute_recovery_key(self):
        for r in self:
            r.recovery_key = C.geheim_entschluesseln(common.ruhe_schluessel(self.env), r.recovery_enc) \
                if r.recovery_enc else False

    def _compute_checks(self):
        self.env.cr.execute("SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user")
        createdb = bool(self.env.cr.fetchone()[0])
        try:
            from ..lib import bb_quelle
            info = bb_quelle.pg_dump_version()[2]
        except P.BackupFehler:
            info = _("pg_dump was not found - database backups will fail.")
        for r in self:
            r.createdb_ok = createdb
            r.pg_dump_info = info

    def _reopen(self):
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new", "name": _("Set Up a Backup Repository")}

    def action_check(self):
        self.ensure_one()
        self.destination_id.action_check()
        return self._reopen()

    def action_create(self):
        self.ensure_one()
        if not self.env.is_system():
            raise UserError(_("Only administrators may create a repository."))
        ziel_satz = self.destination_id
        if (self.passphrase or "") != (self.passphrase2 or ""):
            raise UserError(_("The two passphrases differ."))
        if self.passphrase and len(self.passphrase) < 12:
            raise UserError(_("The passphrase must have at least 12 characters."))
        if ziel_satz.type == "cloud":
            self.env["biricon.backup.cloud.account"]._konto()._bereit_fuer_repository()
        ziel_satz.action_check()
        if ziel_satz.state != "ok":
            raise UserError(_("The target is not reachable: %s", ziel_satz.last_error or ""))
        Repo = self.env["biricon.backup.repository"]
        mk, wk = os.urandom(32), C.wk_neu()
        repo_uid = P.neue_uuid()
        merk = os.path.join(common.zustand_dir(self.env), "anlage-ziel-%d.json" % ziel_satz.id)
        cloud = ziel_satz.type == "cloud"
        if cloud:
            # The server creates the repository before this transaction is committed. If the
            # transaction is rolled back afterwards, the next attempt must ask for the SAME
            # repository (the server answers a known id of the same instance with the existing
            # one) - otherwise an orphan stays behind and uses up the package. So the id and
            # the keys of the attempt are noted in a file first, outside the database.
            alt = L.json_lesen(merk) or {}
            schluessel = common.ruhe_schluessel(self.env)
            if P.RE_UUID.match(str(alt.get("repo_uid") or "")) and not Repo.search_count(
                    [("repo_uid", "=", alt["repo_uid"])]):
                try:
                    mk = bytes.fromhex(C.geheim_entschluesseln(schluessel, alt["mk_enc"]))
                    wk = C.wk_bytes(C.geheim_entschluesseln(schluessel, alt["wk_enc"]))
                    repo_uid = alt["repo_uid"]
                    _logger.info("biricon_backup: repeating the interrupted creation of repository %s", repo_uid)
                except (KeyError, ValueError, P.BackupFehler):
                    pass
            L.json_schreiben(merk, {"repo_uid": repo_uid,
                                    "mk_enc": C.geheim_verschluesseln(schluessel, mk.hex()),
                                    "wk_enc": C.geheim_verschluesseln(schluessel, C.wk_text(wk))})
        satz = Repo.create({"name": self.name, "destination_id": ziel_satz.id, "repo_uid": repo_uid,
                            "compression": self.compression})
        datei = common.repo_datei(self.env, repo_uid)
        ziel = None
        try:
            if cloud:
                konto = self.env["biricon.backup.cloud.account"]._konto()
                konto._ruf(lambda c: c.repo_anlegen(repo_uid, self.name))
            if os.path.exists(datei):
                os.unlink(datei)        # left by the interrupted attempt; the same key is written again
            C.datei_schreiben_geheim(datei, mk.hex().encode())
            ziel = ziel_satz._ziel(satz, "sichern")
            try:
                werkzeug = R.werkzeug_bauen(common.MODUL_PFAD)
            except OSError:
                werkzeug = None
            repo = R.Repo.anlegen(ziel, repo_uid, mk, common.db_kennung(self.env), self.compression,
                                  wk, self.passphrase or None, werkzeug)
        except P.BackupFehler as e:
            if os.path.exists(datei):
                os.unlink(datei)
            raise UserError(_("The repository could not be created: %s", L.bereinigen(e)))
        finally:
            if ziel is not None:
                ziel.schliessen()
        satz.write({"state": "bereit", "key_fingerprint": repo.schluessel.fingerabdruck,
                    "passphrase_slot": bool(self.passphrase)})
        self.write({"repository_id": satz.id, "step": "schluessel", "passphrase": False,
                    "passphrase2": False,
                    "recovery_enc": C.geheim_verschluesseln(common.ruhe_schluessel(self.env), C.wk_text(wk))})
        return self._reopen()

    def action_confirm(self):
        """The key was printed: prove it by typing its last two groups."""
        self.ensure_one()
        erwartet = C.normalisieren("".join((self.recovery_key or "").split("-")[-2:]))
        if not erwartet or C.normalisieren(self.confirm_input or "") != erwartet:
            raise UserError(_("That does not match the last two groups of the recovery key."))
        self.repository_id.write({"recovery_confirmed": True, "recovery_checked_on": fields.Date.today()})
        if self.create_plan and not self.repository_id.plan_ids:
            self.env["biricon.backup.plan"].create({
                "name": _("Daily backup to %s", self.repository_id.name),
                "repository_id": self.repository_id.id,
                "notify_user_ids": [(4, self.env.user.id)]})
        self.write({"recovery_enc": False, "confirm_input": False, "step": "fertig"})
        return self._reopen()
