# SPDX-License-Identifier: AGPL-3.0-or-later
"""Biricon Cloud: HTTP client for protocol v1. No Odoo import.

``CloudClient`` speaks the control plane (signed ``BB1`` requests),
``CloudZiel`` is the append-only target on the data plane (bearer token).
Only HTTPS with certificate verification; plain HTTP is accepted solely for
loopback addresses (tests on the same machine).  Redirects are never
followed.
"""
import http.client
import json
import socket
import ssl
import threading
import time
import urllib.parse

from .. import bb_proto as P
from .base import Drossel, Ziel, wiederholen

LOOPBACK = ("127.0.0.1", "localhost", "::1")
UA = "biricon-backup/%s" % P.VERSION


class _Http:
    """One keep-alive connection per thread."""

    def __init__(self, basis_url, timeout=60):
        u = urllib.parse.urlsplit(basis_url.rstrip("/"))
        if u.scheme == "http":
            if u.hostname not in LOOPBACK:
                raise P.Endgueltig("the cloud address must use https")
        elif u.scheme != "https":
            raise P.Endgueltig("the cloud address must use https")
        if not u.hostname:
            raise P.Endgueltig("invalid cloud address")
        self.schema, self.host, self.port = u.scheme, u.hostname, u.port
        self.praefix = u.path.rstrip("/") + P.API
        self.timeout = timeout
        self._lokal = threading.local()

    def _verbindung(self, neu=False):
        c = getattr(self._lokal, "c", None)
        if c is not None and neu:
            try:
                c.close()
            except Exception:
                pass
            c = None
        if c is None:
            if self.schema == "https":
                c = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout,
                                                context=ssl.create_default_context())
            else:
                c = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
            self._lokal.c = c
        return c

    def anfrage(self, methode, pfad, body=b"", kopf=None, timeout=None, max_bytes=None):
        """Returns (status, headers dict lower-case, body bytes).
        Network errors raise Voruebergehend."""
        k = {"User-Agent": UA, "Accept": "application/json"}
        k.update(kopf or {})
        letzter = None
        for versuch in (0, 1):      # one silent retry for a stale keep-alive socket
            c = self._verbindung(neu=bool(versuch))
            try:
                if timeout:
                    c.timeout = timeout
                    if c.sock:
                        c.sock.settimeout(timeout)
                c.request(methode, pfad, body=body or None, headers=k)
                r = c.getresponse()
                if max_bytes:
                    daten = r.read(max_bytes + 1)
                    if len(daten) > max_bytes:
                        self._verbindung(neu=True)
                        raise P.Endgueltig("answer larger than allowed", code="antwort_zu_gross")
                else:
                    daten = r.read()
                return r.status, {a.lower(): b for a, b in r.getheaders()}, daten
            except (http.client.RemoteDisconnected, http.client.CannotSendRequest,
                    BrokenPipeError, ConnectionResetError) as e:
                letzter = e
                continue
            except ssl.SSLCertVerificationError:
                self._verbindung(neu=True)
                raise P.Endgueltig("TLS certificate of the cloud server could not be verified",
                                   code="ziel_nicht_erreichbar")
            except (OSError, http.client.HTTPException, socket.timeout) as e:
                self._verbindung(neu=True)
                raise P.Voruebergehend("network error: %s" % type(e).__name__)
        raise P.Voruebergehend("network error: %s" % type(letzter).__name__)

    def schliessen(self):
        c = getattr(self._lokal, "c", None)
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
            self._lokal.c = None


def _auswerten(status, kopf, daten, roh=False):
    """Map an answer to a result or one of the error classes (protocol §8)."""
    if 200 <= status < 300:
        if roh:
            return daten
        try:
            obj = json.loads(daten or b"{}")
        except ValueError:
            raise P.Voruebergehend("answer is not JSON")
        if isinstance(obj, dict):
            obj["_status"] = status
        return obj
    try:
        obj = json.loads(daten or b"{}")
        if not isinstance(obj, dict):
            obj = {}
    except ValueError:
        obj = {}
    code = obj.get("code") or "http_%d" % status
    retry = None
    try:
        retry = int(kopf.get("retry-after", ""))
    except ValueError:
        pass
    if status == 507:
        raise P.ServerFehler(status, code or "quota_ueberschritten", obj.get("meldung", ""), obj)
    if status in (408, 429) or status >= 500 or (status == 400 and code == "pruefsumme"):
        raise P.Voruebergehend("%s %s" % (status, code), retry_after=retry,
                               ausgelastet=(status == 429 and code == "ausgelastet"),
                               server_code=code)
    raise P.ServerFehler(status, code, obj.get("meldung", ""), obj)


class CloudClient:
    """Control plane. ``seed``: Ed25519 seed of the instance key."""

    def __init__(self, basis_url, seed=None, instanz_id=None, server_id=None,
                 timeout=30, warten=time.sleep, versuche=8):
        self.http = _Http(basis_url, timeout)
        self.seed, self.instanz_id, self.server_id = seed, instanz_id, server_id
        self.warten, self.versuche = warten, versuche
        self.versatz = 0
        self.info_daten = None

    # -- low level

    def offen(self, methode, pfad, body=None):
        """Unsigned call."""
        b = P.kanonisch(body) if body is not None else b""
        kopf = {"Content-Type": "application/json"} if b else {}

        def tun():
            return _auswerten(*self.http.anfrage(methode, self.http.praefix + pfad, b, kopf))
        return wiederholen(tun, self.warten, self.versuche)

    def signiert(self, methode, pfad, body=None, neu=False, roh=None, typ="application/json",
                 antwort_roh=False, max_bytes=None, mit_kopf=False):
        if not self.seed:
            raise P.Anmeldung("instance key missing", code="schluessel_fehlt")
        if not self.server_id:
            self.info()
        b = bytes(roh) if roh is not None else (P.kanonisch(body) if body is not None else b"")
        voll = self.http.praefix + pfad
        zeit_korrigiert = [False]

        def tun():
            kopf = P.bb1_kopf(self.seed, None if neu else self.instanz_id, self.server_id,
                              methode, voll, b, zeit=int(time.time()) + self.versatz)
            if b:
                kopf["Content-Type"] = typ
            try:
                status, kopf_antwort, daten = self.http.anfrage(methode, voll, b, kopf, max_bytes=max_bytes)
                erg = _auswerten(status, kopf_antwort, daten, roh=antwort_roh)
                return (erg, kopf_antwort) if mit_kopf else erg
            except P.ServerFehler as e:
                if e.status == 401 and e.server_code == "zeit" and not zeit_korrigiert[0]:
                    zeit_korrigiert[0] = True
                    try:
                        self.versatz = int(e.antwort["server_zeit"]) - int(time.time())
                    except (KeyError, TypeError, ValueError):
                        raise e
                    return tun()
                raise
        return wiederholen(tun, self.warten, self.versuche)

    # -- calls

    def info(self):
        i = self.offen("GET", "/info")
        if "1" not in (i.get("proto") or []):
            raise P.Endgueltig("server does not speak protocol 1")
        sid = i.get("server_id") or ""
        if not P.RE_SERVER_ID.match(sid):
            raise P.Endgueltig("server answered with an invalid server_id")
        if self.server_id and self.server_id != sid:
            raise P.Endgueltig("the server identity changed", code="ziel_anmeldung",
                               server_gewechselt=True)
        self.server_id = sid
        self.info_daten = i
        return i

    def pakete(self, sprache="de", land=""):
        q = urllib.parse.urlencode([(k, v) for k, v in (("sprache", sprache), ("land", land)) if v])
        return self.offen("GET", "/pakete" + ("?" + q if q else ""))

    def registrieren(self, name, odoo_version, db_kennung, kontakt_email, sprache="de",
                     modul_version=P.VERSION):
        body = {"pub": P.b64u(P.pub_roh(self.seed)), "name": name[:64],
                "odoo_version": odoo_version, "modul_version": modul_version,
                "db_kennung": db_kennung, "kontakt_email": kontakt_email,
                "sprache": sprache if sprache in ("de", "en") else "en"}
        r = self.signiert("POST", "/instanz/registrieren", body, neu=True)
        self.instanz_id = r.get("instanz_id")
        return r

    def instanz(self):
        return self.signiert("GET", "/instanz")

    def kopplung_neu(self):
        return self.signiert("POST", "/instanz/kopplung/neu", {})

    def bestellung(self, body):
        return self.signiert("POST", "/bestellung", body)

    def bestellung_status(self, bestellung_id):
        return self.signiert("GET", "/bestellung/%s" % bestellung_id)

    def repo_anlegen(self, repo_id, name):
        return self.signiert("POST", "/repo", {"repo_id": repo_id, "name": name[:64]})

    def faehig(self, name):
        """True if the server announced the capability in ``/info``."""
        if self.info_daten is None:
            self.info()
        return name in ((self.info_daten or {}).get("faehigkeiten") or [])

    def sitzung(self, repo_id, zweck, standort=None):
        body = {"repo_id": repo_id, "zweck": zweck}
        if standort:
            body["standort"] = standort
        return self.signiert("POST", "/sitzung", body)

    def bericht(self, bericht):
        return self.signiert("POST", "/bericht", bericht)

    # -- restore test of the Biricon Cloud (extension E11)

    def testschluessel_hinterlegen(self, repo_id, versiegelt, einwilligung_version):
        """Deposit the SEALED recovery key (the server never sees the plain key)."""
        return self.signiert("POST", "/wiederherstellungstest/schluessel", {
            "repo_id": repo_id, "versiegelt": versiegelt, "einwilligung": True,
            "einwilligung_version": einwilligung_version})

    def testschluessel_widerrufen(self, repo_id):
        return self.signiert("POST", "/wiederherstellungstest/schluessel/widerrufen", {"repo_id": repo_id})

    def testreihe(self, repo_id, limit=50, sprache="de"):
        q = urllib.parse.urlencode([("repo_id", repo_id), ("limit", str(int(limit))),
                                    ("sprache", sprache if sprache in ("de", "en") else "en")])
        return self.signiert("GET", "/wiederherstellungstest?" + q)

    def test_pdf(self, test_id):
        return self.signiert("GET", "/wiederherstellungstest/%s/pdf" % test_id, antwort_roh=True)

    def wiederherstellung_sitzung(self, code, standort=None):
        body = {"code": code}
        if standort:
            body["standort"] = standort
        return self.offen("POST", "/wiederherstellung/sitzung", body)

    # -- module distribution (SPEC Modulverteilung)

    def modul_liste(self):
        return self.signiert("GET", "/module")

    def modul_laden(self, name, version, max_bytes):
        """Archive bytes and the answer headers (lower case). Name and version must have been checked."""
        return self.signiert("GET", "/modul/%s/%s" % (name, version), antwort_roh=True,
                             max_bytes=max_bytes, mit_kopf=True)

    def schliessen(self):
        self.http.schliessen()


class CloudZiel(Ziel):
    """Data plane of one repository. Either with a ``client`` (the token is
    renewed by itself) or with a fixed read token from a restore code."""

    art = "cloud"

    def __init__(self, basis_url, repo_id, client=None, zweck="sichern", token=None,
                 timeout=120, warten=time.sleep, versuche=8, abbruch=None, standort=None,
                 daten_url=None, info=None):
        self.http = _Http(basis_url, timeout)
        self.haupt_url, self.timeout, self.standort = basis_url, timeout, standort
        self.info_daten = info
        self.drossel_profil = self.drossel_zeitzone = None
        self.repo_id, self.client, self.zweck = repo_id, client, zweck
        self.warten, self.versuche, self.abbruch = warten, versuche, abbruch
        self._token, self._bis = token, (time.time() + 3000 if token else 0)
        self._sperre = threading.Lock()
        self.drossel = Drossel(0, warten)
        self.parallel_max = 2
        self.rest_bytes = None
        self.grenzen = {"has_max": 1000, "chunk_max_bytes": 8388608}
        self.server_schluessel = []
        self._gleichzeitig = threading.BoundedSemaphore(2)
        self.basis = self.http.praefix + "/repo/" + repo_id
        self._daten_url_setzen(daten_url or (info or {}).get("daten_url"))
        if info:
            self.grenzen.update(info.get("grenzen") or {})
            self.server_schluessel = info.get("server_schluessel") or []

    def _daten_url_setzen(self, url):
        """Extension E1: the data plane may live at its own address."""
        url = (url or "").rstrip("/") or self.haupt_url
        if url != getattr(self, "_daten_url", self.haupt_url):
            self.http.schliessen()
            self.http = _Http(url, self.timeout)
            self.basis = self.http.praefix + "/repo/" + self.repo_id
        self._daten_url = url

    def faehig(self, name):
        info = self.info_daten or (self.client.info_daten if self.client else None) or {}
        return name in (info.get("faehigkeiten") or [])

    def faehigkeiten(self):
        return {"atomar": True, "nur_anhaengen": True, "stapel_exists": True,
                "bereich": False, "verwaltet": True}

    # -- token

    def _token_holen(self, erzwingen=False):
        with self._sperre:
            if self._token and not erzwingen and self._bis - time.time() > 300:
                return self._token
            if self.client is None:
                if self._token and not erzwingen:
                    return self._token
                raise P.Anmeldung("the read token expired; request a new restore code")
            s = self.client.sitzung(self.repo_id, self.zweck, self.standort) if self.standort \
                else self.client.sitzung(self.repo_id, self.zweck)
            self._token = s["token"]
            self._bis = time.time() + int(s.get("gueltig_sekunden") or 3600)
            d = s.get("drossel") or {}
            self.parallel_max = max(1, int(d.get("parallel_max") or 2))
            self._gleichzeitig = threading.BoundedSemaphore(self.parallel_max)
            self.drossel_server = d.get("bytes_je_sekunde")
            self.drossel_profil, self.drossel_zeitzone = d.get("profil"), d.get("zeitzone")
            self.rest_bytes = s.get("rest_bytes")
            info = self.info_daten = self.client.info_daten or {}
            self._daten_url_setzen(s.get("daten_url") or info.get("daten_url"))
            self.grenzen.update(info.get("grenzen") or {})
            self.server_schluessel = info.get("server_schluessel") or []
            return self._token

    drossel_server = None

    def oeffnen(self):
        """Fetch a token now (fails early on subscription/quota problems)."""
        self._token_holen()
        return self

    def _ruf(self, methode, pfad, body=b"", typ=None, roh=False):
        erneuert = [False]

        def tun():
            kopf = {"Authorization": "Bearer " + self._token_holen()}
            if body:
                kopf["Content-Type"] = typ or "application/json"
            with self._gleichzeitig:
                try:
                    return _auswerten(*self.http.anfrage(methode, self.basis + pfad, body, kopf), roh=roh)
                except P.ServerFehler as e:
                    # also for token_ungueltig: the server invalidates tokens when the subscription
                    # changes; the new session call then tells the real reason (402 ...)
                    if e.status == 401 and e.server_code in ("token_abgelaufen", "token_ungueltig") \
                            and not erneuert[0] and self.client is not None:
                        erneuert[0] = True
                        self._token_holen(erzwingen=True)
                        kopf["Authorization"] = "Bearer " + self._token
                        return _auswerten(*self.http.anfrage(methode, self.basis + pfad, body, kopf), roh=roh)
                    raise
        return wiederholen(tun, self.warten, self.versuche, self.abbruch)

    # -- names of the repository layout mapped to the API

    @staticmethod
    def _api(name):
        if name == "config":
            return "/objekte/config"
        if name.startswith("keys/") and P.RE_FACH.match(name[5:]):
            return "/objekte/keys/" + name[5:]
        if name.startswith("chunks/"):
            cid = name.rsplit("/", 1)[-1]
            if P.RE_CHUNK.match(cid):
                return "/chunks/" + cid
        return None

    def pruefen(self):
        self._token_holen()
        return {"frei_bytes": self.rest_bytes}

    def put(self, name, daten, ueberschreiben=False):
        pfad = self._api(name)
        if pfad is None:
            return False            # marker and tools do not exist in the cloud
        if pfad.startswith("/chunks/"):
            self.drossel.nehmen(len(daten))
            r = self._ruf("PUT", pfad, bytes(daten), "application/octet-stream")
            return bool(r.get("neu", r.get("_status") == 201))
        try:
            r = self._ruf("PUT", pfad, bytes(daten), "application/json")
        except P.ServerFehler as e:
            if e.server_code == "existiert":
                raise P.Endgueltig("object exists with different content: %s" % name)
            raise
        return r.get("_status") == 201

    def stapel_grenzen(self):
        """(max bytes, max chunks) of one batch upload, or None (extension E2)."""
        if not self.faehig("stapel_upload"):
            return None
        return (int(self.grenzen.get("stapel_max_bytes") or 8388608),
                int(self.grenzen.get("stapel_max_chunks") or 256))

    def put_viele(self, paare):
        """Upload several small chunks in one request. ``paare``: list of
        (name, blob). Returns a list of bool (stored new) in the same order."""
        saetze, ids = [], []
        for name, blob in paare:
            cid = name.rsplit("/", 1)[-1]
            ids.append(cid)
            saetze.append(bytes.fromhex(cid) + len(blob).to_bytes(4, "big") + bytes(blob))
        try:
            r = self._ruf("POST", "/chunks/stapel", b"".join(saetze), "application/octet-stream")
            ergebnis = {e.get("id"): e for e in r.get("ergebnis") or []}
        except P.ServerFehler as e:
            if e.server_code != "stapel_ungueltig":
                raise
            ergebnis = {}       # deliver one by one
        aus = []
        for (name, blob), cid in zip(paare, ids):
            e = ergebnis.get(cid)
            if e is None or e.get("code") in ("pruefsumme", "chunk_ungueltig"):
                aus.append(self.put(name, blob))
            elif e.get("code"):
                raise P.ServerFehler(507 if e["code"] == "quota_ueberschritten" else 400, e["code"])
            else:
                aus.append(bool(e.get("neu")))
        return aus

    def status(self):
        """Extension E8.1: immutability, second site, usage. None if unknown."""
        if not self.faehig("repo_status"):
            return None
        return self._ruf("GET", "/status")

    def get(self, name):
        pfad = self._api(name)
        if pfad is None:
            raise P.NichtGefunden("object not found: %s" % name)
        try:
            return self._ruf("GET", pfad, roh=True)
        except P.ServerFehler as e:
            if e.status == 404 and e.server_code in ("chunk_unbekannt", "objekt_unbekannt"):
                raise P.NichtGefunden("object not found: %s" % name)
            raise

    def exists(self, name):
        return bool(self.exists_many([name]))

    def exists_many(self, namen):
        namen = list(namen)
        da = set()
        chunks = {}
        for n in namen:
            pfad = self._api(n)
            if pfad and pfad.startswith("/chunks/"):
                chunks[pfad[8:]] = n
            elif pfad:
                try:
                    self.get(n)
                    da.add(n)
                except P.NichtGefunden:
                    pass
        ids = sorted(chunks)
        schritt = max(1, int(self.grenzen.get("has_max") or 1000))
        for i in range(0, len(ids), schritt):
            teil = ids[i:i + schritt]
            r = self._ruf("POST", "/chunks/has", P.kanonisch({"ids": teil}))
            fehlen = set(r.get("fehlen") or [])
            da.update(chunks[c] for c in teil if c not in fehlen)
        return da

    def list(self, praefix):
        if praefix.startswith("keys"):
            for f in self.faecher():
                yield "keys/" + f, 0
        elif praefix.startswith("snapshots"):
            for s in self.snapshot_liste():
                yield "snapshots/%s.json" % s["snapshot"], 0
        else:
            raise P.NichtErlaubt("the cloud does not list this prefix")

    def faecher(self):
        return list(self._ruf("GET", "/objekte/keys").get("faecher") or [])

    # -- snapshots

    def snapshot_abschliessen(self, sid, refs, umschlag, signatur):
        try:
            self._ruf("PUT", "/snapshots/%s/refs" % sid, bytes(refs), "application/octet-stream")
        except P.ServerFehler as e:
            # already committed (repeat after a lost answer): the commit below
            # answers with the same receipt or refuses a different envelope
            if e.server_code != "snapshot_existiert":
                raise
        r = self._ruf("POST", "/snapshots/%s/commit" % sid,
                      P.kanonisch({"umschlag": umschlag, "signatur": signatur}))
        q = r.get("quittung")
        if q and self.server_schluessel and not P.quittung_pruefen(self.server_schluessel, q):
            raise P.Endgueltig("the receipt of the server has no valid signature")
        if q:
            d = q.get("daten") or {}
            if d.get("snapshot") != sid or d.get("refs_sha256") != umschlag["refs_sha256"] \
                    or d.get("manifest") != umschlag["manifest"]:
                raise P.Endgueltig("the receipt of the server does not match the snapshot")
        return q

    def snapshot_liste(self):
        aus, bis = [], None
        while True:
            q = "?limit=500" + ("&bis=" + urllib.parse.quote(bis) if bis else "")
            r = self._ruf("GET", "/snapshots" + q)
            aus.extend(r.get("snapshots") or [])
            bis = r.get("weiter")
            if not bis or not r.get("snapshots"):
                return aus

    def snapshot_holen(self, sid):
        try:
            return self._ruf("GET", "/snapshots/%s" % sid)
        except P.ServerFehler as e:
            if e.status == 404:
                raise P.NichtGefunden("snapshot not found")
            raise

    def snapshot_refs(self, sid):
        return self._ruf("GET", "/snapshots/%s/refs" % sid, roh=True)

    def snapshot_zum_datum(self, zeit_text):
        try:
            return self._ruf("GET", "/snapshots/stand?datum=" + urllib.parse.quote(zeit_text))
        except P.ServerFehler as e:
            if e.status == 404:
                raise P.NichtGefunden("no snapshot at or before that date")
            raise

    def schliessen(self):
        self.http.schliessen()
