# SPDX-License-Identifier: AGPL-3.0-or-later
"""Module distribution of the Biricon Backup centre: checks only. No Odoo import.

The centre offers signed archives of Biricon modules.  This file decides whether
a downloaded archive may be unpacked: SHA-256, Ed25519 signature against the
built-in release key, name rules, archive rules.  Nothing here installs,
updates or restarts anything, and nothing is ever unpacked into an addons path.
"""
import ast
import hashlib
import io
import os
import re
import shutil
import tarfile

from . import bb_proto as P

# ---- release key -----------------------------------------------------------
# Public half of the module release key (ed25519, base64url, 32 bytes).  The private half
# never leaves the owner's development host.  Outside test mode only this built-in key
# counts; the system parameter biricon_backup.modul_release_pub is honoured in test mode only.
RELEASE_PUB = "Iy7lcCBsvqrDYnRCvMmZ5adhPZD2VMmyTv81c2kLVEQ"
RELEASE_KEY_ID = "57f48f68d1ce12dd"

# Until 2.4.1 this was a closed list: nothing else was accepted.  New modules appear all the
# time, and every one of them needed a new version of this client on every instance first.
# Since 2.4.2 the name is free; what protects an instance is
#   * the Ed25519 signature of the release key (the private half is not on the centre),
#   * the centre offering a module only to instances it is assigned to,
#   * the administrator loading and installing by hand, and
#   * the rule that a name whose code already lives in a FOREIGN addons folder (Odoo itself,
#     OCA, anything that is neither in the managed folder nor a Biricon module) is refused - so a signed archive can never replace
#     "sale" or "base".  That rule needs the addons paths and is applied by the Odoo model;
#     GESPERRT is the same rule for callers without Odoo.
# The old list remains as the names that are accepted although their code lives in another
# addons folder (instances that got these modules by git before the distribution existed),
# and as the names always reported to the centre.
POSITIVLISTE = (
    "biricon_backup", "biricon_hardware_bridge", "biricon_hwb_lieferschein", "web_rbl", "web_rbl_feed",
    "qr_zubehoer", "helpdesk_mgmt_link_documents", "biricon_crash_report", "bmd_sync",
    "account_invoice_sepa_qr", "partner_archive_users", "web_app_company_icon", "website_page_cache",
    "document_number_prefix_year", "sale_product_set_layout", "qr_zubehoer_helpdesk",
    "account_statement_import_paypal_api", "account_statement_matcher", "snmp_monitoring")
GESPERRT = frozenset((
    "base", "web", "bus", "mail", "portal", "website", "account", "sale", "sale_management", "stock",
    "purchase", "crm", "project", "hr", "hr_timesheet", "mrp", "point_of_sale", "product", "contacts",
    "calendar", "payment", "auth_signup", "base_setup", "web_editor", "html_editor", "digest"))

MAX_ARCHIV = 50 * 1024 * 1024
MAX_ENTPACKT = 200 * 1024 * 1024
MAX_DATEIEN = 20000
RE_MODUL = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
RE_VERSION = re.compile(r"^[0-9]+(\.[0-9]+){1,5}$")
RE_PFADTEIL = re.compile(r"^[^\x00-\x1f\\]+$")


class ModulFehler(P.Endgueltig):
    """The archive or its proof is not acceptable. ``code`` says why."""


def release_schluessel(testmodus=False, parameter=None):
    """Raw public key (32 bytes) or ModulFehler. The parameter counts only in test mode."""
    text = (parameter or "").strip() if testmodus else ""
    text = text or RELEASE_PUB
    if not text:
        raise ModulFehler("no release key built in: module archives are refused", code="release_schluessel_fehlt")
    try:
        roh = P.b64u_dec(text)
    except Exception:  # noqa: BLE001
        raise ModulFehler("release key is not valid", code="release_schluessel_fehlt")
    if len(roh) != 32:
        raise ModulFehler("release key is not valid", code="release_schluessel_fehlt")
    return roh


def namen_ok(name, version=None, fremd=None):
    """Is this a module name (and version) the client may take from the centre?

    ``fremd``: optional callable name -> bool saying that the code of this name lives in an
    addons folder that is not managed here.  Such a name is refused.
    """
    if not (isinstance(name, str) and RE_MODUL.match(name)) or name in GESPERRT:
        return False
    if fremd is not None and name not in POSITIVLISTE and fremd(name):
        return False
    return version is None or bool(isinstance(version, str) and RE_VERSION.match(version))


def version_tuple(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return ()


def ohne_serie(v):
    """'19.0.2.4.0' -> (2, 4, 0); versions without series prefix stay as they are."""
    t = version_tuple(v)
    return t[2:] if len(t) >= 5 and t[0] >= 10 else t


def neuer(angebot, installiert):
    a, i = ohne_serie(angebot), ohne_serie(installiert)
    return bool(a) and a > i


# ---- proof -----------------------------------------------------------------

def sha256_pruefen(daten, erwartet):
    if not isinstance(erwartet, str) or hashlib.sha256(daten).hexdigest() != erwartet.lower():
        raise ModulFehler("SHA-256 of the archive does not match", code="sha256")


def signatur_pruefen(daten, signatur_b64, pub):
    """``signatur_b64``: base64 (standard or url-safe) of the 64 byte signature over the exact bytes."""
    if not signatur_b64:
        raise ModulFehler("signature missing", code="signatur_fehlt")
    try:
        s = signatur_b64.strip()
        sig = P.b64u_dec(s.replace("+", "-").replace("/", "_"))
    except Exception:  # noqa: BLE001
        raise ModulFehler("signature unreadable", code="signatur")
    if len(sig) != 64 or not P.pruefen(pub, sig, daten):
        raise ModulFehler("signature does not match the release key", code="signatur")


# ---- archive ---------------------------------------------------------------

def _manifest_lesen(text):
    try:
        d = ast.literal_eval(text.decode("utf-8"))
    except Exception:  # noqa: BLE001
        raise ModulFehler("manifest unreadable", code="archiv_manifest")
    if not isinstance(d, dict):
        raise ModulFehler("manifest unreadable", code="archiv_manifest")
    return d


def archiv_pruefen(daten, name, version):
    """Check a tar.gz in memory. Returns a summary {dateien, bytes, depends, manifest}.
    Rules: exactly one top folder <name>/, no .., no absolute path, only plain files and
    folders (no link, device, fifo), size limits, manifest version == version."""
    if len(daten) > MAX_ARCHIV:
        raise ModulFehler("archive too large", code="archiv_gross")
    if not namen_ok(name, version):
        raise ModulFehler("module name or version not allowed", code="modul_unbekannt")
    dateien = gesamt = 0
    manifest = None
    try:
        tf = tarfile.open(fileobj=io.BytesIO(daten), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError):
        raise ModulFehler("not a tar.gz archive", code="archiv_format")
    try:
        with tf:
            for m in tf:
                n = m.name
                if n.startswith("./"):
                    n = n[2:]
                if (not n or n.startswith("/") or "\x00" in n or not RE_PFADTEIL.match(n)
                        or ".." in n.split("/")):
                    raise ModulFehler("unsafe path in archive", code="archiv_pfad")
                teile = [t for t in n.split("/") if t]
                if teile[0] != name:
                    raise ModulFehler("archive must contain exactly the folder %s/" % name, code="archiv_pfad")
                if m.issym() or m.islnk():
                    raise ModulFehler("link in archive", code="archiv_link")
                if not (m.isfile() or m.isdir()):
                    raise ModulFehler("special file in archive", code="archiv_geraet")
                if m.isdir():
                    continue
                if len(teile) < 2:
                    raise ModulFehler("file outside the module folder", code="archiv_pfad")
                dateien += 1
                gesamt += m.size
                if dateien > MAX_DATEIEN or gesamt > MAX_ENTPACKT:
                    raise ModulFehler("archive too large when unpacked", code="archiv_gross")
                if n == "%s/__manifest__.py" % name:
                    if m.size > 1024 * 1024:
                        raise ModulFehler("manifest too large", code="archiv_manifest")
                    manifest = tf.extractfile(m).read()
    except (tarfile.TarError, OSError, EOFError):
        raise ModulFehler("archive damaged", code="archiv_format")
    if manifest is None:
        raise ModulFehler("manifest missing", code="archiv_manifest")
    mf = _manifest_lesen(manifest)
    if str(mf.get("version")) != version and ohne_serie(mf.get("version")) != ohne_serie(version):
        raise ModulFehler("manifest version %s differs from %s" % (mf.get("version"), version),
                          code="archiv_version")
    return {"dateien": dateien, "bytes": gesamt, "depends": list(mf.get("depends") or []),
            "manifest": mf}


def entpacken(daten, name, version, wurzel):
    """Unpack into <wurzel>/<name>-<version>/<name>/ (must not exist). File by file, no
    extractall, modes normalised (0644/0755, no setuid). Call archiv_pruefen first."""
    ziel = os.path.join(wurzel, "%s-%s" % (name, version))
    if os.path.lexists(ziel):
        raise ModulFehler("staging folder exists already", code="ziel_vorhanden")
    os.makedirs(wurzel, mode=0o700, exist_ok=True)
    os.makedirs(ziel, mode=0o755)
    try:
        with tarfile.open(fileobj=io.BytesIO(daten), mode="r:gz") as tf:
            for m in tf:
                n = m.name[2:] if m.name.startswith("./") else m.name
                voll = os.path.join(ziel, n)
                if os.path.commonpath([ziel, os.path.realpath(voll)]) != os.path.realpath(ziel):
                    raise ModulFehler("unsafe path in archive", code="archiv_pfad")
                if m.isdir():
                    os.makedirs(voll, mode=0o755, exist_ok=True)
                elif m.isfile():
                    os.makedirs(os.path.dirname(voll), mode=0o755, exist_ok=True)
                    quelle = tf.extractfile(m)
                    with open(voll, "xb") as f:
                        shutil.copyfileobj(quelle, f)
                    os.chmod(voll, 0o755 if m.mode & 0o100 else 0o644)
                else:
                    raise ModulFehler("special file in archive", code="archiv_geraet")
    except BaseException:
        shutil.rmtree(ziel, ignore_errors=True)
        raise
    return ziel


def ordner_summe(pfad):
    """(files, bytes) of a folder, links not followed."""
    n = b = 0
    for r, _d, fs in os.walk(pfad):
        for f in fs:
            try:
                st = os.lstat(os.path.join(r, f))
            except OSError:
                continue
            n += 1
            b += st.st_size
    return n, b


def ordner_vergleich(alt, neu):
    """Counts for the second confirmation: added / removed / changed files."""
    def karte(w):
        d = {}
        for r, _x, fs in os.walk(w):
            for f in fs:
                p = os.path.join(r, f)
                if f.endswith(".pyc") or "__pycache__" in p:
                    continue
                d[os.path.relpath(p, w)] = p
        return d

    def sha(p):
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for blk in iter(lambda: f.read(1 << 20), b""):
                h.update(blk)
        return h.hexdigest()
    a, n = karte(alt), karte(neu)
    geaendert = 0
    for k in set(a) & set(n):
        try:
            if os.path.islink(a[k]) or sha(a[k]) != sha(n[k]):
                geaendert += 1
        except OSError:
            geaendert += 1
    return {"neu": len(set(n) - set(a)), "entfernt": len(set(a) - set(n)), "geaendert": geaendert}
