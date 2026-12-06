# SPDX-License-Identifier: AGPL-3.0-or-later
"""Repository of Biricon Backup: chunks, snapshots, indexes, verification,
retention for self-managed targets. No Odoo import.
"""
import concurrent.futures
import hashlib
import json
import os
import random
import tempfile
import threading
import time

from . import bb_chunker as K
from . import bb_crypto as C
from . import bb_proto as P
from .ziele.base import MARKER, MARKER_INHALT, Drossel, chunk_name, wiederholen

MANIFEST_MAX = 4 * 1024 * 1024
STAPEL_BLOB_MAX = 1024 * 1024       # only smaller blobs go into a batch upload


class Repo:
    """An opened repository on a target."""

    def __init__(self, ziel, config, schluessel=None):
        self.ziel, self.config, self.schluessel = ziel, config, schluessel
        self.repo_id = config["repo"]
        self.kompression = config.get("kompression", "zlib")
        self.chunker = config.get("chunker") or K.STANDARD

    # ------------------------------------------------------------ create/open

    @classmethod
    def anlegen(cls, ziel, repo_id, mk, db_kennung="", kompression="zlib",
                wiederherstellungsschluessel=None, passphrase=None, werkzeug=None):
        """Create a repository: marker, config, key slots. Write-once objects."""
        if not P.RE_UUID.match(repo_id):
            raise P.Endgueltig("repo id must be a UUID 4")
        if kompression == "zstd" and not C.zstd_vorhanden():
            kompression = "zlib"
        config = {"v": 1, "repo": repo_id, "erstellt": P.zeit_text(),
                  "db_kennung": db_kennung, "chunker": K.STANDARD,
                  "kompression": kompression}
        verwaltet = ziel.faehigkeiten().get("verwaltet")
        if not verwaltet:
            if ziel.exists("config"):
                raise P.Endgueltig("the target already contains a repository")
            ziel.put(MARKER, MARKER_INHALT)
        try:
            ziel.put("config", P.kanonisch(config))
        except P.Endgueltig:
            # written before (repeat after a crash): take the stored one
            config = json.loads(ziel.get("config"))
            if config.get("repo") != repo_id:
                raise
        if wiederherstellungsschluessel is not None:
            _fach_anlegen(ziel, "wiederherstellung", mk, repo_id, wiederherstellungsschluessel,
                          C.fach_wiederherstellung(mk, repo_id, wiederherstellungsschluessel))
        if passphrase:
            _fach_anlegen(ziel, "passphrase-1", mk, repo_id, passphrase,
                          C.fach_passphrase(mk, repo_id, passphrase))
        if werkzeug and not verwaltet:
            ziel.put("werkzeug/bbackup-%s.pyz" % P.VERSION.replace(".", "-"), werkzeug)
        return cls(ziel, config, C.Schluessel(mk, repo_id))

    @classmethod
    def oeffnen(cls, ziel, mk=None, geheimnis=None):
        """Open with the master key, or with a recovery key / passphrase."""
        if not ziel.faehigkeiten().get("verwaltet"):
            if not ziel.exists(MARKER):
                raise P.Voruebergehend(
                    "marker file BIRICON-BACKUP is missing - is the share mounted?")
        try:
            config = json.loads(ziel.get("config"))
        except ValueError:
            raise P.Endgueltig("repository config is not JSON")
        if config.get("v") != 1 or not P.RE_UUID.match(config.get("repo") or ""):
            raise P.Endgueltig("unsupported repository format")
        repo = cls(ziel, config)
        if mk is None and geheimnis is not None:
            mk = repo.mk_aus_geheimnis(geheimnis)
        if mk is not None:
            repo.schluessel = C.Schluessel(mk, repo.repo_id)
        return repo

    def mk_aus_geheimnis(self, geheimnis):
        """Try every key slot with a recovery key (text/bytes) or passphrase."""
        letzter = C.SchluesselFehler("no key slot in the repository")
        als_wk = None
        if isinstance(geheimnis, str):
            try:
                als_wk = C.wk_bytes(geheimnis)
            except C.SchluesselFehler:
                als_wk = None
        elif isinstance(geheimnis, (bytes, bytearray)):
            als_wk = bytes(geheimnis)
        for fach in self.ziel.faecher():
            try:
                f = json.loads(self.ziel.get("keys/" + fach))
                if f.get("kdf") == "hkdf-sha256":
                    if als_wk is None:
                        continue
                    return C.fach_oeffnen(f, self.repo_id, als_wk)
                if isinstance(geheimnis, str):
                    return C.fach_oeffnen(f, self.repo_id, geheimnis)
            except (C.SchluesselFehler, ValueError) as e:
                letzter = e if isinstance(e, C.SchluesselFehler) else letzter
        raise letzter

    def schluessel_passt(self):
        """Whether the repository key in use opens this repository: True or
        False, tested with the manifest of the youngest readable snapshot;
        None if there is no snapshot to test with."""
        if not self.schluessel:
            raise C.SchluesselFehler("repository key missing")
        for s in reversed(self.snapshots()):
            try:
                cid = self.snapshot(s["snapshot"])["umschlag"]["manifest"]
                return self.schluessel.passt(cid, wiederholen(lambda: self.ziel.get(chunk_name(cid))))
            except (P.BackupFehler, KeyError, TypeError, ValueError):
                continue        # a damaged snapshot says nothing about the key
        return None

    def fach_setzen(self, name, fach):
        _fach_schreiben(self.ziel, name, fach)

    # ------------------------------------------------------------ chunks

    def chunk_lesen(self, cid):
        if not self.schluessel:
            raise C.SchluesselFehler("repository key missing")
        blob = wiederholen(lambda: self.ziel.get(chunk_name(cid)))
        return self.schluessel.oeffnen(cid, blob)

    def chunks_lesen(self, cids):
        for cid in cids:
            yield self.chunk_lesen(cid)

    def liste_lesen(self, cids):
        """A chunk-id list stored as raw 32-byte ids in chunks -> hex ids."""
        for stueck in self.chunks_lesen(cids):
            for i in range(0, len(stueck), 32):
                yield stueck[i:i + 32].hex()

    def index_lesen(self, cids):
        """Index = JSON lines spread over chunks (cut at line ends)."""
        for stueck in self.chunks_lesen(cids):
            for zeile in stueck.split(b"\n"):
                if zeile:
                    yield json.loads(zeile)

    # ------------------------------------------------------------ snapshots

    def snapshots(self):
        """Active snapshots, oldest first."""
        liste = [s for s in self.ziel.snapshot_liste()
                 if s.get("status", "aktiv") == "aktiv" and s.get("stand")]
        return sorted(liste, key=lambda s: (s["stand"], s["snapshot"]))

    def snapshot_zum_datum(self, zeit_text):
        """Youngest snapshot with ``stand`` <= the given time."""
        passend = [s for s in self.snapshots() if s["stand"] <= zeit_text]
        if not passend:
            raise P.NichtGefunden("no snapshot at or before %s" % zeit_text)
        return passend[-1]

    def snapshot(self, sid):
        return self.ziel.snapshot_holen(sid)

    def manifest(self, sid, umschlag=None):
        u = umschlag or self.snapshot(sid)["umschlag"]
        m = json.loads(self.chunk_lesen(u["manifest"]))
        if m.get("snapshot") != sid or m.get("repo") != self.repo_id:
            raise C.BlobFehler("manifest does not belong to this snapshot")
        return m

    def refs(self, sid):
        return self.ziel.snapshot_refs(sid)

    # ------------------------------------------------------------ verify

    def pruefen(self, sid, stufe="inhalt", prozent=2, pub=None, takt=None, zufall=None):
        """Verify a snapshot. Levels: 'vorhanden', 'unversehrt', 'inhalt'.
        Returns {'stufe', 'ergebnis', 'geprueft', 'fehler', 'details'}."""
        erg = {"stufe": stufe, "ergebnis": "ok", "geprueft": 0, "fehler": 0, "details": []}

        def fehler(text):
            erg["fehler"] += 1
            erg["ergebnis"] = "fehler"
            if len(erg["details"]) < 20:
                erg["details"].append(text)
        try:
            s = self.snapshot(sid)
            u, refs = s["umschlag"], self.refs(sid)
        except P.BackupFehler as e:
            fehler("snapshot unreadable: %s" % e)
            return erg
        if not P.refs_ok(refs) or hashlib.sha256(refs).hexdigest() != u.get("refs_sha256") \
                or len(refs) // 32 != u.get("refs_anzahl"):
            fehler("reference list does not match the envelope")
            return erg
        if pub is not None and not P.umschlag_pruefen(pub, u, s.get("signatur", "")):
            fehler("envelope signature invalid")
        if not P.refs_enthaelt(refs, u["manifest"]):
            fehler("manifest not in reference list")
        ids = P.refs_liste(refs)
        # level 1: present
        for i in range(0, len(ids), 1000):
            teil = ids[i:i + 1000]
            namen = {chunk_name(c): c for c in teil}
            da = wiederholen(lambda: self.ziel.exists_many(list(namen)))
            for n, c in namen.items():
                if n not in da:
                    fehler("chunk missing: %s" % c[:16])
            erg["geprueft"] += len(teil)
            if takt:
                takt()
        if stufe == "vorhanden" or erg["fehler"]:
            return erg
        # level 2/3: read
        if stufe == "unversehrt":
            auswahl = ids
        else:
            pflicht = self._pflicht_chunks(u, fehler)
            rnd = zufall or random.Random()
            n = max(0, int(len(ids) * prozent / 100.0)) if prozent < 100 else len(ids)
            auswahl = list(pflicht | set(rnd.sample(ids, min(len(ids), n))))
        erg["geprueft"] = 0
        for cid in auswahl:
            try:
                blob = wiederholen(lambda: self.ziel.get(chunk_name(cid)))
                if stufe == "unversehrt":
                    C.aussen_pruefen(blob)
                else:
                    self.schluessel.oeffnen(cid, blob)
            except P.BackupFehler as e:
                fehler("chunk %s: %s" % (cid[:16], type(e).__name__))
            erg["geprueft"] += 1
            if takt:
                takt()
        return erg

    def _pflicht_chunks(self, umschlag, fehler):
        """Manifest and all index/list chunks: always verified at level 3."""
        pflicht = {umschlag["manifest"]}
        try:
            m = json.loads(self.chunk_lesen(umschlag["manifest"]))
        except P.BackupFehler as e:
            fehler("manifest unreadable: %s" % type(e).__name__)
            return pflicht
        t = m.get("teile") or {}
        pitr = t.get("pitr") or {}
        for teil in [t.get("db"), t.get("filestore"), t.get("konfig"), pitr.get("basis"),
                     pitr.get("wal")] + list(t.get("addons") or []):
            if teil:
                pflicht.update(teil.get("liste") or [])
                pflicht.update(teil.get("index") or [])
        return pflicht

    # ------------------------------------------------------------ retention

    def aufraeumen(self, regel, trockenlauf=False, mindestalter_s=86400, jetzt=None):
        """Retention for self-managed targets: delete snapshots outside the
        rule, then chunks no remaining snapshot refers to (only chunks older
        than ``mindestalter_s``, so a running backup is never hurt)."""
        if self.ziel.faehigkeiten().get("nur_anhaengen"):
            raise P.NichtErlaubt("target is append-only; retention is done by the server")
        alle = self.snapshots()
        halten = aufbewahrung_waehlen(alle, regel, jetzt)
        weg = [s for s in alle if s["snapshot"] not in halten]
        erg = {"snapshots_geloescht": [s["snapshot"] for s in weg], "chunks_geloescht": 0,
               "bytes_frei": 0, "trockenlauf": trockenlauf}
        if not weg:
            return erg
        gebraucht = set()
        for s in alle:
            if s["snapshot"] in halten:
                r = self.refs(s["snapshot"])
                gebraucht.update(r[i:i + 32] for i in range(0, len(r), 32))
        if not trockenlauf:
            for s in weg:           # envelope first: a snapshot without one is gone
                self.ziel.delete("snapshots/%s.json" % s["snapshot"])
                self.ziel.delete("refs/%s.refs" % s["snapshot"])
        for name, groesse in list(self.ziel.list("chunks/")):
            cid = name.rsplit("/", 1)[-1]
            if not P.RE_CHUNK.match(cid) or bytes.fromhex(cid) in gebraucht:
                continue
            alter = self.ziel.alter(name)
            if alter is None or alter < mindestalter_s:
                continue
            erg["chunks_geloescht"] += 1
            erg["bytes_frei"] += groesse
            if not trockenlauf:
                self.ziel.delete(name)
        return erg


def _fach_schreiben(ziel, name, fach):
    if not P.RE_FACH.match(name):
        raise P.Endgueltig("invalid key slot name")
    ziel.put("keys/" + name, P.kanonisch(fach))


def _fach_anlegen(ziel, name, mk, repo_id, geheimnis, fach):
    """Write a key slot of a new repository. If the slot is there already (a
    creation that was interrupted is repeated with the same keys), it must
    open with the same secret to the same master key."""
    try:
        _fach_schreiben(ziel, name, fach)
    except P.Endgueltig:
        try:
            if C.fach_oeffnen(json.loads(ziel.get("keys/" + name)), repo_id, geheimnis) == mk:
                return
        except (P.BackupFehler, ValueError):
            pass
        raise P.Endgueltig("the target already holds a key slot '%s' with another key" % name)


def aufbewahrung_waehlen(snapshots, regel, jetzt=None):
    """GFS selection. ``regel``: letzte, taeglich, woechentlich, monatlich,
    jaehrlich, mindest_tage. Returns the set of snapshot names to keep."""
    jetzt = time.time() if jetzt is None else jetzt
    sn = sorted(snapshots, key=lambda s: s["stand"], reverse=True)
    halten = set()
    for s in sn[:max(1, int(regel.get("letzte") or 0))]:    # never delete the newest
        halten.add(s["snapshot"])
    mind = int(regel.get("mindest_tage") or 0) * 86400
    for s in sn:
        if mind and jetzt - P.zeit_wert(s["stand"]) < mind:
            halten.add(s["snapshot"])

    def eimer(schluessel, anzahl):
        gesehen = set()
        for s in sn:
            if len(gesehen) >= anzahl:
                break
            k = schluessel(time.gmtime(P.zeit_wert(s["stand"])))
            if k not in gesehen:
                gesehen.add(k)
                halten.add(s["snapshot"])
    eimer(lambda t: (t.tm_year, t.tm_yday), int(regel.get("taeglich") or 0))
    eimer(lambda t: time.strftime("%G-%V", t), int(regel.get("woechentlich") or 0))
    eimer(lambda t: (t.tm_year, t.tm_mon), int(regel.get("monatlich") or 0))
    eimer(lambda t: t.tm_year, int(regel.get("jaehrlich") or 0))
    return halten


class Schreiber:
    """Collects the chunks of one snapshot and uploads what the target does
    not have yet. Bounded memory: at most ``stapel_bytes`` of plain text wait
    for the existence check; uploads run in ``threads`` threads.
    """

    def __init__(self, repo, bekannt=None, threads=2, drossel=None, takt=None,
                 stapel_bytes=24 * 1024 * 1024, stapel_anzahl=256):
        self.repo, self.ziel, self.s = repo, repo.ziel, repo.schluessel
        self.bekannt = bekannt if bekannt is not None else set()   # raw ids at the target
        self.gesehen = set()                                       # raw ids of this snapshot
        self.drossel = drossel or Drossel(0)
        self.takt = takt or (lambda: None)
        self.threads = max(1, threads)
        self.stapel_bytes, self.stapel_anzahl = stapel_bytes, stapel_anzahl
        self._stapel, self._stapel_groesse = [], 0
        self._pool = concurrent.futures.ThreadPoolExecutor(self.threads, thread_name_prefix="bb-up")
        self._platz = threading.BoundedSemaphore(self.threads + 2)
        self._fehler = None
        self._sperre = threading.Lock()
        self.bytes_logisch = 0        # all plain bytes of the snapshot
        self.bytes_neu = 0            # stored bytes uploaded in this run
        self.bytes_neu_logisch = 0    # plain bytes of the uploaded chunks
        self.chunks_neu = 0
        self.stapel_anfragen = 0      # batch requests sent

    def hinzu(self, klartext):
        """Add a chunk; returns its id (hex)."""
        cid = self.s.chunk_id(klartext)
        roh = bytes.fromhex(cid)
        self.bytes_logisch += len(klartext)
        if roh in self.gesehen:
            return cid
        self.gesehen.add(roh)
        if roh in self.bekannt:
            return cid
        self._stapel.append((cid, klartext))
        self._stapel_groesse += len(klartext)
        if self._stapel_groesse >= self.stapel_bytes or len(self._stapel) >= self.stapel_anzahl:
            self.leeren()
        return cid

    def uebernehmen(self, cids_hex, groesse):
        """Take chunks over from the predecessor without reading the data."""
        self.bytes_logisch += groesse
        for c in cids_hex:
            self.gesehen.add(bytes.fromhex(c))

    def hat(self, cid_hex):
        return bytes.fromhex(cid_hex) in self.gesehen

    def _hochladen(self, cid, blob, logisch):
        try:
            self.drossel.nehmen(len(blob))
            neu = wiederholen(lambda: self.ziel.put(chunk_name(cid), blob), abbruch=self.takt)
            with self._sperre:
                if neu:
                    self.bytes_neu += len(blob)
                    self.bytes_neu_logisch += logisch
                    self.chunks_neu += 1
        except BaseException as e:      # noqa: B902 - handed to the main thread
            with self._sperre:
                self._fehler = self._fehler or e
        finally:
            self._platz.release()

    def _hochladen_stapel(self, saetze):
        """Several small chunks in one request (targets with batch upload)."""
        try:
            self.drossel.nehmen(sum(len(b) for _c, b, _l in saetze))
            neu = wiederholen(lambda: self.ziel.put_viele(
                [(chunk_name(c), b) for c, b, _l in saetze]), abbruch=self.takt)
            with self._sperre:
                self.stapel_anfragen += 1
                for (_c, blob, logisch), n in zip(saetze, neu):
                    if n:
                        self.bytes_neu += len(blob)
                        self.bytes_neu_logisch += logisch
                        self.chunks_neu += 1
        except BaseException as e:      # noqa: B902 - handed to the main thread
            with self._sperre:
                self._fehler = self._fehler or e
        finally:
            self._platz.release()

    def leeren(self):
        """Existence check for the waiting chunks, upload the missing ones."""
        stapel, self._stapel, self._stapel_groesse = self._stapel, [], 0
        if not stapel:
            self._pruefe_fehler()
            return
        namen = [chunk_name(c) for c, _k in stapel]
        da = wiederholen(lambda: self.ziel.exists_many(namen), abbruch=self.takt)
        grenzen = self.ziel.stapel_grenzen()
        sammel, sammel_bytes = [], 0

        def abschicken():
            nonlocal sammel, sammel_bytes
            if len(sammel) == 1:
                self._platz.acquire()
                self._pool.submit(self._hochladen, *sammel[0])
            elif sammel:
                self._platz.acquire()
                self._pool.submit(self._hochladen_stapel, sammel)
            sammel, sammel_bytes = [], 0
        for (cid, klartext), name in zip(stapel, namen):
            self._pruefe_fehler()
            if name in da:
                continue
            self.takt()
            _cid, blob = self.s.blob(klartext, self.repo.kompression, cid)
            if grenzen and len(blob) < STAPEL_BLOB_MAX:
                if sammel and (sammel_bytes + len(blob) + 36 > grenzen[0] or len(sammel) >= grenzen[1]):
                    abschicken()
                sammel.append((cid, blob, len(klartext)))
                sammel_bytes += len(blob) + 36
                continue
            self._platz.acquire()
            self._pool.submit(self._hochladen, cid, blob, len(klartext))
        abschicken()
        del stapel

    def _pruefe_fehler(self):
        if self._fehler:
            raise self._fehler

    def warten(self):
        """Flush and wait for all uploads."""
        self.leeren()
        for _i in range(self.threads + 2):
            self._platz.acquire()
        for _i in range(self.threads + 2):
            self._platz.release()
        self._pruefe_fehler()

    def schliessen(self):
        self._pool.shutdown(wait=True, cancel_futures=True)

    # -- composite objects

    def strom(self, chunks):
        """Add an iterator of chunks; returns the list of ids."""
        return [self.hinzu(c) for c in chunks]

    def liste_schreiben(self, cids_hex):
        """Store a long list of chunk ids as chunks; returns the ids of those."""
        roh = b"".join(bytes.fromhex(c) for c in cids_hex)
        groesse = self.repo.chunker["fest"] - self.repo.chunker["fest"] % 32
        return [self.hinzu(roh[i:i + groesse]) for i in range(0, len(roh), groesse)] if roh else []

    def index_schreiben(self, eintraege, arbeitsverzeichnis=None):
        """Store index entries (dicts) as JSON lines, line-chunked.
        Uses a temporary file so that memory stays flat."""
        z = self.repo.chunker["zeilen"]
        with tempfile.TemporaryFile(dir=arbeitsverzeichnis, prefix="bb-index-") as f:
            for e in eintraege:
                f.write(json.dumps(e, sort_keys=True, separators=(",", ":"),
                                   ensure_ascii=False).encode("utf-8") + b"\n")
            f.seek(0)
            return self.strom(K.strom_zeilen_chunks(f.read, z["min"], z["d"], z["max"]))

    def abschliessen(self, manifest, sid, stand, art, vorgaenger, instanz_seed, instanz_id):
        """Store manifest, reference list and signed envelope.
        Returns (envelope, signature, receipt or None)."""
        m = json.dumps(manifest, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False).encode("utf-8")
        if len(m) > MANIFEST_MAX:
            raise P.Endgueltig("manifest larger than 4 MiB")
        logisch = self.bytes_logisch
        mid = self.hinzu(m)
        self.warten()
        refs = b"".join(sorted(self.gesehen))
        u = P.umschlag(self.repo.repo_id, sid, stand, art, vorgaenger, mid,
                       hashlib.sha256(refs).hexdigest(), len(refs) // 32, logisch,
                       instanz_id, P.key_id(P.pub_roh(instanz_seed)))
        sig = P.umschlag_signieren(instanz_seed, u)
        quittung = wiederholen(
            lambda: self.ziel.snapshot_abschliessen(sid, refs, u, sig), abbruch=self.takt)
        return u, sig, quittung


def werkzeug_bauen(modul_pfad):
    """Build the emergency tool ``bbackup.pyz`` (lib + cli) in memory."""
    import io
    import zipfile
    puffer = io.BytesIO()
    with zipfile.ZipFile(puffer, "w", zipfile.ZIP_DEFLATED) as z:
        for unter in ("lib", os.path.join("lib", "ziele"), "cli"):
            ordner = os.path.join(modul_pfad, unter)
            for name in sorted(os.listdir(ordner)):
                if name.endswith(".py"):
                    z.write(os.path.join(ordner, name), "%s/%s" % (unter.replace(os.sep, "/"), name))
        z.writestr("__main__.py", "import sys\nfrom cli.bbackup import main\nsys.exit(main())\n")
    return b"#!/usr/bin/env python3\n" + puffer.getvalue()
