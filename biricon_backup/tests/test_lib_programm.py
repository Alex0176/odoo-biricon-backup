# SPDX-License-Identifier: AGPL-3.0-or-later
"""Restore with the repository key itself, and the program ``biricon-restore``.

What runs here for real: ``bbackup`` restores a database and a filestore with
nothing but the key of the key file (``--repo-schluessel``, the file variant,
the environment); a wrong key ends with exit code 3; ``restore_server.sh``
takes the same key and runs bbackup through ``BBACKUP_BEFEHL``; the entry of
the program (``packaging/biricon_restore.py``) unpacks the script and runs it
as a dry run and in try-out mode (``RESTORE_ROOT``).  What cannot run here:
PyInstaller - the built programs are tested by the workflow that builds them
(``packaging/smoke_test.sh``), with the very same entry module.
"""
import importlib.util
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from lib import bb_crypto as C, bb_lauf as L, bb_proto as P, bb_repo as R
    from lib.ziele.lokal import LokalZiel
    from test_lib_db import CLI, MODUL, DbFall, psql
    from test_lib_server import SKRIPT, ServerFall
else:
    from ..lib import bb_crypto as C, bb_lauf as L, bb_proto as P, bb_repo as R
    from ..lib.ziele.lokal import LokalZiel
    from .test_lib_db import CLI, MODUL, DbFall, psql
    from .test_lib_server import SKRIPT, ServerFall

PACKAGING = os.path.join(os.path.dirname(MODUL), "packaging")
EINSTIEG = os.path.join(PACKAGING, "biricon_restore.py")


def einstieg_laden():
    spec = importlib.util.spec_from_file_location("biricon_restore_einstieg", EINSTIEG)
    modul = importlib.util.module_from_spec(spec)
    pfad = list(sys.path)
    try:
        spec.loader.exec_module(modul)
    finally:
        sys.path[:] = pfad          # the entry puts the module folder in front: not for the other tests
    return modul


def baum(wurzel):
    aus = {}
    for ordner, _unter, dateien in os.walk(wurzel):
        for d in dateien:
            with open(os.path.join(ordner, d), "rb") as f:
                aus[os.path.relpath(os.path.join(ordner, d), wurzel)] = f.read()
    return aus


class TestSchluesselPruefung(unittest.TestCase):
    """The check that tells a wrong repository key from a damaged repository."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bbtest-", dir=os.environ.get("BBTEST_TMP"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_passt(self):
        repo_id = "0f8fad5b-d9cb-469f-a165-70867728950e"
        s, fremd = C.Schluessel(bytes(range(32)), repo_id), C.Schluessel(bytes(32), repo_id)
        cid, blob = s.blob(b"inhalt " * 100)
        self.assertIs(s.passt(cid, blob), True)
        self.assertIs(fremd.passt(cid, blob), False)
        # the same key for another repository is another key
        self.assertIs(C.Schluessel(bytes(range(32)), P.neue_uuid()).passt(cid, blob), False)
        kaputt = bytearray(blob)
        kaputt[30] ^= 1
        with self.assertRaises(C.BlobFehler):       # damage is not "wrong key"
            s.passt(cid, bytes(kaputt))

    def test_mk_aus_text(self):
        mk = os.urandom(32)
        self.assertEqual(C.mk_aus_text(mk.hex()), mk)
        self.assertEqual(C.mk_aus_text((mk.hex().upper() + "\r\n").encode()), mk)
        for unsinn in ("", "xyz", mk.hex()[:-1], mk.hex() + "00", "0x" + mk.hex()):
            with self.assertRaises(C.SchluesselFehler):
                C.mk_aus_text(unsinn)
        # the key file is read by the same function
        datei = os.path.join(self.tmp, "k", "repo.key")
        C.datei_schreiben_geheim(datei, mk.hex().encode())
        self.assertEqual(C.mk_datei_lesen(datei), mk)

    def test_repository_ohne_stand(self):
        mk = os.urandom(32)
        repo = R.Repo.anlegen(LokalZiel(os.path.join(self.tmp, "r"), fsync=False), P.neue_uuid(), mk,
                              "", "zlib", C.wk_neu())
        self.assertIsNone(repo.schluessel_passt())      # nothing to test with: no verdict
        repo.schluessel = None
        with self.assertRaises(C.SchluesselFehler):
            repo.schluessel_passt()


class TestRepositorySchluessel(DbFall):
    zeilen = 2000

    def cli(self, *a, env=None):
        umg = {k: v for k, v in os.environ.items() if not k.startswith("BBACKUP_")}
        umg.update(env or {})
        return subprocess.run([sys.executable, CLI] + list(a), capture_output=True, text=True, env=umg,
                              timeout=300, stdin=subprocess.DEVNULL)

    def test_wiederherstellung_nur_mit_dem_repository_schluessel(self):
        """A new machine: no state folder, no recovery key, no passphrase -
        only the key that lies in the key file of the instance."""
        erg = L.Lauf(self.job("voll")).ausfuehren()
        self.assertEqual(erg["status"], "ok", erg.get("log"))
        sid, schluessel = erg["snapshot"], self.mk.hex()
        leer = os.path.join(self.tmp, "neue-maschine")
        basis = ("--ziel", self.pfad, "--zustand", leer)
        # as an argument: database and filestore come back
        neu = self.db + "_k"
        self.dbs.append(neu)
        ordner = os.path.join(self.tmp, "zurueck")
        aus = self.cli("restore", *basis, "--repo-schluessel", schluessel, "--snapshot", sid,
                       "--db", neu, "--zielordner", ordner)
        self.assertEqual(aus.returncode, 0, aus.stdout + aus.stderr)
        self.assertEqual(psql(neu, "SELECT count(*) FROM daten"), str(self.zeilen))
        self.assertEqual(psql(neu, "SELECT md5(string_agg(a || b, '' ORDER BY id)) FROM daten"),
                         psql(self.db, "SELECT md5(string_agg(a || b, '' ORDER BY id)) FROM daten"))
        self.assertEqual(baum(os.path.join(ordner, "filestore", neu)), baum(self.fs))
        self.assertFalse(os.path.exists(os.path.join(leer, "repo-%s.key" % erg["repo_id"]
                                                     if "repo_id" in erg else "x")))
        # from the environment and from a file (a copy of the key file)
        aus = self.cli("list", *basis, env={"BBACKUP_REPO_SCHLUESSEL": schluessel})
        self.assertEqual(aus.returncode, 0, aus.stderr)
        self.assertIn(sid, aus.stdout)
        datei = os.path.join(self.tmp, "kopie.key")
        shutil.copy(os.path.join(self.zustand, "repo.key"), datei)
        aus = self.cli("verify", *basis, "--repo-schluessel-datei", datei, "--snapshot", sid)
        self.assertEqual(aus.returncode, 0, aus.stdout + aus.stderr)
        self.assertIn("inhalt  ok", aus.stdout)
        aus = self.cli("key", *basis, "--repo-schluessel", schluessel)
        self.assertEqual(aus.returncode, 0, aus.stderr)
        self.assertIn(C.Schluessel(self.mk, self.repo().repo_id).fingerabdruck, aus.stdout)
        # the key never appears in what the tool prints
        self.assertNotIn(schluessel, aus.stdout + aus.stderr)

    def test_falscher_schluessel_endet_mit_3(self):
        erg = L.Lauf(self.job("voll")).ausfuehren()
        self.assertEqual(erg["status"], "ok", erg.get("log"))
        basis = ("--ziel", self.pfad, "--zustand", os.path.join(self.tmp, "leer"))
        falsch = os.urandom(32).hex()
        neu = self.db + "_f"
        self.dbs.append(neu)
        ordner = os.path.join(self.tmp, "falsch")
        for befehl in (("list",), ("verify", "--snapshot", erg["snapshot"]), ("key",),
                       ("restore", "--snapshot", erg["snapshot"], "--db", neu, "--zielordner", ordner),
                       ("server", "plan")):
            aus = self.cli(*befehl, *basis, "--repo-schluessel", falsch)
            self.assertEqual(aus.returncode, 3, "%s: %s%s" % (befehl, aus.stdout, aus.stderr))
            self.assertIn("does not belong to this repository", aus.stderr)
            self.assertNotIn(falsch, aus.stdout + aus.stderr)
        self.assertEqual(psql("postgres", "SELECT count(*) FROM pg_database WHERE datname = '%s'" % neu), "0")
        self.assertFalse(os.path.exists(ordner))
        # malformed: the same exit code, before the target is touched
        for unsinn in ("kein-hex", falsch[:-2]):
            aus = self.cli("list", *basis, "--repo-schluessel", unsinn)
            self.assertEqual(aus.returncode, 3, aus.stderr)
            self.assertIn("malformed", aus.stderr)
        aus = self.cli("list", "--ziel", os.path.join(self.tmp, "gibt-es-nicht"), "--repo-schluessel", "zz")
        self.assertEqual(aus.returncode, 3, aus.stderr)
        aus = self.cli("list", *basis, "--repo-schluessel-datei", os.path.join(self.tmp, "fehlt.key"))
        self.assertEqual(aus.returncode, 3, aus.stderr)
        # the right key of ANOTHER repository
        aus = self.cli("list", *basis, env={"BBACKUP_REPO_SCHLUESSEL": falsch})
        self.assertEqual(aus.returncode, 3, aus.stderr)

    def test_benutzername_im_ziel(self):
        """A user name with '@' or '\\' travels percent-encoded in the target address."""
        if __package__ in (None, ""):
            from cli import bbackup
        else:
            from ..cli import bbackup

        class A:
            host_key = None
            ziel = "sftp://firma%5Cbackup%40nas@nas.example.com:2222/srv/sicherung"
        d = bbackup._ziel_beschreibung(A())
        self.assertEqual((d["benutzer"], d["host"], d["port"], d["pfad"]),
                         ("firma\\backup@nas", "nas.example.com", 2222, "/srv/sicherung"))
        A.ziel = "smb://backup@nas.example.com/freigabe/odoo/sicherung"
        d = bbackup._ziel_beschreibung(A())
        self.assertEqual((d["benutzer"], d["freigabe"], d["pfad"]), ("backup", "freigabe", "odoo/sicherung"))


@unittest.skipUnless(os.path.isfile(SKRIPT), "restore_server.sh not found")
class TestSkriptMitRepositorySchluessel(ServerFall):

    def skript(self, *a, env=None):
        umg = {k: v for k, v in os.environ.items() if not k.startswith(("BBACKUP_", "RESTORE_"))}
        umg.update(env or {})
        return subprocess.run(["bash", SKRIPT] + list(a), capture_output=True, text=True, env=umg,
                              timeout=600, stdin=subprocess.DEVNULL)

    def test_dry_run_mit_repository_schluessel(self):
        erg, _m = self.sichern()
        schluessel = self.mk.hex()
        arbeit, log = os.path.join(self.tmp, "arbeit"), os.path.join(self.tmp, "lauf.log")
        fest = ("--ziel", self.pfad, "--dry-run", "--arbeit", arbeit, "--protokoll", log)
        aus = self.skript(*fest, "--repo-schluessel", schluessel, "--stand", erg["snapshot"])
        self.assertEqual(aus.returncode, 0, aus.stdout[-3000:] + aus.stderr[-2000:])
        self.assertIn(erg["snapshot"], aus.stdout)
        self.assertIn("would restore the database %s" % self.db, aus.stdout)
        with open(log) as f:
            protokoll = f.read()
        self.assertNotIn(schluessel, aus.stdout + aus.stderr + protokoll)
        with open(os.path.join(arbeit, "plan.sh")) as f:
            self.assertNotIn(schluessel, f.read())
        # '=' form and the file form
        aus = self.skript(*fest, "--repo-schluessel=" + schluessel)
        self.assertEqual(aus.returncode, 0, aus.stdout[-2000:])
        datei = os.path.join(self.tmp, "kopie.key")
        shutil.copy(os.path.join(self.zustand, "repo.key"), datei)
        aus = self.skript(*fest, "--repo-schluessel-datei", datei)
        self.assertEqual(aus.returncode, 0, aus.stdout[-2000:])
        # a wrong one: exit code 3, like a wrong recovery key
        aus = self.skript(*fest, "--repo-schluessel", os.urandom(32).hex())
        self.assertEqual(aus.returncode, 3, aus.stdout[-1500:])
        self.assertIn("key or passphrase is wrong", aus.stdout)
        # no key at all and no terminal: the message names the new option
        aus = self.skript(*fest)
        self.assertEqual(aus.returncode, 1)
        self.assertIn("--repo-schluessel", aus.stdout)
        # the help knows it
        self.assertIn("--repo-schluessel HEX", self.skript("--help").stdout)

    def test_schluessel_verschwindet_aus_der_prozessliste(self):
        self.sichern()
        marke = os.path.join(self.tmp, "argv")
        py = os.path.join(self.tmp, "bin", "python3")
        os.makedirs(os.path.dirname(py))
        with open(py, "w") as f:
            f.write('#!/bin/bash\ntr "\\0" " " </proc/$PPID/cmdline >>%s\necho >>%s\nexec %s "$@"\n'
                    % (marke, marke, sys.executable))
        os.chmod(py, 0o755)
        schluessel = self.mk.hex()
        aus = self.skript("--ziel", self.pfad, "--repo-schluessel", schluessel, "--dry-run",
                          "--arbeit", os.path.join(self.tmp, "arbeit"), "--protokoll", os.path.join(self.tmp, "l"),
                          env={"PATH": os.path.dirname(py) + os.pathsep + os.environ["PATH"]})
        self.assertEqual(aus.returncode, 0, aus.stdout[-2000:] + aus.stderr)
        with open(marke) as f:
            zeilen = f.read()
        self.assertIn("restore_server.sh", zeilen)
        self.assertNotIn(schluessel, zeilen)
        self.assertNotIn("--repo-schluessel", zeilen)

    def test_bbackup_befehl(self):
        """BBACKUP_BEFEHL is the one place that says how bbackup is run: with
        it the script needs neither bbackup.pyz nor python3 on the PATH."""
        erg, _m = self.sichern()
        marke = os.path.join(self.tmp, "aufrufe")
        starter = os.path.join(self.tmp, "mein-bbackup")
        with open(starter, "w") as f:
            f.write('#!/bin/bash\necho "$1 $2" >>%s\nexec %s %s "$@"\n' % (marke, sys.executable, CLI))
        os.chmod(starter, 0o755)
        # a PATH without python3: the stand-in fails loudly if the script calls it
        ohne = os.path.join(self.tmp, "ohne")
        os.makedirs(ohne)
        with open(os.path.join(ohne, "python3"), "w") as f:
            f.write("#!/bin/bash\necho 'python3 was called' >&2\nexit 99\n")
        os.chmod(os.path.join(ohne, "python3"), 0o755)
        aus = self.skript("--ziel", self.pfad, "--repo-schluessel", self.mk.hex(), "--dry-run",
                          "--bbackup", os.path.join(self.tmp, "gibt-es-nicht.pyz"),
                          "--arbeit", os.path.join(self.tmp, "arbeit"), "--protokoll", os.path.join(self.tmp, "l"),
                          env={"BBACKUP_BEFEHL": starter, "PATH": ohne + os.pathsep + os.environ["PATH"]})
        self.assertEqual(aus.returncode, 0, aus.stdout[-3000:] + aus.stderr[-2000:])
        self.assertIn("the program brings what is needed to read the backup", aus.stdout)
        self.assertIn(erg["snapshot"], aus.stdout)
        with open(marke) as f:
            aufrufe = f.read().splitlines()
        self.assertGreaterEqual(aufrufe.count("server plan"), 2)
        # two words are split at the blank
        aus = self.skript("--ziel", self.pfad, "--repo-schluessel", self.mk.hex(), "--dry-run",
                          "--arbeit", os.path.join(self.tmp, "arbeit"), "--protokoll", os.path.join(self.tmp, "l"),
                          env={"BBACKUP_BEFEHL": "%s %s" % (sys.executable, CLI)})
        self.assertEqual(aus.returncode, 0, aus.stdout[-2000:])
        # without the variable everything is as before: bbackup.pyz or the given file
        aus = self.skript("--ziel", self.pfad, "--repo-schluessel", self.mk.hex(), "--dry-run",
                          "--bbackup", os.path.join(self.tmp, "gibt-es-nicht.pyz"),
                          "--arbeit", os.path.join(self.tmp, "arbeit"), "--protokoll", os.path.join(self.tmp, "l"))
        self.assertEqual(aus.returncode, 1)
        self.assertIn("bbackup.pyz not found", aus.stdout)


@unittest.skipUnless(os.path.isfile(EINSTIEG), "packaging/ is not part of this installation")
class TestProgrammEinstieg(unittest.TestCase):
    """The entry module of the built program, run by Python."""

    @classmethod
    def setUpClass(cls):
        cls.e = einstieg_laden()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bbtest-", dir=os.environ.get("BBTEST_TMP"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def lauf(self, *a, env=None):
        umg = {k: v for k, v in os.environ.items() if not k.startswith(("BBACKUP_", "RESTORE_"))}
        umg.update(env or {})
        return subprocess.run([sys.executable, EINSTIEG] + list(a), capture_output=True, text=True,
                              env=umg, timeout=600, stdin=subprocess.DEVNULL)

    def test_version_hilfe_und_bbackup(self):
        aus = self.lauf("--version")
        self.assertEqual((aus.returncode, aus.stdout.strip()), (0, "biricon-restore %s" % P.VERSION))
        aus = self.lauf("--help")
        self.assertEqual(aus.returncode, 0)
        for wort in ("biricon-restore server", "selftest", "restore", "verify", "key"):
            self.assertIn(wort, aus.stdout)
        self.assertEqual(self.lauf().returncode, 0)             # no arguments: the help, not an error
        aus = self.lauf("list", "--ziel", os.path.join(self.tmp, "nichts"), "--repo-schluessel", "zz")
        self.assertEqual(aus.returncode, 3)                     # bbackup itself, with its exit codes
        self.assertIn("bbackup:", aus.stderr)
        # 'server plan|dateien|pruefung' stays the bbackup command the script uses
        aus = self.lauf("server", "plan")
        self.assertEqual(aus.returncode, 2)
        self.assertIn("--ziel", aus.stderr)
        # anything else after 'server' goes to the script
        aus = self.lauf("server", "--version")
        self.assertEqual((aus.returncode, aus.stdout.strip()), (0, "restore_server.sh %s" % P.VERSION))
        self.assertEqual(self.lauf("server", "--unsinn").returncode, 64)
        self.assertIn("--repo-schluessel", self.lauf("server", "--help").stdout)

    def test_selbsttest(self):
        puffer = io.StringIO()
        self.assertEqual(self.e.selbsttest((), puffer), 0, puffer.getvalue())
        text = puffer.getvalue()
        # every vector is reported; installed optional libraries add lines of their own
        self.assertGreaterEqual(text.count("\nok      ") + text.startswith("ok      "), len(self.e._vektoren()))
        self.assertIn("self test passed", text)
        self.assertEqual(self.e.selbsttest(("--unsinn",), io.StringIO()), 64)
        # a vector that does not match is a failure, also for the exit code
        with mock.patch.object(self.e, "BLOB_V", "00" + self.e.BLOB_V[2:]):
            puffer = io.StringIO()
            self.assertEqual(self.e.selbsttest((), puffer), 1)
            self.assertIn("FAILED  chunk blob", puffer.getvalue())
        # a missing optional part fails only when everything is demanded
        with mock.patch.object(self.e, "_zusaetze", lambda: [("SFTP targets (paramiko)", False)]):
            self.assertEqual(self.e.selbsttest((), io.StringIO()), 0)
            self.assertEqual(self.e.selbsttest(("--vollstaendig",), io.StringIO()), 1)

    def test_umgebung_fuer_kindprozesse(self):
        e = self.e
        umg = {"LD_LIBRARY_PATH": "/tmp/_MEI123", "LD_LIBRARY_PATH_ORIG": "/opt/eigen/lib", "PATH": "/usr/bin"}
        self.assertEqual(e.umgebung_bereinigen(dict(umg), gefroren=True),
                         {"LD_LIBRARY_PATH": "/opt/eigen/lib", "PATH": "/usr/bin"})
        self.assertEqual(e.umgebung_bereinigen({"LD_LIBRARY_PATH": "/tmp/_MEI123", "A": "1"}, gefroren=True),
                         {"A": "1"})
        self.assertEqual(e.umgebung_bereinigen(dict(umg), gefroren=False), umg)     # plain Python: untouched

    def test_befehl_und_skript_im_privaten_ordner(self):
        e = self.e
        self.assertEqual(e.bbackup_befehl(self.tmp, ["/usr/local/bin/biricon-restore"]),
                         "/usr/local/bin/biricon-restore")
        self.assertFalse(os.listdir(self.tmp))
        # a path with a blank: a starter stands in, and it really starts the program
        befehl = e.bbackup_befehl(self.tmp, [sys.executable, EINSTIEG, "--version", "mit leer"][:2]
                                  + ["--zustand", os.path.join(self.tmp, "mit leer")])
        self.assertEqual(befehl, "/bin/sh " + os.path.join(self.tmp, "bbackup"))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.tmp, "bbackup")).st_mode), 0o700)
        aus = subprocess.run(befehl.split() + ["--version"], capture_output=True, text=True, timeout=60)
        self.assertEqual(aus.returncode, 2)         # '--zustand' before a command: argparse says so
        self.assertIn("biricon-restore", aus.stderr)
        with self.assertRaises(RuntimeError):
            e.bbackup_befehl(os.path.join(self.tmp, "mit leer"), ["/pfad mit leer/x"])
        ziel = e.skript_auspacken(self.tmp)
        self.assertEqual(stat.S_IMODE(os.stat(ziel).st_mode), 0o700)
        with open(ziel, "rb") as a, open(SKRIPT, "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_server_nur_unter_linux(self):
        puffer = io.StringIO()
        with mock.patch.object(self.e, "WINDOWS", True):
            self.assertEqual(self.e.server(["--ziel", "C:/repo"], puffer), 2)
        self.assertIn("only under Linux", puffer.getvalue())
        with mock.patch.object(self.e.shutil, "which", lambda name: None):
            puffer = io.StringIO()
            self.assertEqual(self.e.server(["--version"], puffer), 2)
            self.assertIn("bash", puffer.getvalue())

    def test_server_raeumt_auf_und_gibt_den_exit_code_weiter(self):
        gesehen = {}
        echt = tempfile.mkdtemp

        def merken(**kw):
            gesehen["ordner"] = echt(dir=self.tmp, **kw)
            return gesehen["ordner"]
        with mock.patch.object(self.e.tempfile, "mkdtemp", merken):
            self.assertEqual(self.e.server(["--unsinn"], io.StringIO()), 64)
        self.assertTrue(gesehen["ordner"])
        self.assertFalse(os.path.exists(gesehen["ordner"]))

    @unittest.skipUnless(shutil.which("bash"), "bash not available")
    def test_rauchtest_mit_python(self):
        """The smoke test of the workflow, with Python instead of the built
        program: repository key, exit code 3, server --dry-run, clean up."""
        aus = subprocess.run(
            ["bash", os.path.join(PACKAGING, "smoke_test.sh"), P.VERSION, sys.executable, EINSTIEG],
            capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL,
            env=dict({k: v for k, v in os.environ.items() if not k.startswith(("BBACKUP_", "RESTORE_", "SMOKE_"))},
                     SMOKE_TMP=os.path.join(self.tmp, "rauch"), TMPDIR=self.tmp))
        self.assertEqual(aus.returncode, 0, aus.stdout[-4000:] + aus.stderr[-2000:])
        self.assertIn("SMOKE TEST PASSED", aus.stdout)
        self.assertFalse([n for n in os.listdir(self.tmp) if n.startswith("biricon-restore-")
                          and os.path.isfile(os.path.join(self.tmp, n, "restore_server.sh"))])

    @unittest.skipUnless(shutil.which("bash"), "bash not available")
    @unittest.skipIf(os.environ.get("GITHUB_ACTIONS"), "the build tests the program itself in containers")
    def test_server_im_uebungsmodus(self):
        """Try-out mode (RESTORE_ROOT): the script from inside the program
        writes the files of the snapshot below the prefix, reading the
        repository through the program itself, with the repository key."""
        repo, zustand, quelle = (os.path.join(self.tmp, n) for n in ("repo", "zustand", "quelle"))
        os.makedirs(os.path.join(quelle, "addons", "mein_modul"))
        with open(os.path.join(quelle, "addons", "mein_modul", "__manifest__.py"), "w") as f:
            f.write("{'name': 'Mein Modul'}\n")
        os.makedirs(os.path.join(quelle, "filestore", "ab"))
        with open(os.path.join(quelle, "filestore", "ab", "abc"), "wb") as f:
            f.write(os.urandom(5000))
        self.assertEqual(self.lauf("init", "--ziel", repo, "--zustand", zustand).returncode, 0)
        aus = self.lauf("backup", "--ziel", repo, "--zustand", zustand, "--voll",
                        "--filestore", os.path.join(quelle, "filestore"), "--addons", os.path.join(quelle, "addons"))
        self.assertEqual(aus.returncode, 0, aus.stdout + aus.stderr)
        datei = [n for n in os.listdir(zustand) if n.startswith("repo-")][0]
        with open(os.path.join(zustand, datei)) as f:
            schluessel = f.read().strip()
        wurzel = os.path.join(self.tmp, "wurzel")
        aus = self.lauf("server", "--ziel", repo, "--repo-schluessel", schluessel, "--ja",
                        env={"RESTORE_ROOT": wurzel, "TMPDIR": self.tmp})
        self.assertEqual(aus.returncode, 0, aus.stdout[-4000:] + aus.stderr[-2000:])
        self.assertIn("TRY-OUT below", aus.stdout)
        self.assertIn("the program brings what is needed to read the backup", aus.stdout)
        unter = wurzel + os.path.join(quelle, "addons")
        self.assertEqual(baum(unter), baum(os.path.join(quelle, "addons")))
        self.assertTrue(os.path.isfile(os.path.join(wurzel, "etc", "odoo", "odoo.conf")))
        self.assertNotIn(schluessel, aus.stdout + aus.stderr)
        for ordner, _u, dateien in os.walk(wurzel):
            for d in dateien:
                with open(os.path.join(ordner, d), "rb") as f:
                    self.assertNotIn(schluessel.encode(), f.read(), d)
        self.assertFalse([n for n in os.listdir(self.tmp) if n.startswith("biricon-restore-")])


if __name__ == "__main__":
    unittest.main()
