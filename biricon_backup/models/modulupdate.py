# SPDX-License-Identifier: AGPL-3.0-or-later
"""Module updates offered by the Biricon Backup centre (SPEC Modulverteilung).

What this model does: ask the centre which modules are assigned to this instance, load,
check and unpack an archive into a staging folder on request of an administrator, and
optionally put the folder in place.  What it never does: install, ``-u``, restart, or
write into an addons path without the second confirmation.
"""
import ast
import logging
import os
import re
import shutil

from odoo import _, api, fields, models, release, tools
from odoo.exceptions import AccessError, UserError

from ..lib import bb_lauf as L
from ..lib import bb_modul as M
from ..lib import bb_proto as P
from . import common

_logger = logging.getLogger(__name__)

OFFEN = ("verfuegbar", "geladen", "bereit")
RE_ALT = re.compile(r"[^0-9A-Za-z._-]")


def _testmodus():
    return bool(tools.config.get("test_enable"))


class BackupModulUpdate(models.Model):
    _name = "biricon.backup.modulupdate"
    _description = "Module Update from the Backup Centre"
    _order = "sicherheit desc, name, id desc"

    name = fields.Char(string="Module", required=True, readonly=True)
    installiert = fields.Char(string="Installed", readonly=True)
    verfuegbar = fields.Char(string="Available", required=True, readonly=True)
    neu = fields.Boolean(string="New Installation", readonly=True,
                         help="The centre assigned this module to the instance and it is not installed yet.")
    groesse = fields.Integer(string="Size (bytes)", readonly=True)
    sicherheit = fields.Boolean(string="Security Update", readonly=True)
    hinweise = fields.Text(string="Notes", readonly=True)
    sha256 = fields.Char(string="SHA-256", readonly=True)
    status = fields.Selection(
        [("verfuegbar", "Available"), ("geladen", "Loaded"), ("bereit", "Ready"),
         ("abgelehnt", "Rejected"), ("installiert", "Installed")],
        default="verfuegbar", required=True, readonly=True)
    geladen_am = fields.Datetime(string="Loaded on", readonly=True)
    fehler = fields.Char(string="Error", readonly=True)
    abhaengigkeiten = fields.Char(string="Dependencies", readonly=True)
    fehlende_abhaengigkeiten = fields.Char(string="Missing Dependencies", readonly=True)
    bereitgestellt = fields.Boolean(string="Folder Replaced", readonly=True)
    bereit_pfad = fields.Char(string="Staging Folder", readonly=True)

    _name_version_uniq = models.Constraint("UNIQUE (name, verfuegbar)", "This version is already listed.")

    # -- helpers

    @api.model
    def _parameter(self, name, vorgabe=None):
        return common.parameter(self.env, name, vorgabe)

    @api.model
    def _aktiv(self):
        return self._parameter("modul_updates", "aus") == "an"

    @api.model
    def _neutralisiert(self):
        return self.env["ir.config_parameter"].sudo().get_param("biricon_backup.neutralisiert") == "1"

    @api.model
    def _nur_administrator(self):
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only administrators may do this."))

    @api.model
    def _staging_wurzel(self):
        return os.path.join(tools.config["data_dir"], "bb_module_neu")

    @api.model
    def _fremdes_modul(self, name):
        """True if the code of this module lives in an addons folder that is not the folder
        managed by the module distribution: Odoo itself, OCA, anything put there by hand.
        Such a name is never accepted from the centre - a signed archive must not be able to
        replace "sale".  Names on the old list are exempt in M.namen_ok (they came by git)."""
        try:
            from odoo.modules.module import get_module_path
            pfad = get_module_path(name, display_warning=False)
        except Exception:  # noqa: BLE001
            return True
        if not pfad:
            return False
        eltern = os.path.realpath(os.path.dirname(os.path.realpath(pfad)))
        ziel = self._parameter("modul_zielordner")
        if ziel and os.path.realpath(ziel) == eltern:
            return False
        # put there by hand from the staging folder (no target folder configured), or by git:
        # our own modules name Biricon as author in the manifest that is already on this disk
        try:
            with open(os.path.join(pfad, "__manifest__.py"), encoding="utf-8") as f:
                autor = str(ast.literal_eval(f.read()).get("author") or "")
        except Exception:  # noqa: BLE001
            return True
        return "biricon" not in autor.lower()

    @api.model
    def _name_ok(self, name, version=None):
        return M.namen_ok(name, version, fremd=self._fremdes_modul)

    @api.model
    def _gemeldete_namen(self):
        """Names whose installed version goes to the centre: the old list and whatever the
        centre itself has offered this instance.  Never the whole module list of the instance."""
        return list(set(M.POSITIVLISTE) | set(self.sudo().search([]).mapped("name")))

    @api.model
    def _installierte_versionen(self):
        """{name: latest_version} of the installed modules the centre knows about. Only these go to the centre."""
        zeilen = self.env["ir.module.module"].sudo().search_read(
            [("name", "in", self._gemeldete_namen()), ("state", "in", ("installed", "to upgrade"))],
            ["name", "latest_version", "installed_version"])
        return {z["name"]: (z["latest_version"] or z["installed_version"] or "") for z in zeilen
                if z["latest_version"] or z["installed_version"]}

    @api.model
    def _meldung_module(self):
        """For the next plan report: {} unless the switch is on."""
        if not self._aktiv() or self._neutralisiert():
            return {}
        return self._installierte_versionen()

    @api.model
    def _modul_bekannt(self, name):
        """'installed' | 'uninstalled' | None (code not present in this instance)."""
        m = self.env["ir.module.module"].sudo().search([("name", "=", name)], limit=1)
        if not m:
            return None
        return "installed" if m.state in ("installed", "to upgrade") else "uninstalled"

    # -- sync with the centre

    @api.model
    def _status_lokal(self):
        """Rows whose version is installed now become 'installed'. No network."""
        inst = self._installierte_versionen()
        for r in self.sudo().search([("status", "!=", "installiert")]):
            if r.name in inst and not M.neuer(r.verfuegbar, inst[r.name]):
                r.write({"status": "installiert", "installiert": inst[r.name]})
            elif r.name in inst and inst[r.name] != r.installiert:
                r.installiert = inst[r.name]
        return True

    @api.model
    def _liste_uebernehmen(self, daten):
        inst = self._installierte_versionen()
        serie = release.series if hasattr(release, "series") else release.major_version
        eintraege = daten.get("module") if isinstance(daten, dict) else daten
        if not isinstance(eintraege, list):
            raise P.Endgueltig("module list has an unexpected form", code="ungueltig")
        gesehen = set()
        for e in eintraege:
            if not isinstance(e, dict):
                continue
            name, version = e.get("name"), e.get("version")
            if not self._name_ok(name, version):
                continue            # never the name of a foreign module, whatever the centre says
            if serie and not str(version).startswith(serie + "."):
                continue            # only the series of this Odoo
            alt = inst.get(name, "")
            if alt and not M.neuer(version, alt):
                continue
            gesehen.add((name, version))
            werte = {"installiert": alt or False, "neu": not alt,
                     "groesse": int(e.get("groesse") or 0), "sicherheit": bool(e.get("sicherheit")),
                     "hinweise": (e.get("hinweise") or "")[:20000] or False,
                     "sha256": str(e.get("sha256") or "")[:64]}
            zeile = self.sudo().search([("name", "=", name), ("verfuegbar", "=", version)], limit=1)
            if zeile:
                if zeile.status == "verfuegbar" or zeile.status == "abgelehnt" and zeile.sha256 != werte["sha256"]:
                    zeile.write(dict(werte, **({"status": "verfuegbar", "fehler": False}
                                               if zeile.status == "abgelehnt" else {})))
                else:
                    zeile.write({k: werte[k] for k in ("installiert", "neu", "sicherheit", "hinweise")})
            else:
                self.sudo().create(dict(werte, name=name, verfuegbar=version))
        # offers that the centre no longer makes (withdrawn, unassigned): only the unloaded ones go
        for r in self.sudo().search([("status", "=", "verfuegbar")]):
            if (r.name, r.verfuegbar) not in gesehen:
                r.unlink()
        return len(gesehen)

    @api.model
    def _abrufen(self, client=None):
        konto = self.env["biricon.backup.cloud.account"].sudo().search([("instance_uid", "!=", False)], limit=1)
        if not konto or konto.state != "aktiv":
            return False
        own = client is None
        if own:
            client = konto._client(timeout=20, versuche=1)
        try:
            n = self._liste_uebernehmen(client.modul_liste())
            # the centre knows module distribution: from now on the plan report may carry the versions
            self.env["ir.config_parameter"].sudo().set_param("biricon_backup.modul_zentrale", "1")
            return n
        finally:
            if own:
                client.schliessen()

    @api.model
    def _cron_modulupdates(self):
        """Daily. Inactive without link or switch. Never raises, never sends to a customer."""
        try:
            self._status_lokal()
            if not self._aktiv() or self._neutralisiert():
                return False
            return self._abrufen() is not False
        except Exception as e:  # noqa: BLE001 - an unreachable centre must not stop other crons
            _logger.info("biricon_backup: module list not read (%s)", type(e).__name__)
            return False

    @api.model
    def action_pruefen(self, *_args):
        """Button: look at the centre now (administrators)."""
        self._nur_administrator()
        if not self._aktiv():
            raise UserError(_("Module updates are switched off. Switch them on first."))
        if self._neutralisiert():
            raise UserError(_("This database is a neutralised copy and does not talk to the cloud."))
        self._status_lokal()
        try:
            n = self._abrufen()
        except P.ServerFehler as e:
            return self._meldung(_("The centre refused the request: %s", e.server_code), "danger")
        except P.BackupFehler as e:
            return self._meldung(_("The centre is not reachable right now: %s", L.bereinigen(e)), "warning")
        if n is False:
            return self._meldung(_("This instance is not linked to the Biricon Cloud."), "warning")
        return self._meldung(_("%d module update(s) offered.", n), "info")

    @api.model
    def action_umschalten(self, *_args):
        self._nur_administrator()
        param = self.env["ir.config_parameter"].sudo()
        neu = "aus" if self._aktiv() else "an"
        param.set_param("biricon_backup.modul_updates", neu)
        return self._meldung(
            _("Module updates are now ON. The names and versions of installed Biricon modules go to the "
              "centre with the plan report.") if neu == "an" else _("Module updates are now OFF."), "info")

    @staticmethod
    def _meldung(text, art="info"):
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"message": text, "type": art, "sticky": art != "info"}}

    # -- download and check

    def action_laden(self):
        """Load, check and unpack into the staging folder. Administrators only, never from a cron."""
        self._nur_administrator()
        if self._neutralisiert():
            raise UserError(_("This database is a neutralised copy and does not talk to the cloud."))
        if len(self) != 1:
            raise UserError(_("Select one module update."))
        r = self.sudo()
        if r.status not in ("verfuegbar", "abgelehnt"):
            raise UserError(_("This update was loaded already."))
        try:
            pub = M.release_schluessel(_testmodus(), self._parameter("modul_release_pub"))
        except M.ModulFehler:
            r.fehler = _("No release key is built into this version of the module; archives are refused.")
            return self._meldung(r.fehler, "danger")
        if not self._name_ok(r.name, r.verfuegbar):
            r.write({"status": "abgelehnt", "fehler": _(
                "This name belongs to a module from another addons folder and is not accepted.")})
            return self._meldung(r.fehler, "danger")
        konto = self.env["biricon.backup.cloud.account"].sudo().search([("instance_uid", "!=", False)], limit=1)
        if not konto:
            raise UserError(_("This instance is not linked to the Biricon Cloud."))
        client = konto._client(timeout=120, versuche=1)
        try:
            daten, kopf = client.modul_laden(r.name, r.verfuegbar, M.MAX_ARCHIV)
        except P.ServerFehler as e:
            r.fehler = _("The centre refused the download: %s", e.server_code)
            return self._meldung(r.fehler, "danger")
        except P.BackupFehler as e:
            r.fehler = L.bereinigen(e)[:200]
            return self._meldung(_("The centre is not reachable right now: %s", r.fehler), "warning")
        finally:
            client.schliessen()
        return r._pruefen_und_entpacken(daten, kopf.get("x-bbs-signatur"), kopf.get("x-bbs-sha256"), pub)

    def _pruefen_und_entpacken(self, daten, signatur, sha_kopf, pub):
        self.ensure_one()
        try:
            if sha_kopf and sha_kopf.lower() != (self.sha256 or "").lower():
                raise M.ModulFehler("SHA-256 of the answer differs from the list", code="sha256")
            M.sha256_pruefen(daten, self.sha256)
            M.signatur_pruefen(daten, signatur, pub)
            self.write({"status": "geladen", "geladen_am": fields.Datetime.now()})
            info = M.archiv_pruefen(daten, self.name, self.verfuegbar)
            ziel = M.entpacken(daten, self.name, self.verfuegbar, self._staging_wurzel())
        except M.ModulFehler as e:
            self.write({"status": "abgelehnt", "fehler": "%s: %s" % (e.code, str(e)[:150])})
            _logger.warning("biricon_backup: module archive %s %s rejected (%s)", self.name, self.verfuegbar, e.code)
            return self._meldung(_("The archive was rejected (%s). Nothing was unpacked.", e.code), "danger")
        deps = [d for d in info["depends"] if isinstance(d, str)]
        fehlend = []
        for d in deps:
            if d in ("base", "mail", "web"):
                continue
            wo = self._modul_bekannt(d)
            if wo == "installed":
                continue
            fehlend.append(d if wo == "uninstalled" else "%s (%s)" % (d, _("code missing in this instance")))
        self.write({"status": "bereit", "fehler": False, "bereit_pfad": ziel,
                    "abhaengigkeiten": ", ".join(deps) or False,
                    "fehlende_abhaengigkeiten": ", ".join(fehlend) or False})
        return self.action_anleitung()

    # -- instructions and placing

    def _anleitung_text(self):
        self.ensure_one()
        konfig = tools.config["config"] or "<odoo.conf>"
        db = self.env.cr.dbname
        pfad = self.bereit_pfad or "<%s>" % _("staging folder")
        flag = "-i" if self.neu else "-u"
        zeilen = [_("Module %(n)s %(v)s is ready for you. Nothing was installed and nothing was restarted.",
                    n=self.name, v=self.verfuegbar), ""]
        if self.hinweise:
            zeilen += [_("Notes of the release:"), self.hinweise, ""]
        if self.neu and self.fehlende_abhaengigkeiten:
            zeilen += [_("ATTENTION - dependencies missing in this instance: %s", self.fehlende_abhaengigkeiten),
                       _("Modules marked \"code missing\" must be supplied first; the others are installed "
                         "together with -i."), ""]
        elif self.neu and self.abhaengigkeiten:
            zeilen += [_("Dependencies (all installed): %s", self.abhaengigkeiten), ""]
        zeilen += [
            _("Steps:"),
            _("1. Make a backup (database and addons folder). Then test on a COPY of the database."),
            _("2. Replace the module folder with the new one from:"),
            "   %s/%s" % (pfad, self.name),
            _("   (keep the old folder, e.g. as %(n)s.vorher-%(v)s, outside the scan of Odoo)",
              n=self.name, v=self.installiert or "alt"),
            _("3. Run on the copy (never on the productive database first):"),
            "   python odoo-bin -c %s -d <%s> --workers=0 %s %s --stop-after-init" % (
                konfig, _("copy of %s", db), flag, self.name),
            _("4. If that is clean, the same on %s, then restart the Odoo service yourself.", db),
            "   python odoo-bin -c %s -d %s --workers=0 %s %s --stop-after-init" % (konfig, db, flag, self.name),
            "   sudo systemctl restart <odoo-service>",
            "",
            _("The status turns to \"Installed\" when the version in the database matches."),
        ]
        return "\n".join(zeilen)

    def action_anleitung(self):
        self.ensure_one()
        self._nur_administrator()
        w = self.env["biricon.backup.modulupdate.wizard"].create({"update_id": self.id})
        return {"type": "ir.actions.act_window", "name": _("Install Module Update"),
                "res_model": w._name, "res_id": w.id, "view_mode": "form", "target": "new"}

    def action_bereitstellen(self):
        """Opens the confirmation with the difference summary."""
        return self.action_anleitung()

    @api.model
    def _zielordner(self):
        z = self._parameter("modul_zielordner")
        if not z:
            return None
        z = os.path.realpath(z)
        erlaubt = [os.path.realpath(str(p).strip()) for p in (tools.config.get("addons_path") or []) if str(p).strip()]
        if not os.path.isdir(z) or z not in erlaubt:
            raise UserError(_("The folder in biricon_backup.modul_zielordner must exist and be one of the "
                              "addons paths of this instance."))
        return z

    def _vergleich(self):
        """(old folder or None, new folder, summary dict) for the confirmation."""
        self.ensure_one()
        neu = os.path.join(self.bereit_pfad or "", self.name)
        if not (self.bereit_pfad and os.path.isdir(neu)):
            raise UserError(_("The staging folder is missing. Load the archive again."))
        ziel = self._zielordner()
        alt = os.path.join(ziel, self.name) if ziel else None
        n_neu, b_neu = M.ordner_summe(neu)
        erg = {"ziel": ziel, "alt": alt if alt and os.path.lexists(alt) else None,
               "neu_dateien": n_neu, "neu_bytes": b_neu}
        if erg["alt"]:
            erg["alt_dateien"], erg["alt_bytes"] = M.ordner_summe(erg["alt"] + "/")
            erg.update(M.ordner_vergleich(erg["alt"] + "/", neu))
        return erg

    def _bereitstellen(self):
        """Second confirmation done: set the old folder aside, put the new one in place. No -u, no restart."""
        self.ensure_one()
        self._nur_administrator()
        if self.status != "bereit":
            raise UserError(_("The update is not ready."))
        erg = self._vergleich()
        ziel = erg["ziel"]
        if not ziel:
            raise UserError(_("biricon_backup.modul_zielordner is not set: follow the steps by hand."))
        neu = os.path.join(self.bereit_pfad, self.name)
        ziel_modul = os.path.join(ziel, self.name)
        tmp = ziel_modul + ".neu-tmp"
        vorher = None
        if os.path.lexists(tmp):
            raise UserError(_("%s exists already; remove it first.", tmp))
        if erg["alt"]:
            alt_version = RE_ALT.sub("_", self.installiert or self._manifest_version(erg["alt"]) or "unbekannt")
            vorher = "%s.vorher-%s" % (ziel_modul, alt_version)
            if os.path.lexists(vorher):
                raise UserError(_("%s exists already; remove or rename it first.", vorher))
        try:
            shutil.copytree(neu, tmp, symlinks=True)
            if vorher:
                os.rename(ziel_modul, vorher)
            os.rename(tmp, ziel_modul)
        except OSError as e:
            shutil.rmtree(tmp, ignore_errors=True)
            if vorher and os.path.lexists(vorher) and not os.path.lexists(ziel_modul):
                os.rename(vorher, ziel_modul)
            raise UserError(_("Placing the folder failed (%s). The old folder is in place.", e.strerror or type(e).__name__))
        if vorher and not os.path.islink(vorher):
            # an old copy inside an addons path must not show up as a second module
            man = os.path.join(vorher, "__manifest__.py")
            if os.path.isfile(man):
                os.rename(man, man + ".vorher")
        self.sudo().write({"bereitgestellt": True})
        return {"neu": ziel_modul, "vorher": vorher}

    @staticmethod
    def _manifest_version(ordner):
        try:
            import ast
            with open(os.path.join(ordner, "__manifest__.py"), encoding="utf-8") as f:
                return str(ast.literal_eval(f.read()).get("version") or "")
        except Exception:  # noqa: BLE001
            return ""


class BackupModulUpdateWizard(models.TransientModel):
    _name = "biricon.backup.modulupdate.wizard"
    _description = "Install Module Update"

    update_id = fields.Many2one("biricon.backup.modulupdate", string="Module Update", required=True, ondelete="cascade")
    anleitung = fields.Text(string="Steps", compute="_compute_texte")
    vergleich = fields.Text(string="Comparison", compute="_compute_texte")
    kann_bereitstellen = fields.Boolean(string="Can Place Folder", compute="_compute_texte")

    @api.depends("update_id")
    def _compute_texte(self):
        for w in self:
            u = w.update_id.sudo()
            w.anleitung = u._anleitung_text()
            w.vergleich = False
            w.kann_bereitstellen = False
            if u.status == "bereit" and u._parameter("modul_zielordner"):
                try:
                    e = u._vergleich()
                except UserError as ex:
                    w.vergleich = ex.args[0]
                    continue
                w.kann_bereitstellen = bool(e["ziel"])
                w.vergleich = _("Target: %(z)s/%(n)s\nNew: %(nd)d files, %(nb)s", z=e["ziel"], n=u.name,
                                nd=e["neu_dateien"], nb=tools.human_size(e["neu_bytes"]))
                if e.get("alt"):
                    w.vergleich += _("\nOld (will be set aside as %(n)s.vorher-<version>): %(od)d files, %(ob)s\n"
                                     "Changed: %(c)d, added: %(a)d, removed: %(r)d",
                                     n=u.name, od=e["alt_dateien"], ob=tools.human_size(e["alt_bytes"]),
                                     c=e["geaendert"], a=e["neu"], r=e["entfernt"])
                else:
                    w.vergleich += _("\nThere is no old folder (new installation).")

    def action_bereitstellen(self):
        self.ensure_one()
        erg = self.update_id._bereitstellen()
        text = _("Folder placed: %s. Odoo was not restarted and nothing was updated.", erg["neu"])
        return self.env["biricon.backup.modulupdate"]._meldung(text, "info")
