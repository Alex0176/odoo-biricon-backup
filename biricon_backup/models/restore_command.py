# SPDX-License-Identifier: AGPL-3.0-or-later
"""The command that brings a snapshot back on another machine.

Built from what the instance knows about the repository: where it is, which
snapshot, and - only when an administrator asks for it - the repository key.
Secrets of the target (passwords, private keys) and the restore code of the
Biricon Cloud are never part of the text: placeholders stand in for them.
"""
import re
import shlex
import urllib.parse

from odoo import _, api, fields, models

from . import common

PROGRAMM_URL = "https://github.com/Alex0176/odoo-biricon-backup/releases/latest/download"
PLATZHALTER = "<SCHLUESSEL>"
P_KENNWORT = "<ZIEL-KENNWORT>"
P_SCHLUESSELDATEI = "<DATEI-MIT-PRIVATEM-SCHLUESSEL>"
P_CODE = "<WIEDERHERSTELLUNGSCODE>"
P_DB = "<NEUE-DATENBANK>"
P_PFAD = "<PFAD-ZUM-REPOSITORY>"
PROGRAMM = "biricon-restore"
PROGRAMM_WINDOWS = "biricon-restore-windows-x86_64.exe"
STANDARD_PORT = {"sftp": 22, "ftp": 21, "smb": 445}


def _sh(woerter):
    return " ".join(shlex.quote(str(w)) for w in woerter)


def _ps(woerter):
    """Quoting that both PowerShell and cmd.exe read the same way."""
    aus = []
    for w in woerter:
        w = str(w)
        aus.append(w if re.fullmatch(r"[A-Za-z0-9_@%+=:,./\\-]+", w) else '"%s"' % w.replace('"', '\\"'))
    return " ".join(aus)


class BackupRepository(models.Model):
    _inherit = "biricon.backup.repository"

    def _programm_url(self):
        return (common.parameter(self.env, "programm_url", PROGRAMM_URL) or PROGRAMM_URL).rstrip("/")

    def _ziel_adresse(self):
        """The target as ``--ziel`` reads it. No secret."""
        self.ensure_one()
        d = self.destination_id
        if d.type == "lokal":
            return d.path or ""
        if d.type == "cloud":
            return "cloud:%s" % (d._beschreibung(self).get("url") or "")
        schema = {"sftp": "sftp", "smb": "smb", "ftp": "ftps" if d.tls else "ftp"}[d.type]
        netz = d.host or ""
        if d.port and d.port != STANDARD_PORT[d.type]:
            netz += ":%d" % d.port
        if d.user:
            netz = "%s@%s" % (urllib.parse.quote(d.user, safe=""), netz)
        pfad = (d.path or "").strip("/")
        if d.type == "smb":
            pfad = "/".join(t for t in ((d.share or "").strip("\\/ "), pfad) if t)
        return "%s://%s/%s" % (schema, netz, pfad)

    def _ziel_woerter(self, skript):
        """(words that name the target, name of the secret the target needs or
        None).  ``skript``: for restore_server.sh / ``biricon-restore server``
        (which take the secret as an option); otherwise for bbackup, which
        reads it from the environment."""
        self.ensure_one()
        d = self.destination_id
        if d.type == "cloud":
            url = d._beschreibung(self).get("url") or ""
            return ((["--server", url] if skript else ["--ziel", "cloud:%s" % url])
                    + ["--repo", self.repo_uid or "", "--code", P_CODE]), None
        woerter = ["--ziel", self._ziel_adresse()]
        geheim = None
        if d.type == "sftp":
            if d.host_key:
                woerter += ["--host-key", d.host_key]
            if d.key_auth:
                geheim = "schluessel"
                woerter += ["--sftp-schluessel-datei", P_SCHLUESSELDATEI] if skript else ["--sftp-schluessel"]
            else:
                geheim = "kennwort"
        elif d.type in ("ftp", "smb"):
            geheim = "kennwort"
        if skript and geheim == "kennwort":
            woerter += ["--ziel-passwort", P_KENNWORT]
        return woerter, geheim

    def _wiederherstellungsbefehle(self, stand=None, schluessel=PLATZHALTER, produktiv=False):
        """The commands for a new machine, as texts:

        ``programm``  two lines: fetch the program, restore the whole server
        ``paket``     the same with restore_server.sh of the emergency kit
        ``daten``     only the data, with bbackup.pyz of the emergency kit
        ``windows``   only the data, with the program for Windows

        ``schluessel`` is the repository key as hexadecimal text, or the
        placeholder.  The caller decides who may see the result."""
        self.ensure_one()
        basis = self._programm_url()
        ziel_s, _geheim = self._ziel_woerter(True)
        ziel_b, geheim = self._ziel_woerter(False)
        server = ziel_s + (["--stand", stand] if stand else []) + ["--repo-schluessel", schluessel] \
            + ["--produktiv" if produktiv else "--neutralisieren"]
        daten = ["restore"] + ziel_b + (["--snapshot", stand] if stand else []) \
            + ["--repo-schluessel", schluessel, "--db", P_DB]
        test = [] if produktiv else ["--test"]
        holen = 'U="%s/%s-linux-$(uname -m)"; (wget -qO %s "$U" || curl -fsSLo %s "$U") && chmod +x %s' % (
            basis, PROGRAMM, PROGRAMM, PROGRAMM, PROGRAMM)
        vorab = {"kennwort": ["export BBACKUP_ZIEL_GEHEIMNIS=%s" % shlex.quote(P_KENNWORT)],
                 "schluessel": ['export BBACKUP_ZIEL_GEHEIMNIS="$(cat %s)"' % shlex.quote(P_SCHLUESSELDATEI)],
                 None: []}[geheim]
        fenster = list(daten)
        if self.destination_id.type == "lokal":
            fenster[fenster.index("--ziel") + 1] = P_PFAD
        vorab_w = {"kennwort": ["$env:BBACKUP_ZIEL_GEHEIMNIS = '%s'" % P_KENNWORT],
                   "schluessel": ["$env:BBACKUP_ZIEL_GEHEIMNIS = Get-Content -Raw '%s'" % P_SCHLUESSELDATEI],
                   None: []}[geheim]
        return {
            "programm": "\n".join([holen, "./%s server %s" % (PROGRAMM, _sh(server))]),
            "paket": "./restore_server.sh %s" % _sh(server),
            "daten": "\n".join(vorab + ["python3 bbackup.pyz %s" % _sh(
                daten + ["--zielordner", "/srv/restore"] + test)]),
            "windows": "\n".join(
                ['curl.exe -fLO "%s/%s"' % (basis, PROGRAMM_WINDOWS)] + vorab_w
                + [".\\%s %s" % (PROGRAMM_WINDOWS, _ps(fenster + ["--zielordner", "C:\\biricon-restore"] + test))]),
        }

    def _befehl_hinweise(self):
        """What the reader must put in place of the placeholders."""
        self.ensure_one()
        d = self.destination_id
        zeilen = []
        if d.type == "cloud":
            zeilen.append(_(
                "%(p)s: a restore code of the Biricon Cloud. It is issued in the customer portal when "
                "it is needed and is valid for a limited time only - it cannot be kept in stock.",
                p=P_CODE))
        elif d.type == "lokal":
            zeilen.append(_(
                "The target is a local path: the disk or share must be mounted on the new machine at "
                "the same path, or put the new path after --ziel."))
        elif d.key_auth and d.type == "sftp":
            zeilen.append(_(
                "%(p)s: a file with the private key of the SFTP login. It is not shown here.",
                p=P_SCHLUESSELDATEI))
        else:
            zeilen.append(_(
                "%(p)s: the password of the target. It is not shown here; take it from your "
                "password manager.", p=P_KENNWORT))
        zeilen.append(_(
            "%(p)s: the name the restored database gets (only for the commands that restore the data "
            "alone; they need the PostgreSQL client programs and access to a database server).", p=P_DB))
        return zeilen

    def action_restore_command(self):
        self.ensure_one()
        return self.env["biricon.backup.command.wizard"]._oeffnen(self)


class BackupSnapshot(models.Model):
    _inherit = "biricon.backup.snapshot"

    restore_command = fields.Text(
        string="Restore Command", compute="_compute_restore_command",
        help="Brings this snapshot back onto an empty Linux machine. <SCHLUESSEL> stands for the key "
             "of the repository: administrators get the command with the key through 'Show Restore "
             "Command'.")

    @api.depends("snapshot_uid", "repository_id")
    def _compute_restore_command(self):
        for r in self:
            r.restore_command = r.repository_id._wiederherstellungsbefehle(r.snapshot_uid)["programm"] \
                if r.repository_id.repo_uid and r.snapshot_uid else False

    def action_restore_command(self):
        self.ensure_one()
        return self.env["biricon.backup.command.wizard"]._oeffnen(self.repository_id, snapshot=self)


class BackupPlan(models.Model):
    _inherit = "biricon.backup.plan"

    def action_restore_command(self):
        self.ensure_one()
        return self.env["biricon.backup.command.wizard"]._oeffnen(self.repository_id, plan=self)
