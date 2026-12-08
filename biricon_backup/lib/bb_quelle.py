# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sources of a backup: database (stream), filestore, addons, configuration.
No Odoo import; PostgreSQL is reached only through its client programs
(``psql``, ``pg_dump``), the connection data come from the environment
(``PGHOST``, ``PGPORT``, ``PGUSER``, ``PGPASSWORD``).
"""
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

from . import bb_chunker as K
from . import bb_proto as P
from . import bb_sys as S

FS = "\x1f"
GEHEIM = re.compile(r"(passw|secret|token|api_?key|private|credential)", re.I)
AUSLASSEN_ORDNER = ("__pycache__", ".git", "node_modules", ".idea", ".vscode")
AUSLASSEN_ENDUNG = (".pyc", ".pyo", ".swp", "~")


def werkzeug(name):
    pfad = shutil.which(name)
    if not pfad:
        raise P.Endgueltig("%s not found" % name, code="pg_dump_fehlt")
    return pfad


class PgSitzung:
    """A light session through a ``psql`` co-process.  Holds the snapshot
    transaction and serves the guard queries; never writes."""

    def __init__(self, db, env=None, anwendung="bbackup"):
        self.db = db
        self.env = dict(env if env is not None else os.environ)
        self.env["PGAPPNAME"] = anwendung
        self.env.setdefault("PGCONNECT_TIMEOUT", "10")
        self.env["PGOPTIONS"] = (self.env.get("PGOPTIONS", "") +
                                 " -c statement_timeout=30000 -c lock_timeout=5000"
                                 " -c idle_in_transaction_session_timeout=0").strip()
        self._sperre = threading.Lock()
        self._marke = "BB" + os.urandom(6).hex()
        self._err = tempfile.TemporaryFile(prefix="bb-psql-")
        self.p = subprocess.Popen(
            [werkzeug("psql"), "-X", "-q", "-A", "-t", "-F", FS, "-v", "ON_ERROR_STOP=0",
             "-d", db], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._err,
            env=self.env, **S.start_optionen())
        try:
            v = self.wert("SHOW server_version_num")
            self.server_version = int(v)
        except (P.BackupFehler, TypeError, ValueError):
            fehler = self._fehlertext()
            self.schliessen()
            if "password" in fehler or "authentication" in fehler:
                raise P.Endgueltig("database login failed", code="rechte")
            raise P.Endgueltig("database not reachable", code="pg_dump_fehler")

    def _fehlertext(self):
        try:
            self._err.seek(0)
            return self._err.read()[-2000:].decode("utf-8", "replace")
        except (OSError, ValueError):
            return ""

    def strom(self, sql):
        """Run one statement; yields rows as lists of str. NULL = ''."""
        with self._sperre:
            if self.p.poll() is not None:
                raise P.Endgueltig("database session ended", code="pg_dump_fehler")
            try:
                self.p.stdin.write((sql.strip().rstrip(";") + ";\n\\echo %s :SQLSTATE\n"
                                    % self._marke).encode("utf-8"))
                self.p.stdin.flush()
            except (BrokenPipeError, OSError):
                raise P.Endgueltig("database session ended", code="pg_dump_fehler")
            marke = self._marke.encode()
            while True:
                zeile = self.p.stdout.readline()
                if not zeile:
                    raise P.Endgueltig("database session ended", code="pg_dump_fehler")
                if zeile.startswith(marke):
                    zustand = zeile[len(marke):].strip().decode()
                    if zustand not in ("00000", ""):
                        raise P.Endgueltig("query failed (SQLSTATE %s)" % zustand,
                                           code="pg_dump_fehler", sqlstate=zustand)
                    return
                yield zeile.rstrip(b"\n").decode("utf-8", "replace").split(FS)

    def abfrage(self, sql):
        return list(self.strom(sql))

    def wert(self, sql):
        z = self.abfrage(sql)
        return z[0][0] if z and z[0] else None

    def schnappschuss(self):
        """Open the read-only snapshot transaction; returns the snapshot id."""
        self.abfrage("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        self.snapshot_id = self.wert("SELECT pg_export_snapshot()")
        self.stand = int(self.wert("SELECT extract(epoch from now())::bigint"))
        return self.snapshot_id

    def tabelle_vorhanden(self, name):
        return self.wert("SELECT to_regclass('public.%s') IS NOT NULL" % name) == "t"

    def modul_update_laeuft(self):
        """Pending module operations or a session holding/requesting ACCESS EXCLUSIVE."""
        if self.tabelle_vorhanden("ir_module_module"):
            n = self.wert("SELECT count(*) FROM ir_module_module "
                          "WHERE state IN ('to install','to upgrade','to remove')")
            if int(n or 0):
                return True
        n = self.wert(
            "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
            "WHERE d.datname = current_database() AND l.locktype = 'relation' "
            "AND l.mode = 'AccessExclusiveLock' AND l.pid <> pg_backend_pid() "
            # autovacuum takes this lock for a moment when it truncates the empty end of
            # a table and gives it up as soon as anybody waits: not a module update
            "AND l.pid NOT IN (SELECT a.pid FROM pg_stat_activity a "
            "WHERE a.backend_type = 'autovacuum worker')")
        return bool(int(n or 0))

    def wartende(self, anwendungen):
        """Longest time (s) any session of this database has been waiting for a
        lock held by this session or by a session with one of the given
        application names (our pg_dump)."""
        if not anwendungen:
            raise P.Endgueltig("guard without the name of our dump", code="pg_dump_fehler")
        namen = ",".join("'%s'" % a.replace("'", "") for a in anwendungen)
        seit = ("(SELECT min(l.waitstart) FROM pg_locks l WHERE l.pid = a.pid AND NOT l.granted)"
                if self.server_version >= 140000 else "a.query_start")
        # inside a transaction pg_stat_activity is frozen at its first use
        self.abfrage("SELECT pg_stat_clear_snapshot()")
        # a failing guard query must never end the snapshot transaction: the savepoint takes the error
        self.abfrage("SAVEPOINT bb_waechter")
        try:
            v = self.wert(
                "SELECT coalesce(max(extract(epoch from clock_timestamp() - coalesce(%s, a.query_start))), 0)::int "
                "FROM pg_stat_activity a WHERE a.wait_event_type = 'Lock' "
                "AND a.datname = current_database() AND EXISTS ("
                " SELECT 1 FROM unnest(pg_blocking_pids(a.pid)) b(pid) "
                " JOIN pg_stat_activity d ON d.pid = b.pid "
                " WHERE d.pid = pg_backend_pid() OR d.application_name IN (%s))" % (seit, namen))
        except P.BackupFehler:
            self.abfrage("ROLLBACK TO SAVEPOINT bb_waechter")
            raise
        self.abfrage("RELEASE SAVEPOINT bb_waechter")
        return int(v or 0)

    def schliessen(self):
        p = self.p
        if p.poll() is None:
            try:
                p.stdin.close()
            except OSError:
                pass
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        for f in (p.stdout, self._err):
            try:
                f.close()
            except OSError:
                pass


def pg_dump_version():
    try:
        aus = subprocess.run([werkzeug("pg_dump"), "--version"], capture_output=True,
                             text=True, timeout=10).stdout
        m = re.search(r"(\d+)(?:\.(\d+))?", aus)
        return (int(m.group(1)), int(m.group(2) or 0), aus.strip()) if m else (0, 0, aus.strip())
    except (OSError, subprocess.SubprocessError):
        raise P.Endgueltig("pg_dump not usable", code="pg_dump_fehlt")


class DbStrom:
    """``pg_dump --format=custom --compress=0`` over a pipe.  No temporary
    dump on disk; reading slower from the pipe throttles the server (back
    pressure)."""

    def __init__(self, db, snapshot_id=None, env=None, anwendung="bbackup-dump",
                 ohne_daten=(), lock_wait_s=10, takt=None):
        self.env = dict(env if env is not None else os.environ)
        self.env["PGAPPNAME"] = anwendung
        self.anwendung = anwendung
        self.takt = takt or (lambda: None)
        befehl = [werkzeug("pg_dump"), "--format=custom", "--compress=0", "--no-owner",
                  "--lock-wait-timeout=%d" % (lock_wait_s * 1000)]
        if snapshot_id:
            befehl.append("--snapshot=%s" % snapshot_id)
        for muster in ohne_daten:
            if muster and re.match(r"^[A-Za-z0-9_.*?]+$", muster):
                befehl.append("--exclude-table-data=%s" % muster)
        befehl += ["-d", db]
        self._err = tempfile.TemporaryFile(prefix="bb-pgdump-")
        self.p = subprocess.Popen(befehl, stdout=subprocess.PIPE, stderr=self._err,
                                  env=self.env, **S.start_optionen())
        self.fd = self.p.stdout.fileno()
        self.bytes = 0
        self.sha = hashlib.sha256()
        self.beendet_durch = None

    def lesen(self, n):
        self.takt()
        daten = os.read(self.fd, n)
        if daten:
            self.bytes += len(daten)
            self.sha.update(daten)
        return daten

    def chunks(self, chunker):
        z = chunker["zeilen"]
        return K.strom_zeilen_chunks(self.lesen, z["min"], z["d"], z["max"])

    def beenden(self, grund):
        """Stop the dump (guard). The server releases its locks at once."""
        self.beendet_durch = self.beendet_durch or grund
        if self.p.poll() is None:
            S.gruppe_beenden(self.p)

    def abschluss(self):
        """Wait for the end; returns the exit code. Raises on failure."""
        try:
            code = self.p.wait(60)
        except subprocess.TimeoutExpired:
            self.p.kill()
            code = self.p.wait()
        self.exit = code
        try:
            self._err.seek(0)
            fehler = self._err.read()[-4000:].decode("utf-8", "replace")
        except OSError:
            fehler = ""
        finally:
            self._err.close()
            self.p.stdout.close()
        if self.beendet_durch:
            raise P.Abbruch("dump stopped: %s" % self.beendet_durch, code=self.beendet_durch,
                            pg_dump_exit=code)
        if code != 0:
            if "lock timeout" in fehler or "canceling statement due to lock" in fehler:
                raise P.Abbruch("pg_dump could not get its locks (DDL running)",
                                code="ddl_laeuft", pg_dump_exit=code)
            if "aborting because of server version mismatch" in fehler:
                raise P.Endgueltig("pg_dump is older than the server", code="pg_dump_version",
                                   pg_dump_exit=code)
            if "permission denied" in fehler:
                raise P.Endgueltig("pg_dump: permission denied", code="rechte", pg_dump_exit=code)
            raise P.Endgueltig("pg_dump failed with exit code %d" % code, code="pg_dump_fehler",
                               pg_dump_exit=code)
        return code

    def abraeumen(self):
        if self.p.poll() is None:
            S.gruppe_beenden(self.p, hart=True)
            self.p.wait()
        for f in (self.p.stdout, self._err):
            try:
                f.close()
            except OSError:
                pass


# ---------------------------------------------------------------- files

def datei_chunks(pfad, groesse, takt=None, sha1=None, leserate=None):
    """Fixed chunks of a file, read block by block."""
    with open(pfad, "rb", buffering=0) as f:
        def lesen(n):
            if takt:
                takt()
            d = f.read(min(n, 1024 * 1024))
            if d:
                if sha1 is not None:
                    sha1.update(d)
                if leserate is not None:
                    leserate.nehmen(len(d))
            return d
        for c in K.feste_chunks(lesen, groesse):
            yield c


class Filestore:
    """Odoo filestore: content-addressed, immutable files ``aa/<sha1>``.

    ``alt``: {name: (size, [chunk ids])} from the predecessor (difference run).
    """

    def __init__(self, pfad, schreiber, alt=None, voll=False, takt=None, leserate=None):
        self.pfad, self.w, self.alt = pfad, schreiber, alt or {}
        self.voll, self.takt, self.leserate = voll, takt or (lambda: None), leserate
        self.fertig = {}        # name -> (size, raw chunk ids joined)
        self.neu = 0            # files read in this run
        self.beschaedigt = 0
        self.uebersprungen = 0
        self.bytes = 0

    def _lesen(self, name, streng):
        """Read, verify the SHA-1 against the name and add the file.
        Returns True, False (not usable now) or None (missing)."""
        voll = os.path.join(self.pfad, name)
        try:
            st = os.stat(voll)
        except FileNotFoundError:
            return None
        except OSError:
            self.uebersprungen += 1
            return False
        if not self.voll and name in self.alt and self.alt[name][0] == st.st_size:
            groesse, cids = self.alt[name]
            self.w.uebernehmen(cids, groesse)
            self.fertig[name] = (groesse, b"".join(bytes.fromhex(c) for c in cids))
            self.bytes += groesse
            return True
        sha1 = hashlib.sha1()
        try:
            stuecke = list(datei_chunks(voll, self.w.repo.chunker["fest"], self.takt, sha1,
                                        self.leserate)) if st.st_size <= self.w.repo.chunker["fest"] \
                else None
            if stuecke is None:
                # large file: the name cannot be verified before the chunks are
                # added; a mismatch only leaves unreferenced chunks behind
                cids = [self.w.hinzu(c) for c in datei_chunks(
                    voll, self.w.repo.chunker["fest"], self.takt, sha1, self.leserate)]
        except FileNotFoundError:
            return None
        except OSError:
            self.uebersprungen += 1
            return False
        erwartet = os.path.basename(name)
        if re.match(r"^[0-9a-f]{40}$", erwartet) and sha1.hexdigest() != erwartet:
            if streng:
                self.beschaedigt += 1
            return False
        if stuecke is not None:
            cids = [self.w.hinzu(c) for c in stuecke]
        self.fertig[name] = (st.st_size, b"".join(bytes.fromhex(c) for c in cids))
        self.bytes += st.st_size
        self.neu += 1
        return True

    def namen_auf_platte(self):
        try:
            ordner = sorted(e.name for e in os.scandir(self.pfad)
                            if e.is_dir(follow_symlinks=False) and e.name != "checklist")
        except OSError:
            return
        for o in ordner:
            try:
                dateien = sorted(e.name for e in os.scandir(os.path.join(self.pfad, o))
                                 if e.is_file(follow_symlinks=False))
            except OSError:
                continue
            for d in dateien:
                yield "%s/%s" % (o, d)

    def vorlauf(self):
        """Before the snapshot: upload whatever the target does not have yet."""
        for name in self.namen_auf_platte():
            self._lesen(name, streng=False)

    def nachlauf(self, referenziert):
        """After the snapshot: exactly the referenced files. Returns the index
        entries (sorted) and the list of missing names."""
        fehlend, eintraege = [], []
        for name in sorted(set(referenziert)):
            if not re.match(r"^[0-9a-zA-Z_./-]+$", name) or ".." in name or name.startswith("/"):
                self.uebersprungen += 1
                continue
            if name not in self.fertig:
                if self._lesen(name, streng=True) is None:
                    fehlend.append(name)
                    continue
            if name not in self.fertig:
                continue
            groesse, roh = self.fertig[name]
            eintraege.append({"p": name, "s": groesse,
                              "c": [roh[i:i + 32].hex() for i in range(0, len(roh), 32)]})
        return eintraege, fehlend

    def alles(self):
        """Without a database list: every file on disk."""
        return self.nachlauf(list(self.namen_auf_platte()))


def git_stand(pfad):
    """Commit, remote and dirty flag of a checkout; empty dict if none."""
    if not shutil.which("git") or not os.path.exists(os.path.join(pfad, ".git")):
        return {}

    def git(*a):
        try:
            r = subprocess.run(["git", "-C", pfad] + list(a), capture_output=True, text=True,
                               timeout=30, env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))
            return r.stdout.strip() if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None
    commit = git("rev-parse", "HEAD")
    if not commit:
        return {}
    remote = git("config", "--get", "remote.origin.url") or ""
    remote = re.sub(r"//[^/@]*@", "//", remote)     # never store credentials of a remote
    status = git("status", "--porcelain", "--untracked-files=no")
    return {"commit": commit, "remote": remote, "dirty": bool(status)}


class Verzeichnis:
    """A directory tree (addons path). Directory symlinks are followed (loop
    safe), file symlinks are stored as links.

    ``alt``: {path: (size, mtime, [chunk ids])} from the predecessor.
    """

    def __init__(self, pfad, schreiber, alt=None, voll=False, takt=None, leserate=None, ausschluss=()):
        self.pfad, self.w, self.alt = os.path.abspath(pfad), schreiber, alt or {}
        # folders inside the tree that are left out (resolved paths), e.g. a data directory
        self.ausschluss = {os.path.realpath(a) for a in ausschluss if a}
        self.voll, self.takt, self.leserate = voll, takt or (lambda: None), leserate
        self.dateien = self.uebersprungen = self.bytes = 0
        # directory symlinks that were followed: [{"p": relative path ("" = the
        # root itself), "ziel": link text, "echt": resolved absolute path}]
        self.verweise = []

    def _verweis(self, pfad, rel):
        try:
            self.verweise.append({"p": rel, "ziel": os.readlink(pfad), "echt": os.path.realpath(pfad)})
        except OSError:
            pass

    def eintraege(self):
        gesehen = set()
        stapel = [(self.pfad, "")]
        aus = []
        if os.path.islink(self.pfad):
            self._verweis(self.pfad, "")
        while stapel:
            ordner, rel = stapel.pop()
            echt = os.path.realpath(ordner)
            if echt in gesehen:
                continue
            gesehen.add(echt)
            try:
                liste = sorted(os.scandir(ordner), key=lambda e: e.name)
            except OSError:
                self.uebersprungen += 1
                continue
            for e in liste:
                r = (rel + "/" + e.name) if rel else e.name
                try:
                    if e.is_dir():      # follows symlinks to directories
                        if e.name not in AUSLASSEN_ORDNER and not (
                                self.ausschluss and os.path.realpath(e.path) in self.ausschluss):
                            if e.is_symlink():
                                self._verweis(e.path, r)
                            stapel.append((e.path, r))
                    elif e.is_symlink() and not os.path.exists(e.path):
                        aus.append({"p": r, "l": os.readlink(e.path)})
                    elif e.is_file():
                        if e.name.endswith(AUSLASSEN_ENDUNG):
                            continue
                        ein = self._datei(e.path, r, e.stat())
                        if ein:
                            aus.append(ein)
                except OSError:
                    self.uebersprungen += 1
        aus.sort(key=lambda x: x["p"])
        self.verweise.sort(key=lambda x: x["p"])
        return aus

    def _datei(self, voll, rel, st):
        mtime = int(st.st_mtime)
        alt = self.alt.get(rel)
        if not self.voll and alt and alt[0] == st.st_size and alt[1] == mtime:
            self.w.uebernehmen(alt[2], st.st_size)
            cids = alt[2]
        else:
            try:
                cids = [self.w.hinzu(c) for c in datei_chunks(
                    voll, self.w.repo.chunker["fest"], self.takt, None, self.leserate)]
            except OSError:
                self.uebersprungen += 1
                return None
        self.dateien += 1
        self.bytes += st.st_size
        return {"p": rel, "s": st.st_size, "m": mtime, "x": st.st_mode & 0o7777, "c": cids}


def konfig_schwaerzen(text):
    """Blank out secrets of an ``odoo.conf``. Returns (text, number blanked)."""
    aus, n = [], 0
    for zeile in text.splitlines():
        m = re.match(r"^(\s*)([A-Za-z0-9_.-]+)(\s*=\s*)(.*)$", zeile)
        if m and GEHEIM.search(m.group(2)) and m.group(4).strip() not in ("", "False", "None"):
            aus.append("%s%s%s********" % (m.group(1), m.group(2), m.group(3)))
            n += 1
        else:
            aus.append(zeile)
    return "\n".join(aus) + "\n", n


def python_pakete():
    try:
        from importlib import metadata
        return {d.metadata["Name"]: d.version for d in metadata.distributions()
                if d.metadata and d.metadata["Name"]}
    except Exception:
        return {}


KERN_TABELLEN = ("res_users", "res_partner", "res_company", "ir_module_module", "ir_model",
                 "ir_model_fields", "ir_attachment", "ir_ui_view", "res_groups", "ir_cron")
# changed by a neutralisation or by Odoo itself between dump and count
NIE_ZAEHLEN = ("ir_config_parameter", "ir_logging", "bus_bus", "ir_cron_trigger", "ir_cron_progress",
               # emptied by the neutralize.sql of Odoo: a neutralised test copy has none of them
               "mail_push", "mail_push_device", "mail_mail", "certificate_certificate")


def zeilen_stichprobe(sitzung, ohne_daten=(), hoechstens=12, zeilen_max=200000):
    """Row counts of a few tables inside the snapshot transaction (cheap:
    small tables only). Stored in the manifest; a restore compares them."""
    import fnmatch
    try:
        tabellen = sitzung.abfrage(
            "SELECT c.relname, greatest(c.reltuples, 0)::bigint FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
            "AND c.relkind = 'r' AND c.relname ~ '^[a-z0-9_]+$' ORDER BY c.relname")
    except P.BackupFehler:
        return []
    klein = [t[0] for t in tabellen if int(t[1] or 0) <= zeilen_max and t[0] not in NIE_ZAEHLEN
             and not any(fnmatch.fnmatch(t[0], m) for m in ohne_daten)]
    wahl = [t for t in KERN_TABELLEN if t in klein]
    rest = [t for t in klein if t not in wahl]
    frei = max(0, hoechstens - len(wahl))
    if rest and frei:
        schritt = max(1, len(rest) // frei)
        wahl += rest[::schritt][:frei]
    aus = []
    for t in wahl:
        try:
            aus.append({"t": t, "n": int(sitzung.wert('SELECT count(*) FROM "%s"' % t) or 0)})
        except (P.BackupFehler, ValueError):
            continue
    return aus


# ---------------------------------------------------------------- system

def last_1min():
    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):
        return 0.0


def speicher_info():
    """(MemAvailable MiB, swap used MiB) or (None, None)."""
    try:
        werte = {}
        with open("/proc/meminfo") as f:
            for z in f:
                k, _, v = z.partition(":")
                werte[k] = int(v.split()[0])
        return (werte.get("MemAvailable", 0) // 1024,
                (werte.get("SwapTotal", 0) - werte.get("SwapFree", 0)) // 1024)
    except (OSError, ValueError, IndexError):
        return None, None


def warte_bis(bedingung, sekunden, schritt=0.2):
    ende = time.monotonic() + sekunden
    while time.monotonic() < ende:
        if bedingung():
            return True
        time.sleep(schritt)
    return bedingung()
