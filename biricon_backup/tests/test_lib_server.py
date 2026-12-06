# SPDX-License-Identifier: AGPL-3.0-or-later
"""Environment manifest and restore of a whole server.

What runs here for real: a backup writes the environment manifest (core with
local changes and untracked files, addons with directory links and
uncommitted changes, role and extensions of the database), ``bbackup server``
reads it, writes every file below a prefix, and ``tools/restore_server.sh``
runs as a dry run and in try-out mode (``RESTORE_ROOT``) with a real restore
of the database.  What cannot run here: apt, systemd, users, the clone of
the Odoo core from the network - the script only logs those in try-out mode.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from lib import bb_crypto as C, bb_lauf as L, bb_quelle as Q, bb_server as SV, bb_umgebung as U
    from test_lib_db import CLI, MODUL, DbFall, psql
else:
    from ..lib import bb_crypto as C, bb_lauf as L, bb_quelle as Q, bb_server as SV, bb_umgebung as U
    from .test_lib_db import CLI, MODUL, DbFall, psql

SKRIPT = os.path.join(MODUL, "tools", "restore_server.sh")
KONFIG = """[options]
admin_passwd = super-secret-master
db_host = db.internal.example
db_port = 5433
db_user = erp
db_password = super-secret-db
addons_path = %(addons)s,%(kern)s/addons
data_dir = %(data)s
http_port = 8170
proxy_mode = True
logfile = %(log)s
"""


def git(pfad, *a):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    r = subprocess.run(["git", "-C", pfad, "-c", "init.defaultBranch=19.0"] + list(a),
                       capture_output=True, text=True, env=env)
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


def schreibe(pfad, text):
    os.makedirs(os.path.dirname(pfad), exist_ok=True)
    with open(pfad, "w") as f:
        f.write(text)


def baum(wurzel):
    """{relative path: content or link text} of a tree (links to directories are followed)."""
    aus = {}
    for ordner, unter, dateien in os.walk(wurzel, followlinks=True):
        unter[:] = [u for u in unter if u != ".git"]
        for d in dateien:
            p = os.path.join(ordner, d)
            with open(p, "rb") as f:
                aus[os.path.relpath(p, wurzel)] = f.read()
    return aus


@unittest.skipUnless(shutil.which("git"), "git not available")
class ServerFall(DbFall):
    """A small 'server': core checkout with local changes, two addons paths
    (one with a bought module, a linked module and an uncommitted change),
    configuration with secrets."""
    zeilen = 3000

    def setUp(self):
        super().setUp()
        q = self.quelle = os.path.join(self.tmp, "quelle")
        self.kern = os.path.join(q, "srv", "odoo")
        schreibe(os.path.join(self.kern, "odoo-bin"), "#!/usr/bin/env python3\nprint('odoo')\n")
        schreibe(os.path.join(self.kern, "addons", "base", "__manifest__.py"), "{'name': 'Base'}\n")
        schreibe(os.path.join(self.kern, "addons", "mail", "__manifest__.py"), "{'name': 'Mail'}\n")
        schreibe(os.path.join(self.kern, "requirements.txt"), "cryptography\n")
        git(self.kern, "init", "-q")
        git(self.kern, "add", "-A")
        git(self.kern, "commit", "-q", "-m", "core")
        git(self.kern, "remote", "add", "origin", "https://user:token@git.example.com/odoo/odoo.git")
        self.commit = git(self.kern, "rev-parse", "HEAD")
        # local change of a tracked file and an untracked file in the core
        schreibe(os.path.join(self.kern, "addons", "mail", "__manifest__.py"), "{'name': 'Mail', 'patched': 1}\n")
        schreibe(os.path.join(self.kern, "addons", "hotfix", "__manifest__.py"), "{'name': 'Hotfix'}\n")
        # addons: a git checkout with an uncommitted change and a bought module without git
        self.addons = os.path.join(q, "srv", "custom")
        schreibe(os.path.join(self.addons, "eigen", "__manifest__.py"), "{'name': 'Eigen'}\n")
        git(self.addons, "init", "-q")
        git(self.addons, "add", "-A")
        git(self.addons, "commit", "-q", "-m", "addons")
        schreibe(os.path.join(self.addons, "eigen", "__manifest__.py"), "{'name': 'Eigen', 'local': True}\n")
        schreibe(os.path.join(self.addons, "gekauft", "__manifest__.py"), "{'name': 'Bought'}\n")
        schreibe(os.path.join(self.addons, "gekauft", "models", "x.py"), "X = 1\n")
        # a module linked in from a folder outside of every addons path
        self.extern = os.path.join(q, "srv", "repos", "verlinkt")
        schreibe(os.path.join(self.extern, "__manifest__.py"), "{'name': 'Linked'}\n")
        os.symlink(self.extern, os.path.join(self.addons, "verlinkt"))
        self.konfig = os.path.join(q, "etc", "odoo", "odoo.conf")
        self.data = os.path.join(q, "var", "lib", "odoo")
        schreibe(self.konfig, KONFIG % {"addons": self.addons, "kern": self.kern, "data": self.data,
                                         "log": os.path.join(q, "var", "log", "odoo", "odoo.log")})
        psql(self.db, "INSERT INTO ir_module_module (name, state, latest_version) VALUES "
                      "('eigen', 'installed', '19.0.1.0'), ('gekauft', 'installed', '19.0.1.0'), "
                      "('verlinkt', 'installed', '19.0.1.0'), ('hotfix', 'installed', '19.0.1.0')")
        self.geheim = "eine lange passphrase mit 'zeichen' $x"
        self.repo().fach_setzen("passphrase-1", C.fach_passphrase(self.mk, self.repo().repo_id, self.geheim))

    def umgebung(self):
        return {"kern_pfad": self.kern, "odoo_bin": os.path.join(self.kern, "odoo-bin"),
                "addons_pfade": [self.addons, os.path.join(self.kern, "addons")],
                "konfig_pfad": self.konfig, "data_dir": self.data, "dienst": None,
                "http_port": 8170, "gevent_port": 8172, "proxy_mode": True, "workers": 2,
                "logfile": os.path.join(self.quelle, "var", "log", "odoo", "odoo.log")}

    def sichern(self, mit_umgebung=True):
        job = self.job("voll")
        job["quellen"].update(addons=[self.addons], konfig=self.konfig)
        job["umgebung"] = self.umgebung() if mit_umgebung else False
        erg = L.Lauf(job).ausfuehren()
        self.assertEqual(erg["status"], "ok", erg.get("log"))
        return erg, self.repo().manifest(erg["snapshot"])

    def cli(self, *a, env=None, **kw):
        umg = dict(os.environ, BBACKUP_SCHLUESSEL=self.geheim)
        umg.update(env or {})
        return subprocess.run([sys.executable, CLI] + list(a), capture_output=True, text=True,
                              env=umg, timeout=300, **kw)


class TestUmgebungsmanifest(ServerFall):

    def test_lauf_schreibt_das_umgebungsmanifest(self):
        erg, m = self.sichern()
        u = m["umgebung"]
        self.assertEqual(u["v"], 1)
        self.assertEqual(u["python"]["version"], ".".join(str(x) for x in sys.version_info[:3]))
        self.assertTrue(u["os"].get("arch"))
        self.assertTrue(u["benutzer"]["name"])
        self.assertIn("apt_manuell", u)
        # the core: commit, remote without credentials, local changes as patch, untracked files
        k = u["kern"]
        self.assertEqual((k["pfad"], k["commit"], k["dirty"]), (self.kern, self.commit, True))
        self.assertEqual(k["remote"], "https://git.example.com/odoo/odoo.git")
        self.assertTrue(k["patch"])
        self.assertEqual(k["neu_dateien"], 1)
        patch = b"".join(self.repo().chunks_lesen(k["patch"]))
        self.assertIn(b"'patched': 1", patch)
        # database role and extensions come from the snapshot session
        self.assertEqual(u["postgres"]["rolle"]["name"], psql(self.db, "SELECT current_user"))
        self.assertIsInstance(u["postgres"]["erweiterungen"], list)
        # configuration: where it was; its secrets stay blanked in the stored copy
        self.assertEqual(u["konfig"]["pfad"], self.konfig)
        text = SV.konfig_text(self.repo(), m)
        self.assertNotIn("super-secret", text)
        self.assertNotIn("super-secret", json.dumps(u))
        # addons: files with the uncommitted change, the linked module, the link itself
        a = m["teile"]["addons"][0]
        self.assertEqual((a["pfad"], a["dirty"]), (self.addons, True))
        self.assertEqual(a["verweise"], [{"p": "verlinkt", "ziel": self.extern, "echt": self.extern}])
        namen = {e["p"] for e in self.repo().index_lesen(a["index"])}
        self.assertLessEqual({"eigen/__manifest__.py", "gekauft/models/x.py", "verlinkt/__manifest__.py"}, namen)
        # (no systemd service starts this stand-in server: on a machine with systemd that is noted)
        self.assertEqual([x for x in u["unvollstaendig"] if x != "dienst"], [])
        self.assertIsNone(u["dienst"])
        # the report to a monitoring server never carries the environment
        self.assertNotIn("umgebung", erg["bericht"])
        self.assertNotIn(self.kern, json.dumps(erg["bericht"]))

    def test_nicht_gesicherter_addons_pfad_wird_gemeldet(self):
        fremd = os.path.join(self.quelle, "srv", "vergessen")
        schreibe(os.path.join(fremd, "m", "__manifest__.py"), "{}\n")
        u = U.erfassen(dict(self.umgebung(), addons_pfade=[self.addons, fremd]), None, None, None,
                       [{"pfad": self.addons}])
        self.assertEqual(u["addons_nicht_gesichert"], [fremd])
        self.assertIn("addons", u["unvollstaendig"])

    def test_dienst_und_system(self):
        self.assertEqual(U.dienst_erkennen("0::/system.slice/odoo19.service\n"), "odoo19.service")
        self.assertEqual(U.dienst_erkennen("0::/system.slice/system-odoo.slice/odoo@prod.service"),
                         "odoo@prod.service")
        self.assertIsNone(U.dienst_erkennen("0::/user.slice/user-1000.slice/user@1000.service/app.slice"))
        self.assertIsNone(U.dienst_angaben("../../etc/passwd"))
        w = os.path.join(self.tmp, "sys")
        schreibe(os.path.join(w, "etc", "os-release"), 'ID=debian\nVERSION_ID="13"\nVERSION_CODENAME=trixie\n'
                                                       'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n')
        schreibe(os.path.join(w, "etc", "timezone"), "Europe/Vienna\n")
        schreibe(os.path.join(w, "etc", "default", "locale"), 'LANG="de_AT.UTF-8"\n')
        o = U.os_angaben(w)
        self.assertEqual((o["id"], o["version_id"], o["codename"]), ("debian", "13", "trixie"))
        self.assertEqual(U.zeitzone(w), "Europe/Vienna")
        self.assertEqual(U.locale_angaben(w), {"LANG": "de_AT.UTF-8"})

    def systemd(self, einheiten, dateien=None):
        """Stand-ins for systemd: ``einheiten`` {name: (FragmentPath, argv)} is
        what ``systemctl show`` answers, ``dateien`` {name: unit text} lie in
        a folder of unit files.  Returns (zeige, ordner, calls)."""
        ordner = os.path.join(self.tmp, "units-%s" % os.urandom(3).hex())
        os.makedirs(ordner)
        for name, text in (dateien or {}).items():
            schreibe(os.path.join(ordner, name), text)
        rufe = []

        def block(name):
            pfad, argv = einheiten[name]
            return "Id=%s\nFragmentPath=%s\nExecStart={ path=%s ; argv[]=%s ; ignore_errors=no ; " \
                   "start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }\n" % (
                       name, pfad, argv.split()[0] if argv else "", argv)

        def zeige(argumente):
            rufe.append(list(argumente))
            if "--all" in argumente:
                return "\n".join(block(n) for n in sorted(einheiten))
            name = argumente[1]
            # like systemd: an unknown unit is answered too, with empty values
            return block(name) if name in einheiten else "Id=%s\nFragmentPath=\n" % name
        return zeige, (ordner,), rufe

    def test_dienst_nur_wenn_plausibel(self):
        """Finding of the field test: a run started by hand (odoo shell, a
        script, systemd-run) sits in a transient unit. Its name must never
        become the service of the restored server."""
        py, kern, konf = "/srv/erp/venv/bin/python", "/srv/erp/odoo/odoo-bin", "/etc/odoo/prod.conf"
        start = "%s %s -c %s" % (py, kern, konf)
        zeige, ordner, rufe = self.systemd({
            "odoo-prod.service": ("/etc/systemd/system/odoo-prod.service", start),
            "odoo-test.service": ("/etc/systemd/system/odoo-test.service", "%s %s --config=/etc/odoo/test.conf" % (py, kern)),
            "run-p22605-i22905.service": ("/run/systemd/transient/run-p22605-i22905.service", start),
            "ssh.service": ("/usr/lib/systemd/system/ssh.service", "/usr/sbin/sshd -D $SSHD_OPTS"),
            "nginx.service": ("/usr/lib/systemd/system/nginx.service", "/usr/sbin/nginx -c /etc/nginx/nginx.conf")})
        kw = {"zeige": zeige, "ordner": ordner}
        # what counts as transient
        for name in ("run-p22605-i22905.service", "run-u12.service", "session-4.scope", "user@1000.service",
                     "app.scope", "", None, "../x.service"):
            self.assertTrue(U.dienst_fluechtig(name), name)
        self.assertFalse(U.dienst_fluechtig("odoo-prod.service"))
        self.assertFalse(U.dienst_fluechtig("odoo@prod.service"))
        # the start command must be the one of THIS Odoo
        self.assertTrue(U.dienst_plausibel("odoo-prod.service", konf, kern, **kw))
        self.assertTrue(U.dienst_plausibel("odoo-prod.service", konf, None, **kw))
        self.assertTrue(U.dienst_plausibel("odoo-prod.service", None, kern, **kw))
        self.assertTrue(U.dienst_plausibel("odoo-prod.service", None, None, **kw))         # any odoo-bin
        self.assertFalse(U.dienst_plausibel("odoo-prod.service", "/etc/odoo/andere.conf", None, **kw))
        self.assertFalse(U.dienst_plausibel("ssh.service", konf, kern, **kw))
        self.assertFalse(U.dienst_plausibel("nginx.service", konf, kern, **kw))         # '-c' of another program
        self.assertFalse(U.dienst_plausibel("run-p22605-i22905.service", konf, kern, **kw))
        self.assertFalse(U.dienst_plausibel("gibt-es-nicht.service", konf, kern, **kw))    # no unit file
        # the service itself started the run: taken as it is, no search
        del rufe[:]
        self.assertEqual(U.dienst_bestimmen("odoo-prod.service", konf, kern, **kw), ("odoo-prod.service", "cgroup"))
        self.assertEqual(len(rufe), 1)
        # started by hand: the transient unit is dropped, the service is found by its configuration file
        self.assertEqual(U.dienst_bestimmen("run-p22605-i22905.service", konf, kern, **kw),
                         ("odoo-prod.service", "gesucht"))
        self.assertEqual(U.dienst_bestimmen(None, konf, kern, **kw), ("odoo-prod.service", "gesucht"))
        self.assertEqual(U.dienst_bestimmen("session-4.scope", "/etc/odoo/test.conf", kern, **kw),
                         ("odoo-test.service", "gesucht"))
        # another service of the same machine is not ours either (same odoo-bin, other configuration)
        self.assertEqual(U.dienst_bestimmen("odoo-test.service", konf, kern, **kw), ("odoo-prod.service", "gesucht"))
        # only odoo-bin known and two services start it: no guess
        self.assertEqual(U.dienst_bestimmen("run-u1.service", None, kern, **kw), (None, "unbekannt"))
        # nothing fits: empty, never the transient name
        self.assertEqual(U.dienst_bestimmen("run-p22605-i22905.service", "/srv/x/odoo.conf", "/srv/x/odoo-bin", **kw),
                         (None, "unbekannt"))
        # the remembered service is used without a search - as long as it is still plausible
        del rufe[:]
        self.assertEqual(U.dienst_bestimmen("run-p1-i2.service", konf, kern, gemerkt="odoo-prod.service", **kw),
                         ("odoo-prod.service", "gemerkt"))
        self.assertFalse([r for r in rufe if "--all" in r])
        self.assertEqual(U.dienst_bestimmen("run-p1-i2.service", konf, kern, gemerkt="ssh.service", **kw),
                         ("odoo-prod.service", "gesucht"))
        # systemctl answers nothing (not loaded): the unit files decide
        zeige2, ordner2, _r = self.systemd({}, {
            "odoo.service": "[Service]\nUser=odoo\nExecStart=/usr/bin/odoo --config /etc/odoo/odoo.conf\n",
            "anderes.service": "[Service]\nExecStart=/usr/bin/anderes --config /etc/anderes.conf\n",
            "run-r1.service": "[Service]\nExecStart=/usr/bin/odoo --config /etc/odoo/odoo.conf\n"})
        self.assertEqual(U.dienst_bestimmen("run-x.service", "/etc/odoo/odoo.conf", None, zeige=zeige2, ordner=ordner2),
                         ("odoo.service", "gesucht"))
        self.assertTrue(U.dienst_plausibel("odoo.service", "/etc/odoo/odoo.conf", None, zeige=zeige2, ordner=ordner2))
        self.assertTrue(U.dienst_plausibel("odoo.service", "/etc/odoo/odoo.conf", None,
                                           zeige=lambda a: None, ordner=ordner2))          # no systemctl at all
        self.assertFalse(U.dienst_plausibel("anderes.service", "/etc/odoo/odoo.conf", None, zeige=zeige2, ordner=ordner2))
        # the words of a start command, in both spellings
        self.assertTrue(U.start_passt("ExecStart=-/x/python /x/odoo-bin -c/etc/o.conf", "/etc/o.conf"))
        self.assertTrue(U.start_passt("ExecStart=/x/python /x/odoo-bin --config '/etc/o.conf'", "/etc/o.conf"))
        self.assertFalse(U.start_passt("ExecStart=/x/python /x/odoo-bin -c /etc/o.conf.bak", "/etc/o.conf"))
        self.assertFalse(U.start_passt("", "/etc/o.conf", "/x/odoo-bin"))

    def test_manifest_ohne_fluechtige_unit(self):
        """A real run whose starter sat in a transient unit: the manifest holds
        no service, the run says so, and the restore plans a standard unit.
        The service recognised last is remembered for such runs."""
        from unittest import mock
        py, kern = sys.executable, os.path.join(self.kern, "odoo-bin")
        zeige, ordner, _rufe = self.systemd(
            {"odoo-fall.service": (os.path.join(self.tmp, "odoo-fall.service"), "%s %s -c %s" % (py, kern, self.konfig)),
             "run-p22605-i22905.service": ("/run/systemd/transient/run-p22605-i22905.service", "/bin/true")})
        schreibe(os.path.join(self.tmp, "odoo-fall.service"),
                 "[Service]\nUser=erp\nExecStart=%s %s -c %s\n" % (py, kern, self.konfig))
        leer, ordner_leer, _r = self.systemd({})

        def lauf(dienst, zeige, ordner):
            job = self.job("voll")
            job["quellen"].update(addons=[self.addons], konfig=self.konfig)
            job["umgebung"] = dict(self.umgebung(), dienst=dienst)
            with mock.patch.object(U, "_systemctl", zeige), mock.patch.object(U, "UNIT_ORDNER", ordner):
                erg = L.Lauf(job).ausfuehren()
            self.assertEqual(erg["status"], "ok", erg.get("log"))
            return erg, self.repo().manifest(erg["snapshot"])["umgebung"]

        # 1. nothing known, started from a transient unit: no service in the manifest, a warning in the log
        erg, u = lauf("run-p22605-i22905.service", leer, ordner_leer)
        self.assertIsNone(u["dienst"])
        self.assertEqual((u["dienst_herkunft"], u["dienst_verworfen"]), ("unbekannt", "run-p22605-i22905.service"))
        self.assertIn("dienst", u["unvollstaendig"])
        self.assertTrue([z for z in erg["log"] if "WARNING: the systemd service of this Odoo could not be "
                         "determined (this run was started from run-p22605-i22905.service)" in z], erg["log"])
        self.assertNotIn("run-p22605", json.dumps({k: v for k, v in u.items() if k != "dienst_verworfen"}))
        # ... and the restore plans the documented standard unit instead of a transient one
        m = self.repo().manifest(erg["snapshot"])
        plan = SV.plan_bauen(self.repo(), m, {})
        self.assertEqual((plan["dienst"], plan["unit_gesichert"], plan["unit_pfad"]),
                         (SV.VORGABEN["dienst"], False, "/etc/systemd/system/%s" % SV.VORGABEN["dienst"]))
        w = os.path.join(self.tmp, "w1")
        r = SV.dateien_schreiben(self.repo(), m, plan, w, os.path.join(self.tmp, "a1"), ("dienst",))
        with open(SV.unter(w, r["unit"])) as f:
            unit = f.read()
        self.assertIn("ExecStart=%s/bin/python %s/odoo-bin -c %s" % (plan["venv"], self.kern, self.konfig), unit)
        self.assertIn("User=%s" % plan["benutzer"], unit)
        self.assertNotIn("run-p", unit)
        # 2. started by hand again, but the real service exists: found by its configuration file
        erg, u = lauf("run-p22605-i22905.service", zeige, ordner)
        self.assertEqual((u["dienst"]["name"], u["dienst_herkunft"]), ("odoo-fall.service", "gesucht"))
        self.assertIn("User=erp", u["dienst"]["unit"])
        self.assertNotIn("dienst", u["unvollstaendig"])
        self.assertFalse([z for z in erg["log"] if "could not be determined" in z])
        with open(os.path.join(self.zustand, "dienst.merk")) as f:
            self.assertEqual(f.read().strip(), "odoo-fall.service")
        # 3. the service itself starts the run
        erg, u = lauf("odoo-fall.service", zeige, ordner)
        self.assertEqual((u["dienst"]["name"], u["dienst_herkunft"]), ("odoo-fall.service", "cgroup"))
        # 4. a remembered name that is no longer plausible does not survive
        with open(os.path.join(self.zustand, "dienst.merk"), "w") as f:
            f.write("run-p1-i1.service\n")
        erg, u = lauf(None, leer, ordner_leer)
        self.assertIsNone(u["dienst"])

    def test_verzeichnis_merkt_verweise(self):
        class Kein:
            repo = type("R", (), {"chunker": {"fest": 1 << 20}})

            def hinzu(self, c):
                return "0" * 64
        v = Q.Verzeichnis(self.addons, Kein())
        namen = {e["p"] for e in v.eintraege()}
        self.assertIn("verlinkt/__manifest__.py", namen)
        self.assertEqual([x["p"] for x in v.verweise], ["verlinkt"])
        self.assertFalse(any(n.startswith(".git") for n in namen))


class TestServerWiederherstellung(ServerFall):

    def test_plan_dateien_und_pruefung(self):
        erg, m = self.sichern()
        repo = self.repo()
        plan = SV.plan_bauen(repo, m)
        self.assertEqual(plan["kern"]["commit"], self.commit)
        self.assertEqual((plan["kern"]["patch"], plan["kern"]["neu"], plan["kern"]["aus_backup"]), (True, 1, False))
        self.assertEqual(plan["pg_haupt"], int(psql(self.db, "SHOW server_version_num")) // 10000)
        self.assertEqual((plan["konfig_pfad"], plan["data_dir"], plan["http_port"]), (self.konfig, self.data, 8170))
        self.assertEqual(plan["filestore"], os.path.join(self.data, "filestore", self.db))
        self.assertEqual(plan["addons_nicht_gesichert"], [])
        self.assertTrue(plan["umgebung"])
        self.assertNotIn("kern_commit", plan["fehlend"])
        with self.assertRaises(Exception):
            SV.plan_bauen(repo, m, {"unsinn": "x"})
        # the shell reads the plan back exactly, also unpleasant values
        plan["dienst"] = "o'do\"o $(id) `x`.service"
        aus = subprocess.run(["bash", "-c", 'eval "$1"; printf "%s|%s|%s" "$P_DIENST" "$P_KERN_COMMIT" "$P_PG_HAUPT"',
                              "x", SV.plan_shell(plan)], capture_output=True, text=True)
        self.assertEqual(aus.stdout, "%s|%s|%s" % (plan["dienst"], self.commit, plan["pg_haupt"]), aus.stderr)
        plan = SV.plan_bauen(repo, m)

        w = os.path.join(self.tmp, "neu")
        arbeit = os.path.join(self.tmp, "arbeit")
        r = SV.dateien_schreiben(repo, m, plan, w, arbeit)
        ziel = SV.unter(w, self.addons)
        # every addons file is back, with the uncommitted change and the bought module
        self.assertEqual(baum(ziel), baum(self.addons))
        # the linked module is a link again, its content is where the link pointed
        self.assertTrue(os.path.islink(os.path.join(ziel, "verlinkt")))
        self.assertTrue(os.path.isfile(os.path.join(SV.unter(w, self.extern), "__manifest__.py")))
        self.assertEqual((r["verweise"], r["verweis_probleme"]), (1, []))
        # a second call (interrupted restore repeated) changes nothing
        r = SV.dateien_schreiben(repo, m, plan, w, arbeit)
        self.assertEqual(baum(ziel), baum(self.addons))
        self.assertTrue(os.path.islink(os.path.join(ziel, "verlinkt")))
        # configuration: local database, a new master password, nothing of the old secrets
        with open(SV.unter(w, self.konfig)) as f:
            konf = SV.konfig_werte(f.read())
        self.assertEqual((konf["db_host"], konf["db_password"], konf["db_user"]),
                         ("False", "False", plan["benutzer"]))
        self.assertNotIn(konf["admin_passwd"], ("********", "super-secret-master", ""))
        self.assertEqual(os.stat(SV.unter(w, self.konfig)).st_mode & 0o777, 0o640)
        self.assertTrue(any("admin_passwd" in h for h in r["konfig_hinweise"]))
        # no unit in the backup (the test is no service): one is generated
        with open(SV.unter(w, plan["unit_pfad"])) as f:
            unit = f.read()
        self.assertIn("%s/odoo-bin -c %s" % (self.kern, self.konfig), unit)
        self.assertIn("User=%s" % plan["benutzer"], unit)
        with open(r["anforderungen"]) as f:
            anf = f.read()
        self.assertRegex(anf, r"(?m)^cryptography==[0-9.]+$")
        self.assertNotRegex(anf, r"(?mi)^pip==")
        # the core: a clone of exactly that commit plus patch plus untracked files is the core as it was
        klon = SV.unter(w, self.kern)
        subprocess.run(["git", "clone", "-q", self.kern, klon], check=True, capture_output=True)
        git(klon, "checkout", "-q", "-f", plan["kern"]["commit"])
        self.assertNotIn(b"patched", baum(klon)["addons/mail/__manifest__.py"])
        git(klon, "apply", "--whitespace=nowarn", r["kern_patch"])
        SV.dateien_schreiben(repo, m, plan, w, arbeit, teile=("kern_neu",))
        self.assertEqual(baum(klon), baum(self.kern))

        # final check against a restored database
        neu = self.db + "_r"
        self.dbs.append(neu)
        fs = SV.unter(w, os.path.join(self.data, "filestore", neu))
        aus = self.cli("restore", "--ziel", self.pfad, "--db", neu, "--filestore", fs, "--teile", "db,filestore",
                       "--test", "--zustand", os.path.join(self.tmp, "z2"))
        self.assertEqual(aus.returncode, 0, aus.stderr)
        plan = SV.plan_bauen(repo, m, {"db_name": neu})
        kern_addons = [os.path.join(self.kern, "addons")]
        punkte = {p["name"]: p for p in SV.pruefen(m, plan, neu, w, dict(os.environ), None, kern_addons)}
        self.assertEqual([n for n, p in punkte.items() if p["ok"] is False], [], punkte)
        self.assertTrue(punkte["module_code"]["ok"])
        self.assertTrue(punkte["tabellen"]["ok"])
        self.assertTrue(punkte["anhaenge"]["ok"])
        self.assertTrue(punkte["neutralisiert"]["ok"])
        # an installed module whose code is missing is named
        shutil.rmtree(os.path.join(ziel, "gekauft"))
        punkte = {p["name"]: p for p in SV.pruefen(m, plan, None, w, None, None, kern_addons)}
        self.assertIs(punkte["module_code"]["ok"], False)
        self.assertIn("gekauft", punkte["module_code"]["text"])
        self.assertNotIn("eigen,", punkte["module_code"]["text"])

    def test_verweis_auf_anderen_addons_pfad_und_doppelt(self):
        """Two links to the same folder and a link into another backed-up path."""
        zweiter = os.path.join(self.quelle, "srv", "zweiter")
        schreibe(os.path.join(zweiter, "geteilt", "__manifest__.py"), "{}\n")
        os.symlink(os.path.join(zweiter, "geteilt"), os.path.join(self.addons, "geteilt"))
        os.symlink(self.extern, os.path.join(self.addons, "verlinkt2"))
        job = self.job("voll")
        job["quellen"].update(addons=[self.addons, zweiter], konfig=self.konfig)
        job["umgebung"] = dict(self.umgebung(), addons_pfade=[self.addons, zweiter])
        erg = L.Lauf(job).ausfuehren()
        self.assertEqual(erg["status"], "ok", erg.get("log"))
        m = self.repo().manifest(erg["snapshot"])
        w = os.path.join(self.tmp, "neu")
        r = SV.dateien_schreiben(self.repo(), m, SV.plan_bauen(self.repo(), m), w, os.path.join(self.tmp, "a"))
        self.assertEqual(r["verweis_probleme"], [])
        ziel = SV.unter(w, self.addons)
        for name in ("geteilt", "verlinkt", "verlinkt2"):
            self.assertTrue(os.path.islink(os.path.join(ziel, name)), name)
            self.assertTrue(os.path.isfile(os.path.join(ziel, name, "__manifest__.py")), name)
        self.assertFalse(os.path.islink(os.path.join(SV.unter(w, zweiter), "geteilt")))

    def test_port_aus_konfiguration_nicht_aus_dem_sichernden_prozess(self):
        """A backup started by hand runs in a process with a port of its own;
        the restored service reads the stored configuration."""
        erg, m = self.sichern()
        m["umgebung"]["konfig"]["http_port"] = 9999
        self.assertEqual(SV.plan_bauen(self.repo(), m)["http_port"], 8170)
        dienst = m["umgebung"]["dienst"] = dict(m["umgebung"].get("dienst") or {})
        dienst["unit"] = "[Service]\nExecStart=/usr/bin/odoo -c /etc/odoo.conf --http-port=8171\n"
        self.assertEqual(SV.plan_bauen(self.repo(), m)["http_port"], 8171)
        dienst["dropins"] = [{"pfad": "/etc/systemd/system/odoo.service.d/x.conf",
                              "text": "[Service]\nExecStart=\nExecStart=/usr/bin/odoo -c /etc/odoo.conf -p 8172\n"}]
        self.assertEqual(SV.plan_bauen(self.repo(), m)["http_port"], 8172)
        self.assertEqual(SV.plan_bauen(self.repo(), m, {"http_port": 8200})["http_port"], 8200)

    def test_stand_ohne_umgebungsmanifest(self):
        """A snapshot of 19.0.2.0.0 has no environment manifest: the plan comes
        from the stored configuration and documented defaults."""
        erg, m = self.sichern(mit_umgebung=False)
        self.assertIsNone(m["umgebung"])
        m.pop("umgebung")       # exactly like an old manifest
        plan = SV.plan_bauen(self.repo(), m)
        self.assertFalse(plan["umgebung"])
        self.assertEqual((plan["data_dir"], plan["http_port"]), (self.data, 8170))      # from odoo.conf
        self.assertEqual(plan["addons_pfade"], [self.addons, os.path.join(self.kern, "addons")])
        self.assertEqual((plan["benutzer"], plan["kern"]["pfad"], plan["dienst"]),
                         (SV.VORGABEN["benutzer"], SV.VORGABEN["kern_pfad"], SV.VORGABEN["dienst"]))
        self.assertLessEqual({"benutzer", "kern_pfad", "kern_commit", "konfig_pfad", "dienst"}, set(plan["fehlend"]))
        self.assertEqual(plan["kern"]["zweig"], "19.0")
        plan = SV.plan_bauen(self.repo(), m, {"kern_pfad": self.kern, "kern_commit": self.commit, "benutzer": "erp"})
        self.assertEqual((plan["kern"]["commit"], plan["benutzer"], plan["gruppe"]), (self.commit, "erp", "erp"))
        w = os.path.join(self.tmp, "neu")
        r = SV.dateien_schreiben(self.repo(), m, plan, w, os.path.join(self.tmp, "a"))
        self.assertTrue(os.path.isfile(os.path.join(SV.unter(w, self.addons), "gekauft", "models", "x.py")))
        self.assertIsNone(r["kern_patch"])
        with open(SV.unter(w, plan["unit_pfad"])) as f:
            self.assertIn("User=erp", f.read())

    def test_unit_der_quelle_auf_venv(self):
        unit = "[Service]\nExecStart=/usr/bin/python3 /srv/odoo/odoo-bin -c /etc/odoo.conf\nUser=odoo\n"
        text, g = SV.unit_auf_venv(unit, "/usr/bin/python3", "/srv/venv")
        self.assertTrue(g)
        self.assertIn("ExecStart=/srv/venv/bin/python /srv/odoo/odoo-bin -c /etc/odoo.conf", text)
        text, g = SV.unit_auf_venv("[Service]\nExecStart=/srv/odoo/odoo-bin -c x\n", None, "/srv/venv")
        self.assertIn("ExecStart=/srv/venv/bin/python /srv/odoo/odoo-bin -c x", text)
        self.assertEqual(SV.unit_auf_venv(text, None, "/srv/venv"), (text, False))

    def test_http_pruefung(self):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                gut = self.path == "/web/login" or self.headers.get("Host") == "shop.example.com"
                self.send_response(200 if gut else 404)
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        self.assertEqual(SV.http_status("127.0.0.1", port, "/web/login"), 200)
        self.assertEqual(SV.http_status("127.0.0.1", port, "/", "shop.example.com"), 200)
        self.assertEqual(SV.http_status("127.0.0.1", port, "/", "other.example.com"), 404)
        self.assertIsNone(SV.http_status("127.0.0.1", 1, "/"))
        psql(self.db, "CREATE TABLE website (id serial, domain text); INSERT INTO website (domain) "
                      "VALUES ('https://shop.example.com'), ('other.example.com'), (NULL)")
        erg, m = self.sichern()
        punkte = {p["name"]: p["ok"] for p in SV.pruefen(
            m, SV.plan_bauen(self.repo(), m), self.db, "", dict(os.environ), "127.0.0.1:%d" % port,
            neutralisiert=False)}
        self.assertTrue(punkte["login"])
        self.assertTrue(punkte["website shop.example.com"])
        self.assertIs(punkte["website other.example.com"], False)


class TestKernAlsDateien(ServerFall):
    """Enterprise, or a core that no restore could fetch from the public
    repository: the whole core is backed up as files. Tested against a
    stand-in core - there is no Odoo Enterprise on the test host."""

    def oeffentlich(self):
        git(self.kern, "remote", "set-url", "origin", "https://github.com/odoo/odoo.git")
        git(self.kern, "update-ref", "refs/remotes/origin/19.0", "HEAD")

    def test_entscheidung(self):
        # the stand-in core of the fixture: remote of somebody else, commit on no remote branch
        p = U.kern_pruefen(self.kern)
        self.assertTrue(p["dateien"])
        self.assertEqual(p["gruende"], ["remote_nicht_oeffentlich", "commit_nicht_oeffentlich"])
        # Community at a public commit with a small local change: Git plus patch is enough
        self.oeffentlich()
        p = U.kern_pruefen(self.kern)
        self.assertEqual((p["dateien"], p["gruende"]), (False, []))
        self.assertIn(b"patched", p["patch"])
        for remote in ("git@github.com:odoo/odoo.git", "https://github.com/odoo/odoo", "ssh://git@github.com/odoo/odoo.git"):
            self.assertTrue(U.OEFFENTLICH.match(remote), remote)
        for remote in ("https://github.com/odoo/enterprise.git", "https://github.com/evil/odoo.git",
                       "https://github.com.example.org/odoo/odoo.git", ""):
            self.assertFalse(U.OEFFENTLICH.match(remote), remote)
        # Enterprise, the plan option, a package installation: always files
        self.assertEqual(U.kern_pruefen(self.kern, "enterprise")["gruende"], ["enterprise"])
        self.assertEqual(U.kern_pruefen(self.kern, modus="immer")["gruende"], ["immer"])
        self.assertEqual(U.kern_pruefen(self.kern, paket=True)["gruende"], ["paket"])
        # a local commit that the public repository does not have
        schreibe(os.path.join(self.kern, "addons", "base", "x.py"), "X = 1\n")
        git(self.kern, "add", "-A")
        git(self.kern, "commit", "-q", "-m", "local")
        self.assertEqual(U.kern_pruefen(self.kern)["gruende"], ["commit_nicht_oeffentlich"])
        # no Git at all
        shutil.rmtree(os.path.join(self.kern, ".git"))
        self.assertEqual(U.kern_pruefen(self.kern)["gruende"], ["kein_git"])

    def lauf(self, art="voll", edition="enterprise", modus="auto"):
        job = self.job(art)
        job["quellen"].update(addons=[self.addons], konfig=self.konfig,
                              kern={"pfad": self.kern, "modus": modus,
                                    "ausschluss": [os.path.join(self.kern, "daten")]})
        job["umgebung"] = dict(self.umgebung(), edition=edition)
        erg = L.Lauf(job).ausfuehren()
        self.assertEqual(erg["status"], "ok", erg.get("log"))
        return erg, self.repo().manifest(erg["snapshot"])

    def test_enterprise_kern_wird_gesichert_und_wiederhergestellt(self):
        self.oeffentlich()
        schreibe(os.path.join(self.kern, "addons", "web_enterprise", "__manifest__.py"), "{'name': 'Enterprise'}\n")
        schreibe(os.path.join(self.kern, "daten", "filestore", "gross.bin"), "not part of the code\n")
        os.chmod(os.path.join(self.kern, "odoo-bin"), 0o755)
        erg, m = self.lauf()
        u = m["umgebung"]
        self.assertEqual(u["edition"], "enterprise")
        k = u["kern"]
        self.assertTrue(k["gesichert"])
        self.assertEqual(k["dateien_gruende"], ["enterprise"])
        self.assertNotIn("patch", k, "files are the source; no patch is needed")
        self.assertNotIn("enterprise_kern", u["unvollstaendig"])
        teil = [a for a in m["teile"]["addons"] if a.get("kern")]
        self.assertEqual([a["pfad"] for a in teil], [self.kern])
        namen = {e["p"] for e in self.repo().index_lesen(teil[0]["index"])}
        self.assertLessEqual({"odoo-bin", "addons/web_enterprise/__manifest__.py", "addons/hotfix/__manifest__.py",
                              "addons/mail/__manifest__.py"}, namen)
        self.assertFalse([n for n in namen if n.startswith(("daten/", ".git/"))], "data and .git are left out")
        self.assertIn("core is backed up as files: enterprise", "\n".join(erg["log"]))
        # the plan of the restore: the core comes from the backup, no repository is asked
        plan = SV.plan_bauen(self.repo(), m)
        self.assertEqual((plan["edition"], plan["kern"]["aus_backup"], plan["kern"]["gruende"]),
                         ("enterprise", True, ["enterprise"]))
        text = "\n".join(SV.plan_text(plan))
        self.assertIn("(enterprise edition) core at %s: SOURCE: files of the backup (enterprise)" % self.kern, text)
        self.assertIn("Addons %s: SOURCE: files of the backup" % self.addons, text)
        self.assertNotIn("public Git", text)
        w = os.path.join(self.tmp, "neu")
        SV.dateien_schreiben(self.repo(), m, plan, w, os.path.join(self.tmp, "a"))
        neu = SV.unter(w, self.kern)
        erwartet = {n: d for n, d in baum(self.kern).items() if not n.startswith("daten/")}
        self.assertEqual(baum(neu), erwartet, "the core as it ran: with the local change and the untracked module")
        self.assertTrue(os.access(os.path.join(neu, "odoo-bin"), os.X_OK))
        self.assertEqual(SV.module_ohne_code(["base", "mail", "hotfix", "web_enterprise", "eigen", "gekauft"],
                                             plan["addons_pfade"] + [os.path.join(self.kern, "addons")], w), [])
        # the next difference run takes the unchanged core over instead of reading it again
        erg2, m2 = self.lauf("differenz")
        self.assertEqual(erg2["art"], "differenz")
        self.assertLess(erg2["bericht"]["chunks_neu"], 8)
        self.assertTrue([a for a in m2["teile"]["addons"] if a.get("kern")])
        # the script: dry run names the source of every part and does not fetch the core
        if os.path.isfile(SKRIPT):
            umg = {k_: v for k_, v in os.environ.items() if not k_.startswith(("BBACKUP_", "RESTORE_"))}
            aus = subprocess.run(["bash", SKRIPT, "--ziel", self.pfad, "--passphrase", self.geheim, "--dry-run",
                                  "--arbeit", os.path.join(self.tmp, "arbeit"), "--protokoll",
                                  os.path.join(self.tmp, "l.log")], capture_output=True, text=True, env=umg,
                                 stdin=subprocess.DEVNULL, timeout=300)
            self.assertEqual(aus.returncode, 0, aus.stdout[-3000:] + aus.stderr)
            self.assertIn("SOURCE: files of the backup (enterprise)", aus.stdout)
            self.assertIn("the core is part of the backup", aus.stdout)
            self.assertNotIn("fetch -q --depth 1", aus.stdout)
            self.assertNotIn("github.com/odoo", aus.stdout.split("== step 3")[1])

    def test_community_oeffentlich_bleibt_bei_git(self):
        self.oeffentlich()
        erg, m = self.lauf(edition="community")
        k = m["umgebung"]["kern"]
        self.assertEqual((k["gesichert"], k["dateien_gruende"]), (False, []))
        self.assertTrue(k["patch"])
        self.assertFalse([a for a in m["teile"]["addons"] if a.get("kern")])
        plan = SV.plan_bauen(self.repo(), m)
        self.assertIn("SOURCE: public Git, clone of https://github.com/odoo/odoo.git at %s" % self.commit,
                      "\n".join(SV.plan_text(plan)))
        # the plan option backs it up anyway
        erg, m = self.lauf(edition="community", modus="immer")
        self.assertEqual(m["umgebung"]["kern"]["dateien_gruende"], ["immer"])
        self.assertTrue([a for a in m["teile"]["addons"] if a.get("kern")])

    def test_enterprise_ohne_kern_im_backup_wird_gemeldet(self):
        """A snapshot of an Enterprise system written without the core (older
        version, addons switched off): said loudly, not papered over."""
        job = self.job("voll")
        job["quellen"].update(addons=[self.addons], konfig=self.konfig)
        job["umgebung"] = dict(self.umgebung(), edition="enterprise")
        erg = L.Lauf(job).ausfuehren()
        m = self.repo().manifest(erg["snapshot"])
        self.assertIn("enterprise_kern", m["umgebung"]["unvollstaendig"])
        self.assertIn("NOT in the backup", "\n".join(SV.plan_text(SV.plan_bauen(self.repo(), m))))

    def test_neutralisierung_enterprise(self):
        psql(self.db, "INSERT INTO ir_config_parameter (key, value) VALUES ('database.enterprise_code', 'M123'), "
                      "('database.expiration_date', '2030-01-01 00:00:00'); "
                      "INSERT INTO ir_cron (name, active) VALUES ('Publisher: Update Notification', true); "
                      "INSERT INTO ir_model_data (module, name, res_id) VALUES "
                      "('mail', 'ir_cron_module_update_notification', currval('ir_cron_id_seq'))")
        psql(self.db, "ALTER TABLE ir_model_data ADD COLUMN model text; UPDATE ir_model_data SET model = 'ir.cron'")
        self.sichern()
        for test, code, cron in ((True, "", "f"), (False, "M123", "t")):
            neu = "%s_%s" % (self.db, "n" if test else "p")
            self.dbs.append(neu)
            aus = self.cli("restore", "--ziel", self.pfad, "--db", neu, "--teile", "db",
                           "--zustand", os.path.join(self.tmp, "z3"), *(["--test"] if test else []))
            self.assertEqual(aus.returncode, 0, aus.stderr)
            self.assertEqual(psql(neu, "SELECT coalesce(max(value), '') FROM ir_config_parameter "
                                       "WHERE key = 'database.enterprise_code'"), code)
            self.assertEqual(psql(neu, "SELECT active FROM ir_cron WHERE name LIKE 'Publisher%'"), cron)
            # the licence state of the copy is not changed by this tool
            self.assertEqual(psql(neu, "SELECT value FROM ir_config_parameter WHERE key = 'database.expiration_date'"),
                             "2030-01-01 00:00:00")
            uuid = psql(neu, "SELECT value FROM ir_config_parameter WHERE key = 'database.uuid'")
            self.assertEqual(uuid != "6f1e7a0c-1111-4222-8333-444455556666", True)


@unittest.skipUnless(os.path.isfile(SKRIPT), "restore_server.sh not found")
class TestSkript(ServerFall):

    def skript(self, *a, env=None, eingabe=None):
        umg = {k: v for k, v in os.environ.items() if not k.startswith(("BBACKUP_", "RESTORE_"))}
        umg.update(env or {})
        return subprocess.run(["bash", SKRIPT] + list(a), capture_output=True, text=True, env=umg,
                              timeout=600, input=eingabe, stdin=None if eingabe is not None else subprocess.DEVNULL)

    def test_syntax_und_hilfe(self):
        self.assertEqual(subprocess.run(["bash", "-n", SKRIPT]).returncode, 0)
        aus = self.skript("--help")
        self.assertEqual(aus.returncode, 0)
        for wort in ("--produktiv", "--dry-run", "--schluessel", "--nginx", "--pakete-wie-vorher", "history"):
            self.assertIn(wort, aus.stdout)
        self.assertEqual(self.skript("--unsinn").returncode, 64)
        with open(SKRIPT) as f:
            text = f.read()
        self.assertEqual(text.split('VERSION="', 1)[1].split('"', 1)[0], L.P.VERSION)

    def test_dry_run_zeigt_den_ganzen_plan(self):
        erg, m = self.sichern()
        schluessel = self.geheim
        arbeit = os.path.join(self.tmp, "arbeit")
        log = os.path.join(self.tmp, "lauf.log")
        vorher = set(os.listdir(self.quelle)), baum(self.addons)
        aus = self.skript("--ziel", self.pfad, "--schluessel", schluessel, "--dry-run", "--arbeit", arbeit,
                          "--protokoll", log, "--nginx", "--domain", "erp.example.com")
        self.assertEqual(aus.returncode, 0, aus.stdout[-3000:] + aus.stderr[-2000:])
        t = aus.stdout
        haupt = int(psql(self.db, "SHOW server_version_num")) // 10000
        for erwartet in (
                "DRY RUN", erg["snapshot"], self.commit, "PostgreSQL %d server" % haupt,
                "would run: apt-get install", "postgresql-%d" % haupt, "libpq-dev",
                "createuser --login", "would write every addons path", self.addons,
                "would run: runuser -u %s -- git -C %s fetch -q --depth 1 origin %s" % (
                    m["umgebung"]["benutzer"]["name"], self.kern, self.commit),
                "git -C %s apply" % self.kern, "-m venv", "pip install -r",
                "would restore the database %s" % self.db, "would neutralise",
                "would write: /etc/logrotate.d/", "systemctl enable", "nginx", "erp.example.com",
                "NEUTRALISED copy", "firewall was not touched", "would check: service active"):
            self.assertIn(erwartet, t)
        # the key is neither in the output nor in the log, and nothing was changed
        with open(log) as f:
            protokoll = f.read()
        self.assertNotIn(schluessel, t + aus.stderr + protokoll)
        with open(os.path.join(arbeit, "plan.sh")) as f:
            self.assertNotIn(schluessel, f.read())
        self.assertEqual((set(os.listdir(self.quelle)), baum(self.addons)), vorher)
        self.assertFalse([n for n in os.listdir(arbeit) if n.startswith("schritt.")])
        self.assertEqual(os.stat(log).st_mode & 0o777, 0o600)
        # a wrong key stops before anything else
        aus = self.skript("--ziel", self.pfad, "--schluessel", "falsch", "--dry-run",
                          "--arbeit", arbeit, "--protokoll", log)
        self.assertEqual(aus.returncode, 3, aus.stdout[-1500:])
        self.assertIn("key or passphrase is wrong", aus.stdout)
        # a snapshot that does not exist: its own exit code
        aus = self.skript("--ziel", self.pfad, "--schluessel", schluessel, "--dry-run", "--arbeit", arbeit,
                          "--protokoll", log, "--stand", "20200101T000000Z-00000000")
        self.assertEqual(aus.returncode, 4, aus.stdout[-1500:])
        self.assertIn("snapshot not found", aus.stdout)
        # exactly the named snapshot is taken, and the phases are marked on stdout
        aus = self.skript("--ziel", self.pfad, "--schluessel", schluessel, "--dry-run", "--arbeit", arbeit,
                          "--protokoll", log, "--stand", erg["snapshot"])
        self.assertEqual(aus.returncode, 0, aus.stdout[-1500:])
        self.assertEqual([z.split()[1] for z in aus.stdout.splitlines() if z.startswith("BB-PHASE ")],
                         ["umgebung", "daten_holen", "datenbank", "filestore", "odoo_start", "pruefung", "fertig"])
        # without a key and without a terminal: no question, a clear message
        aus = self.skript("--ziel", self.pfad, "--dry-run", "--arbeit", arbeit, "--protokoll", log)
        self.assertEqual(aus.returncode, 1)
        self.assertIn("no key", aus.stdout)

    def test_schluessel_verschwindet_aus_der_prozessliste(self):
        """Secrets given as arguments are moved into the environment and the
        script starts itself again without them."""
        self.sichern()
        marke = os.path.join(self.tmp, "argv")
        py = os.path.join(self.tmp, "bin", "python3")
        # a stand-in 'python3' in front of the PATH records the command line of the script
        schreibe(py, '#!/bin/bash\ntr "\\0" " " </proc/$PPID/cmdline >>%s\necho >>%s\nexec %s "$@"\n'
                 % (marke, marke, sys.executable))
        os.chmod(py, 0o755)
        schluessel = self.geheim
        aus = self.skript("--ziel", self.pfad, "--schluessel", schluessel, "--dry-run",
                          "--arbeit", os.path.join(self.tmp, "arbeit"), "--protokoll", os.path.join(self.tmp, "l"),
                          env={"PATH": os.path.dirname(py) + os.pathsep + os.environ["PATH"]})
        self.assertEqual(aus.returncode, 0, aus.stdout[-2000:] + aus.stderr)
        with open(marke) as f:
            zeilen = f.read()
        self.assertIn("restore_server.sh", zeilen)
        self.assertIn("--dry-run", zeilen)
        self.assertNotIn(schluessel, zeilen)
        self.assertNotIn("--schluessel", zeilen)
        # key from a file works the same way
        datei = os.path.join(self.tmp, "key")
        schreibe(datei, schluessel + "\n")
        aus = self.skript("--ziel", self.pfad, "--schluessel-datei", datei, "--dry-run",
                          "--arbeit", os.path.join(self.tmp, "arbeit"), "--protokoll", os.path.join(self.tmp, "l"))
        self.assertEqual(aus.returncode, 0, aus.stdout[-2000:])

    def test_uebungslauf_mit_praefix_und_echter_datenbank(self):
        """Try-out mode: every file below the prefix, the database really
        restored and neutralised, system commands only logged; a second run
        continues instead of starting over."""
        erg, m = self.sichern()
        w = os.path.join(self.tmp, "wurzel")
        neu = self.db + "_s"
        self.dbs.append(neu)
        env = {"RESTORE_ROOT": w, "RESTORE_TEST_DB": "1"}
        ergebnis = os.path.join(self.tmp, "ergebnis.json")
        argumente = ("--ziel", self.pfad, "--passphrase", self.geheim, "--db", neu, "--ja",
                     "--pakete-wie-vorher", "--stand", erg["snapshot"], "--ergebnis-datei", ergebnis)
        aus = self.skript(*argumente, env=env)
        # 5 = finished, the final check found something: the core is not cloned in try-out
        # mode, so the code of its modules is (rightly) reported as missing
        self.assertEqual(aus.returncode, 5, aus.stdout[-4000:] + aus.stderr[-2000:])
        t = aus.stdout
        self.assertIn("TRY-OUT below", t)
        self.assertIn("try-out, not run: apt-get install", t)
        self.assertIn("try-out, not run: systemctl restart", t)
        self.assertIn("try-out, not run: runuser -u", t)
        self.assertEqual([z.split()[2] for z in t.splitlines() if " FAILED " in z], ["module_code"])
        # files at their original paths below the prefix
        ziel = SV.unter(w, self.addons)
        self.assertEqual(baum(ziel), baum(self.addons))
        self.assertTrue(os.path.islink(os.path.join(ziel, "verlinkt")))
        self.assertTrue(os.path.isfile(SV.unter(w, self.konfig)))
        self.assertTrue(os.path.isdir(SV.unter(w, self.data)))
        self.assertTrue(os.listdir(SV.unter(w, os.path.join(self.data, "filestore", neu))))
        self.assertTrue([n for n in os.listdir(SV.unter(w, "/etc/logrotate.d"))])
        arbeit = SV.unter(w, "/var/lib/biricon-restore")
        self.assertTrue(os.path.isfile(os.path.join(arbeit, "kern.patch")))
        # the database is there, neutralised, and compared with the manifest
        self.assertEqual(psql(neu, "SELECT count(*) FROM daten"), str(self.zeilen))
        self.assertEqual(psql(neu, "SELECT count(*) FROM ir_mail_server WHERE active"), "0")
        self.assertEqual(psql(neu, "SELECT value FROM ir_config_parameter WHERE key = 'biricon_backup.neutralisiert'"), "1")
        bericht = [n for n in os.listdir(arbeit) if n.startswith("bericht-")]
        self.assertEqual(len(bericht), 1)
        with open(os.path.join(arbeit, bericht[0])) as f:
            b = f.read()
        self.assertRegex(b, r"OK +tabellen")
        self.assertRegex(b, r"OK +anhaenge")
        self.assertRegex(b, r"OK +neutralisiert")
        # the core was not cloned in try-out mode: its modules are reported as missing code,
        # the modules from the backup are not
        self.assertRegex(b, r"FAILED +module_code")
        zeile = [z for z in b.splitlines() if "module_code" in z][0]
        self.assertIn("base", zeile)
        self.assertNotIn("gekauft", zeile)
        self.assertNotIn("verlinkt", zeile)
        self.assertIn("What is left for you", b)
        # the machine readable result for a caller that goes on working with the copy
        with open(ergebnis) as f:
            e = json.load(f)
        self.assertEqual((e["ok"], e["snapshot"], e["modus"], e["db_name"]), (False, erg["snapshot"], "neutralisiert", neu))
        self.assertEqual((e["http_port"], e["url"], e["dienst_aktiv"]), (8170, "http://127.0.0.1:8170", False))
        self.assertEqual(e["pfade"]["filestore"], os.path.join(self.data, "filestore", neu))
        nach = {p["name"]: p for p in e["pruefungen"]}
        self.assertEqual(nach["module"]["werte"], {"ist": 6, "soll": 6})
        self.assertEqual(nach["tabellen"]["werte"]["ist"], nach["tabellen"]["werte"]["soll"])
        self.assertEqual(nach["zeilen"]["werte"]["abweichend"], 0)
        self.assertEqual(nach["module_code"]["werte"]["ohne_code"], ["base", "mail"])
        self.assertEqual([z.split()[1] for z in t.splitlines() if z.startswith("BB-PHASE ")],
                         ["umgebung", "daten_holen", "datenbank", "filestore", "odoo_start", "pruefung", "fertig"])
        self.assertNotIn(self.geheim, t + b)
        for n in os.listdir(SV.unter(w, "/var/log")):
            with open(os.path.join(SV.unter(w, "/var/log"), n)) as f:
                self.assertNotIn(self.geheim, f.read())
        # second run: continues, does not restore the database again, does not stop at "not empty"
        aus2 = self.skript(*argumente, env=env)
        self.assertEqual(aus2.returncode, 5, aus2.stdout[-4000:])
        self.assertIn("going on where it stopped", aus2.stdout)
        self.assertGreaterEqual(aus2.stdout.count("done in an earlier run"), 3)
        # a fresh working folder on the now populated prefix: refuses without --force
        aus3 = self.skript(*argumente, "--arbeit", os.path.join(self.tmp, "arbeit2"), env=env)
        self.assertEqual(aus3.returncode, 1)
        self.assertIn("not empty", aus3.stdout)
        # --produktiv is said loudly and restores without neutralising
        prod = self.db + "_p"
        self.dbs.append(prod)
        aus4 = self.skript("--ziel", self.pfad, "--schluessel", self.geheim, "--db", prod, "--ja",
                           "--produktiv", env=dict(env, RESTORE_ROOT=os.path.join(self.tmp, "wurzel2")))
        self.assertEqual(aus4.returncode, 5, aus4.stdout[-4000:])
        self.assertIn("PRODUCTIVE restore", aus4.stdout)
        self.assertEqual(psql(prod, "SELECT count(*) FROM ir_mail_server WHERE active"), "1")


if __name__ == "__main__":
    unittest.main()
