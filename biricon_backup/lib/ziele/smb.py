# SPDX-License-Identifier: AGPL-3.0-or-later
"""SMB target (direct, without mounting). Needs the optional package
``smbprotocol``; without it the target type is cleanly unavailable
(``VORHANDEN`` is False). No Odoo import.

Recommended in most cases: mount the share and use the local target.  This
adapter speaks SMB 2/3 with signing (``smbprotocol`` has no SMB 1).  It was
written against the documented ``smbclient`` interface and is covered by
tests with a stand-in for that interface only - NOT against a real SMB
server (see the manual).
"""
import os
import threading
import time

from .. import bb_proto as P
from .base import Ziel, name_pruefen

try:
    import smbclient
    from smbprotocol import exceptions as smb_fehler
    VORHANDEN = True
except Exception:  # pragma: no cover - optional dependency
    smbclient = None
    smb_fehler = None
    VORHANDEN = False

MELDUNG = "SMB is not available: Python package 'smbprotocol' is not installed"


class SmbZiel(Ziel):
    art = "smb"

    def __init__(self, host, freigabe, pfad="", benutzer="", passwort="", port=445,
                 timeout=30, nur_anhaengen=False, modul=None):
        self.smb = modul or smbclient
        if self.smb is None:
            raise P.Endgueltig(MELDUNG, code="ziel_nicht_erreichbar")
        if not host or not freigabe:
            raise P.Endgueltig("SMB target needs a host and a share")
        self.host, self.port = host, int(port or 445)
        self.benutzer, self.passwort, self.timeout = benutzer, passwort, timeout
        self.nur_anhaengen = nur_anhaengen
        teile = [t for t in (pfad or "").replace("\\", "/").split("/") if t]
        if any(t in (".", "..") for t in teile):
            raise P.Endgueltig("invalid path on the share")
        self.wurzel = "\\\\%s\\%s" % (host, freigabe.strip("\\/")) + "".join("\\" + t for t in teile)
        self._sperre = threading.Lock()
        self._sitzung = False
        self._ordner = set()

    def faehigkeiten(self):
        f = super().faehigkeiten()
        f["nur_anhaengen"] = self.nur_anhaengen
        return f

    def _kw(self):
        return {"port": self.port}

    def _anmelden(self):
        with self._sperre:
            if not self._sitzung:
                try:
                    self.smb.register_session(
                        self.host, username=self.benutzer or None, password=self.passwort or None,
                        port=self.port, connection_timeout=self.timeout, require_signing=True)
                except Exception as e:
                    raise self._fehler(e, anmeldung=True)
                self._sitzung = True

    def _fehler(self, e, anmeldung=False):
        name = type(e).__name__
        if isinstance(e, P.BackupFehler):
            return e
        if name in ("LogonFailure", "AccessDenied", "SMBAuthenticationError", "PasswordExpired",
                    "AccountDisabled", "AccountLockedOut"):
            return P.Anmeldung("SMB login refused") if anmeldung or name != "AccessDenied" \
                else P.NichtErlaubt("no write access on the SMB share")
        if name in ("DiskFull", "QuotaExceeded") or getattr(e, "errno", None) == 28:
            return P.KeinPlatz("no space on the SMB share")
        if isinstance(e, (FileNotFoundError,)) or name in ("ObjectNameNotFound", "ObjectPathNotFound",
                                                           "NoSuchFile"):
            return P.NichtGefunden("object not found")
        if isinstance(e, (PermissionError,)):
            return P.NichtErlaubt("no write access on the SMB share")
        if isinstance(e, (OSError, ValueError)) or "Timeout" in name or "Connection" in name:
            with self._sperre:
                self._sitzung = False
            return P.Voruebergehend("SMB error: %s" % name)
        return P.Endgueltig("SMB error: %s" % name)

    def _pfad(self, name):
        return self.wurzel + "".join("\\" + t for t in name_pruefen(name).split("/"))

    def _tun(self, fn):
        self._anmelden()
        try:
            return fn()
        except Exception as e:      # noqa: B902 - mapped to our error classes
            raise self._fehler(e)

    def _mkdirs(self, ordner):
        if ordner not in self._ordner:
            self._tun(lambda: self.smb.makedirs(ordner, exist_ok=True, **self._kw()))
            self._ordner.add(ordner)

    def pruefen(self):
        self._mkdirs(self.wurzel + "\\tmp")
        testdatei = "tmp/schreibtest-%d-%s" % (os.getpid(), os.urandom(4).hex())
        self.put(testdatei, b"biricon-backup", ueberschreiben=True)
        self._tun(lambda: self.smb.remove(self._pfad(testdatei), **self._kw()))
        return {"frei_bytes": None}

    def put(self, name, daten, ueberschreiben=False):
        ziel = self._pfad(name)
        if not ueberschreiben and self.exists(name):
            return False
        self._mkdirs(ziel.rsplit("\\", 1)[0])
        self._mkdirs(self.wurzel + "\\tmp")
        tmp = "%s\\tmp\\%d-%s" % (self.wurzel, os.getpid(), os.urandom(8).hex())

        def schreiben():
            with self.smb.open_file(tmp, mode="wb", **self._kw()) as f:
                f.write(bytes(daten))
            self.smb.replace(tmp, ziel, **self._kw())
        try:
            self._tun(schreiben)
        except P.BackupFehler:
            try:
                self.smb.remove(tmp, **self._kw())
            except Exception:
                pass
            raise
        return True

    def get(self, name):
        def lesen():
            with self.smb.open_file(self._pfad(name), mode="rb", **self._kw()) as f:
                return f.read()
        try:
            return self._tun(lesen)
        except P.NichtGefunden:
            raise P.NichtGefunden("object not found: %s" % name)

    def exists(self, name):
        try:
            self._tun(lambda: self.smb.stat(self._pfad(name), **self._kw()))
            return True
        except P.NichtGefunden:
            return False

    def list(self, praefix):
        start = self.wurzel + "".join("\\" + t for t in praefix.split("/") if t)
        stapel = [start]
        while stapel:
            ordner = stapel.pop()
            try:
                eintraege = self._tun(lambda: sorted(self.smb.scandir(ordner, **self._kw()),
                                                     key=lambda e: e.name))
            except P.NichtGefunden:
                continue
            for e in eintraege:
                voll = ordner + "\\" + e.name
                if e.is_dir():
                    stapel.append(voll)
                else:
                    yield voll[len(self.wurzel) + 1:].replace("\\", "/"), e.stat().st_size

    def delete(self, name):
        if self.nur_anhaengen:
            raise P.NichtErlaubt("target is append-only")
        try:
            self._tun(lambda: self.smb.remove(self._pfad(name), **self._kw()))
        except P.NichtGefunden:
            pass

    def alter(self, name):
        try:
            st = self._tun(lambda: self.smb.stat(self._pfad(name), **self._kw()))
            return max(0.0, time.time() - st.st_mtime)
        except P.BackupFehler:
            return None

    def schliessen(self):
        with self._sperre:
            if self._sitzung:
                try:
                    self.smb.delete_session(self.host, port=self.port)
                except Exception:
                    pass
                self._sitzung = False
