# SPDX-License-Identifier: AGPL-3.0-or-later
"""Protocol helpers for Biricon Backup (protocol v1).

Canonical JSON, base64url, identifiers, the signed request ``BB1``, the
snapshot envelope (``BBS1``), the server receipt (``BBQ1``) and the error
classes shared by all targets.  No Odoo import.
"""
import base64
import calendar
import hashlib
import json
import os
import re
import time
import uuid

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey, Ed25519PublicKey)

VERSION = "19.0.2.1.0"
API = "/biricon_backup/v1"

RE_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
RE_CHUNK = re.compile(r"^[0-9a-f]{64}$")
RE_SNAPSHOT = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
RE_FACH = re.compile(r"^[a-z0-9-]{1,32}$")
RE_PAKET = re.compile(r"^[a-z0-9-]{1,32}$")
RE_SERVER_ID = re.compile(r"^[a-z0-9-]{4,40}$")
RE_NAME = re.compile(r"^[A-Za-z0-9._/-]+$")

LAUF_CODES = (
    "modul_update_laeuft", "ddl_laeuft", "ddl_wartet", "zeit_ueberschritten",
    "last_zu_hoch", "kein_arbeitsplatz", "kein_platz_ziel", "pg_dump_fehlt",
    "pg_dump_version", "pg_dump_fehler", "rechte", "ziel_nicht_erreichbar",
    "ziel_anmeldung", "quota_ueberschritten", "abo_abgelaufen",
    "schluessel_fehlt", "fremde_datenbank", "filestore_fehlend",
    "filestore_beschaedigt", "dateien_uebersprungen",
    "pruefung_fehlgeschlagen", "wiederherstellung_fehlgeschlagen", "speicher_grenze",
    "abgebrochen_benutzer", "prozess_gestorben", "intern")
# aborts that are retried by the scheduler and are no failure by themselves
WIEDERHOLBARE_CODES = ("modul_update_laeuft", "ddl_laeuft", "ddl_wartet",
                       "last_zu_hoch", "zeit_ueberschritten")


# ---------------------------------------------------------------- errors

class BackupFehler(Exception):
    """Base class. ``code`` is one of the run error codes of the protocol."""
    code = "intern"

    def __init__(self, meldung="", code=None, **mehr):
        super().__init__(meldung or code or self.code)
        if code:
            self.code = code
        self.mehr = mehr


class Voruebergehend(BackupFehler):
    code = "ziel_nicht_erreichbar"


class Endgueltig(BackupFehler):
    pass


class NichtErlaubt(Endgueltig):
    code = "rechte"


class KeinPlatz(Endgueltig):
    code = "kein_platz_ziel"


class Anmeldung(Endgueltig):
    code = "ziel_anmeldung"


class NichtGefunden(Endgueltig):
    pass


class Abbruch(BackupFehler):
    """The run stops on purpose (guard, limit, user)."""
    code = "abgebrochen_benutzer"


class ServerFehler(Endgueltig):
    """Final answer of the cloud server; ``server_code`` is its ``code``."""

    def __init__(self, status, server_code, meldung="", antwort=None):
        super().__init__("%s %s %s" % (status, server_code, meldung))
        self.status = status
        self.server_code = server_code
        self.antwort = antwort or {}
        self.code = {
            "quota_ueberschritten": "quota_ueberschritten",
            "abo_abgelaufen": "abo_abgelaufen", "abo_fehlt": "abo_abgelaufen",
            "token_ungueltig": "ziel_anmeldung", "signatur": "ziel_anmeldung",
            "instanz_gesperrt": "ziel_anmeldung",
            "instanz_unbestaetigt": "ziel_anmeldung",
        }.get(server_code, "intern")


# ---------------------------------------------------------------- basics

def kanonisch(obj):
    """Canonical JSON bytes. Floats are not allowed."""
    _keine_floats(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def _keine_floats(obj):
    if isinstance(obj, float):
        raise ValueError("float in canonical JSON")
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValueError("non-string key in canonical JSON")
            _keine_floats(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _keine_floats(v)


def b64u(daten):
    return base64.urlsafe_b64encode(daten).rstrip(b"=").decode("ascii")


def b64u_dec(text):
    if isinstance(text, str):
        text = text.encode("ascii")
    return base64.urlsafe_b64decode(text + b"=" * (-len(text) % 4))


def zeit_text(sekunden=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ",
                         time.gmtime(time.time() if sekunden is None else sekunden))


def zeit_wert(text):
    """``JJJJ-MM-TTThh:mm:ssZ`` -> UNIX seconds (UTC)."""
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def neue_uuid():
    return str(uuid.uuid4())


def snapshot_name(stand_sekunden, zufall=None):
    zufall = os.urandom(4) if zufall is None else zufall
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(stand_sekunden)) + "-" + zufall.hex()


def db_kennung(db_uuid):
    return hashlib.sha256(db_uuid.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------- Ed25519

def schluessel_neu():
    """New instance key; returns the 32 byte seed."""
    return os.urandom(32)


def _priv(seed):
    return Ed25519PrivateKey.from_private_bytes(seed)


def pub_roh(seed):
    return _priv(seed).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def key_id(pub):
    return hashlib.sha256(pub).hexdigest()[:16]


def signieren(seed, daten):
    return _priv(seed).sign(daten)


def pruefen(pub, signatur, daten):
    try:
        Ed25519PublicKey.from_public_bytes(pub).verify(signatur, daten)
        return True
    except (InvalidSignature, ValueError):
        return False


# ---------------------------------------------------------------- BB1

LEER_SHA256 = hashlib.sha256(b"").hexdigest()


def bb1_text(server_id, zeit, nonce, methode, pfad, body):
    return "\n".join([
        "BB1", server_id, str(int(zeit)), nonce, methode.upper(), pfad,
        hashlib.sha256(body or b"").hexdigest()]).encode("utf-8")


def bb1_signatur(seed, server_id, zeit, nonce, methode, pfad, body=b""):
    return b64u(signieren(seed, bb1_text(server_id, zeit, nonce, methode, pfad, body)))


def bb1_kopf(seed, instanz_id, server_id, methode, pfad, body=b"", zeit=None, nonce=None):
    """Header dict for a signed control request."""
    zeit = int(time.time() if zeit is None else zeit)
    nonce = nonce or os.urandom(16).hex()
    sig = bb1_signatur(seed, server_id, zeit, nonce, methode, pfad, body)
    return {"Authorization": "BB1 %s:%s" % (instanz_id or "neu", sig),
            "X-BB-Time": str(zeit), "X-BB-Nonce": nonce}


def bb1_pruefen(pub, server_id, kopf_auth, kopf_zeit, kopf_nonce, methode, pfad, body):
    """Verify form and signature (not time window or nonce reuse).
    Returns (instanz_id, zeit, nonce) or raises ValueError."""
    m = re.match(r"^BB1 ([0-9a-f-]{36}|neu):([A-Za-z0-9_-]{86})$", kopf_auth or "")
    if not m or not re.match(r"^[0-9]{1,12}$", kopf_zeit or "") \
            or not re.match(r"^[0-9a-f]{32}$", kopf_nonce or ""):
        raise ValueError("form")
    text = bb1_text(server_id, int(kopf_zeit), kopf_nonce, methode, pfad, body)
    if not pruefen(pub, b64u_dec(m.group(2)), text):
        raise ValueError("signatur")
    return m.group(1), int(kopf_zeit), kopf_nonce


# ---------------------------------------------------------------- envelope

UMSCHLAG_FELDER = ("v", "repo", "snapshot", "stand", "art", "vorgaenger",
                   "manifest", "refs_sha256", "refs_anzahl", "bytes_logisch",
                   "instanz", "key_id")


def umschlag(repo, snapshot, stand, art, vorgaenger, manifest, refs_sha256,
             refs_anzahl, bytes_logisch, instanz, kid):
    return {"v": 1, "repo": repo, "snapshot": snapshot, "stand": stand,
            "art": art, "vorgaenger": vorgaenger, "manifest": manifest,
            "refs_sha256": refs_sha256, "refs_anzahl": int(refs_anzahl),
            "bytes_logisch": int(bytes_logisch), "instanz": instanz,
            "key_id": kid}


def umschlag_signieren(seed, umschlag_obj):
    return b64u(signieren(seed, b"BBS1\n" + kanonisch(umschlag_obj)))


def umschlag_pruefen(pub, umschlag_obj, signatur):
    return pruefen(pub, b64u_dec(signatur), b"BBS1\n" + kanonisch(umschlag_obj))


def umschlag_form_ok(u):
    try:
        return (isinstance(u, dict) and u.get("v") == 1
                and RE_UUID.match(u["repo"]) and RE_SNAPSHOT.match(u["snapshot"])
                and zeit_wert(u["stand"]) >= 0
                and u["art"] in ("voll", "differenz")
                and (u["vorgaenger"] is None or RE_SNAPSHOT.match(u["vorgaenger"]))
                and RE_CHUNK.match(u["manifest"]) and RE_CHUNK.match(u["refs_sha256"])
                and isinstance(u["refs_anzahl"], int) and u["refs_anzahl"] >= 1
                and isinstance(u["bytes_logisch"], int) and u["bytes_logisch"] >= 0
                and isinstance(u["instanz"], str)
                and re.match(r"^[0-9a-f]{16}$", u["key_id"]) is not None) and True
    except (KeyError, TypeError, ValueError):
        return False


def quittung_signieren(seed, daten):
    return b64u(signieren(seed, b"BBQ1\n" + kanonisch(daten)))


def quittung_pruefen(server_schluessel, quittung):
    """``server_schluessel``: list from ``/info``. True if signed by one of them."""
    try:
        daten, sig = quittung["daten"], b64u_dec(quittung["signatur"])
    except (KeyError, TypeError, ValueError):
        return False
    for s in server_schluessel or []:
        if s.get("key_id") == daten.get("key_id") and s.get("alg", "ed25519") == "ed25519":
            if pruefen(b64u_dec(s["pub"]), sig, b"BBQ1\n" + kanonisch(daten)):
                return True
    return False


def nachweis_pruefen(server_schluessel, nachweis, pdf=None):
    """Proof ``BBP1`` of a restore test in the Biricon Cloud (E11.4): signed
    by one of the server keys; with ``pdf`` (bytes) also the checksum of the
    report.  Returns 'gueltig', 'ungueltig' or 'pdf_abweichend'."""
    try:
        daten, sig = nachweis["daten"], b64u_dec(nachweis["signatur"])
    except (KeyError, TypeError, ValueError):
        return "ungueltig"
    gut = False
    for s in server_schluessel or []:
        try:
            if s.get("key_id") == daten.get("key_id") and s.get("alg", "ed25519") == "ed25519" \
                    and pruefen(b64u_dec(s["pub"]), sig, b"BBP1\n" + kanonisch(daten)):
                gut = True
        except (KeyError, TypeError, ValueError):
            continue
    if not gut:
        return "ungueltig"
    if pdf is not None and hashlib.sha256(pdf).hexdigest() != daten.get("pdf_sha256"):
        return "pdf_abweichend"
    return "gueltig"


# ---------------------------------------------------------------- refs

def refs_bytes(chunk_ids_hex):
    """Sorted, de-duplicated reference list as raw bytes."""
    return b"".join(sorted({bytes.fromhex(c) for c in chunk_ids_hex}))


def refs_ok(daten):
    """n x 32 bytes, strictly ascending."""
    if len(daten) % 32:
        return False
    vor = None
    for i in range(0, len(daten), 32):
        c = daten[i:i + 32]
        if vor is not None and c <= vor:
            return False
        vor = c
    return True


def refs_liste(daten):
    return [daten[i:i + 32].hex() for i in range(0, len(daten), 32)]


def refs_enthaelt(daten, chunk_hex):
    """Binary search in a reference list."""
    ziel = bytes.fromhex(chunk_hex)
    lo, hi = 0, len(daten) // 32
    while lo < hi:
        mi = (lo + hi) // 2
        c = daten[mi * 32:mi * 32 + 32]
        if c == ziel:
            return True
        if c < ziel:
            lo = mi + 1
        else:
            hi = mi
    return False
