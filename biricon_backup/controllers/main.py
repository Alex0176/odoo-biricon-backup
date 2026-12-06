# SPDX-License-Identifier: AGPL-3.0-or-later
import io
import os
import zipfile

from odoo import http
from werkzeug.exceptions import Forbidden

from odoo.exceptions import AccessError
from odoo.http import content_disposition, request

from ..lib import bb_repo as R
from ..models import common

ANLEITUNG = """Biricon Backup - emergency kit
==============================

This archive lets you restore your backups WITHOUT a running Odoo.
It contains NO keys. You need in addition:

  * the recovery key (your printout) or the passphrase of the repository
    (or the repository key itself: an administrator gets the complete
    commands with it in Odoo, "Show Restore Command" at a snapshot; then
    --repo-schluessel takes the place of --schluessel below)
  * access to the target (path, SFTP login, or - for the Biricon Cloud - a
    restore code from the customer portal)

A whole server onto an EMPTY machine (Debian 12/13, Ubuntu 22.04/24.04), as
root - packages, PostgreSQL, Odoo core, all addons, virtual environment,
configuration, service, database and filestore, neutralised by default:

  ./restore_server.sh --ziel <target> --schluessel '<recovery key>' --dry-run
  ./restore_server.sh --ziel <target> --schluessel '<recovery key>'
  (see ./restore_server.sh --help; --produktiv for the real emergency)

Only the data, on a server you prepared yourself (Python >= 3.10, package
"cryptography", PostgreSQL client):

  export BBACKUP_SCHLUESSEL='<recovery key or passphrase>'
  python3 bbackup.pyz list    --ziel <target>
  python3 bbackup.pyz restore --ziel <target> --datum YYYY-MM-DD \\
          --db <new database> --zielordner /srv/restore

<target> is  /absolute/path   or   sftp://user@host/path --host-key SHA256:...
or  cloud:https://<server> --code <restore code>.  See config.json for the
values of this repository and docs/ in the module for the full manual.

Notfallpaket (Deutsch): Dieses Archiv stellt Sicherungen OHNE laufendes Odoo
wieder her. Es enthaelt KEINE Schluessel. Sie brauchen zusaetzlich den
Wiederherstellungsschluessel (Ausdruck) oder die Passphrase und den Zugang
zum Ziel. Ganzer Server auf eine leere Maschine: restore_server.sh (als root,
zuerst mit --dry-run). Befehle siehe oben.
"""
SKRIPT = "restore_server.sh"


def _skript():
    with open(os.path.join(common.MODUL_PFAD, "tools", SKRIPT), "rb") as f:
        return f.read()


class BackupUi(http.Controller):

    @http.route("/biricon_backup/ui/fortschritt/<int:run_id>", type="jsonrpc", auth="user")
    def fortschritt(self, run_id):
        """Live progress of a run, read from its status file. A run whose
        process has ended is taken over at once, not at the next cron tick."""
        if not request.env.user.has_group("biricon_backup.group_backup_user"):
            raise AccessError(request.env._("You are not allowed to see backup runs."))
        run = request.env["biricon.backup.run"].browse(run_id).exists()
        if not run:
            return {"state": "unbekannt"}
        run.sudo()._einlesen_wenn_fertig()
        return run.fortschritt()

    @http.route("/biricon_backup/ui/restore_script", type="http", auth="user", readonly=True)
    def restore_script(self):
        """restore_server.sh on its own (it holds no keys and nothing about this server)."""
        if not request.env.is_system():
            raise Forbidden(request.env._("Only administrators may download the emergency kit."))
        daten = _skript()
        return request.make_response(daten, [
            ("Content-Type", "text/x-shellscript; charset=utf-8"),
            ("Content-Length", str(len(daten))),
            ("Content-Disposition", content_disposition(SKRIPT)),
            ("Cache-Control", "no-store")])

    @http.route("/biricon_backup/ui/notfallblatt/<int:wizard_id>", type="http", auth="user", readonly=True)
    def notfallblatt(self, wizard_id):
        """The emergency sheet of the restore command wizard, as a page to
        print.  It may hold the repository key: administrators only, their own
        wizard only, never cached, no script, nothing loaded from elsewhere."""
        if not request.env.is_system():
            raise Forbidden(request.env._("Only administrators may see the restore command with the key."))
        w = request.env["biricon.backup.command.wizard"].search([("id", "=", wizard_id)], limit=1)
        if not w or w.create_uid != request.env.user:
            return request.not_found()
        html = request.env["ir.qweb"]._render(
            "biricon_backup.notfallblatt", dict(w._blatt_werte(), lang=(request.env.lang or "en").split("_")[0]))
        daten = ("<!DOCTYPE html>\n%s" % html).encode("utf-8")
        return request.make_response(daten, [
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Length", str(len(daten))),
            ("Cache-Control", "no-store, max-age=0"),
            ("Pragma", "no-cache"),
            ("Referrer-Policy", "no-referrer"),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")])

    @http.route("/biricon_backup/ui/notfallpaket/<int:repo_id>", type="http", auth="user", readonly=True)
    def notfallpaket(self, repo_id):
        """bbackup.pyz, the description of the repository, instructions. Never keys."""
        if not request.env.is_system():
            # a plain 403, whatever else is installed (an AccessError becomes 403 or 404)
            raise Forbidden(request.env._("Only administrators may download the emergency kit."))
        repo = request.env["biricon.backup.repository"].browse(repo_id).exists()
        if not repo:
            return request.not_found()
        puffer = io.BytesIO()
        with zipfile.ZipFile(puffer, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("bbackup.pyz", R.werkzeug_bauen(common.MODUL_PFAD))
            z.writestr("config.json", repo._notfall_config())
            z.writestr("README.txt", ANLEITUNG)
            info = zipfile.ZipInfo(SKRIPT)
            info.external_attr = 0o755 << 16        # executable after unzip
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, _skript())
        daten = puffer.getvalue()
        return request.make_response(daten, [
            ("Content-Type", "application/zip"),
            ("Content-Length", str(len(daten))),
            ("Content-Disposition", content_disposition("biricon-backup-notfallpaket.zip")),
            ("Cache-Control", "no-store")])
