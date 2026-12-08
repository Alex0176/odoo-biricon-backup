# SPDX-License-Identifier: AGPL-3.0-or-later
"""One run of Biricon Backup as its own operating system process.

Reads a job (dict / JSON file), writes a status file every 5 s (atomically
replaced) and a result file at the end.  Never imports Odoo, never opens an
ORM connection.  Implements the non-blocking rules: lowest CPU and I/O
priority, memory limit, no start during module updates, guard against
sessions waiting for our locks, pause under load, maximum duration.
"""
import json
import os
import platform
import re
import socket
import threading
import time
import traceback

from . import bb_crypto as C
from . import bb_proto as P
from . import bb_quelle as Q
from . import bb_repo as R
from . import bb_sys as S
from .ziele.base import Drossel

GRENZEN = {
    "max_stunden": 6, "bandbreite_kib_s": 0, "leserate_mib_s": 0,
    "pause_last": None, "pause_mem_mb": 800, "max_pause_min": 20,
    "ddl_wartezeit_s": 20, "speicher_mb": 1536, "upload_threads": 2,
    "reserve_prozent": 10, "reserve_mb": 2048, "lock_wait_s": 10,
    "waechter_s": 5, "last_s": 10, "stapel_mb": 24, "versuche": 8,
    "bandbreite_profil": None, "zeitzone": None,
}


def ortszeit(zeitzone=None, jetzt=None):
    """(ISO weekday 1..7, minutes since midnight) in the given IANA time zone.
    Falls back to UTC if the zone is unknown or no time zone data exists."""
    import datetime
    t = datetime.datetime.fromtimestamp(time.time() if jetzt is None else jetzt,
                                        datetime.timezone.utc)
    if zeitzone and zeitzone != "UTC":
        try:
            import zoneinfo
            t = t.astimezone(zoneinfo.ZoneInfo(zeitzone))
        except Exception:
            pass
    return t.isoweekday(), t.hour * 60 + t.minute


def _minuten(text):
    h, _d, m = str(text).partition(":")
    return int(h) * 60 + int(m or 0)


def profil_wert(profil, zeitzone=None, jetzt=None, feld="kib_s"):
    """Value of the first window of a bandwidth profile that covers the local
    time; (False, None) if none does.  Entries: {"von": "HH:MM", "bis":
    "HH:MM", "tage": [1..7] (optional), <feld>: number or None}.  ``bis`` is
    exclusive, "24:00" is allowed, ``von`` > ``bis`` runs over midnight and
    belongs to the day of ``von``."""
    if not profil:
        return False, None
    tag, minute = ortszeit(zeitzone, jetzt)
    for e in profil:
        try:
            von, bis = _minuten(e.get("von", "00:00")), _minuten(e.get("bis", "24:00"))
        except (ValueError, AttributeError):
            continue
        tage = e.get("tage") or (1, 2, 3, 4, 5, 6, 7)
        gestern = 7 if tag == 1 else tag - 1
        if von < bis:
            trifft = tag in tage and von <= minute < bis
        elif von > bis:
            trifft = (tag in tage and minute >= von) or (gestern in tage and minute < bis)
        else:
            trifft = tag in tage
        if trifft:
            return True, e.get(feld)
    return False, None


def profil_lesen(text):
    """Parse the plan field: one window per line, ``HH:MM-HH:MM <KiB/s>``,
    optionally followed by week days ``1-5`` or ``6,7``. Raises ValueError."""
    aus = []
    for nr, zeile in enumerate((text or "").splitlines(), 1):
        zeile = zeile.split("#", 1)[0].strip()
        if not zeile:
            continue
        m = re.match(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s+(\d+)(?:\s+([1-7,\-\s]+))?$", zeile)
        if not m:
            raise ValueError(nr)
        h1, m1, h2, m2 = (int(m.group(i)) for i in (1, 2, 3, 4))
        if h1 > 24 or h2 > 24 or m1 > 59 or m2 > 59 or h1 * 60 + m1 > 1440 or h2 * 60 + m2 > 1440:
            raise ValueError(nr)
        e = {"von": "%02d:%02d" % (h1, m1), "bis": "%02d:%02d" % (h2, m2), "kib_s": int(m.group(5))}
        if m.group(6):
            tage = set()
            for teil in m.group(6).replace(" ", "").split(","):
                a, _d, b = teil.partition("-")
                if not a:
                    raise ValueError(nr)
                tage.update(range(int(a), int(b or a) + 1))
            e["tage"] = sorted(tage)
        aus.append(e)
    return aus


# ---------------------------------------------------------------- helpers

def json_schreiben(pfad, obj):
    """Atomic replace, mode 0600."""
    tmp = "%s.%d.tmp" % (pfad, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, pfad)


def json_lesen(pfad, vorgabe=None):
    try:
        with open(pfad, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return vorgabe


pid_lebt = S.pid_lebt


def bereinigen(zeile):
    """A log line fit for the report: no paths, at most 200 characters."""
    zeile = re.sub(r"(?<![A-Za-z0-9:])/[^\s'\":,;]+", "<pfad>", str(zeile))
    zeile = re.sub(r"[\r\n\t]+", " ", zeile)
    return zeile[:200]


prioritaet_senken = S.prioritaet_senken


def rss_max_mb():
    try:
        import resource
        return (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                + resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss) // 1024
    except Exception:
        return 0


def ziel_oeffnen(z, zweck="sichern", instanz_seed=None, warten=time.sleep, abbruch=None, versuche=8):
    """Build a target from the job description."""
    art = z.get("art")
    if art == "lokal":
        from .ziele.lokal import LokalZiel
        return LokalZiel(z["pfad"], nur_anhaengen=bool(z.get("nur_anhaengen")))
    if art == "sftp":
        from .ziele import sftp
        geheim = os.environ.get("BBACKUP_ZIEL_GEHEIMNIS") or None
        return sftp.SftpZiel(z["host"], z["pfad"], z.get("benutzer") or "", port=z.get("port") or 22,
                             passwort=None if z.get("mit_schluessel") else geheim,
                             schluessel_pem=geheim if z.get("mit_schluessel") else None,
                             host_key=z.get("host_key"))
    if art == "ftp":
        from .ziele.ftp import FtpZiel
        return FtpZiel(z["host"], z["pfad"], z.get("benutzer") or "",
                       os.environ.get("BBACKUP_ZIEL_GEHEIMNIS") or "", port=z.get("port") or 21,
                       tls=z.get("tls", True), ca_datei=z.get("ca_datei"),
                       nur_anhaengen=bool(z.get("nur_anhaengen")))
    if art == "smb":
        from .ziele.smb import SmbZiel
        return SmbZiel(z["host"], z.get("freigabe") or "", z.get("pfad") or "", z.get("benutzer") or "",
                       os.environ.get("BBACKUP_ZIEL_GEHEIMNIS") or "", port=z.get("port") or 445,
                       nur_anhaengen=bool(z.get("nur_anhaengen")))
    if art == "cloud":
        from .ziele.cloud import CloudClient, CloudZiel
        if z.get("token"):      # a read token issued already: read only, one repository
            if not P.RE_UUID.match(str(z.get("repo_id") or "")):
                raise P.Endgueltig("a read token needs the repository id")
            info = CloudClient(z["url"], warten=warten).info()
            return CloudZiel(z["url"], z["repo_id"], token=z["token"], zweck="lesen", warten=warten,
                             standort=z.get("standort"), daten_url=info.get("daten_url"), info=info)
        if z.get("code"):       # restore code from the portal: read only
            c = CloudClient(z["url"], warten=warten)
            info = c.info()
            s = c.wiederherstellung_sitzung(C.wcode_normal(z["code"]), z.get("standort"))
            repos = [r["repo_id"] for r in s.get("repos") or []]
            repo_id = z.get("repo_id") or (repos[0] if len(repos) == 1 else None)
            if repo_id not in repos:
                raise P.Endgueltig("the restore code covers these repositories: %s; choose one"
                                   % ", ".join(repos))
            z["repo_id"] = repo_id
            return CloudZiel(z["url"], repo_id, token=s["token"], zweck="lesen", warten=warten,
                             standort=z.get("standort"), daten_url=s.get("daten_url"), info=info)
        c = CloudClient(z["url"], seed=instanz_seed, instanz_id=z.get("instanz_id"),
                        server_id=z.get("server_id"), warten=warten, versuche=versuche)
        c.info()
        return CloudZiel(z["url"], z["repo_id"], client=c, zweck=zweck, warten=warten,
                         abbruch=abbruch, versuche=versuche,
                         standort=z.get("standort") if zweck == "lesen" else None).oeffnen()
    raise P.Endgueltig("unknown target type: %s" % art)


class Sperre:
    """Lock file with PID (O_EXCL); a lock of a dead process is taken over."""

    def __init__(self, pfad):
        self.pfad, self.haben = pfad, False

    def nehmen(self):
        os.makedirs(os.path.dirname(self.pfad), mode=0o700, exist_ok=True)
        for _versuch in (0, 1):
            try:
                fd = os.open(self.pfad, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                self.haben = True
                return True
            except FileExistsError:
                try:
                    with open(self.pfad) as f:
                        pid = int(f.read().strip() or 0)
                except (OSError, ValueError):
                    pid = 0
                if pid_lebt(pid) and pid != os.getpid():
                    return False
                try:
                    os.unlink(self.pfad)
                except OSError:
                    return False
        return False

    def lassen(self):
        if self.haben:
            try:
                os.unlink(self.pfad)
            except OSError:
                pass
            self.haben = False


# ---------------------------------------------------------------- the run

class Lauf:

    def __init__(self, job):
        self.job = job
        self.lauf_id = job.get("lauf_id") or P.neue_uuid()
        self.art = job.get("art") or "differenz"
        self.g = dict(GRENZEN)
        self.g.update({k: v for k, v in (job.get("grenzen") or {}).items() if v is not None})
        if self.g["pause_last"] is None:
            self.g["pause_last"] = 0.8 * (os.cpu_count() or 1)
        self.zustand = job.get("zustand_dir") or os.path.join(
            os.path.expanduser("~"), ".biricon_backup", job.get("db") or "standard")
        os.makedirs(os.path.join(self.zustand, "jobs"), mode=0o700, exist_ok=True)
        self.status_datei = job.get("status_datei") or os.path.join(
            self.zustand, "jobs", self.lauf_id + ".status.json")
        self.ergebnis_datei = job.get("ergebnis_datei") or os.path.join(
            self.zustand, "jobs", self.lauf_id + ".ergebnis.json")
        self.stopp_datei = job.get("stopp_datei") or os.path.join(
            self.zustand, "jobs", self.lauf_id + ".stop")
        self.pause_datei = os.path.join(self.zustand, "pause")
        self.beginn = time.time()
        self.mono0 = time.monotonic()
        self.phase, self.fortschritt = "vorbereitung", 0
        self.bytes_total = self.bytes_done = 0
        self.log = []
        self.warnungen = {}
        self.abbruch_code = None
        self.pause = threading.Event()
        self.pause_s = 0.0
        self._ende = threading.Event()
        self._haupt = threading.current_thread()
        self.sitzung = self.dump = self.schreiber = self.ziel = self.drossel = None
        # the name of our pg_dump is fixed with the run, long before pg_dump exists: the guard
        # must always know whom it must not count as a foreign session
        self.dump_name = "bbackup-dump-%s" % self.lauf_id[:8]
        self.prio = {}
        self.bericht_extra = {}
        self._swap = []
        self._phasen = []
        self._status_sperre = threading.Lock()

    # -- logging and status

    def melde(self, text):
        self.log.append("%s %s" % (time.strftime("%H:%M:%S", time.gmtime()), text))
        if len(self.log) > 400:
            del self.log[100:200]

    def warnung(self, code, anzahl=1):
        if anzahl:
            self.warnungen[code] = self.warnungen.get(code, 0) + anzahl

    def status_schreiben(self):
        w = self.schreiber
        with self._status_sperre:
            try:
                json_schreiben(self.status_datei, {
                    "lauf_id": self.lauf_id, "pid": os.getpid(), "phase": self.phase,
                    "fortschritt": int(self.fortschritt), "heartbeat": int(time.time()),
                    "bytes_done": w.bytes_logisch if w else self.bytes_done,
                    "bytes_total": self.bytes_total,
                    "bytes_neu": w.bytes_neu if w else 0, "chunks_neu": w.chunks_neu if w else 0,
                    "pause": self.pause.is_set(), "pause_s": int(self.pause_s),
                    "prio": self.prio, "art": self.art})
            except OSError:
                pass

    def phase_setzen(self, phase, fortschritt):
        self.phase, self.fortschritt = phase, fortschritt
        self._phasen.append((phase, time.monotonic()))
        self.melde("phase %s" % phase)
        self.status_schreiben()

    def phasen_zeiten(self, ende=None):
        """[{"phase", "s"}]: how long every phase took (a phase entered twice
        is listed twice)."""
        ende = time.monotonic() if ende is None else ende
        marken = [("vorbereitung", self.mono0)] + self._phasen + [(None, ende)]
        return [{"phase": p, "s": round(max(0.0, marken[i + 1][1] - t), 1)}
                for i, (p, t) in enumerate(marken[:-1])]

    # -- guards

    def takt(self):
        """Called from every read loop. Raises on abort, sleeps while paused."""
        if self.abbruch_code:
            raise P.Abbruch("run aborted: %s" % self.abbruch_code, code=self.abbruch_code)
        if self.pause.is_set() and threading.current_thread() is self._haupt:
            start = time.monotonic()
            self.melde("pause (load)")
            while self.pause.is_set():
                if self.abbruch_code:
                    raise P.Abbruch("run aborted: %s" % self.abbruch_code, code=self.abbruch_code)
                time.sleep(0.5)
                if self.pause_s + (time.monotonic() - start) > self.g["max_pause_min"] * 60:
                    self.pause_s += time.monotonic() - start
                    raise P.Abbruch("paused for too long under load", code="last_zu_hoch")
            self.pause_s += time.monotonic() - start
            self.melde("resume")

    def abbrechen(self, code):
        if not self.abbruch_code:
            self.abbruch_code = code
            self.melde("abort: %s" % code)
        d = self.dump
        if d is not None:
            d.beenden(code)

    def last_zu_hoch(self):
        """Reason for a pause or None."""
        if os.path.exists(self.pause_datei):
            return "pause_datei"
        if Q.last_1min() > float(self.g["pause_last"]):
            return "last"
        frei, swap = Q.speicher_info()
        if frei is not None and self.g["pause_mem_mb"] and frei < int(self.g["pause_mem_mb"]):
            return "speicher"
        if swap is not None:
            jetzt = time.monotonic()
            self._swap = [(t, s) for t, s in self._swap if jetzt - t <= 60] + [(jetzt, swap)]
            if swap - self._swap[0][1] > 128:      # swap grew by >128 MiB within a minute
                return "swap"
        return None

    def _waechter(self):
        n = 0
        ddl_seit = None
        while not self._ende.wait(1.0):
            n += 1
            try:
                if os.path.exists(self.stopp_datei):
                    self.abbrechen("abgebrochen_benutzer")
                if time.monotonic() - self.mono0 > float(self.g["max_stunden"]) * 3600:
                    self.abbrechen("zeit_ueberschritten")
                if n % max(1, int(self.g["last_s"])) == 0 or (self.pause.is_set() and n % 2 == 0):
                    grund = self.last_zu_hoch()
                    if grund and not self.pause.is_set():
                        self.pause.set()
                    elif not grund and self.pause.is_set():
                        self.pause.clear()
                s = self.sitzung
                if s is not None and getattr(s, "snapshot_id", None) \
                        and n % max(1, int(self.g["waechter_s"])) == 0 and not self.abbruch_code:
                    try:
                        wartet = s.wartende([self.dump_name])
                    except P.BackupFehler:
                        wartet = 0
                    if wartet:
                        ddl_seit = ddl_seit or time.monotonic()
                    else:
                        ddl_seit = None
                    if wartet >= int(self.g["ddl_wartezeit_s"]) or (
                            ddl_seit and time.monotonic() - ddl_seit >= int(self.g["ddl_wartezeit_s"])):
                        self.melde("a session waits for our lock since %d s" % wartet)
                        self.abbrechen("ddl_wartet")
                        self._sitzung_schliessen()      # frees the locks of the snapshot session
                if n % 10 == 0 and self.drossel is not None:
                    self.drossel.setzen(self.drossel_rate())
                if n % 30 == 0:
                    self._reserve_pruefen()
                if n % 5 == 0:
                    self.status_schreiben()
            except Exception as e:      # the guard must never die silently
                self.melde("guard error: %s" % type(e).__name__)

    def drossel_rate(self, jetzt=None):
        """Upload limit in bytes per second that applies right now: the
        minimum of the plan (fixed limit or the window of its profile, in the
        time zone of the plan) and of the server (session and its profile)."""
        g = self.g
        eigen = int(g["bandbreite_kib_s"] or 0) * 1024
        trifft, wert = profil_wert(g.get("bandbreite_profil"), g.get("zeitzone"), jetzt)
        if trifft:
            eigen = int(wert or 0) * 1024
        z = self.ziel
        server = int(getattr(z, "drossel_server", 0) or 0)
        profil = getattr(z, "drossel_profil", None)
        if profil:
            trifft, wert = profil_wert(profil, getattr(z, "drossel_zeitzone", None), jetzt,
                                       "bytes_je_sekunde")
            server = int(wert or 0) if trifft else 0
        werte = [x for x in (eigen, server) if x > 0]
        return min(werte) if werte else 0

    def _reserve_pruefen(self):
        z = self.ziel
        frei = getattr(z, "frei_bytes", lambda: None)() if z is not None else None
        if frei is None or z.art != "lokal":
            return
        try:
            import shutil
            gesamt = shutil.disk_usage(z.wurzel).total
        except OSError:
            return
        if frei < int(self.g["reserve_mb"]) * 1024 * 1024 or \
                frei * 100 < gesamt * float(self.g["reserve_prozent"]):
            self.melde("free space below the reserve")
            self.abbrechen("kein_platz_ziel")

    def _sitzung_schliessen(self):
        s, self.sitzung = self.sitzung, None
        if s is not None:
            s.schliessen()

    # -- main

    def ausfuehren(self):
        """Run the job. Returns the result dict (also written to the result file)."""
        erg = {"lauf_id": self.lauf_id, "art": self.art, "status": "fehler", "code": "intern",
               "snapshot": None, "stand": None, "quittung": None, "pid": os.getpid()}
        sperre = Sperre(os.path.join(self.zustand, "plan-%s.lock" % (self.job.get("plan_id") or "x")))
        laeuft = os.path.join(self.zustand, "laeuft")
        waechter = threading.Thread(target=self._waechter, name="bb-waechter", daemon=True)
        try:
            if not self.job.get("ohne_prio"):
                self.prio = prioritaet_senken(self.g.get("speicher_mb"))
            self.prio["variante"] = os.environ.get("BBACKUP_VARIANTE") or "popen"
            self.status_schreiben()
            if not sperre.nehmen():
                raise P.Abbruch("another run of this plan is active", code="intern", gesperrt=True)
            try:
                with open(laeuft, "w") as f:
                    f.write(str(os.getpid()))
            except OSError:
                pass
            waechter.start()
            if self.art in ("voll", "differenz"):
                self._sichern(erg)
            elif self.art == "pruefung":
                self._pruefen(erg)
            elif self.art == "restore":
                from . import bb_restore
                bb_restore.lauf_wiederherstellen(self, erg)
            elif self.art in ("pitr_basis", "pitr_wal"):
                from . import bb_pitr
                bb_pitr.lauf_pitr(self, erg)
            elif self.art == "prune":
                self._aufraeumen(erg)
            else:
                raise P.Endgueltig("unknown job type")
            erg["status"], erg["code"] = ("warnung" if self.warnungen else "ok"), None
        except P.Abbruch as e:
            erg["status"], erg["code"] = "abgebrochen", e.code
            erg["pg_dump_exit"] = e.mehr.get("pg_dump_exit")
            self.melde("aborted: %s" % e.code)
        except P.BackupFehler as e:
            code = self.abbruch_code or e.code
            erg["status"] = "abgebrochen" if self.abbruch_code else "fehler"
            erg["code"] = code
            erg["pg_dump_exit"] = e.mehr.get("pg_dump_exit")
            if getattr(e, "server_code", None) == "chunks_fehlen":
                erg["naechster_voll"] = True
            self.melde("failed: %s (%s)" % (code, bereinigen(e)))
        except MemoryError:
            erg["status"], erg["code"] = "fehler", "speicher_grenze"
            self.melde("failed: memory limit reached")
        except Exception as e:
            erg["status"], erg["code"] = "fehler", "intern"
            self.melde("failed: %s" % type(e).__name__)
            self.melde(bereinigen(traceback.format_exc().strip().splitlines()[-1]))
            erg["traceback"] = [bereinigen(z) for z in traceback.format_exc().splitlines()[-12:]]
        finally:
            self._ende.set()
            if self.dump is not None:
                self.dump.abraeumen()
            self._sitzung_schliessen()
            if self.schreiber is not None:
                self.schreiber.schliessen()
            if self.ziel is not None:
                try:
                    self.ziel.schliessen()
                except Exception:
                    pass
            sperre.lassen()
            try:
                if sperre.haben is False and os.path.exists(laeuft):
                    with open(laeuft) as f:
                        if f.read().strip() == str(os.getpid()):
                            os.unlink(laeuft)
            except OSError:
                pass
        erg["ende"] = P.zeit_text()
        erg["beginn"] = P.zeit_text(self.beginn)
        erg["phasen"] = self.phasen_zeiten()
        self.melde("phase times: " + ", ".join("%s %ss" % (p["phase"], p["s"]) for p in erg["phasen"]))
        erg["pause_s"] = int(self.pause_s)
        erg["rss_max_mb"] = rss_max_mb()
        erg["prio"] = self.prio
        erg["warnungen"] = [{"code": c, "anzahl": n} for c, n in sorted(self.warnungen.items())][:50]
        erg["log"] = self.log[-200:]
        erg["bericht"] = self._bericht(erg)
        self.phase, self.fortschritt = "fertig", 100
        json_schreiben(self.ergebnis_datei, erg)
        self.status_schreiben()
        if (self.job.get("bericht") or {}).get("senden"):
            bericht_senden(self.job, erg)
            json_schreiben(self.ergebnis_datei, erg)
        return erg

    # -- backup

    def _schluessel(self):
        s = self.job.get("schluessel") or {}
        mk = C.mk_datei_lesen(s["mk_datei"]) if s.get("mk_datei") else None
        seed = None
        if s.get("instanz_datei"):
            seed = bytes.fromhex(C.datei_lesen_geheim(s["instanz_datei"]).strip().decode("ascii"))
        return mk, seed

    def _repo_oeffnen(self, zweck):
        mk, seed = self._schluessel()
        if mk is None and not self.job.get("geheimnis"):
            raise C.SchluesselFehler("repository key file missing")
        self.ziel = ziel_oeffnen(self.job["ziel"], zweck, seed, abbruch=self.takt,
                                 versuche=int(self.g["versuche"]))
        if zweck == "sichern":
            from .ziele.base import wiederholen
            info = wiederholen(self.ziel.pruefen, versuche=int(self.g["versuche"]), abbruch=self.takt)
            self._reserve_pruefen()
            if self.abbruch_code:
                raise P.KeinPlatz("free space on the target is below the reserve")
            self.frei_ziel = info.get("frei_bytes")
        repo = R.Repo.oeffnen(self.ziel, mk=mk, geheimnis=self.job.get("geheimnis"))
        erwartet = self.job.get("repo_id")
        if erwartet and repo.repo_id != erwartet:
            raise P.Endgueltig("the target holds a different repository", code="fremde_datenbank")
        return repo, seed

    def _sichern(self, erg):
        job, q = self.job, self.job.get("quellen") or {}
        grund = self.last_zu_hoch()
        if grund and grund != "swap":
            raise P.Abbruch("load too high before start (%s)" % grund, code="last_zu_hoch")
        repo, seed = self._repo_oeffnen("sichern")
        if seed is None:
            raise C.SchluesselFehler("instance key file missing")
        env = dict(os.environ)
        db = job.get("db") if q.get("db", True) else None
        b = self.bericht_extra
        if db:
            pgv = Q.pg_dump_version()
            self.sitzung = Q.PgSitzung(db, env, "bbackup-%s" % self.lauf_id[:8])
            if pgv[0] < self.sitzung.server_version // 10000:
                raise P.Endgueltig("pg_dump %d is older than the server" % pgv[0],
                                   code="pg_dump_version")
            if self.sitzung.modul_update_laeuft():
                raise P.Abbruch("module update or DDL in progress", code="modul_update_laeuft")
            self._fremd_pruefen(repo)
            try:
                self.bytes_total = int(self.sitzung.wert(
                    "SELECT pg_database_size(current_database())") or 0)
            except P.BackupFehler:
                pass
        # predecessor
        vorgaenger, vor_manifest, bekannt = None, None, set()
        snaps = repo.snapshots()
        if snaps:
            vorgaenger = snaps[-1]["snapshot"]
            if self.art == "differenz":
                try:
                    vor_manifest = repo.manifest(vorgaenger)
                    refs = repo.refs(vorgaenger)
                    bekannt = {refs[i:i + 32] for i in range(0, len(refs), 32)}
                except P.BackupFehler as e:
                    self.melde("predecessor unreadable (%s): full run" % type(e).__name__)
                    vor_manifest, bekannt = None, set()
        if vor_manifest is None and self.art == "differenz":
            self.art = erg["art"] = "voll"
            self.melde("no usable predecessor: running a full backup")
        voll = self.art == "voll"
        drossel = self.drossel = Drossel(self.drossel_rate())
        leserate = Drossel(int(self.g["leserate_mib_s"] or 0) * 1024 * 1024) \
            if self.g["leserate_mib_s"] and self.ziel.art == "lokal" else None
        threads = min(int(self.g["upload_threads"]), getattr(self.ziel, "parallel_max", 99))
        w = self.schreiber = R.Schreiber(repo, bekannt, threads, drossel, self.takt,
                                         stapel_bytes=int(self.g["stapel_mb"]) * 1024 * 1024)
        arbeit = job.get("arbeitsverzeichnis") or os.path.join(self.zustand, "work")
        os.makedirs(arbeit, mode=0o700, exist_ok=True)
        teile = {}
        vt = (vor_manifest or {}).get("teile") or {}

        # 1 filestore, first pass (no database resource held)
        fs = None
        if q.get("filestore"):
            self.phase_setzen("filestore", 5)
            alt = {}
            if vt.get("filestore") and not voll:
                for e in repo.index_lesen(vt["filestore"].get("index") or []):
                    alt[e["p"]] = (e["s"], e["c"])
            fs = Q.Filestore(q["filestore"], w, alt, voll, self.takt, leserate)
            fs.vorlauf()
            del alt
            self.bytes_total += fs.bytes

        # 2 addons and configuration
        if q.get("addons"):
            self.phase_setzen("addons", 30)
            teile["addons"] = []
            alt_addons = {a.get("pfad"): a for a in vt.get("addons") or []}
            b["addons"] = {"dateien": 0, "uebersprungen": 0}
            for pfad in q["addons"]:
                self._pfad_sichern(pfad, repo, w, alt_addons, voll, leserate, arbeit, teile, b)
        if q.get("konfig"):
            teile["konfig"] = self._konfig(w, q)
        # what a bare server needs to become this machine again (never fails the run)
        umgebung = None
        if job.get("umgebung") is not False:
            try:
                from . import bb_umgebung
                kern_q, kern_pruefung = q.get("kern") or {}, None
                if kern_q.get("pfad") and os.path.isdir(kern_q["pfad"]):
                    ua = job.get("umgebung") or {}
                    kern_pruefung = bb_umgebung.kern_pruefen(
                        kern_q["pfad"], ua.get("edition") or "community", kern_q.get("modus") or "auto",
                        bool(ua.get("paket")))
                    da = [x["pfad"] for x in teile.get("addons") or []]
                    if kern_pruefung["dateien"] and not any(
                            kern_q["pfad"] == g or kern_q["pfad"].startswith(g.rstrip("/") + "/") for g in da):
                        # Enterprise, or a core no restore could fetch again: the code itself
                        self.phase_setzen("kern", 35)
                        self.melde("core is backed up as files: %s" % ", ".join(kern_pruefung["gruende"]))
                        teile.setdefault("addons", [])
                        b.setdefault("addons", {"dateien": 0, "uebersprungen": 0})
                        self._pfad_sichern(kern_q["pfad"], repo, w,
                                           {x.get("pfad"): x for x in vt.get("addons") or []}, voll,
                                           leserate, arbeit, teile, b, kern=True,
                                           ausschluss=kern_q.get("ausschluss") or ())
                umgebung = bb_umgebung.erfassen(job.get("umgebung"), w, arbeit, self.takt,
                                                teile.get("addons") or (), kern_pruefung,
                                                merk_datei=os.path.join(self.zustand, "dienst.merk"))
                if "dienst" in (umgebung.get("unvollstaendig") or ()):
                    self.melde("WARNING: the systemd service of this Odoo could not be determined%s: the "
                               "snapshot holds no service unit, a restore of the server generates a "
                               "standard one" % (" (this run was started from %s)" % umgebung["dienst_verworfen"]
                                                 if umgebung.get("dienst_verworfen") else ""))
                if umgebung.get("unvollstaendig"):
                    self.melde("environment manifest incomplete: %s" % ", ".join(umgebung["unvollstaendig"]))
            except P.Abbruch:
                raise
            except Exception as e:      # noqa: B902
                self.melde("environment manifest not written: %s" % type(e).__name__)

        # 3 snapshot: database state and attachment list from the same instant
        quelle = {"hostname": socket.gethostname(), "os": platform.platform(),
                  "python": platform.python_version()}
        quelle.update(job.get("manifest") or {})
        module = {}
        stand = int(time.time())
        if db:
            self.phase_setzen("schnappschuss", 40)
            t_snap = time.monotonic()
            s = self.sitzung
            s.schnappschuss()
            stand = s.stand
            quelle.update(self._db_angaben(s, db))
            if umgebung is not None:
                from . import bb_umgebung
                umgebung["postgres"] = bb_umgebung.postgres_angaben(s)
            if s.tabelle_vorhanden("ir_module_module"):
                module = {z[0]: z[1] for z in s.abfrage(
                    "SELECT name, coalesce(latest_version, '') FROM ir_module_module "
                    "WHERE state = 'installed' ORDER BY name")}
            if fs is not None:
                if s.tabelle_vorhanden("ir_attachment"):
                    s.abfrage("SET statement_timeout = '15min'")
                    namen = [z[0] for z in s.strom(
                        "SELECT DISTINCT store_fname FROM ir_attachment "
                        "WHERE store_fname IS NOT NULL AND store_fname <> ''")]
                    s.abfrage("SET statement_timeout = '30s'")
                    self.phase_setzen("filestore", 45)
                    eintraege, fehlend = fs.nachlauf(namen)
                    del namen
                else:
                    eintraege, fehlend = fs.alles()
                teile["filestore"] = self._filestore_teil(w, fs, eintraege, fehlend, arbeit)
                del eintraege
            # 4 dump with exactly this snapshot
            self.phase_setzen("datenbank", 50)
            self.dump = Q.DbStrom(db, s.snapshot_id, env, self.dump_name,
                                  q.get("ohne_daten") or (), int(self.g["lock_wait_s"]), self.takt)
            cids = w.strom(self.dump.chunks(repo.chunker))
            dump, self.dump = self.dump, None
            try:
                code = dump.abschluss()
            except P.BackupFehler as e:
                b["db"] = {"format": "strom", "pg_dump_exit": e.mehr.get("pg_dump_exit") or 1,
                           "bytes": dump.bytes, "tabellen": 0,
                           "schnappschuss_s": int(time.monotonic() - t_snap)}
                raise
            tabellen = int(s.wert("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'") or 0)
            stichprobe = Q.zeilen_stichprobe(s, q.get("ohne_daten") or ())
            self._sitzung_schliessen()
            dauer = int(time.monotonic() - t_snap)
            teile["db"] = {"format": "strom", "liste": w.liste_schreiben(cids), "chunks": len(cids),
                           "bytes": dump.bytes, "sha256": dump.sha.hexdigest(),
                           "pg_dump_exit": code, "tabellen": tabellen, "name": db,
                           "stichprobe": stichprobe}
            b["db"] = {"format": "strom", "pg_dump_exit": code, "bytes": dump.bytes,
                       "tabellen": tabellen, "schnappschuss_s": dauer}
            if dauer > 7200:
                self.melde("snapshot was open for more than 2 h; consider a time window, "
                           "a bandwidth limit or a read replica")
            del cids
        elif fs is not None:
            eintraege, fehlend = fs.alles()
            teile["filestore"] = self._filestore_teil(w, fs, eintraege, fehlend, arbeit)

        # 5 manifest, reference list, envelope
        self.phase_setzen("abschluss", 90)
        sid = P.snapshot_name(stand)
        stand_text = P.zeit_text(stand)
        w.warten()
        manifest = {
            "v": 1, "repo": repo.repo_id, "snapshot": sid, "stand": stand_text, "art": self.art,
            "vorgaenger": vorgaenger, "quelle": quelle, "module": module,
            "python_pakete": Q.python_pakete(), "teile": teile, "chunker": repo.chunker,
            "umgebung": umgebung,
            "statistik": {"bytes_logisch": w.bytes_logisch, "bytes_neu": w.bytes_neu,
                          "chunks_neu": w.chunks_neu},
            "werkzeug": "bbackup %s" % P.VERSION}
        instanz_id = job.get("instanz_id") or (job.get("ziel") or {}).get("instanz_id") or \
            "00000000-0000-4000-8000-000000000000"
        u, _sig, quittung = w.abschliessen(manifest, sid, stand_text, self.art, vorgaenger,
                                           seed, instanz_id)
        erg.update({"snapshot": sid, "stand": stand_text, "quittung": quittung,
                    "bytes_logisch": u["bytes_logisch"], "refs_anzahl": u["refs_anzahl"]})
        b.update({"bytes_logisch": u["bytes_logisch"], "bytes_neu": w.bytes_neu,
                  "bytes_dedup": max(0, w.bytes_logisch - w.bytes_neu_logisch),
                  "chunks_neu": w.chunks_neu, "chunks_gesamt": u["refs_anzahl"]})
        self.melde("snapshot %s: %d chunks, %d new, %d bytes stored" %
                   (sid, u["refs_anzahl"], w.chunks_neu, w.bytes_neu))

        # 6 verification after the run
        pr = job.get("pruefung") or {}
        stufe = pr.get("stufe", "inhalt")
        if stufe and stufe != "keine":
            self.phase_setzen("pruefung", 95)
            p = repo.pruefen(sid, stufe, pr.get("prozent", 2), P.pub_roh(seed), self.takt)
            b["pruefung"] = {"stufe": p["stufe"], "ergebnis": p["ergebnis"], "geprueft": p["geprueft"],
                             "fehler": p["fehler"], "zeit": P.zeit_text()}
            erg["pruefung"] = b["pruefung"]
            if p["ergebnis"] != "ok":
                for d in p["details"]:
                    self.melde("verify: %s" % d)
                raise P.Endgueltig("verification after the run failed",
                                   code="pruefung_fehlgeschlagen")

    def _pfad_sichern(self, pfad, repo, w, alt_addons, voll, leserate, arbeit, teile, b, kern=False,
                      ausschluss=()):
        """Back up one directory tree of code (an addons path or the core)."""
        if not os.path.isdir(pfad):
            self.warnung("dateien_uebersprungen")
            return
        alt = {}
        if pfad in alt_addons and not voll:
            for e in repo.index_lesen(alt_addons[pfad].get("index") or []):
                if "c" in e:
                    alt[e["p"]] = (e["s"], e.get("m"), e["c"])
        v = Q.Verzeichnis(pfad, w, alt, voll, self.takt, leserate, ausschluss)
        eintraege = v.eintraege()
        eintrag = {"pfad": pfad, "name": os.path.basename(pfad.rstrip("/")),
                   "dateien": v.dateien, "bytes": v.bytes,
                   "index": w.index_schreiben(eintraege, arbeit)}
        eintrag.update(Q.git_stand(pfad))
        if v.verweise:
            eintrag["verweise"] = v.verweise[:2000]
        if kern:
            eintrag["kern"] = True
        teile["addons"].append(eintrag)
        b["addons"]["dateien"] += v.dateien
        b["addons"]["uebersprungen"] += v.uebersprungen
        self.warnung("dateien_uebersprungen", v.uebersprungen)

    def _fremd_pruefen(self, repo):
        s = self.sitzung
        if not s.tabelle_vorhanden("ir_config_parameter"):
            return
        if s.wert("SELECT value FROM ir_config_parameter WHERE key = 'biricon_backup.neutralisiert'") == "1":
            raise P.Endgueltig("this database is a neutralised copy; it must not write into a repository",
                               code="fremde_datenbank")
        uuid_db = s.wert("SELECT value FROM ir_config_parameter WHERE key = 'database.uuid'")
        erwartet = repo.config.get("db_kennung")
        if uuid_db and erwartet and P.db_kennung(uuid_db) != erwartet:
            raise P.Endgueltig("the repository belongs to another database", code="fremde_datenbank")

    def _db_angaben(self, s, db):
        z = s.abfrage("SELECT pg_encoding_to_char(encoding), datcollate, datctype "
                      "FROM pg_database WHERE datname = current_database()")[0]
        aus = {"db_name": db, "pg_version": s.wert("SHOW server_version"),
               "pg_dump_version": Q.pg_dump_version()[2], "encoding": z[0], "collate": z[1],
               "ctype": z[2]}
        if s.tabelle_vorhanden("ir_config_parameter"):
            aus["db_uuid"] = s.wert("SELECT value FROM ir_config_parameter WHERE key = 'database.uuid'")
        if s.tabelle_vorhanden("ir_module_module") and not aus.get("odoo_version"):
            v = s.wert("SELECT latest_version FROM ir_module_module WHERE name = 'base'") or ""
            if v and "odoo_version" not in (self.job.get("manifest") or {}):
                aus["odoo_version"] = ".".join(v.split(".")[:2])
        return aus

    def _filestore_teil(self, w, fs, eintraege, fehlend, arbeit):
        teil = {"index": w.index_schreiben(eintraege, arbeit), "dateien": len(eintraege),
                "bytes": sum(e["s"] for e in eintraege), "fehlend": fehlend[:1000],
                "fehlend_anzahl": len(fehlend), "beschaedigt": fs.beschaedigt}
        self.bericht_extra["filestore"] = {
            "dateien": len(eintraege), "bytes": teil["bytes"], "neu": fs.neu,
            "fehlend": len(fehlend), "beschaedigt": fs.beschaedigt, "uebersprungen": fs.uebersprungen}
        self.warnung("filestore_fehlend", len(fehlend))
        self.warnung("filestore_beschaedigt", fs.beschaedigt)
        self.warnung("dateien_uebersprungen", fs.uebersprungen)
        if fehlend:
            self.melde("%d referenced filestore files are missing" % len(fehlend))
        return teil

    def _konfig(self, w, q):
        try:
            with open(q["konfig"], encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            self.warnung("dateien_uebersprungen")
            return {"index": [], "geschwaerzt": 0}
        n = 0
        if not q.get("konfig_klartext"):
            text, n = Q.konfig_schwaerzen(text)
        cid = w.hinzu(text.encode("utf-8"))
        eintrag = {"p": "odoo.conf", "s": len(text.encode("utf-8")), "c": [cid]}
        return {"index": w.index_schreiben([eintrag]), "geschwaerzt": n,
                "klartext": bool(q.get("konfig_klartext"))}

    # -- verify / prune jobs

    def _pruefen(self, erg):
        repo, seed = self._repo_oeffnen("lesen")
        pr = self.job.get("pruefung") or {}
        snaps = repo.snapshots()
        sid = self.job.get("snapshot") or (snaps[-1]["snapshot"] if snaps else None)
        if not sid:
            raise P.NichtGefunden("no snapshot to verify")
        self.phase_setzen("pruefung", 10)
        p = repo.pruefen(sid, pr.get("stufe", "inhalt"), pr.get("prozent", 2),
                         P.pub_roh(seed) if seed else None, self.takt)
        erg.update({"snapshot": sid, "pruefung": {
            "stufe": p["stufe"], "ergebnis": p["ergebnis"], "geprueft": p["geprueft"],
            "fehler": p["fehler"], "zeit": P.zeit_text()}})
        self.bericht_extra["pruefung"] = erg["pruefung"]
        for d in p["details"]:
            self.melde("verify: %s" % d)
        if p["ergebnis"] != "ok":
            raise P.Endgueltig("verification failed", code="pruefung_fehlgeschlagen")

    def _aufraeumen(self, erg):
        repo, _seed = self._repo_oeffnen("sichern")
        self.phase_setzen("aufraeumen", 10)
        r = repo.aufraeumen(self.job.get("aufbewahrung") or {}, bool(self.job.get("trockenlauf")))
        erg["aufraeumen"] = r
        self.melde("retention: %d snapshots, %d chunks removed" %
                   (len(r["snapshots_geloescht"]), r["chunks_geloescht"]))

    # -- report (protocol §7)

    def _bericht(self, erg):
        job, pl = self.job, (self.job.get("bericht") or {})
        ende = time.time()
        art = {"voll": "voll", "differenz": "differenz", "pruefung": "pruefung",
               "restore": "pruefung", "pitr_basis": "voll",
               "pitr_wal": "differenz"}.get(erg.get("art") or self.art, "pruefung")
        b = {
            "lauf_id": self.lauf_id, "plan_id": job.get("plan_id") or P.neue_uuid(),
            "plan_name": (job.get("plan_name") or "")[:64],
            "repo_id": job.get("repo_id") if (job.get("ziel") or {}).get("art") == "cloud" else None,
            "ziel_art": (job.get("ziel") or {}).get("art") or "lokal",
            "art": art, "status": erg["status"], "code": erg.get("code"),
            "beginn": P.zeit_text(self.beginn), "ende": P.zeit_text(ende),
            "dauer_s": int(ende - self.beginn),
            "snapshot": erg.get("snapshot") if art in ("voll", "differenz") else None,
            "stand": erg.get("stand") if art in ("voll", "differenz") else None,
            "bytes_logisch": 0, "bytes_neu": 0, "bytes_dedup": 0, "chunks_neu": 0, "chunks_gesamt": 0,
            "warnungen": erg.get("warnungen") or [],
            "protokoll": [bereinigen(z) for z in self.log[-40:]],
            "plan": {"intervall_stunden": int(pl.get("intervall_stunden") or 24),
                     "toleranz_stunden": int(pl.get("toleranz_stunden") or 6),
                     "naechster_lauf": pl.get("naechster_lauf"),
                     "ueberwachung": bool(pl.get("ueberwachung", True))},
            "ressourcen": {"rss_max_mb": int(erg.get("rss_max_mb") or 0),
                           "pause_s": int(self.pause_s),
                           "wiederholungen": int(job.get("wiederholung") or 0)},
            "modul_version": P.VERSION}
        b.update(self.bericht_extra)
        if erg.get("pg_dump_exit") is not None and "db" not in b:
            b["db"] = {"format": "strom", "pg_dump_exit": int(erg["pg_dump_exit"]), "bytes": 0,
                       "tabellen": 0, "schnappschuss_s": 0}
        return b


def bericht_senden(job, erg):
    """POST /bericht with the instance key. Marks the result in ``erg``."""
    z = job.get("bericht") or {}
    try:
        from .ziele.cloud import CloudClient
        seed = bytes.fromhex(C.datei_lesen_geheim(
            (job.get("schluessel") or {})["instanz_datei"]).strip().decode("ascii"))
        c = CloudClient(z["url"], seed=seed, instanz_id=z.get("instanz_id"),
                        server_id=z.get("server_id"), timeout=20, versuche=3)
        try:
            r = c.bericht(erg["bericht"])
        finally:
            c.schliessen()
        erg["bericht_gesendet"] = True
        erg["bewertung"] = r.get("bewertung")
        erg["befunde"] = r.get("befunde") or []
        erg["naechster_bericht_bis"] = r.get("naechster_bericht_bis")
    except P.ServerFehler as e:
        erg["bericht_gesendet"] = False
        erg["bericht_fehler"] = e.server_code
        # final answers: do not repeat
        erg["bericht_endgueltig"] = True
    except (P.BackupFehler, KeyError, ValueError, OSError) as e:
        erg["bericht_gesendet"] = False
        erg["bericht_fehler"] = type(e).__name__
    return erg


def job_ausfuehren(pfad):
    job = json_lesen(pfad)
    if not isinstance(job, dict):
        raise SystemExit("job file unreadable")
    erg = Lauf(job).ausfuehren()
    return 0 if erg["status"] in ("ok", "warnung") else (3 if erg["status"] == "abgebrochen" else 2)
