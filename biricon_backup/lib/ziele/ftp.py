# SPDX-License-Identifier: AGPL-3.0-or-later
"""FTP / FTPS target (``ftplib`` of the standard library). No Odoo import.

FTPS (explicit TLS, certificate verified) is the default; plain FTP needs
the explicit switch ``tls=False``: the stored objects are encrypted either
way, the login is not.  Objects are written to ``tmp/`` and renamed
(``RNFR``/``RNTO``), so a reader never sees half an object.
"""
import calendar
import ftplib
import io
import os
import posixpath
import ssl
import threading
import time

from .. import bb_proto as P
from .base import Ziel, name_pruefen


class _FtpTls(ftplib.FTP_TLS):
    """FTP_TLS that reuses the TLS session of the control connection for the
    data connections (many servers demand that)."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host,
                                            session=getattr(self.sock, "session", None))
        return conn, size


class FtpZiel(Ziel):
    art = "ftp"

    def __init__(self, host, pfad, benutzer="", passwort="", port=21, tls=True, timeout=30,
                 ca_datei=None, nur_anhaengen=False):
        if not host:
            raise P.Endgueltig("FTP target needs a host")
        if not pfad or not pfad.startswith("/"):
            raise P.Endgueltig("FTP target needs an absolute remote path")
        self.host, self.port = host, int(port or 21)
        self.benutzer, self.passwort = benutzer or "anonymous", passwort or ""
        self.tls, self.timeout, self.ca_datei = bool(tls), timeout, ca_datei
        self.wurzel = pfad.rstrip("/") or "/"
        self.nur_anhaengen = nur_anhaengen
        self._lokal = threading.local()
        self._alle, self._sperre = [], threading.Lock()
        self._ordner = set()
        self._mlsd = None       # None unknown, True/False after the first try

    def faehigkeiten(self):
        f = super().faehigkeiten()
        f.update(nur_anhaengen=self.nur_anhaengen, stapel_exists=True)
        return f

    # -- connection per thread

    def _verbinden(self):
        try:
            if self.tls:
                kontext = ssl.create_default_context(cafile=self.ca_datei or None)
                f = _FtpTls(context=kontext, timeout=self.timeout)
            else:
                f = ftplib.FTP(timeout=self.timeout)
            f.connect(self.host, self.port)
            f.login(self.benutzer, self.passwort)
            if self.tls:
                f.prot_p()
            f.voidcmd("TYPE I")
        except ssl.SSLCertVerificationError:
            raise P.Endgueltig("TLS certificate of the FTP server could not be verified",
                               code="ziel_nicht_erreichbar")
        except ftplib.error_perm as e:
            if str(e)[:3] in ("530", "331", "332", "534", "431"):
                raise P.Anmeldung("FTP login refused")
            raise P.Endgueltig("FTP server refused the connection: %s" % str(e)[:3],
                               code="ziel_nicht_erreichbar")
        except ftplib.all_errors as e:
            raise P.Voruebergehend("FTP server not reachable: %s" % type(e).__name__)
        with self._sperre:
            self._alle.append(f)
        return f

    def _ftp(self):
        f = getattr(self._lokal, "f", None)
        if f is None:
            f = self._lokal.f = self._verbinden()
        return f

    def _weg(self):
        f, self._lokal.f = getattr(self._lokal, "f", None), None
        if f is not None:
            try:
                f.close()
            except Exception:
                pass

    def _tun(self, fn):
        """Run ``fn(ftp)`` and map the errors. A dead connection is dropped,
        the caller's retry loop (``wiederholen``) opens a new one."""
        f = self._ftp()
        try:
            return fn(f)
        except ftplib.error_perm as e:
            code = str(e)[:3]
            if code in ("530", "532"):
                self._weg()
                raise P.Anmeldung("FTP login refused")
            if code == "552":
                raise P.KeinPlatz("FTP server: storage allocation exceeded")
            raise _Perm(code, str(e)[:120])
        except ftplib.error_temp as e:
            code = str(e)[:3]
            if code == "452":
                raise P.KeinPlatz("FTP server: insufficient storage space")
            if code in ("421", "425", "426"):
                self._weg()
            raise P.Voruebergehend("FTP temporary error %s" % code)
        except (OSError, EOFError, ftplib.Error) as e:
            self._weg()
            raise P.Voruebergehend("FTP connection error: %s" % type(e).__name__)

    def _pfad(self, name):
        return posixpath.join(self.wurzel, name_pruefen(name))

    def _mkdirs(self, ordner):
        if ordner in self._ordner:
            return
        teile, pfad = [t for t in ordner.split("/") if t], ""
        for t in teile:
            pfad += "/" + t
            if pfad in self._ordner:
                continue

            def anlegen(f, p=pfad):
                try:
                    f.mkd(p)
                except ftplib.error_perm:
                    pass                # exists already (or is refused: STOR will tell)
            self._tun(anlegen)
            self._ordner.add(pfad)
        self._ordner.add(ordner)

    # -- interface

    def pruefen(self):
        self._mkdirs(posixpath.join(self.wurzel, "tmp"))
        testdatei = "tmp/schreibtest-%d-%s" % (os.getpid(), os.urandom(4).hex())
        self.put(testdatei, b"biricon-backup", ueberschreiben=True)
        if self.get(testdatei) != b"biricon-backup":
            raise P.Endgueltig("FTP server returned different content (ASCII mode?)")
        self._tun(lambda f: f.delete(self._pfad(testdatei)))
        return {"frei_bytes": None}

    def put(self, name, daten, ueberschreiben=False):
        ziel = self._pfad(name)
        if not ueberschreiben and self.exists(name):
            return False
        self._mkdirs(posixpath.dirname(ziel))
        self._mkdirs(posixpath.join(self.wurzel, "tmp"))
        tmp = posixpath.join(self.wurzel, "tmp", "%d-%s" % (os.getpid(), os.urandom(8).hex()))
        try:
            self._tun(lambda f: f.storbinary("STOR " + tmp, io.BytesIO(bytes(daten)), 65536))
            try:
                self._tun(lambda f: f.rename(tmp, ziel))
            except _Perm:
                if not ueberschreiben:
                    raise
                # some servers do not rename over an existing file
                self._tun(lambda f: f.delete(ziel))
                self._tun(lambda f: f.rename(tmp, ziel))
        except _Perm as e:
            self._aufraeumen(tmp)
            if e.ftp_code == "550":
                raise P.NichtErlaubt("FTP server refused to write (550)")
            raise P.Endgueltig("FTP server refused to write (%s)" % e.ftp_code)
        except P.BackupFehler:
            self._aufraeumen(tmp)
            raise
        return True

    def _aufraeumen(self, tmp):
        try:
            self._tun(lambda f: f.delete(tmp))
        except (P.BackupFehler, _Perm):
            pass

    def get(self, name):
        puffer = io.BytesIO()
        try:
            self._tun(lambda f: f.retrbinary("RETR " + self._pfad(name), puffer.write, 65536))
        except _Perm:
            raise P.NichtGefunden("object not found: %s" % name)
        return puffer.getvalue()

    def exists(self, name):
        try:
            return self._tun(lambda f: f.size(self._pfad(name))) is not None
        except _Perm:
            return False

    def _ordner_inhalt(self, ordner):
        """{name: (is_dir, size)} of one remote folder; {} if it does not exist."""
        if self._mlsd is not False:
            try:
                aus = {}
                for n, fakten in self._tun(lambda f: list(f.mlsd(ordner, ["type", "size"]))):
                    if fakten.get("type") in ("cdir", "pdir") or n in (".", ".."):
                        continue
                    aus[n] = (fakten.get("type") == "dir", int(fakten.get("size") or 0))
                self._mlsd = True
                return aus
            except _Perm as e:
                if e.ftp_code not in ("500", "502", "504"):
                    return {}           # 550: the folder does not exist
                self._mlsd = False      # the server has no MLSD
        try:
            namen = self._tun(lambda f: f.nlst(ordner))
        except _Perm:
            return {}
        aus = {}
        for n in namen:
            kurz = posixpath.basename(n.rstrip("/"))
            if kurz in ("", ".", ".."):
                continue
            try:
                g = self._tun(lambda f, p=posixpath.join(ordner, kurz): f.size(p))
                aus[kurz] = (False, int(g or 0))
            except _Perm:
                aus[kurz] = (True, 0)
        return aus

    def exists_many(self, namen):
        """One listing per folder instead of one request per object."""
        je_ordner = {}
        for n in namen:
            je_ordner.setdefault(posixpath.dirname(self._pfad(n)), []).append(n)
        da = set()
        for ordner, liste in je_ordner.items():
            if len(liste) < 3:
                da.update(n for n in liste if self.exists(n))
                continue
            inhalt = self._ordner_inhalt(ordner)
            da.update(n for n in liste if posixpath.basename(n) in inhalt
                      and not inhalt[posixpath.basename(n)][0])
        return da

    def list(self, praefix):
        start = posixpath.join(self.wurzel, *[t for t in praefix.split("/") if t])
        stapel = [start]
        while stapel:
            ordner = stapel.pop()
            for n, (ist_ordner, groesse) in sorted(self._ordner_inhalt(ordner).items()):
                voll = posixpath.join(ordner, n)
                if ist_ordner:
                    stapel.append(voll)
                else:
                    yield posixpath.relpath(voll, self.wurzel), groesse

    def delete(self, name):
        if self.nur_anhaengen:
            raise P.NichtErlaubt("target is append-only")
        try:
            self._tun(lambda f: f.delete(self._pfad(name)))
        except _Perm:
            pass

    def alter(self, name):
        try:
            antwort = self._tun(lambda f: f.sendcmd("MDTM " + self._pfad(name)))
            t = calendar.timegm(time.strptime(antwort[4:18], "%Y%m%d%H%M%S"))
            return max(0.0, time.time() - t)
        except (_Perm, P.BackupFehler, ValueError):
            return None

    def marker_vorhanden(self):
        return self.exists("BIRICON-BACKUP")

    def schliessen(self):
        with self._sperre:
            alle, self._alle = self._alle, []
        for f in alle:
            try:
                f.quit()
            except Exception:
                try:
                    f.close()
                except Exception:
                    pass
        self._lokal = threading.local()


class _Perm(P.Endgueltig):
    """A 5xx answer whose meaning depends on the call."""
    code = "rechte"

    def __init__(self, ftp_code, text=""):
        super().__init__("FTP server answered %s" % ftp_code)
        self.ftp_code = ftp_code
