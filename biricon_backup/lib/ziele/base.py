# SPDX-License-Identifier: AGPL-3.0-or-later
"""Target interface of Biricon Backup. No Odoo import.

Object names are the relative paths of the repository layout
(``config``, ``keys/<slot>``, ``chunks/<aa>/<id>``, ``snapshots/<sid>.json``,
``refs/<sid>.refs``, ``werkzeug/...``); they never come from user input.
"""
import json
import threading
import time

from .. import bb_proto as P

MARKER = "BIRICON-BACKUP"
MARKER_INHALT = b"BIRICON-BACKUP 1\n"


def name_pruefen(name):
    if not P.RE_NAME.match(name) and name != MARKER:
        raise P.Endgueltig("invalid object name")
    if name.startswith("/") or ".." in name.split("/") or "//" in name:
        raise P.Endgueltig("invalid object name")
    return name


def chunk_name(cid):
    return "chunks/%s/%s" % (cid[:2], cid)


class Drossel:
    """Token bucket (bytes per second); thread-safe. 0 / None = unlimited."""

    def __init__(self, bytes_je_s=0, warten=time.sleep, uhr=time.monotonic):
        self.rate = int(bytes_je_s or 0)
        self._warten, self._uhr = warten, uhr
        self._sperre = threading.Lock()
        self._frei_ab = uhr()

    def setzen(self, bytes_je_s):
        self.rate = int(bytes_je_s or 0)

    def nehmen(self, n):
        """Block until ``n`` bytes may be sent."""
        if self.rate <= 0 or n <= 0:
            return
        with self._sperre:
            jetzt = self._uhr()
            start = max(self._frei_ab, jetzt - 1.0)   # at most 1 s of burst
            self._frei_ab = start + n / float(self.rate)
            pause = self._frei_ab - jetzt
        if pause > 0:
            self._warten(pause)


def wiederholen(aufruf, warten=time.sleep, versuche=8, abbruch=None):
    """Retry ``aufruf`` on :class:`Voruebergehend`: 2, 4, ... 60 s, 8 tries.
    An error with ``mehr['ausgelastet']`` does not count (up to 30 min)."""
    n, pause, gewartet = 0, 2, 0
    while True:
        try:
            return aufruf()
        except P.Voruebergehend as e:
            if abbruch:
                abbruch()
            warte = e.mehr.get("retry_after") or pause
            if e.mehr.get("ausgelastet"):
                gewartet += warte
                if gewartet > 1800:
                    raise
            else:
                n += 1
                if n >= versuche:
                    raise
                pause = min(pause * 2, 60)
            warten(min(float(warte), 300.0))


class Ziel:
    """Base class of all targets. Calls are thread-safe."""

    art = "basis"

    def faehigkeiten(self):
        return {"atomar": True, "nur_anhaengen": False, "stapel_exists": False,
                "bereich": False, "verwaltet": False}

    def pruefen(self):
        """Reachability and write test; returns {'frei_bytes': int|None}."""
        raise NotImplementedError

    def put(self, name, daten, ueberschreiben=False):
        """Store ``daten`` (bytes). False = the name existed, nothing done."""
        raise NotImplementedError

    def get(self, name):
        """Return the object as bytes; raises NichtGefunden."""
        raise NotImplementedError

    def exists(self, name):
        raise NotImplementedError

    def stapel_grenzen(self):
        """(max bytes, max count) if the target takes several objects in one
        request (:meth:`put_viele`), else None."""
        return None

    def put_viele(self, paare):
        return [self.put(n, d) for n, d in paare]

    def exists_many(self, namen):
        return {n for n in namen if self.exists(n)}

    def list(self, praefix):
        """Iterator of (name, size)."""
        raise NotImplementedError

    def delete(self, name):
        raise P.NichtErlaubt("target does not allow deleting")

    def alter(self, name):
        """Age of an object in seconds or None if unknown."""
        return None

    def schliessen(self):
        pass

    # -- snapshot level (the cloud overrides these with its own calls)

    def snapshot_abschliessen(self, sid, refs, umschlag, signatur):
        """Store reference list and signed envelope. Returns a receipt or None."""
        self.put("refs/%s.refs" % sid, refs, ueberschreiben=True)
        inhalt = P.kanonisch({"umschlag": umschlag, "signatur": signatur})
        if not self.put("snapshots/%s.json" % sid, inhalt):
            if self.get("snapshots/%s.json" % sid) != inhalt:
                raise P.Endgueltig("snapshot exists with different content")
        return None

    def snapshot_liste(self):
        """List of dicts {'snapshot', 'stand', 'art', ...} (unsorted)."""
        aus = []
        for name, _g in self.list("snapshots/"):
            if not name.endswith(".json"):
                continue
            sid = name[len("snapshots/"):-5]
            if not P.RE_SNAPSHOT.match(sid):
                continue
            try:
                s = self.snapshot_holen(sid)
            except P.BackupFehler:
                continue
            u = s["umschlag"]
            aus.append({"snapshot": sid, "stand": u.get("stand"), "art": u.get("art"),
                        "bytes_logisch": u.get("bytes_logisch", 0),
                        "refs_anzahl": u.get("refs_anzahl", 0), "status": "aktiv"})
        return aus

    def snapshot_holen(self, sid):
        """{'umschlag': {...}, 'signatur': str, 'quittung': dict|None}."""
        try:
            return json.loads(self.get("snapshots/%s.json" % sid))
        except ValueError:
            raise P.Endgueltig("snapshot file is not JSON")

    def snapshot_refs(self, sid):
        return self.get("refs/%s.refs" % sid)

    def faecher(self):
        return sorted(n[len("keys/"):] for n, _g in self.list("keys/"))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.schliessen()
