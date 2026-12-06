# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keys and the chunk blob of Biricon Backup. No Odoo import.

Only standard building blocks: AES-256-GCM, HKDF-SHA256, scrypt (all from
``cryptography``), HMAC-SHA256 and zlib from the standard library.
"""
import hashlib
import hmac
import os
import uuid
import zlib

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from . import bb_proto as P

MAGIC = b"BBC1"
ALG_ROH, ALG_ZLIB, ALG_ZSTD = 0, 1, 2
BLOB_MIN = 65
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
SCRYPT_N, SCRYPT_R, SCRYPT_P = 131072, 8, 1

try:  # optional
    import zstandard as _zstd
except Exception:  # pragma: no cover - not installed on most systems
    _zstd = None


class SchluesselFehler(P.Endgueltig):
    code = "schluessel_fehlt"


class BlobFehler(P.Endgueltig):
    code = "pruefung_fehlgeschlagen"


def _hkdf(schluessel, salz, info):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salz, info=info).derive(schluessel)


def repo_bytes(repo_id):
    return uuid.UUID(repo_id).bytes


class Schluessel:
    """Derived keys of one repository."""

    def __init__(self, mk, repo_id):
        if len(mk) != 32:
            raise SchluesselFehler("master key must be 32 bytes")
        self.repo_id = repo_id
        salz = repo_bytes(repo_id)
        self.k_enc = _hkdf(mk, salz, b"biricon-backup/v1/enc")
        self.k_id = _hkdf(mk, salz, b"biricon-backup/v1/id")
        self.k_nonce = _hkdf(mk, salz, b"biricon-backup/v1/nonce")
        self._aes = AESGCM(self.k_enc)
        self.fingerabdruck = hashlib.sha256(b"biricon-backup/v1/fp" + self.k_id).hexdigest()[:16]

    # -- chunk blob

    def chunk_id(self, klartext):
        return hmac.new(self.k_id, klartext, hashlib.sha256).hexdigest()

    def blob(self, klartext, kompression="zlib", chunk_id=None):
        """Returns (chunk_id, blob)."""
        cid = chunk_id or self.chunk_id(klartext)
        alg, nutzlast = ALG_ROH, klartext
        if kompression == "zlib" and klartext:
            z = zlib.compress(klartext, 6)
            if len(z) < len(klartext):
                alg, nutzlast = ALG_ZLIB, z
        elif kompression == "zstd" and klartext and _zstd is not None:
            z = _zstd.ZstdCompressor(level=3).compress(klartext)
            if len(z) < len(klartext):
                alg, nutzlast = ALG_ZSTD, z
        algb = bytes([alg])
        nonce = hmac.new(self.k_nonce, algb + nutzlast, hashlib.sha256).digest()[:12]
        kopf = MAGIC + algb
        chiffrat = self._aes.encrypt(nonce, bytes(nutzlast), kopf + bytes.fromhex(cid))
        innen = kopf + nonce + chiffrat
        return cid, innen + hashlib.sha256(innen).digest()

    def oeffnen(self, cid, blob):
        """Outer checksum, decrypt with AAD, decompress, recompute the name."""
        aussen_pruefen(blob)
        alg = blob[4]
        try:
            nutzlast = self._aes.decrypt(blob[5:17], blob[17:-32], blob[:5] + bytes.fromhex(cid))
        except InvalidTag:
            raise BlobFehler("chunk %s: authentication failed" % cid[:12])
        if alg == ALG_ROH:
            klartext = nutzlast
        elif alg == ALG_ZLIB:
            try:
                klartext = zlib.decompress(nutzlast)
            except zlib.error:
                raise BlobFehler("chunk %s: zlib" % cid[:12])
        elif alg == ALG_ZSTD:
            if _zstd is None:
                raise BlobFehler("chunk %s: zstandard not installed" % cid[:12])
            klartext = _zstd.ZstdDecompressor().decompress(nutzlast)
        else:
            raise BlobFehler("chunk %s: unknown algorithm" % cid[:12])
        if not hmac.compare_digest(self.chunk_id(klartext), cid):
            raise BlobFehler("chunk %s: name mismatch" % cid[:12])
        return klartext

    def passt(self, cid, blob):
        """Whether this key is the one the blob was written with (the blob
        itself must be undamaged: its outer checksum is checked first)."""
        aussen_pruefen(blob)
        try:
            self._aes.decrypt(blob[5:17], blob[17:-32], blob[:5] + bytes.fromhex(cid))
        except InvalidTag:
            return False
        return True


def aussen_pruefen(blob):
    """What every target and the server can check without a key."""
    if len(blob) < BLOB_MIN or blob[:4] != MAGIC or blob[4] not in (0, 1, 2):
        raise BlobFehler("chunk blob malformed")
    if hashlib.sha256(blob[:-32]).digest() != bytes(blob[-32:]):
        raise BlobFehler("chunk blob: outer checksum")


def aussen_ok(blob):
    try:
        aussen_pruefen(blob)
        return True
    except BlobFehler:
        return False


def zstd_vorhanden():
    return _zstd is not None


# ---------------------------------------------------------------- recovery key

def _b32(daten, bits_links):
    wert = int.from_bytes(daten, "big") << bits_links
    n = (len(daten) * 8 + bits_links) // 5
    return "".join(CROCKFORD[(wert >> (5 * (n - 1 - i))) & 31] for i in range(n))


def _b32_dec(text, n_bytes, bits_links):
    wert = 0
    for z in text:
        wert = (wert << 5) | CROCKFORD.index(z)
    if wert & ((1 << bits_links) - 1):
        raise ValueError("padding")
    return (wert >> bits_links).to_bytes(n_bytes, "big")


def normalisieren(text):
    t = "".join(z for z in text.upper() if z.isalnum())
    return t.replace("O", "0").replace("I", "1").replace("L", "1")


def wk_text(schluessel):
    """32 bytes -> 11 groups of 5 Crockford characters with 2 check bytes."""
    pruef = hashlib.sha256(b"biricon-backup/v1/rk" + schluessel).digest()[:2]
    t = _b32(schluessel + pruef, 3)
    return "-".join(t[i:i + 5] for i in range(0, 55, 5))


def wk_bytes(text):
    t = normalisieren(text)
    if len(t) != 55 or any(z not in CROCKFORD for z in t):
        raise SchluesselFehler("recovery key: wrong length or characters")
    try:
        roh = _b32_dec(t, 34, 3)
    except ValueError:
        raise SchluesselFehler("recovery key: malformed")
    schluessel, pruef = roh[:32], roh[32:]
    if hashlib.sha256(b"biricon-backup/v1/rk" + schluessel).digest()[:2] != pruef:
        raise SchluesselFehler("recovery key: check characters do not match (typo?)")
    return schluessel


def wk_neu():
    return os.urandom(32)


def wcode_text(roh12):
    """Restore code of the cloud portal (form only, V13)."""
    pruef = hashlib.sha256(b"biricon-backup/v1/wc" + roh12).digest()[:1]
    return _b32(roh12 + pruef, 1)


def wcode_normal(text):
    return normalisieren(text)


# ---------------------------------------------------------------- key slots

def _aad(repo_id):
    return b"BBK1" + repo_bytes(repo_id)


def fach_wiederherstellung(mk, repo_id, wk, salz=None, nonce=None):
    salz = salz or os.urandom(16)
    nonce = nonce or os.urandom(12)
    kk = _hkdf(wk, salz, b"biricon-backup/v1/slot")
    return {"v": 1, "art": "wiederherstellung", "kdf": "hkdf-sha256",
            "salt": P.b64u(salz), "nonce": P.b64u(nonce),
            "wrapped": P.b64u(AESGCM(kk).encrypt(nonce, mk, _aad(repo_id)))}


def fach_passphrase(mk, repo_id, passphrase, salz=None, nonce=None, n=SCRYPT_N):
    salz = salz or os.urandom(16)
    nonce = nonce or os.urandom(12)
    kk = Scrypt(salt=salz, length=32, n=n, r=SCRYPT_R, p=SCRYPT_P).derive(passphrase.encode("utf-8"))
    return {"v": 1, "art": "passphrase", "kdf": "scrypt", "salt": P.b64u(salz),
            "n": n, "r": SCRYPT_R, "p": SCRYPT_P, "nonce": P.b64u(nonce),
            "wrapped": P.b64u(AESGCM(kk).encrypt(nonce, mk, _aad(repo_id)))}


def fach_oeffnen(fach, repo_id, geheimnis):
    """``geheimnis``: recovery key (32 bytes) or passphrase (str). Returns MK."""
    try:
        salz, nonce = P.b64u_dec(fach["salt"]), P.b64u_dec(fach["nonce"])
        wrapped = P.b64u_dec(fach["wrapped"])
        if fach.get("kdf") == "hkdf-sha256":
            if not isinstance(geheimnis, (bytes, bytearray)):
                geheimnis = wk_bytes(geheimnis)
            kk = _hkdf(bytes(geheimnis), salz, b"biricon-backup/v1/slot")
        elif fach.get("kdf") == "scrypt":
            n, r, p = int(fach["n"]), int(fach["r"]), int(fach["p"])
            if n > 2 ** 20 or r > 16 or p > 4:
                raise SchluesselFehler("key slot: scrypt parameters out of range")
            if isinstance(geheimnis, (bytes, bytearray)):
                geheimnis = bytes(geheimnis).decode("utf-8")
            kk = Scrypt(salt=salz, length=32, n=n, r=r, p=p).derive(geheimnis.encode("utf-8"))
        else:
            raise SchluesselFehler("key slot: unknown kdf")
        return AESGCM(kk).decrypt(nonce, wrapped, _aad(repo_id))
    except InvalidTag:
        raise SchluesselFehler("key slot: wrong key or passphrase")
    except (KeyError, TypeError, ValueError) as e:
        if isinstance(e, SchluesselFehler):
            raise
        raise SchluesselFehler("key slot: malformed")


# ---------------------------------------------------------------- key files

def datei_schreiben_geheim(pfad, daten, ersetzen=False):
    """Write a secret file with mode 0600; O_EXCL unless ``ersetzen``."""
    os.makedirs(os.path.dirname(pfad), mode=0o700, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if ersetzen else os.O_EXCL)
    fd = os.open(pfad, flags, 0o600)
    try:
        os.write(fd, daten)
        os.fsync(fd)
    finally:
        os.close(fd)


def datei_lesen_geheim(pfad):
    try:
        with open(pfad, "rb") as f:
            return f.read()
    except OSError:
        raise SchluesselFehler("key file missing: %s" % os.path.basename(pfad))


def mk_aus_text(text, was="repository key"):
    """The repository key as it stands in the key file: 64 hexadecimal characters."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("ascii", "replace")
    try:
        mk = bytes.fromhex("".join(text.split()))
    except ValueError:
        raise SchluesselFehler("%s malformed" % was)
    if len(mk) != 32:
        raise SchluesselFehler("%s malformed" % was)
    return mk


def mk_datei_lesen(pfad):
    return mk_aus_text(datei_lesen_geheim(pfad), "key file")


def geheim_verschluesseln(schluessel32, klartext):
    """Small secrets at rest (target passwords): nonce | AES-GCM."""
    nonce = os.urandom(12)
    return P.b64u(nonce + AESGCM(schluessel32).encrypt(nonce, klartext.encode("utf-8"), b"BBG1"))


def geheim_entschluesseln(schluessel32, text):
    roh = P.b64u_dec(text)
    try:
        return AESGCM(schluessel32).decrypt(roh[:12], roh[12:], b"BBG1").decode("utf-8")
    except InvalidTag:
        raise SchluesselFehler("stored secret cannot be decrypted")


# ---------------------------------------------------------------- sealing for the test runner (E11.2)

def testschluessel_versiegeln(klartext, runner_pub, repo_id, esk=None, nonce=None):
    """Seal a recovery key for the public X25519 key of the restore test
    runner of the Biricon Cloud (format ``BBT1``).  Neither the cloud server
    nor its storage can open the seal; it is bound to one repository.
    ``esk`` / ``nonce`` are fixed only by the test vector."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    k = klartext.encode("utf-8") if isinstance(klartext, str) else bytes(klartext)
    if not 1 <= len(k) <= 1024 or len(runner_pub) != 32:
        raise SchluesselFehler("nothing to seal or invalid runner key")
    geheim = X25519PrivateKey.from_private_bytes(esk) if esk else X25519PrivateKey.generate()
    epk = geheim.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    gemeinsam = geheim.exchange(X25519PublicKey.from_public_bytes(bytes(runner_pub)))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=epk + bytes(runner_pub),
               info=b"biricon-backup/v1/testschluessel").derive(gemeinsam)
    kid = hashlib.sha256(bytes(runner_pub)).hexdigest()[:16]
    aad = b"BBT1\n" + P.kanonisch({"repo": repo_id, "runner_key_id": kid, "v": 1})
    nonce = nonce or os.urandom(12)
    return {"v": 1, "alg": "x25519-hkdf-sha256-aes256gcm", "runner_key_id": kid, "epk": P.b64u(epk),
            "nonce": P.b64u(nonce), "ct": P.b64u(AESGCM(key).encrypt(nonce, k, aad))}
