# SPDX-License-Identifier: AGPL-3.0-or-later
"""SFTP target. Needs the optional package ``paramiko``; without it the
target type is cleanly unavailable (``VORHANDEN`` is False). No Odoo import.

The host key is pinned: the fingerprint shown during setup is stored and
compared on every connection; an unknown or changed key is never accepted.
"""
import base64
import hashlib
import io
import os
import posixpath
import stat
import threading
import time

from .. import bb_proto as P
from .base import Ziel, name_pruefen

try:
    import paramiko
    VORHANDEN = True
except Exception:  # pragma: no cover - optional dependency
    paramiko = None
    VORHANDEN = False


def fingerabdruck(schluessel_bytes):
    """OpenSSH style ``SHA256:...`` fingerprint of a raw host key blob."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(schluessel_bytes).digest()).decode().rstrip("=")


def host_schluessel_holen(host, port=22, timeout=10):
    """Fetch the host key fingerprint for display during setup."""
    if not VORHANDEN:
        raise P.Endgueltig("paramiko is not installed", code="ziel_nicht_erreichbar")
    try:
        t = paramiko.Transport((host, int(port)))
        try:
            t.start_client(timeout=timeout)
            k = t.get_remote_server_key()
            return k.get_name(), fingerabdruck(k.asbytes())
        finally:
            t.close()
    except (OSError, paramiko.SSHException) as e:
        raise P.Voruebergehend("SFTP host not reachable: %s" % type(e).__name__)


class SftpZiel(Ziel):
    art = "sftp"

    def __init__(self, host, pfad, benutzer, passwort=None, schluessel_pem=None,
                 host_key=None, port=22, timeout=30):
        if not VORHANDEN:
            raise P.Endgueltig("SFTP is not available: Python package 'paramiko' is not installed",
                               code="ziel_nicht_erreichbar")
        if not host_key:
            raise P.Endgueltig("SFTP target needs the pinned host key fingerprint")
        if not pfad or not pfad.startswith("/"):
            raise P.Endgueltig("SFTP target needs an absolute remote path")
        self.host, self.port, self.benutzer = host, int(port or 22), benutzer
        self.passwort, self.schluessel_pem = passwort, schluessel_pem
        self.host_key, self.wurzel, self.timeout = host_key.strip(), pfad.rstrip("/") or "/", timeout
        self._lokal = threading.local()
        self._alle, self._sperre = [], threading.Lock()
        self._ordner = set()

    # -- connection per thread

    def _verbinden(self):
        try:
            t = paramiko.Transport((self.host, self.port))
            t.start_client(timeout=self.timeout)
            k = t.get_remote_server_key()
            if fingerabdruck(k.asbytes()) != self.host_key:
                t.close()
                raise P.Anmeldung("SFTP host key changed or unknown; connection refused")
            if self.schluessel_pem:
                pk = None
                for klasse in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
                    try:
                        pk = klasse.from_private_key(io.StringIO(self.schluessel_pem))
                        break
                    except paramiko.SSHException:
                        continue
                if pk is None:
                    raise P.Anmeldung("SFTP private key cannot be read")
                t.auth_publickey(self.benutzer, pk)
            else:
                t.auth_password(self.benutzer, self.passwort or "")
            sftp = paramiko.SFTPClient.from_transport(t)
            sftp.get_channel().settimeout(self.timeout)
            with self._sperre:
                self._alle.append((t, sftp))
            return sftp
        except paramiko.AuthenticationException:
            raise P.Anmeldung("SFTP login refused")
        except (OSError, paramiko.SSHException, EOFError) as e:
            raise P.Voruebergehend("SFTP connection failed: %s" % type(e).__name__)

    def _sftp(self):
        s = getattr(self._lokal, "sftp", None)
        if s is None:
            s = self._lokal.sftp = self._verbinden()
        return s

    def _ruf(self, fn):
        try:
            return fn(self._sftp())
        except FileNotFoundError:
            raise
        except PermissionError:
            raise P.NichtErlaubt("SFTP: permission denied")
        except (OSError, paramiko.SSHException, EOFError) as e:
            self._lokal.sftp = None
            raise P.Voruebergehend("SFTP error: %s" % type(e).__name__)

    def _pfad(self, name):
        return posixpath.join(self.wurzel, name_pruefen(name))

    def _mkdirs(self, sftp, ordner):
        if ordner in self._ordner:
            return
        teile, p = [], ordner
        while p and p != "/":
            try:
                sftp.stat(p)
                break
            except FileNotFoundError:
                teile.append(p)
                p = posixpath.dirname(p)
        for t in reversed(teile):
            try:
                sftp.mkdir(t)
            except OSError:
                sftp.stat(t)    # created by another thread
        self._ordner.add(ordner)

    # -- interface

    def pruefen(self):
        def tun(s):
            self._mkdirs(s, posixpath.join(self.wurzel, "tmp"))
            testdatei = posixpath.join(self.wurzel, "tmp", "schreibtest-%s" % os.urandom(4).hex())
            with s.open(testdatei, "wb") as f:
                f.write(b"biricon-backup")
            s.remove(testdatei)
            return {"frei_bytes": None}     # SFTP has no portable free-space call
        return self._ruf(tun)

    def put(self, name, daten, ueberschreiben=False):
        ziel = self._pfad(name)

        def tun(s):
            if not ueberschreiben:
                try:
                    s.stat(ziel)
                    return False
                except FileNotFoundError:
                    pass
            self._mkdirs(s, posixpath.dirname(ziel))
            self._mkdirs(s, posixpath.join(self.wurzel, "tmp"))
            tmp = posixpath.join(self.wurzel, "tmp", "%d-%s" % (os.getpid(), os.urandom(8).hex()))
            with s.open(tmp, "wb") as f:
                f.set_pipelined(True)
                f.write(daten)
            try:
                s.posix_rename(tmp, ziel)
            except (OSError, paramiko.SSHException):
                try:
                    s.rename(tmp, ziel)
                except OSError:
                    s.remove(ziel)
                    s.rename(tmp, ziel)
            return True
        return self._ruf(tun)

    def get(self, name):
        def tun(s):
            with s.open(self._pfad(name), "rb") as f:
                f.prefetch()
                return f.read()
        try:
            return self._ruf(tun)
        except FileNotFoundError:
            raise P.NichtGefunden("object not found: %s" % name)

    def exists(self, name):
        def tun(s):
            try:
                return stat.S_ISREG(s.stat(self._pfad(name)).st_mode)
            except FileNotFoundError:
                return False
        return self._ruf(tun)

    def exists_many(self, namen):
        """One directory listing per parent folder instead of one stat per name."""
        je_ordner = {}
        for n in namen:
            je_ordner.setdefault(posixpath.dirname(self._pfad(n)), []).append(n)
        da = set()
        for ordner, liste in je_ordner.items():
            def tun(s, ordner=ordner):
                try:
                    return set(s.listdir(ordner))
                except FileNotFoundError:
                    return set()
            vorhanden = self._ruf(tun)
            da.update(n for n in liste if posixpath.basename(n) in vorhanden)
        return da

    def list(self, praefix):
        start = posixpath.join(self.wurzel, *[t for t in praefix.split("/") if t])
        stapel = [start]
        while stapel:
            ordner = stapel.pop()

            def tun(s, ordner=ordner):
                try:
                    return s.listdir_attr(ordner)
                except FileNotFoundError:
                    return []
            for a in sorted(self._ruf(tun), key=lambda a: a.filename):
                voll = posixpath.join(ordner, a.filename)
                if stat.S_ISDIR(a.st_mode):
                    stapel.append(voll)
                elif stat.S_ISREG(a.st_mode):
                    yield posixpath.relpath(voll, self.wurzel), a.st_size

    def delete(self, name):
        def tun(s):
            try:
                s.remove(self._pfad(name))
            except FileNotFoundError:
                pass
        self._ruf(tun)

    def alter(self, name):
        def tun(s):
            try:
                return max(0.0, time.time() - s.stat(self._pfad(name)).st_mtime)
            except FileNotFoundError:
                return None
        return self._ruf(tun)

    def schliessen(self):
        with self._sperre:
            for t, s in self._alle:
                try:
                    s.close()
                    t.close()
                except Exception:
                    pass
            self._alle = []
