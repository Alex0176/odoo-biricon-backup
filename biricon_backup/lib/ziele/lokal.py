# SPDX-License-Identifier: AGPL-3.0-or-later
"""Local path target (also every mounted NFS or SMB share). No Odoo import."""
import errno
import os
import shutil
import time

from .. import bb_proto as P
from .base import MARKER, Ziel, name_pruefen


def pfad_bedenken(pfad, data_dir=None, addons_pfade=()):
    """Reasons why ``pfad`` is a bad place for a repository.
    Returns a list of codes: 'unter_data_dir', 'unter_addons', 'gleiches_geraet'."""
    aus = []
    echt = os.path.realpath(pfad)

    def unter(a, b):
        b = os.path.realpath(b)
        return a == b or a.startswith(b.rstrip(os.sep) + os.sep)
    if data_dir and unter(echt, data_dir):
        aus.append("unter_data_dir")
    if any(unter(echt, a) for a in addons_pfade if a):
        aus.append("unter_addons")
    try:
        pruef = echt
        while not os.path.exists(pruef):
            pruef = os.path.dirname(pruef)
        if data_dir and os.path.exists(data_dir) and os.stat(pruef).st_dev == os.stat(data_dir).st_dev:
            aus.append("gleiches_geraet")
    except OSError:
        pass
    return aus


class LokalZiel(Ziel):
    art = "lokal"

    def __init__(self, pfad, fsync=True, nur_anhaengen=False):
        if not pfad or not os.path.isabs(pfad):
            raise P.Endgueltig("local target needs an absolute path")
        self.wurzel = os.path.abspath(pfad)
        self.fsync = fsync
        self.nur_anhaengen = nur_anhaengen
        self._ordner = set()

    def faehigkeiten(self):
        f = super().faehigkeiten()
        f["nur_anhaengen"] = self.nur_anhaengen
        return f

    def _pfad(self, name):
        return os.path.join(self.wurzel, *name_pruefen(name).split("/"))

    def _fehler(self, e):
        if e.errno in (errno.ENOSPC, errno.EDQUOT):
            return P.KeinPlatz(str(e))
        if e.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            return P.NichtErlaubt("no write access to the target path")
        if e.errno in (errno.ESTALE, errno.EIO, errno.ETIMEDOUT, errno.ENOTCONN, errno.EHOSTDOWN):
            return P.Voruebergehend(str(e))
        return P.Endgueltig(str(e))

    def pruefen(self):
        try:
            os.makedirs(os.path.join(self.wurzel, "tmp"), exist_ok=True)
            testdatei = os.path.join(self.wurzel, "tmp", "schreibtest-%d-%s" % (os.getpid(), os.urandom(4).hex()))
            with open(testdatei, "wb") as f:
                f.write(b"biricon-backup")
            os.unlink(testdatei)
            self._tmp_aufraeumen()
            return {"frei_bytes": shutil.disk_usage(self.wurzel).free}
        except OSError as e:
            raise self._fehler(e)

    def frei_bytes(self):
        try:
            return shutil.disk_usage(self.wurzel).free
        except OSError:
            return None

    def _tmp_aufraeumen(self, alter_s=86400):
        tmp = os.path.join(self.wurzel, "tmp")
        try:
            grenze = time.time() - alter_s
            for e in os.scandir(tmp):
                if e.is_file(follow_symlinks=False) and e.stat().st_mtime < grenze:
                    os.unlink(e.path)
        except OSError:
            pass

    def put(self, name, daten, ueberschreiben=False):
        ziel = self._pfad(name)
        if not ueberschreiben and os.path.exists(ziel):
            return False
        ordner = os.path.dirname(ziel)
        tmpdir = os.path.join(self.wurzel, "tmp")
        try:
            for o in (ordner, tmpdir):
                if o not in self._ordner:
                    os.makedirs(o, exist_ok=True)
                    self._ordner.add(o)
            tmp = os.path.join(tmpdir, "%d-%s" % (os.getpid(), os.urandom(8).hex()))
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            try:
                mv = memoryview(daten)
                while mv:
                    n = os.write(fd, mv)
                    mv = mv[n:]
                if self.fsync:
                    os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, ziel)
            if self.fsync:
                try:                    # a directory cannot be opened on Windows
                    dfd = os.open(ordner, os.O_RDONLY)
                except OSError:
                    dfd = None
                if dfd is not None:
                    try:
                        os.fsync(dfd)
                    except OSError:
                        pass
                    finally:
                        os.close(dfd)
            return True
        except OSError as e:
            try:
                os.unlink(tmp)
            except (OSError, UnboundLocalError):
                pass
            raise self._fehler(e)

    def get(self, name):
        try:
            with open(self._pfad(name), "rb") as f:
                return f.read()
        except FileNotFoundError:
            raise P.NichtGefunden("object not found: %s" % name)
        except OSError as e:
            raise self._fehler(e)

    def exists(self, name):
        return os.path.isfile(self._pfad(name))

    def list(self, praefix):
        start = os.path.join(self.wurzel, *[t for t in praefix.split("/") if t])
        if os.path.isfile(start):
            yield praefix, os.path.getsize(start)
            return
        stapel = [start]
        while stapel:
            ordner = stapel.pop()
            try:
                eintraege = sorted(os.scandir(ordner), key=lambda e: e.name)
            except FileNotFoundError:
                continue
            except OSError as e:
                raise self._fehler(e)
            for e in eintraege:
                if e.is_dir(follow_symlinks=False):
                    stapel.append(e.path)
                elif e.is_file(follow_symlinks=False):
                    rel = os.path.relpath(e.path, self.wurzel).replace(os.sep, "/")
                    yield rel, e.stat().st_size

    def delete(self, name):
        if self.nur_anhaengen:
            raise P.NichtErlaubt("target is append-only")
        try:
            os.unlink(self._pfad(name))
        except FileNotFoundError:
            pass
        except OSError as e:
            raise self._fehler(e)

    def alter(self, name):
        try:
            return max(0.0, time.time() - os.stat(self._pfad(name)).st_mtime)
        except OSError:
            return None

    def marker_vorhanden(self):
        return os.path.isfile(os.path.join(self.wurzel, MARKER))
