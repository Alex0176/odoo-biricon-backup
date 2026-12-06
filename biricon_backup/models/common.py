# SPDX-License-Identifier: AGPL-3.0-or-later
"""Glue between Odoo and the library: state folder, key files, starting the
``bbackup`` process.  Nothing here runs a backup inside an Odoo worker."""
import logging
import os
import shutil
import subprocess
import sys
import threading

from odoo import release, tools
from odoo.tools.misc import exec_pg_environ

from ..lib import bb_crypto as C
from ..lib import bb_lauf as L
from ..lib import bb_proto as P
from ..lib import bb_sys as S

_logger = logging.getLogger(__name__)

MODUL_PFAD = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(MODUL_PFAD, "cli", "bbackup.py")
_systemd = {}


def zustand_dir(env):
    """<data_dir>/biricon_backup/<db>/ - keys, jobs, locks. Never backed up."""
    pfad = os.path.join(tools.config["data_dir"], "biricon_backup", env.cr.dbname)
    os.makedirs(os.path.join(pfad, "jobs"), mode=0o700, exist_ok=True)
    return pfad


def instanz_datei(env):
    return os.path.join(zustand_dir(env), "instanz.key")


def instanz_seed(env, anlegen=True):
    """Ed25519 seed of this database; created on first use (O_EXCL, 0600)."""
    pfad = instanz_datei(env)
    if not os.path.exists(pfad):
        if not anlegen:
            return None
        try:
            C.datei_schreiben_geheim(pfad, P.schluessel_neu().hex().encode())
        except FileExistsError:
            pass
    return bytes.fromhex(C.datei_lesen_geheim(pfad).strip().decode("ascii"))


def repo_datei(env, repo_uid):
    return os.path.join(zustand_dir(env), "repo-%s.key" % repo_uid)


def ruhe_schluessel(env):
    """Key for small secrets at rest (target passwords)."""
    pfad = os.path.join(zustand_dir(env), "geheim.key")
    if not os.path.exists(pfad):
        try:
            C.datei_schreiben_geheim(pfad, os.urandom(32).hex().encode())
        except FileExistsError:
            pass
    return bytes.fromhex(C.datei_lesen_geheim(pfad).strip().decode("ascii"))


def db_kennung(env):
    return P.db_kennung(env["ir.config_parameter"].sudo().get_param("database.uuid") or "")


def parameter(env, name, vorgabe=None, typ=str):
    wert = env["ir.config_parameter"].sudo().get_param("biricon_backup." + name)
    if wert in (None, False, ""):
        return vorgabe
    try:
        return typ(wert)
    except (TypeError, ValueError):
        return vorgabe


def manifest_daten():
    return {"odoo_version": release.major_version, "odoo_serie": release.version,
            "version_info": [str(v) for v in release.version_info]}


def kern_pfad():
    """Folder of the Odoo core (the checkout that holds ``odoo-bin``)."""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(tools.__file__))))


def _addons_pfade():
    return list(tools.config["addons_path"])


def edition(env=None):
    """'enterprise' if ``web_enterprise`` is installed or lies in any addons
    path (also the addons of the core: packages put Enterprise next to it),
    else 'community'."""
    if env is not None:
        if env["ir.module.module"].sudo().search_count(
                [("name", "=", "web_enterprise"), ("state", "in", ("installed", "to upgrade"))]):
            return "enterprise"
    for p in _addons_pfade() + [os.path.join(kern_pfad(), "addons"),
                                                  os.path.join(kern_pfad(), "odoo", "addons")]:
        if os.path.isfile(os.path.join(p, "web_enterprise", "__manifest__.py")):
            return "enterprise"
    return "community"


def kern_quelle(modus="auto"):
    """The core as a source of the backup: its folder and what must be left
    out of it (a data directory or a virtual environment that lives inside)."""
    kern = kern_pfad()
    paket = not os.path.isfile(os.path.join(kern, "odoo-bin"))
    if paket:       # package installation: 'odoo' is a folder among the other Python packages
        kern = os.path.join(kern, "odoo")
    aus = [tools.config["data_dir"]]
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        aus.append(sys.prefix)
    return {"pfad": kern, "modus": modus, "paket": paket, "ausschluss": aus}


def umgebung_daten(env=None):
    """What only the Odoo process knows about its environment; the backup
    process adds the rest (see ``lib/bb_umgebung.py``). No secrets."""
    from ..lib import bb_umgebung
    konf = tools.config
    kq = kern_quelle()
    kern = kq["pfad"]
    odoo_bin = os.path.join(kern, "odoo-bin")

    def wert(name):
        try:
            return konf[name]
        except KeyError:
            return None
    return {"kern_pfad": kern, "odoo_bin": odoo_bin if os.path.isfile(odoo_bin) else None,
            "addons_pfade": list(konf["addons_path"]),
            "konfig_pfad": konf["config"] if konf["config"] and os.path.isfile(konf["config"]) else None,
            "data_dir": konf["data_dir"], "dienst": bb_umgebung.dienst_erkennen(),
            "http_port": wert("http_port"), "gevent_port": wert("gevent_port"),
            "proxy_mode": bool(wert("proxy_mode")), "logfile": wert("logfile") or None,
            "db_host": wert("db_host") or None, "workers": wert("workers"),
            "edition": edition(env), "paket": kq["paket"]}


def addons_vorschlag():
    """Addons paths without the Odoo core."""
    kern = os.path.dirname(os.path.dirname(os.path.abspath(tools.__file__)))
    aus = []
    for p in tools.config["addons_path"]:
        echt = os.path.realpath(p)
        if echt.startswith(os.path.realpath(kern) + os.sep) or echt == MODUL_PFAD:
            continue
        if os.path.basename(echt) == "addons" and os.path.isfile(
                os.path.join(os.path.dirname(echt), "odoo-bin")):
            continue
        aus.append(p)
    return aus


def odoo_sh(env):
    """Odoo.sh mode: parameter ``odoo_sh`` = 1 / 0, or ``auto`` (default):
    detected by the environment of the platform."""
    wert = parameter(env, "odoo_sh", "auto")
    return wert == "1" or (wert == "auto" and S.odoo_sh())


def _systemd_moeglich():
    if "ok" not in _systemd:
        _systemd["ok"] = False
        if shutil.which("systemd-run"):
            try:
                r = subprocess.run(["systemd-run", "--user", "--scope", "-q", "--", "/bin/true"],
                                   capture_output=True, timeout=3)
                _systemd["ok"] = r.returncode == 0
            except (OSError, subprocess.SubprocessError):
                pass
    return _systemd["ok"]


def prozess_starten(env, befehl, job_pfad, geheimnis=None):
    """Start ``bbackup <befehl> --job <file>`` detached from Odoo.

    Returns (pid, variant).  The process gets the database access only
    through the environment, loads no Odoo and survives an Odoo restart.
    """
    umgebung = exec_pg_environ()
    for k in list(umgebung):
        if k.startswith(("ODOO_", "WERKZEUG_")):
            umgebung.pop(k)
    if geheimnis:
        umgebung["BBACKUP_ZIEL_GEHEIMNIS"] = geheimnis
    kommando = [sys.executable, CLI, befehl, "--job", job_pfad]
    variante = "popen"
    if parameter(env, "systemd_run", "auto") == "auto" and not odoo_sh(env) and _systemd_moeglich():
        kommando = ["systemd-run", "--user", "--scope", "-q", "-p", "MemoryMax=512M",
                    "-p", "CPUWeight=20", "-p", "IOWeight=20", "--"] + kommando
        variante = "systemd"
    umgebung["BBACKUP_VARIANTE"] = variante
    log = open(job_pfad + ".log", "ab")
    try:
        p = subprocess.Popen(kommando, env=umgebung, close_fds=True, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, cwd=S.wurzel_verzeichnis(), **S.start_optionen())
    finally:
        log.close()
    # reap the child when it ends while this worker still lives (no zombie)
    threading.Thread(target=p.wait, name="bb-reap-%d" % p.pid, daemon=True).start()
    return p.pid, variante


def job_schreiben(pfad, job):
    L.json_schreiben(pfad, job)
