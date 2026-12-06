# SPDX-License-Identifier: AGPL-3.0-or-later
"""Point-in-time recovery (PITR): base backup and continuous WAL backup into
the ordinary repository format. No Odoo import.

* base run (``pitr_basis``): ``pg_basebackup`` as a tar stream over a pipe
  (no temporary copy on disk) -> chunks; snapshot of type ``voll``.
* WAL run (``pitr_wal``): ``pg_receivewal`` fetches everything up to the
  current position through a replication slot, the finished segments (and
  the unfinished one) are stored as chunks; snapshot of type ``differenz``
  that refers to the base backup AND to every segment since its start.
  Every snapshot is therefore complete by itself.
* restore: unpack the base backup into a new data directory, put the WAL
  next to it, write ``restore_command`` and the recovery target.

A PITR backup covers the whole PostgreSQL cluster (all databases), needs the
REPLICATION privilege, ``wal_level >= replica`` and a free WAL sender.
"""
import hashlib
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time

from . import bb_proto as P
from . import bb_quelle as Q
from . import bb_restore as RS
from . import bb_sys as S

RE_SEGMENT = re.compile(r"^[0-9A-F]{24}$")
RE_WAL_DATEI = re.compile(r"^([0-9A-F]{24}(\.partial)?|[0-9A-F]{8}\.history|[0-9A-F]{24}\.[0-9A-F]{8}\.backup)$")
RE_SLOT = re.compile(r"^[a-z0-9_]{1,63}$")


def werkzeug(name):
    """PostgreSQL server-side client tools are often outside PATH."""
    pfad = shutil.which(name)
    if pfad:
        return pfad
    for wurzel in ("/usr/lib/postgresql", "/usr/pgsql", "C:\\Program Files\\PostgreSQL"):
        try:
            for v in sorted(os.listdir(wurzel), key=lambda x: [int(t) for t in re.findall(r"\d+", x)] or [0],
                            reverse=True):
                for kandidat in (os.path.join(wurzel, v, "bin", name),
                                 os.path.join(wurzel, v, "bin", name + ".exe")):
                    if os.path.isfile(kandidat):
                        return kandidat
        except OSError:
            continue
    raise P.Endgueltig("%s not found" % name, code="pg_dump_fehlt")


def voraussetzungen(env=None, db="postgres"):
    """What PITR needs from the server. Returns {'ok': bool, 'gruende': [codes],
    'wal_level', 'version'}. Codes: werkzeug_fehlt, nicht_erreichbar,
    kein_replikationsrecht, wal_level, keine_wal_sender, keine_slots."""
    aus = {"ok": False, "gruende": [], "wal_level": None, "version": None}
    for name in ("pg_basebackup", "pg_receivewal"):
        try:
            werkzeug(name)
        except P.BackupFehler:
            aus["gruende"].append("werkzeug_fehlt")
            break
    try:
        code, text, _e = RS._psql(
            db, "SELECT (SELECT rolreplication OR rolsuper FROM pg_roles WHERE rolname = current_user), "
                "current_setting('wal_level'), current_setting('max_wal_senders'), "
                "current_setting('max_replication_slots'), current_setting('server_version_num')",
            env, timeout=20)
    except (OSError, subprocess.SubprocessError, P.BackupFehler):
        code, text = 1, ""
    if code != 0 or text.count("|") != 4:
        aus["gruende"].append("nicht_erreichbar")
        return aus
    recht, wal_level, sender, slots, version = text.split("|")
    aus.update(wal_level=wal_level, version=int(version or 0))
    if recht != "t":
        aus["gruende"].append("kein_replikationsrecht")
    if wal_level not in ("replica", "logical"):
        aus["gruende"].append("wal_level")
    if int(sender or 0) < 1:
        aus["gruende"].append("keine_wal_sender")
    if int(slots or 0) < 1:
        aus["gruende"].append("keine_slots")
    aus["ok"] = not aus["gruende"]
    return aus


GRUND_TEXT = {
    "werkzeug_fehlt": "pg_basebackup / pg_receivewal not found",
    "nicht_erreichbar": "database server not reachable",
    "kein_replikationsrecht": "the database user has no REPLICATION privilege "
                              "(ALTER ROLE <user> REPLICATION; plus a 'replication' line in pg_hba.conf)",
    "wal_level": "wal_level must be 'replica' or 'logical'",
    "keine_wal_sender": "max_wal_senders is 0",
    "keine_slots": "max_replication_slots is 0",
}


def voraussetzungen_pruefen(env=None, db="postgres"):
    v = voraussetzungen(env, db)
    if not v["ok"]:
        raise P.Endgueltig("point-in-time recovery is not possible here: %s" % "; ".join(
            GRUND_TEXT.get(g, g) for g in v["gruende"]), code="rechte", gruende=v["gruende"])
    return v


def _fehlertext(err):
    try:
        err.seek(0)
        return err.read()[-2000:].decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""


def _replikation_fehler(text, was):
    if "replication" in text and ("permission denied" in text or "no pg_hba.conf entry" in text
                                  or "must be superuser or replication role" in text):
        return P.Endgueltig("%s: replication connection refused (REPLICATION privilege and a "
                            "'replication' entry in pg_hba.conf are needed)" % was, code="rechte")
    return P.Endgueltig("%s failed" % was, code="pg_dump_fehler")


def slot_anlegen(slot, env=None):
    if not RE_SLOT.match(slot or ""):
        raise P.Endgueltig("invalid replication slot name")
    r = subprocess.run([werkzeug("pg_receivewal"), "--create-slot", "--if-not-exists", "--slot", slot,
                        "--no-password"], env=env, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise _replikation_fehler(r.stderr, "creating the replication slot")


def slot_entfernen(slot, env=None):
    """Drop the slot (otherwise the server keeps WAL for it for ever)."""
    if not RE_SLOT.match(slot or ""):
        raise P.Endgueltig("invalid replication slot name")
    r = subprocess.run([werkzeug("pg_receivewal"), "--drop-slot", "--slot", slot, "--no-password"],
                       env=env, capture_output=True, text=True, timeout=60)
    return r.returncode == 0


def wal_holen(wal_dir, slot, env=None, db="postgres", takt=None, timeout=1800):
    """Receive WAL up to the current position into ``wal_dir`` and stop.
    Returns (server time as UNIX seconds, end LSN)."""
    os.makedirs(wal_dir, mode=0o700, exist_ok=True)
    code, text, _e = RS._psql(db, "SELECT pg_current_wal_flush_lsn(), extract(epoch from now())::bigint",
                              env, timeout=30)
    if code != 0 or "|" not in text:
        raise P.Endgueltig("database server not reachable", code="pg_dump_fehler")
    lsn, zeit = text.split("|")
    err = tempfile.TemporaryFile(prefix="bb-walrecv-")
    p = subprocess.Popen([werkzeug("pg_receivewal"), "-D", wal_dir, "--slot", slot, "--no-loop",
                          "--no-password", "--endpos", lsn, "--status-interval", "1"],
                         env=env, stdout=subprocess.DEVNULL, stderr=err, **S.start_optionen())
    ende = time.monotonic() + timeout
    abfrage = ("SELECT count(*) FROM pg_stat_replication r JOIN pg_replication_slots s "
               "ON s.active_pid = r.pid WHERE s.slot_name = '%s' AND r.write_lsn >= '%s'::pg_lsn"
               % (slot, lsn))
    try:
        n = 0
        while p.poll() is None:
            if takt:
                takt()
            if time.monotonic() > ende:
                break
            time.sleep(0.25)
            n += 1
            # the receiver only notices the end position with the next message of
            # the server (up to half a minute when idle): ask the server instead
            if n % 4 == 0 and RS._psql(db, abfrage, env, timeout=20)[1] == "1":
                break
    finally:
        if p.poll() is None:        # timeout or abort: what was received stays valid
            S.gruppe_beenden(p)
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                S.gruppe_beenden(p, hart=True)
                p.wait()
        text = _fehlertext(err)
        err.close()
    if p.returncode not in (0, -15) and not _wal_dateien(wal_dir):
        raise _replikation_fehler(text, "pg_receivewal")
    return int(zeit), lsn


def _wal_dateien(wal_dir):
    try:
        return sorted(n for n in os.listdir(wal_dir) if RE_WAL_DATEI.match(n))
    except OSError:
        return []


class _Tee:
    """Reads a pipe in blocks, counts and hashes."""

    def __init__(self, fd, takt=None):
        self.fd, self.takt = fd, takt
        self.bytes, self.sha = 0, hashlib.sha256()

    def lesen(self, n):
        if self.takt:
            self.takt()
        d = os.read(self.fd, min(n, 1024 * 1024))
        if d:
            self.bytes += len(d)
            self.sha.update(d)
        return d


def _tar_groesse(kopf):
    feld = kopf[124:136]
    if feld[0] & 0x80:                  # base-256 for members of 8 GiB and more
        return int.from_bytes(feld[1:], "big")
    return int(feld.strip(b"\0 ") or b"0", 8)


def tar_chunks(lesen, groesse, gross=1024 * 1024):
    """Cut a tar stream into chunks along its members: every member of at
    least ``gross`` bytes starts a new chunk and is cut every ``groesse``
    bytes from its own start, small members are collected.  An unchanged
    relation file therefore gives the same chunks in every base backup, no
    matter what changed in front of it (deduplication)."""
    puffer = bytearray()

    def hole(n):
        teil = bytearray()
        while len(teil) < n:
            d = lesen(n - len(teil))
            if not d:
                break
            teil += d
        return bytes(teil)
    while True:
        kopf = hole(512)
        if len(kopf) < 512 or not kopf.strip(b"\0"):
            puffer += kopf              # end marker: pass the rest through
            while True:
                d = lesen(1024 * 1024)
                if not d:
                    break
                puffer += d
                while len(puffer) >= groesse:
                    yield bytes(puffer[:groesse])
                    del puffer[:groesse]
            if puffer:
                yield bytes(puffer)
            return
        try:
            inhalt = _tar_groesse(kopf)
        except ValueError:
            raise P.Endgueltig("unexpected data in the base backup stream", code="pg_dump_fehler")
        rest = inhalt + (-inhalt % 512)
        if puffer and (inhalt >= gross or len(puffer) + 512 >= groesse):
            yield bytes(puffer)
            puffer.clear()
        puffer += kopf
        while rest:
            d = lesen(min(rest, 1024 * 1024, groesse - len(puffer)))
            if not d:
                raise P.Endgueltig("base backup stream ended early", code="pg_dump_fehler")
            puffer += d
            rest -= len(d)
            if len(puffer) >= groesse:
                yield bytes(puffer)
                puffer.clear()
        if inhalt >= gross and puffer:
            yield bytes(puffer)
            puffer.clear()


def basis_sichern(w, env=None, label="bbackup", takt=None, lauf=None):
    """``pg_basebackup`` as tar stream into the writer. Returns the manifest part."""
    err = tempfile.TemporaryFile(prefix="bb-basebackup-")
    p = subprocess.Popen(
        [werkzeug("pg_basebackup"), "-D", "-", "-Ft", "-X", "fetch", "--checkpoint=fast",
         "--no-password", "-l", label[:60]],
        stdout=subprocess.PIPE, stderr=err, env=env, **S.start_optionen())
    if lauf is not None:
        lauf.dump = _Kind(p)        # the guard stops it on abort
    tee = _Tee(p.stdout.fileno(), takt)
    try:
        cids = w.strom(tar_chunks(tee.lesen, w.repo.chunker["fest"]))
        code = p.wait(120)
    except BaseException:
        S.gruppe_beenden(p, hart=True)
        p.wait()
        raise
    finally:
        text = _fehlertext(err)
        err.close()
        p.stdout.close()
        if lauf is not None:
            lauf.dump = None
    if code != 0:
        raise _replikation_fehler(text, "pg_basebackup")
    return {"liste": w.liste_schreiben(cids), "chunks": len(cids), "bytes": tee.bytes,
            "sha256": tee.sha.hexdigest(), "format": "tar"}


class _Kind:
    """Makes a child process look like the dump object of a run (guard)."""
    anwendung = "pg_basebackup"

    def __init__(self, p):
        self.p, self.beendet_durch = p, None

    def beenden(self, grund):
        self.beendet_durch = self.beendet_durch or grund
        S.gruppe_beenden(self.p)

    def abraeumen(self):
        if self.p.poll() is None:
            S.gruppe_beenden(self.p, hart=True)
            self.p.wait()


def wal_eintraege(w, wal_dir, alt, ab_segment="", takt=None):
    """Index entries for the WAL files in ``wal_dir`` plus those taken over
    from the predecessor (``alt``: {name: entry}). Segments before
    ``ab_segment`` are dropped (they belong to an older base backup)."""
    aus = {}
    for name, e in alt.items():
        if name.endswith(".partial"):
            continue                    # replaced by the finished segment or a newer partial
        if RE_SEGMENT.match(name) and name < ab_segment:
            continue
        w.uebernehmen(e["c"], e["s"])
        aus[name] = e
    neu = 0
    for name in _wal_dateien(wal_dir):
        if name in aus or (RE_SEGMENT.match(name[:24]) and len(name) in (24, 32)
                           and name[:24] < ab_segment):
            continue
        pfad = os.path.join(wal_dir, name)
        try:
            groesse = os.path.getsize(pfad)
            cids = [w.hinzu(c) for c in Q.datei_chunks(pfad, w.repo.chunker["fest"], takt)]
        except OSError:
            continue
        aus[name] = {"p": name, "s": groesse, "c": cids}
        neu += 1
    return [aus[n] for n in sorted(aus)], neu


def wal_luecke(eintraege):
    """Name of the first segment that does not follow its predecessor, or
    None. Checked for the default segment size (16 MiB) within one timeline."""
    vor = None
    for e in eintraege:
        name = e["p"][:24]
        if not RE_SEGMENT.match(name) or len(e["p"]) not in (24, 32):
            continue
        if e["s"] != 16 * 1024 * 1024:
            return None
        nr = (name[:8], int(name[8:16], 16) * 256 + int(name[16:24], 16))
        if vor is not None and nr[0] == vor[0] and nr[1] != vor[1] + 1:
            return name
        vor = nr
    return None


def pitr_snapshots(repo):
    """[(snapshot dict, manifest)] of all snapshots with a PITR part, oldest first."""
    aus = []
    for s in repo.snapshots():
        try:
            m = repo.manifest(s["snapshot"])
        except P.BackupFehler:
            continue
        if (m.get("teile") or {}).get("pitr"):
            aus.append((s, m))
    return aus


def _letzter(repo):
    for s in reversed(repo.snapshots()):
        try:
            m = repo.manifest(s["snapshot"])
        except P.BackupFehler:
            continue
        if (m.get("teile") or {}).get("pitr"):
            return s, m
    return None, None


def lauf_pitr(lauf, erg):
    """Base or WAL run inside a run process (same guards as a backup)."""
    from . import bb_repo as R
    job = lauf.job
    pj = job.get("pitr") or {}
    env = dict(os.environ)
    db = pj.get("db") or job.get("db") or "postgres"
    slot = pj.get("slot") or "bbackup"
    basis_lauf = lauf.art == "pitr_basis"
    grund = lauf.last_zu_hoch()
    if grund and grund != "swap":
        raise P.Abbruch("load too high before start (%s)" % grund, code="last_zu_hoch")
    v = voraussetzungen_pruefen(env, db)
    repo, seed = lauf._repo_oeffnen("sichern")
    if seed is None:
        from . import bb_crypto as C
        raise C.SchluesselFehler("instance key file missing")
    vor_s, vor_m = _letzter(repo)
    if not basis_lauf and vor_m is None:
        raise P.Endgueltig("no base backup in the repository yet; run a base backup first",
                           code="pruefung_fehlgeschlagen")
    alle = repo.snapshots()
    vorgaenger = alle[-1]["snapshot"] if alle else None
    lauf.drossel = R.Drossel(lauf.drossel_rate())
    w = lauf.schreiber = R.Schreiber(
        repo, set(), min(int(lauf.g["upload_threads"]), getattr(lauf.ziel, "parallel_max", 99)),
        lauf.drossel, lauf.takt, stapel_bytes=int(lauf.g["stapel_mb"]) * 1024 * 1024)
    wal_dir = pj.get("wal_dir") or os.path.join(lauf.zustand, "wal-%s" % slot)
    arbeit = job.get("arbeitsverzeichnis") or os.path.join(lauf.zustand, "work")
    os.makedirs(arbeit, mode=0o700, exist_ok=True)
    slot_anlegen(slot, env)
    lauf.phase_setzen("wal", 10)
    # WAL first: fixes the start of the archive before the base backup begins
    stand, _lsn = wal_holen(wal_dir, slot, env, db, lauf.takt)
    alt = {}
    if vor_m is not None:
        vp = vor_m["teile"]["pitr"]
        for e in repo.index_lesen(vp["wal"].get("index") or []):
            alt[e["p"]] = e
    if basis_lauf:
        lauf.phase_setzen("basis", 30)
        vorhanden = [n[:24] for n in _wal_dateien(wal_dir) if RE_SEGMENT.match(n[:24])]
        ab = min(vorhanden) if vorhanden else ""
        beginn = P.zeit_text(stand)
        basis = basis_sichern(w, env, "bbackup %s" % lauf.lauf_id[:8], lauf.takt, lauf)
        stand, _lsn = wal_holen(wal_dir, slot, env, db, lauf.takt)
        basis.update({"beginn": beginn, "ende": P.zeit_text(stand), "ab_segment": ab,
                      "pg_version": v["version"]})
    else:
        basis = dict(vp["basis"])
        ids = list(repo.liste_lesen(basis["liste"]))
        w.uebernehmen(ids, basis["bytes"])
        w.uebernehmen(basis["liste"], 0)
        ab = basis.get("ab_segment") or ""
    lauf.phase_setzen("wal", 80)
    eintraege, neu = wal_eintraege(w, wal_dir, alt, ab, lauf.takt)
    segmente = [e["p"] for e in eintraege if RE_SEGMENT.match(e["p"][:24])]
    luecke = wal_luecke(eintraege)
    if luecke:
        lauf.melde("WAL gap before segment %s: a new base backup is needed" % luecke)
        raise P.Endgueltig("the WAL backup has a gap", code="pruefung_fehlgeschlagen", wal_luecke=luecke)
    sid = P.snapshot_name(stand)
    stand_text = P.zeit_text(stand)
    art = "voll" if basis_lauf else "differenz"
    if basis_lauf:
        basis["snapshot"] = sid
    teil = {"basis": basis,
            "wal": {"index": w.index_schreiben(eintraege, arbeit), "dateien": len(eintraege),
                    "segmente": len(segmente), "neu": neu, "bytes": sum(e["s"] for e in eintraege),
                    "erstes": segmente[0][:24] if segmente else None,
                    "letztes": segmente[-1][:24] if segmente else None, "bis": stand_text},
            "slot": slot}
    lauf.phase_setzen("abschluss", 90)
    w.warten()
    manifest = {
        "v": 1, "repo": repo.repo_id, "snapshot": sid, "stand": stand_text, "art": art,
        "vorgaenger": vorgaenger, "quelle": dict(job.get("manifest") or {}, pg_version_num=v["version"]),
        "module": {}, "python_pakete": {}, "teile": {"pitr": teil}, "chunker": repo.chunker,
        "statistik": {"bytes_logisch": w.bytes_logisch, "bytes_neu": w.bytes_neu,
                      "chunks_neu": w.chunks_neu},
        "werkzeug": "bbackup %s" % P.VERSION}
    instanz_id = job.get("instanz_id") or (job.get("ziel") or {}).get("instanz_id") or \
        "00000000-0000-4000-8000-000000000000"
    u, _sig, quittung = w.abschliessen(manifest, sid, stand_text, art, vorgaenger, seed, instanz_id)
    # only now the local copies of the stored, finished segments may go; the
    # newest file stays so that pg_receivewal continues exactly behind it
    lokal = [n for n in _wal_dateien(wal_dir) if RE_SEGMENT.match(n[:24]) and len(n) in (24, 32)]
    behalten = max(lokal) if lokal else None
    for e in eintraege:
        if e["p"] == behalten:
            continue
        if RE_SEGMENT.match(e["p"]) or e["p"].endswith(".backup"):
            try:
                os.unlink(os.path.join(wal_dir, e["p"]))
            except OSError:
                pass
    erg.update({"art": art, "snapshot": sid, "stand": stand_text, "quittung": quittung,
                "bytes_logisch": u["bytes_logisch"], "refs_anzahl": u["refs_anzahl"],
                "pitr": {"basis": basis.get("snapshot"), "basis_ende": basis.get("ende"),
                         "wal_segmente": len(segmente), "wal_neu": neu, "wal_bis": stand_text}})
    b = lauf.bericht_extra
    b.update({"bytes_logisch": u["bytes_logisch"], "bytes_neu": w.bytes_neu,
              "bytes_dedup": max(0, w.bytes_logisch - w.bytes_neu_logisch),
              "chunks_neu": w.chunks_neu, "chunks_gesamt": u["refs_anzahl"],
              "pitr": {"basis": basis.get("snapshot"), "wal_segmente": len(segmente),
                       "wal_bis": stand_text}})
    lauf.melde("pitr %s: snapshot %s, %d WAL files (%d new), %d bytes stored"
               % ("base" if basis_lauf else "wal", sid, len(eintraege), neu, w.bytes_neu))


# ---------------------------------------------------------------- restore

class _ChunkStrom:
    """File-like reader over the chunks of a stored stream."""

    def __init__(self, repo, liste, takt=None):
        self._quelle = repo.chunks_lesen(repo.liste_lesen(liste))
        self._puffer, self.takt = b"", takt
        self.sha, self.bytes = hashlib.sha256(), 0

    def read(self, n=-1):
        while n < 0 or len(self._puffer) < n:
            if self.takt:
                self.takt()
            try:
                stueck = next(self._quelle)
            except StopIteration:
                break
            self.sha.update(stueck)
            self.bytes += len(stueck)
            self._puffer += stueck
        if n < 0:
            aus, self._puffer = self._puffer, b""
        else:
            aus, self._puffer = self._puffer[:n], self._puffer[n:]
        return aus


def zeit_normal(text):
    """``YYYY-MM-DD[ T]hh:mm[:ss][Z]`` (UTC) -> protocol time text."""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(:\d{2})?Z?$", (text or "").strip())
    if not m:
        raise P.Endgueltig("time must look like 2026-12-05T14:30:00Z (UTC)")
    aus = "%sT%s%sZ" % (m.group(1), m.group(2), m.group(3) or ":00")
    P.zeit_wert(aus)
    return aus


def snapshot_fuer_zeit(repo, zeit=None, snapshot=None):
    """Choose the PITR snapshot for a target time. Returns (sid, manifest, note)."""
    kandidaten = pitr_snapshots(repo)
    if not kandidaten:
        raise P.NichtGefunden("the repository holds no point-in-time backup")
    if snapshot:
        for s, m in kandidaten:
            if s["snapshot"] == snapshot:
                return snapshot, m, None
        raise P.NichtGefunden("snapshot %s holds no point-in-time backup" % snapshot)
    if not zeit:
        s, m = kandidaten[-1]
        return s["snapshot"], m, None
    erste = min(m["teile"]["pitr"]["basis"]["ende"] for _s, m in kandidaten)
    if zeit < erste:
        raise P.NichtGefunden("the earliest restorable time is %s" % erste)
    for s, m in kandidaten:
        if s["stand"] >= zeit and m["teile"]["pitr"]["basis"]["ende"] <= zeit:
            return s["snapshot"], m, None
    passend = [(s, m) for s, m in kandidaten if m["teile"]["pitr"]["basis"]["ende"] <= zeit]
    s, m = passend[-1]
    hinweis = None
    if s["stand"] < zeit:
        hinweis = "the WAL backup ends at %s; recovery stops there" % s["stand"]
    return s["snapshot"], m, hinweis


def wiederherstellen(repo, ziel_dir, zeit=None, snapshot=None, wal_dir=None, takt=None, melde=None):
    """Restore a cluster to a point in time into the NEW folder ``ziel_dir``.
    The server is not started. Returns a summary with the next steps."""
    melde = melde or (lambda t: None)
    zeit = zeit_normal(zeit) if zeit else None
    sid, m, hinweis = snapshot_fuer_zeit(repo, zeit, snapshot)
    teil = m["teile"]["pitr"]
    ziel_dir = os.path.abspath(ziel_dir)
    wal_dir = os.path.abspath(wal_dir or ziel_dir.rstrip("/\\") + ".wal")
    for ordner in (ziel_dir, wal_dir):
        if os.path.isdir(ordner) and os.listdir(ordner):
            raise P.Endgueltig("folder %s exists and is not empty" % ordner, code="rechte")
    RS.platz_pruefen(ziel_dir, teil["basis"]["bytes"] + teil["wal"]["bytes"], "the cluster")
    os.makedirs(ziel_dir, mode=0o700, exist_ok=True)
    os.makedirs(wal_dir, mode=0o700, exist_ok=True)
    os.chmod(ziel_dir, 0o700)
    melde("restoring base backup %s (%d MiB)" % (teil["basis"].get("snapshot"),
                                                 teil["basis"]["bytes"] >> 20))
    strom = _ChunkStrom(repo, teil["basis"]["liste"], takt)
    with tarfile.open(fileobj=strom, mode="r|") as tar:
        for glied in tar:
            name = glied.name
            if name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/"):
                raise P.Endgueltig("unsafe path in the base backup")
            if glied.issym() or glied.islnk():
                if name.replace("\\", "/").startswith("pg_tblspc/"):
                    raise P.Endgueltig("base backups with extra tablespaces are not supported")
                continue
            if not (glied.isfile() or glied.isdir()):
                continue
            tar.extract(glied, ziel_dir, set_attrs=True, **_tar_filter())
    strom.read()      # drain the padding so that the checksum covers the whole stream
    if teil["basis"].get("sha256") and strom.sha.hexdigest() != teil["basis"]["sha256"]:
        raise P.Endgueltig("base backup does not match its checksum", code="pruefung_fehlgeschlagen")
    n = 0
    eintraege = list(repo.index_lesen(teil["wal"].get("index") or []))
    fertig = {e["p"] for e in eintraege}
    for e in eintraege:
        name = e["p"]
        if not RE_WAL_DATEI.match(name):
            raise P.Endgueltig("unsafe name in the WAL index")
        if name.endswith(".partial"):
            if name[:24] in fertig:
                continue
            name = name[:24]        # the unfinished last segment is usable as far as it goes
        with open(os.path.join(wal_dir, name), "wb") as f:
            for stueck in repo.chunks_lesen(e["c"]):
                if takt:
                    takt()
                f.write(stueck)
        n += 1
    zeilen = ["", "# added by bbackup (point-in-time recovery)",
              "restore_command = '%s'" % S.kopier_befehl(
                  os.path.join(wal_dir, "%f").replace("\\", "/"), "%p").replace("'", "''"),
              "recovery_target_action = 'promote'"]
    if zeit:
        zeilen.append("recovery_target_time = '%s+00'" % zeit.replace("T", " ").rstrip("Z"))
    with open(os.path.join(ziel_dir, "postgresql.auto.conf"), "a", encoding="utf-8") as f:
        f.write("\n".join(zeilen) + "\n")
    with open(os.path.join(ziel_dir, "recovery.signal"), "w"):
        pass
    for alt in ("postmaster.pid", "standby.signal"):
        try:
            os.unlink(os.path.join(ziel_dir, alt))
        except OSError:
            pass
    schritte = [
        "Cluster restored into %s from snapshot %s (base backup ended %s, WAL until %s)."
        % (ziel_dir, sid, teil["basis"]["ende"], teil["wal"]["bis"]),
        "Recovery target: %s." % (zeit or "end of the saved WAL"),
        "WAL files: %s (%d files). Keep the folder until the server has finished recovery." % (wal_dir, n),
        "Start PostgreSQL %s on this folder with a FREE port, e.g.: "
        "pg_ctl -D %s -o \"-p 5433 -c listen_addresses=127.0.0.1\" -w start"
        % (str(teil["basis"].get("pg_version") or "")[:2], ziel_dir),
        "If the original kept postgresql.conf outside the data directory (Debian/Ubuntu), copy it "
        "into the folder or pass -c config_file=... first.",
        "The server replays the WAL up to the target, then promotes itself. Check the data, then "
        "dump the database you need (pg_dump) or switch the service to this cluster.",
    ]
    if hinweis:
        schritte.insert(2, "NOTE: %s." % hinweis)
    with open(os.path.join(wal_dir, "NEXT-STEPS.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(schritte) + "\n")
    return {"snapshot": sid, "ziel_dir": ziel_dir, "wal_dir": wal_dir, "wal_dateien": n,
            "zeit": zeit, "basis_ende": teil["basis"]["ende"], "wal_bis": teil["wal"]["bis"],
            "hinweis": hinweis, "naechste_schritte": schritte}


def _tar_filter():
    return {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
