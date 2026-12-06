#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""biricon-restore - Biricon Backup as ONE program, without a Python installation.

This is the entry of the programs built with PyInstaller (see
``biricon-restore.spec`` and ``.github/workflows/build-restore.yml``).  It is
``bbackup`` plus two commands of its own:

  biricon-restore server ...    restore of a whole server onto an EMPTY Linux
                                machine: runs restore_server.sh, which is part
                                of the program (Linux only; same options as
                                the script, see ``biricon-restore server --help``)
  biricon-restore selftest      check the cryptography of this program with
                                the test vectors of docs/FORMAT.md
  biricon-restore list | restore | verify | key | ...   exactly like bbackup

Without PyInstaller the same code runs as ``python3 packaging/biricon_restore.py``.
"""
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile

GEFROREN = bool(getattr(sys, "frozen", False))
HIER = os.path.dirname(os.path.abspath(__file__))
if not GEFROREN:
    # lib/ and cli/ as top level packages, like in bbackup.pyz and in the built program
    sys.path.insert(0, os.path.join(os.path.dirname(HIER), "biricon_backup"))

PROG = "biricon-restore"
SKRIPT = "restore_server.sh"
BBACKUP_SERVER_AKTIONEN = ("plan", "dateien", "pruefung")       # 'server <these>' is bbackup itself
WINDOWS = os.name == "nt"

HILFE = """%(prog)s %(version)s - Biricon Backup as one program

  %(prog)s server --ziel TARGET ... [--dry-run]
        restore a whole Odoo server onto an EMPTY Debian/Ubuntu machine, as root
        (Linux only; all options: %(prog)s server --help)
  %(prog)s selftest
        check the cryptography of this program against the published test vectors

Everything else is bbackup:
"""


def umgebung_bereinigen(env, gefroren=None):
    """The start code of a one-file program points the library path at its
    own unpacked libraries.  Programs started from here (bash, apt, psql,
    pg_restore, git ...) must not load those: give them the path that was set
    before, or none."""
    gefroren = GEFROREN if gefroren is None else gefroren
    if gefroren and not WINDOWS:
        for name in ("LD_LIBRARY_PATH", "LIBPATH"):
            vorher = env.pop(name + "_ORIG", None)
            if vorher is not None:
                env[name] = vorher
            else:
                env.pop(name, None)
    return env


def skript_quelle():
    """restore_server.sh: inside the program, or in the module next to this checkout."""
    if GEFROREN:
        return os.path.join(getattr(sys, "_MEIPASS", HIER), SKRIPT)
    return os.path.join(os.path.dirname(HIER), "biricon_backup", "tools", SKRIPT)


def eigener_aufruf():
    """How this very program is started: a list of words."""
    if GEFROREN:
        return [os.path.abspath(sys.executable)]
    return [sys.executable, os.path.abspath(__file__)]


def bbackup_befehl(ordner, aufruf=None):
    """The value of BBACKUP_BEFEHL for restore_server.sh.  The script splits
    it at blanks; if a path holds one, a small starter in the private folder
    stands in for it."""
    aufruf = aufruf or eigener_aufruf()
    if not any(z.isspace() or z in "'\"\\$`*?[" for wort in aufruf for z in wort):
        return " ".join(aufruf)
    starter = os.path.join(ordner, "bbackup")
    if any(z.isspace() for z in starter):
        raise RuntimeError("the temporary folder %s holds a blank: set TMPDIR to another folder" % ordner)
    with open(starter, "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\nexec %s \"$@\"\n" % " ".join(shlex.quote(w) for w in aufruf))
    os.chmod(starter, 0o700)
    return "/bin/sh " + starter         # also works where the folder is mounted noexec


def skript_auspacken(ordner):
    """Copy restore_server.sh into the private folder (0700)."""
    ziel = os.path.join(ordner, SKRIPT)
    with open(skript_quelle(), "rb") as q, open(ziel, "wb") as z:
        shutil.copyfileobj(q, z)
    os.chmod(ziel, 0o700)
    return ziel


def server(argumente, ausgabe=None):
    """``biricon-restore server ...``: unpack restore_server.sh into a private
    temporary folder and run it with bash; every bbackup call of the script
    comes back to this program (BBACKUP_BEFEHL)."""
    ausgabe = ausgabe or sys.stderr
    if WINDOWS:
        print("%s: 'server' restores a whole Odoo server and runs only under Linux "
              "(Debian 12/13, Ubuntu 22.04/24.04). On Windows use 'list', 'restore', 'verify' "
              "and 'key' to get at the data." % PROG, file=ausgabe)
        return 2
    bash = shutil.which("bash")
    if not bash:
        print("%s: 'server' needs bash, which was not found on this machine" % PROG, file=ausgabe)
        return 2
    ordner = tempfile.mkdtemp(prefix="biricon-restore-")
    kind = None
    alte = {}

    def weitergeben(nummer, _rahmen):
        if kind is not None and kind.poll() is None:
            kind.send_signal(nummer)

    try:
        os.chmod(ordner, 0o700)
        umgebung = umgebung_bereinigen(dict(os.environ))
        try:
            umgebung["BBACKUP_BEFEHL"] = bbackup_befehl(ordner)
        except RuntimeError as e:
            print("%s: %s" % (PROG, e), file=ausgabe)
            return 2
        skript = skript_auspacken(ordner)
        for nummer in (signal.SIGTERM, signal.SIGHUP):
            alte[nummer] = signal.signal(nummer, weitergeben)
        kind = subprocess.Popen([bash, skript] + list(argumente), env=umgebung)
        while True:
            try:
                return kind.wait()
            except KeyboardInterrupt:       # Ctrl-C reaches the script as well: wait for its end
                continue
    finally:
        for nummer, alt in alte.items():
            signal.signal(nummer, alt)
        shutil.rmtree(ordner, ignore_errors=True)


# ---------------------------------------------------------------- self test

REPO_V = "0f8fad5b-d9cb-469f-a165-70867728950e"
BLOB_V = (
    "42424331008c7aa2a63dbac45494dee97f4e5aec512b7cf0c07622a5681d30db5ee7ed41b296de7738f62c0cc4f8c277"
    "f8f5a5dc738ab1f62d26a395273658e86f7af5cb3868aebe70988143ba911444f3825c3689fd146a2d925632ae5a6539"
    "7d48e725c9480d0946edbbb0b82edef7e299c46a3fbc6cbe6c16b76ae7262ee43eeca5ad974d44e03556995d05397ab7"
    "7855340e62")
BLOB_LEER_V = ("424243310080d07718c8fa425b902bed08c0511041bf7d6884402625c613ce84a9ad303fc7cc5dbd310a5043"
               "50275be1f0a20f647846ce83eab73d3405315a5dee")


def _vektoren():
    """The test vectors of docs/FORMAT.md, section 6: (name, function that
    raises AssertionError)."""
    from lib import bb_crypto as C
    from lib import bb_proto as P
    mk = bytes(range(0x20, 0x40))
    wk = bytes(range(0x40, 0x60))
    salz, nonce = bytes(range(16)), bytes(range(100, 112))
    klar = b"Biricon Backup Testvektor 1\n" * 3

    def gleich(ist, soll):
        if ist != soll:
            raise AssertionError("got %r, expected %r" % (ist, soll))

    def ableitung():
        s = C.Schluessel(mk, REPO_V)
        gleich(s.k_enc.hex(), "42576b6bd89e7381741870f4687e31fd250d0c4e2f6f37191f04369aebb63ad3")
        gleich(s.k_id.hex(), "be00778cc54e905b7600afb55fa6212894d2d14d7162df4e81ec9db1aaafa214")
        gleich(s.k_nonce.hex(), "4433d96a6f08a8915f05ea8474ad97359e3de283efd38f3de7adb1ff9f5a36fd")

    def blob():
        s = C.Schluessel(mk, REPO_V)
        cid, b = s.blob(klar, "keine")
        gleich(cid, "4dc65af3d36cc1eb5c5c0fb12079d0797d67ae5514e462e5ab3a23c96a0d02d8")
        gleich(b.hex(), BLOB_V)
        gleich(s.oeffnen(cid, bytes.fromhex(BLOB_V)), klar)
        cid, b = s.blob(b"", "keine")
        gleich(cid, "4adb639fb7ec6591d8c31fd4834381b0982a72ff4dbe660e1e43b6a7d47d7363")
        gleich(b.hex(), BLOB_LEER_V)

    def falscher_schluessel():
        s = C.Schluessel(mk, REPO_V)
        fremd = C.Schluessel(bytes(32), REPO_V)
        cid = "4dc65af3d36cc1eb5c5c0fb12079d0797d67ae5514e462e5ab3a23c96a0d02d8"
        gleich(s.passt(cid, bytes.fromhex(BLOB_V)), True)
        gleich(fremd.passt(cid, bytes.fromhex(BLOB_V)), False)
        kaputt = bytearray(bytes.fromhex(BLOB_V))
        kaputt[40] ^= 1
        try:
            s.oeffnen(cid, bytes(kaputt))
        except C.BlobFehler:
            return
        raise AssertionError("a changed blob was accepted")

    def kompression():
        s = C.Schluessel(mk, REPO_V)
        daten = b"compressible " * 4000
        cid, b = s.blob(daten, "zlib")
        gleich(b[4], C.ALG_ZLIB)
        gleich(s.oeffnen(cid, b), daten)

    def wiederherstellungsschluessel():
        text = "810M4-GT48N-34EJ2-9995M-RKAE9-X852M-JKAHA-NCNTR-B5D5P-Q2XBS-FTPHG"
        gleich(C.wk_text(wk), text)
        gleich(C.wk_bytes(text.lower().replace("-", " ")), wk)
        fach = C.fach_wiederherstellung(mk, REPO_V, wk, salz, nonce)
        gleich(fach["wrapped"], "DpXGAeHFLILRFx6OtTCuvCCL_nqv-SVC-iIQuLmnS0aglqD268dcCFNpXA0pfynB")
        gleich(C.fach_oeffnen(fach, REPO_V, text), mk)

    def passphrase():
        fach = C.fach_passphrase(mk, REPO_V, "Korrekt Pferd Batterie Heftklammer", salz, nonce)
        gleich(fach["wrapped"], "dRuXE-9lsQK5fQxAFMu9Ow-7GdrdBH1vRI8ijQEQml1M-60Rh2utf0RTcHdBY8gY")
        gleich(C.fach_oeffnen(fach, REPO_V, "Korrekt Pferd Batterie Heftklammer"), mk)
        try:
            C.fach_oeffnen(fach, REPO_V, "falsch")
        except C.SchluesselFehler:
            return
        raise AssertionError("a wrong passphrase was accepted")

    def repository_schluessel():
        gleich(C.mk_aus_text(mk.hex() + "\n"), mk)
        for unsinn in ("", "zz", mk.hex()[:-2]):
            try:
                C.mk_aus_text(unsinn)
            except C.SchluesselFehler:
                continue
            raise AssertionError("a malformed repository key was accepted")

    def instanzschluessel():
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        pub = Ed25519PrivateKey.from_private_bytes(bytes(range(32))).public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        gleich(P.b64u(pub), "A6EHv_POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg")

    def code():
        gleich(C.wcode_text(bytes(range(200, 212))), "S34WNJYCSQ7CZM6HTB9RP")

    return [("key derivation (HKDF-SHA256)", ableitung), ("chunk blob (AES-256-GCM)", blob),
            ("wrong key and changed blob are refused", falscher_schluessel),
            ("compression (zlib)", kompression),
            ("recovery key and its key slot", wiederherstellungsschluessel),
            ("passphrase slot (scrypt)", passphrase), ("repository key (hex)", repository_schluessel),
            ("instance key (Ed25519)", instanzschluessel), ("restore code", code)]


def _zusaetze():
    """Optional parts: (name, available)."""
    from lib import bb_crypto as C
    from lib.ziele import sftp, smb
    return [("zstd compression (zstandard)", C.zstd_vorhanden()), ("SFTP targets (paramiko)", sftp.VORHANDEN),
            ("SMB targets (smbprotocol)", smb.VORHANDEN)]


def selbsttest(argumente=(), ausgabe=None):
    """``biricon-restore selftest [--vollstaendig]``: exit code 0 if every
    vector matches (with --vollstaendig: and every optional part is there)."""
    ausgabe = ausgabe or sys.stdout
    unbekannt = [a for a in argumente if a != "--vollstaendig"]
    if unbekannt:
        print("%s selftest: unknown option %s (only --vollstaendig)" % (PROG, unbekannt[0]), file=sys.stderr)
        return 64
    fehler = 0
    for name, pruefung in _vektoren():
        try:
            pruefung()
            print("ok      %s" % name, file=ausgabe)
        except Exception as e:      # noqa: BLE001 - every failure is a failed vector
            fehler += 1
            print("FAILED  %s: %s" % (name, e), file=ausgabe)
    for name, da in _zusaetze():
        print("%s %s" % ("ok     " if da else "missing", name), file=ausgabe)
        if not da and "--vollstaendig" in argumente:
            fehler += 1
    print("%s: %s" % (PROG, "self test passed" if not fehler else "SELF TEST FAILED (%d)" % fehler),
          file=ausgabe)
    return 1 if fehler else 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    umgebung_bereinigen(os.environ)         # for psql, pg_restore ... started by bbackup
    if argv[:1] == ["server"] and not (len(argv) > 1 and argv[1] in BBACKUP_SERVER_AKTIONEN):
        return server(argv[1:])
    if argv[:1] == ["selftest"]:
        return selbsttest(argv[1:])
    from cli import bbackup
    from lib import bb_proto as P
    if not argv or argv[0] in ("-h", "--help"):
        sys.stdout.write(HILFE % {"prog": PROG, "version": P.VERSION})
        sys.stdout.flush()
        argv = ["--help"]
    return bbackup.main(argv, prog=PROG)


if __name__ == "__main__":
    sys.exit(main())
