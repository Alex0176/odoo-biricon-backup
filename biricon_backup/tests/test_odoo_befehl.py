# SPDX-License-Identifier: AGPL-3.0-or-later
"""The restore command at every snapshot: who may see the key, that it is
kept nowhere, that showing it leaves a note - and that the command the wizard
writes really restores the snapshot."""
import logging
import os
import shlex
import subprocess
import sys

from odoo import tools
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, new_test_user, tagged
from odoo.tools import mute_logger

from ..lib import bb_repo as R
from ..models import common
from ..models.restore_command import PLATZHALTER
from .test_odoo import BackupFall

FELDER = ("command_program", "command_kit", "command_data", "command_windows")


class Mitschnitt(logging.Handler):
    """Everything any logger writes while it is attached."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.zeilen = []

    def emit(self, record):
        try:
            self.zeilen.append(self.format(record))
            self.zeilen.append(repr(record.args))
        except Exception:      # noqa: BLE001
            self.zeilen.append(str(record.msg))


def spalten_mit(cr, text):
    """Every text-like column of every table that holds ``text``."""
    cr.execute("""SELECT c.table_name, c.column_name FROM information_schema.columns c
                    JOIN information_schema.tables t USING (table_schema, table_name)
                   WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'
                     AND c.data_type IN ('text', 'character varying', 'character', 'json', 'jsonb', 'bytea')""")
    treffer = []
    for tabelle, spalte in cr.fetchall():
        cr.execute('SELECT 1 FROM "%s" WHERE position(%%s in "%s"::text) > 0 LIMIT 1' % (tabelle, spalte), (text,))
        if cr.fetchone():
            treffer.append("%s.%s" % (tabelle, spalte))
    return treffer


@tagged("post_install", "-at_install", "biricon_backup")
class TestWiederherstellungsbefehl(BackupFall):

    def schluessel(self, repo):
        with open(common.repo_datei(self.env, repo.repo_uid)) as f:
            return f.read().strip()

    def test_01_befehl_schluessel_protokoll_und_echte_wiederherstellung(self):
        repo, plan = self.einrichten()
        plan.write({"notify_success": True, "notify_user_ids": [(6, 0, self.verantwortlich.ids)]})
        plan.action_run_now()
        run = self.warte(plan.last_run_id)
        self.assertEqual(run.state, "fertig", run.log)
        snap = run.snapshot_id
        schluessel = self.schluessel(repo)
        self.assertEqual(len(schluessel), 64)
        Wizard = self.env["biricon.backup.command.wizard"]

        # at every snapshot, for everybody who may see snapshots: the command with the placeholder
        befehl = snap.with_user(self.verantwortlich).restore_command
        for erwartet in ("biricon-restore-linux-$(uname -m)", "./biricon-restore server", "--ziel %s" % repo.destination_id.path,
                         "--stand %s" % snap.snapshot_uid, "--repo-schluessel '%s'" % PLATZHALTER,
                         "--neutralisieren", "releases/latest/download"):
            self.assertIn(erwartet, befehl)
        self.assertEqual(len(befehl.splitlines()), 2)
        self.assertNotIn(schluessel, befehl)
        # the success notice carries the command of this snapshot - with the placeholder
        notiz = self.env["mail.message"].sudo().search(
            [("model", "=", "biricon.backup.plan"), ("res_id", "=", plan.id),
             ("subject", "=", "Backup successful")])
        self.assertEqual(len(notiz), 1)
        self.assertIn("&lt;SCHLUESSEL&gt;", notiz.body)
        self.assertIn(snap.snapshot_uid, notiz.body)
        self.assertNotIn(schluessel, notiz.body)
        self.nur_intern(plan)

        # not an administrator: no wizard, from none of the three places, and not directly
        for satz in (snap, repo, plan):
            with self.assertRaises(AccessError):
                satz.with_user(self.verantwortlich).action_restore_command()
        with self.assertRaises(AccessError), mute_logger("odoo.addons.base.models.ir_model"):
            Wizard.with_user(self.verantwortlich).create({"repository_id": repo.id})
        self.assertFalse(self.env["mail.message"].sudo().search(
            [("model", "=", "biricon.backup.repository"), ("res_id", "=", repo.id),
             ("body", "ilike", "Restore command")]))

        mitschnitt = Mitschnitt()
        logging.getLogger().addHandler(mitschnitt)
        self.addCleanup(logging.getLogger().removeHandler, mitschnitt)
        alt = logging.getLogger("odoo").level
        logging.getLogger("odoo").setLevel(logging.DEBUG)
        self.addCleanup(logging.getLogger("odoo").setLevel, alt)

        # the administrator: first the placeholder, the key only on request
        aktion = snap.action_restore_command()
        self.assertEqual((aktion["res_model"], aktion["target"]), ("biricon.backup.command.wizard", "new"))
        w = Wizard.browse(aktion["res_id"])
        self.assertEqual((w.repository_id, w.snapshot_id, w.revealed, w.productive), (repo, snap, False, False))
        for feld in FELDER:
            self.assertIn(PLATZHALTER, w[feld], feld)
            self.assertNotIn(schluessel, w[feld], feld)
        self.assertEqual(w.command_program, befehl)
        with self.assertRaises(UserError):
            w.write({"revealed": True})                 # only the button shows the key
        self.assertFalse(Wizard.create({"repository_id": repo.id, "revealed": True}).revealed)
        self.assertFalse(self.env["mail.message"].sudo().search(
            [("model", "=", "biricon.backup.repository"), ("res_id", "=", repo.id),
             ("body", "ilike", "Restore command")]), "opening alone shows no key and leaves no note")

        w.action_reveal()
        self.env.flush_all()
        self.env.invalidate_all()
        self.assertTrue(w.revealed)
        gelesen = w.read(list(FELDER) + ["hints"])[0]           # what the web client gets
        for feld in FELDER:
            self.assertIn(schluessel, gelesen[feld], feld)
            self.assertNotIn(PLATZHALTER, gelesen[feld], feld)
        self.assertIn("--repo-schluessel %s --neutralisieren" % schluessel, w.command_program)
        # a second click or another snapshot: nothing changes silently
        w.action_reveal()
        with self.assertRaises(UserError):
            w.snapshot_id = False
        # another administrator cannot read somebody else's wizard with the key
        zweiter = new_test_user(self.env, "bb_befehl_admin2", groups="base.group_system")
        with self.assertRaises(AccessError):
            w.with_user(zweiter).command_program

        # exactly one note at the repository: who, which snapshot - not the key, to nobody
        self.env.flush_all()
        notiz = self.env["mail.message"].sudo().search(
            [("model", "=", "biricon.backup.repository"), ("res_id", "=", repo.id),
             ("body", "ilike", "Restore command")])
        self.assertEqual(len(notiz), 1)
        self.assertIn(self.env.user.login, notiz.body)
        self.assertIn(snap.snapshot_uid, notiz.body)
        self.assertEqual(notiz.author_id, self.env.user.partner_id)
        self.assertNotIn(schluessel, notiz.body)
        self.assertFalse(notiz.notification_ids)
        self.assertFalse(notiz.partner_ids)
        self.assertFalse(self.env["mail.mail"].sudo().search([("mail_message_id", "=", notiz.id)]))

        # the key is in no log line (recorded at DEBUG level, SQL statements included) ...
        logging.getLogger().removeHandler(mitschnitt)
        logging.getLogger("odoo").setLevel(alt)
        self.assertTrue([z for z in mitschnitt.zeilen if "mail_message" in z], "the recording saw the SQL log")
        self.assertFalse([z for z in mitschnitt.zeilen if schluessel in z or schluessel.upper() in z])
        # ... and in no column of no table
        self.assertEqual(spalten_mit(self.env.cr, schluessel), [])
        self.assertEqual(spalten_mit(self.env.cr, schluessel.upper()), [])
        self.assertTrue(spalten_mit(self.env.cr, snap.snapshot_uid), "the search itself finds things")
        for name in os.listdir(os.path.join(self.zustand, "jobs")):
            with open(os.path.join(self.zustand, "jobs", name), "rb") as f:
                self.assertNotIn(schluessel.encode(), f.read(), name)

        # --- the commands as written really restore the snapshot ---------------------------------
        umgebung = {k: v for k, v in dict(os.environ, **tools.misc.exec_pg_environ()).items()
                    if not k.startswith(("BBACKUP_", "RESTORE_", "ODOO_"))}
        pyz = os.path.join(self.tmp, "bbackup.pyz")             # the tool of the emergency kit
        with open(pyz, "wb") as f:
            f.write(R.werkzeug_bauen(common.MODUL_PFAD))
        neu = "%s_bef" % self.env.cr.dbname
        self.dbs.append(neu)
        ordner = os.path.join(self.tmp, "zurueck")
        zeilen = w.command_data.splitlines()
        self.assertEqual(len(zeilen), 1, "a local target needs no secret of its own")
        worte = shlex.split(zeilen[0])
        self.assertEqual(worte[:3], ["python3", "bbackup.pyz", "restore"])
        self.assertEqual(worte[-1], "--test")
        ersatz = {"<NEUE-DATENBANK>": neu, "/srv/restore": ordner}
        worte = [sys.executable, pyz] + [ersatz.get(x, x) for x in worte[2:]]
        self.assertNotIn(True, ["<" in x for x in worte], "no placeholder left for a local target")
        aus = subprocess.run(worte, capture_output=True, text=True, env=umgebung, cwd=self.tmp, timeout=600,
                             stdin=subprocess.DEVNULL)
        self.assertEqual(aus.returncode, 0, aus.stdout[-2000:] + aus.stderr[-3000:])
        self.assertNotIn(schluessel, aus.stdout + aus.stderr)

        def sql(db, abfrage):
            r = subprocess.run(["psql", "-X", "-q", "-A", "-t", "-d", db, "-c", abfrage], capture_output=True,
                               text=True, env=umgebung, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip()
        self.assertEqual(sql(neu, "SELECT count(*) FROM ir_module_module WHERE state = 'installed'"),
                         str(self.env["ir.module.module"].search_count([("state", "=", "installed")])))
        # (what this test created is not committed and so not in the dump - committed data is)
        self.assertEqual(sql(neu, "SELECT count(*) FROM ir_model WHERE model = 'biricon.backup.command.wizard'"),
                         "1")
        self.assertEqual(sql(neu, "SELECT count(*) FROM ir_model_fields"),
                         sql(self.env.cr.dbname, "SELECT count(*) FROM ir_model_fields"))
        self.assertEqual(sql(neu, "SELECT value FROM ir_config_parameter WHERE key = 'database.is_neutralized'"),
                         "true")
        self.assertTrue(os.path.isdir(os.path.join(ordner, "addons")))
        # the same command with a wrong key: exit code 3, nothing restored
        falsch = [os.urandom(32).hex() if x == schluessel else {neu: neu + "x"}.get(x, x) for x in worte]
        self.dbs.append(neu + "x")
        aus = subprocess.run(falsch, capture_output=True, text=True, env=umgebung, cwd=self.tmp, timeout=120,
                             stdin=subprocess.DEVNULL)
        self.assertEqual(aus.returncode, 3, aus.stdout + aus.stderr)
        self.assertEqual(sql("postgres", "SELECT count(*) FROM pg_database WHERE datname = '%sx'" % neu), "0")

        # the command for the whole server, with restore_server.sh of the emergency kit: as a dry run
        skript = os.path.join(common.MODUL_PFAD, "tools", "restore_server.sh")
        worte = shlex.split(w.command_kit)
        self.assertEqual(worte[0], "./restore_server.sh")
        fest = ["--dry-run", "--arbeit", os.path.join(self.tmp, "arbeit"),
                "--protokoll", os.path.join(self.tmp, "server.log")]
        aus = subprocess.run(["bash", skript] + worte[1:] + fest + ["--bbackup", pyz], capture_output=True,
                             text=True, env=umgebung, cwd=self.tmp, timeout=600, stdin=subprocess.DEVNULL)
        self.assertEqual(aus.returncode, 0, aus.stdout[-3000:] + aus.stderr[-2000:])
        for erwartet in ("DRY RUN", snap.snapshot_uid, "NEUTRALISED copy",
                         "would restore the database %s" % self.env.cr.dbname):
            self.assertIn(erwartet, aus.stdout)
        self.assertNotIn(schluessel, aus.stdout + aus.stderr)
        with open(os.path.join(self.tmp, "server.log")) as f:
            self.assertNotIn(schluessel, f.read())
        # ... and with the program: its second line, run by the entry module of the program
        einstieg = os.path.join(os.path.dirname(os.path.realpath(common.MODUL_PFAD)), "packaging",
                                "biricon_restore.py")
        hol, aufruf = w.command_program.splitlines()
        self.assertTrue(hol.startswith('U="https://github.com/'))
        worte = shlex.split(aufruf)
        self.assertEqual(worte[:2], ["./biricon-restore", "server"])
        if os.path.isfile(einstieg):
            aus = subprocess.run([sys.executable, einstieg] + worte[1:] + fest, capture_output=True, text=True,
                                 env=dict(umgebung, TMPDIR=self.tmp), cwd=self.tmp, timeout=600,
                                 stdin=subprocess.DEVNULL)
            self.assertEqual(aus.returncode, 0, aus.stdout[-3000:] + aus.stderr[-2000:])
            self.assertIn("the program brings what is needed to read the backup", aus.stdout)
            self.assertIn(snap.snapshot_uid, aus.stdout)
            self.assertNotIn(schluessel, aus.stdout + aus.stderr)

    def test_02_ziele_platzhalter_und_einstellungen(self):
        """What the command says for each kind of target - built from the
        records alone, no connection."""
        Ziel, Repo = self.env["biricon.backup.destination"], self.env["biricon.backup.repository"]
        uid = "0f8fad5b-d9cb-469f-a165-70867728950e"

        def befehle(werte, **kw):
            ziel = Ziel.create(dict({"name": "z-%s" % os.urandom(3).hex()}, **werte))
            repo = Repo.create({"name": "r", "destination_id": ziel.id, "state": "bereit",
                                "repo_uid": "%s%s" % (uid[:-6], os.urandom(3).hex())})
            return repo, repo._wiederherstellungsbefehle("20261205T010203Z-0a1b2c3d", **kw)

        # SFTP with a password: the address, the pinned host key, a placeholder - never the password
        repo, b = befehle({"type": "sftp", "host": "nas.example.com", "port": 2222, "user": "firma\\backup@x",
                           "path": "/srv/sicherung", "secret": "Streng-Geheim-4711",
                           "host_key": "SHA256:abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"})
        self.assertTrue(repo.destination_id.secret_set)
        adresse = "sftp://firma%5Cbackup%40x@nas.example.com:2222/srv/sicherung"
        self.assertEqual(repo._ziel_adresse(), adresse)
        for text in (b["programm"], b["paket"]):
            self.assertIn("--ziel %s --host-key SHA256:abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG "
                          "--ziel-passwort '<ZIEL-KENNWORT>' --stand 20261205T010203Z-0a1b2c3d "
                          "--repo-schluessel '<SCHLUESSEL>' --neutralisieren" % adresse, text)
        self.assertEqual(b["daten"].splitlines()[0], "export BBACKUP_ZIEL_GEHEIMNIS='<ZIEL-KENNWORT>'")
        self.assertIn("--snapshot 20261205T010203Z-0a1b2c3d", b["daten"])
        self.assertIn("$env:BBACKUP_ZIEL_GEHEIMNIS = '<ZIEL-KENNWORT>'", b["windows"])
        self.assertIn('curl.exe -fLO "https://github.com/', b["windows"])
        self.assertIn('--repo-schluessel "<SCHLUESSEL>" --db "<NEUE-DATENBANK>" --zielordner C:\\biricon-restore --test',
                      b["windows"])
        for text in b.values():
            self.assertNotIn("Streng-Geheim-4711", text)
        self.assertTrue([h for h in repo._befehl_hinweise() if "<ZIEL-KENNWORT>" in h])
        # SFTP with a private key
        repo, b = befehle({"type": "sftp", "host": "nas.example.com", "user": "backup", "path": "/srv/s",
                           "key_auth": True, "secret": "-----BEGIN OPENSSH PRIVATE KEY-----\nGANZ-PRIVAT-0815\n"})
        self.assertIn("--ziel sftp://backup@nas.example.com/srv/s --sftp-schluessel-datei "
                      "'<DATEI-MIT-PRIVATEM-SCHLUESSEL>'", b["programm"])
        self.assertIn("--sftp-schluessel ", b["daten"])
        self.assertNotIn("--ziel-passwort", b["programm"])
        self.assertNotIn("GANZ-PRIVAT-0815", "".join(b.values()))
        # FTPS / FTP and SMB
        repo, b = befehle({"type": "ftp", "host": "ftp.example.com", "port": 21, "user": "u", "path": "/b",
                           "tls": True, "secret": "pw"})
        self.assertIn("--ziel ftps://u@ftp.example.com/b --ziel-passwort '<ZIEL-KENNWORT>'", b["paket"])
        repo.destination_id.tls = False
        self.assertIn("--ziel ftp://u@ftp.example.com/b ", repo._wiederherstellungsbefehle()["paket"])
        repo, b = befehle({"type": "smb", "host": "nas", "port": 445, "user": "u", "share": "freigabe",
                           "path": "odoo/sicherung", "secret": "pw"})
        self.assertIn("--ziel smb://u@nas/freigabe/odoo/sicherung --ziel-passwort '<ZIEL-KENNWORT>'", b["programm"])
        # a local path: on Windows a placeholder, the path of this server means nothing there
        repo, b = befehle({"type": "lokal", "path": os.path.join(self.tmp, "mit leer"), "allow_same_disk": True},
                          produktiv=True)
        self.assertIn("--ziel '%s' " % os.path.join(self.tmp, "mit leer"), b["programm"])
        self.assertIn('--ziel "<PFAD-ZUM-REPOSITORY>"', b["windows"])
        self.assertTrue(b["programm"].endswith("--produktiv"))
        self.assertNotIn("--neutralisieren", b["programm"] + b["paket"])
        self.assertNotIn("--test", b["daten"] + b["windows"])
        self.assertNotIn("--stand", repo._wiederherstellungsbefehle()["programm"])      # the latest one
        # the Biricon Cloud: server, repository, and a restore code that only the portal issues
        konto = self.env["biricon.backup.cloud.account"].sudo()._konto()
        konto.server_url = "https://backup.example.com"
        repo, b = befehle({"type": "cloud"})
        self.assertIn("server --server https://backup.example.com --repo %s --code '<WIEDERHERSTELLUNGSCODE>' "
                      "--stand" % repo.repo_uid, b["programm"])
        self.assertIn("--ziel cloud:https://backup.example.com --repo %s --code '<WIEDERHERSTELLUNGSCODE>'"
                      % repo.repo_uid, b["daten"])
        self.assertTrue([h for h in repo._befehl_hinweise() if "customer portal" in h])
        # where the programs come from is one system parameter
        self.env["ir.config_parameter"].sudo().set_param(
            "biricon_backup.programm_url", "https://downloads.example.org/biricon/")
        b = repo._wiederherstellungsbefehle()
        self.assertIn('U="https://downloads.example.org/biricon/biricon-restore-linux-$(uname -m)"', b["programm"])
        self.assertIn('"https://downloads.example.org/biricon/biricon-restore-windows-x86_64.exe"', b["windows"])
        self.assertNotIn("github.com", "".join(b.values()))
        # without a key file the wizard says so instead of showing nonsense
        w = self.env["biricon.backup.command.wizard"].browse(repo.action_restore_command()["res_id"])
        self.assertIn(PLATZHALTER, w.command_program)
        with self.assertRaises(UserError):
            w.action_reveal()
        self.assertFalse(w.revealed)
        self.assertFalse(self.env["mail.message"].sudo().search(
            [("model", "=", "biricon.backup.repository"), ("res_id", "=", repo.id),
             ("body", "ilike", "Restore command")]))

    def test_03_plan_mit_mehreren_zielen(self):
        repo, plan = self.einrichten()
        zweites, _plan2 = self.einrichten()
        plan.extra_repository_ids = [(4, zweites.id)]
        w = self.env["biricon.backup.command.wizard"].browse(plan.action_restore_command()["res_id"])
        self.assertEqual((w.repository_id, w.plan_id, w.snapshot_id.id), (repo, plan, False))
        self.assertEqual(w.allowed_repository_ids, repo | zweites)
        self.assertNotIn("--stand", w.command_program)
        w.repository_id = zweites
        self.assertIn("--ziel %s " % zweites.destination_id.path, w.command_program)
        w.action_reveal()
        self.assertIn(self.schluessel(zweites), w.command_kit)
        self.assertNotIn(self.schluessel(repo), w.command_kit)
        notiz = self.env["mail.message"].sudo().search(
            [("model", "=", "biricon.backup.repository"), ("body", "ilike", "Restore command")])
        self.assertEqual(notiz.res_id, zweites.id)
        self.assertIn("latest at the time of the restore", notiz.body)


@tagged("post_install", "-at_install", "biricon_backup")
class TestNotfallblatt(HttpCase):

    def test_notfallblatt(self):
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp(prefix="bbodoo-", dir=os.environ.get("BBTEST_TMP"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.addCleanup(shutil.rmtree, common.zustand_dir(self.env), True)
        self.env["res.lang"]._activate_lang("en_US")
        admin = self.env.ref("base.user_admin")
        admin.lang = "en_US"
        ziel = self.env["biricon.backup.destination"].create({
            "name": "blatt", "type": "lokal", "path": os.path.join(tmp, "r"), "allow_same_disk": True})
        s = self.env["biricon.backup.setup.wizard"].create({"destination_id": ziel.id, "name": "blatt-repo"})
        s.action_create()
        repo = s.repository_id
        with open(common.repo_datei(self.env, repo.repo_uid)) as f:
            schluessel = f.read().strip()
        Wizard = self.env["biricon.backup.command.wizard"].with_user(admin)
        w = Wizard.browse(repo.with_user(admin).action_restore_command()["res_id"])
        self.assertEqual(w.action_print()["url"], "/biricon_backup/ui/notfallblatt/%d" % w.id)
        fremd = self.env["biricon.backup.command.wizard"].browse(repo.action_restore_command()["res_id"])
        new_test_user(self.env, "bb_blatt_user", groups="biricon_backup.group_backup_manager")
        adresse = "/biricon_backup/ui/notfallblatt/%d" % w.id
        with mute_logger("odoo.http"):
            self.assertNotEqual(self.url_open(adresse, allow_redirects=False).status_code, 200)
            self.authenticate("bb_blatt_user", "bb_blatt_user")
            self.assertEqual(self.url_open(adresse).status_code, 403)
            self.authenticate("admin", "admin")
            self.assertEqual(self.url_open("/biricon_backup/ui/notfallblatt/%d" % fremd.id).status_code, 404)
            self.assertEqual(self.url_open("/biricon_backup/ui/notfallblatt/999999999").status_code, 404)
        r = self.url_open(adresse)
        self.assertEqual(r.status_code, 200)
        self.assertIn("no-store", r.headers["Cache-Control"])
        self.assertIn("default-src 'none'", r.headers["Content-Security-Policy"])
        self.assertTrue(r.text.startswith("<!DOCTYPE html>"))
        for erwartet in ("Emergency Sheet", "blatt-repo", repo.repo_uid, repo.key_fingerprint,
                         self.env.cr.dbname, "./biricon-restore server", "./restore_server.sh",
                         "python3 bbackup.pyz restore", "biricon-restore-windows-x86_64.exe",
                         "&lt;SCHLUESSEL&gt;", "the latest one at the time of the restore", "neutralised copy"):
            self.assertIn(erwartet, r.text)
        self.assertNotIn(schluessel, r.text)
        self.assertNotIn("<script", r.text.lower())
        self.assertNotIn("http-equiv", r.text.lower())
        # after the key was asked for, the sheet holds it - and says so
        w.action_reveal()
        self.env.flush_all()
        r = self.url_open(adresse)
        self.assertEqual(r.status_code, 200)
        self.assertIn("--repo-schluessel %s " % schluessel, r.text)
        self.assertIn("This sheet contains the key of the repository", r.text)
        self.assertEqual(len(self.env["mail.message"].sudo().search(
            [("model", "=", "biricon.backup.repository"), ("res_id", "=", repo.id),
             ("body", "ilike", "Restore command")])), 1)
        self.assertEqual(spalten_mit(self.env.cr, schluessel), [])
