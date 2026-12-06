# SPDX-License-Identifier: AGPL-3.0-or-later
"""Restore of a whole server from a snapshot: the Python half of
``tools/restore_server.sh`` (``bbackup server plan | dateien | pruefung``).
No Odoo import.

The shell script installs packages, users and services; everything that has
to read the repository happens here:

* ``plan``     what the snapshot says about the machine it came from, as
               shell variables.  Snapshots written before the environment
               manifest existed (19.0.2.0.0) are completed from the stored
               ``odoo.conf`` and from documented defaults.
* ``dateien``  addons to their original paths (with the directory symlinks
               they had), configuration, service unit and drop-ins, the
               requirements file, the patch and the untracked files of the
               Odoo core.  All below a root prefix, so it can be tried out
               without touching the system.
* ``pruefung`` the final check: tables, modules, row counts, attachment
               hashes, code of every installed module present, HTTP answers.

Addons always come from the files in the backup.  Git remote and commit of
an addons path are information only; just the Odoo core may be fetched from
its public repository, at exactly the commit that was running.
"""
import configparser
import hashlib
import http.client
import json
import os
import re
import secrets
import shlex
import shutil

from . import bb_proto as P
from . import bb_restore as RS

# Used only where a snapshot does not say (snapshots of 19.0.2.0.0) - see the manual.
VORGABEN = {
    "benutzer": "odoo", "home": "/opt/odoo", "kern_pfad": "/opt/odoo/odoo", "venv": "/opt/odoo/venv",
    "konfig_pfad": "/etc/odoo/odoo.conf", "data_dir": "/var/lib/odoo", "dienst": "odoo.service",
    "http_port": 8069, "gevent_port": 8072, "kern_remote": "https://github.com/odoo/odoo.git",
}
SETZBAR = ("benutzer", "gruppe", "home", "kern_pfad", "kern_remote", "kern_commit", "venv", "konfig_pfad",
           "data_dir", "dienst", "http_port", "db_name", "logfile")
# extensions that are not part of the PostgreSQL server package: apt package pattern
ERWEITERUNG_PAKET = {"vector": "postgresql-%d-pgvector", "postgis": "postgresql-%d-postgis-3",
                     "postgis_topology": "postgresql-%d-postgis-3", "pg_cron": "postgresql-%d-cron",
                     "pg_partman": "postgresql-%d-partman", "pgaudit": "postgresql-%d-pgaudit",
                     "timescaledb": None}
PIP_NIE = {"pip", "setuptools", "wheel", "pkg-resources", "pkg_resources", "distribute"}
UNIT_VORLAGE = """[Unit]
Description=Odoo (restored by Biricon Backup)
After=network.target postgresql.service

[Service]
Type=simple
User=%(benutzer)s
Group=%(gruppe)s
ExecStart=%(venv)s/bin/python %(kern_pfad)s/odoo-bin -c %(konfig_pfad)s
Restart=on-failure
KillMode=mixed

[Install]
WantedBy=multi-user.target
"""


def konfig_text(repo, m):
    """The stored odoo.conf of a snapshot or ''."""
    t = (m.get("teile") or {}).get("konfig") or {}
    for e in repo.index_lesen(t.get("index") or []):
        return b"".join(repo.chunks_lesen(e["c"])).decode("utf-8", "replace")
    return ""


def konfig_werte(text):
    """Options of an odoo.conf as a dict (empty on a broken file)."""
    c = configparser.RawConfigParser()
    try:
        c.read_string(text)
        return dict(c.items("options")) if c.has_section("options") else {}
    except configparser.Error:
        return {}


def _liste(text):
    return [p.strip() for p in (text or "").split(",") if p.strip()]


def _zahl(wert, vorgabe):
    try:
        return int(wert)
    except (TypeError, ValueError):
        return vorgabe


def _unit_port(dienst):
    """The HTTP port given on the command line of the stored unit (a drop-in
    wins over the unit), or None."""
    port = None
    for text in [dienst.get("unit")] + [d.get("text") for d in dienst.get("dropins") or []]:
        for zeile in (text or "").splitlines():
            if not zeile.strip().startswith("ExecStart="):
                continue
            m = re.search(r"(?:--http-port|--xmlrpc-port)[=\s]+(\d+)|\s-p\s+(\d+)", zeile)
            port = (m.group(1) or m.group(2)) if m else None
    return port


def plan_bauen(repo, m, setze=None):
    """Everything the restore of a server needs to know, from the manifest.

    ``setze``: values given by the operator; they win over the snapshot.
    Returns a dict; ``fehlend`` names the values taken from the defaults."""
    setze = {k: v for k, v in (setze or {}).items() if v not in (None, "")}
    unbekannt = set(setze) - set(SETZBAR)
    if unbekannt:
        raise P.Endgueltig("unknown setting: %s" % ", ".join(sorted(unbekannt)))
    u = m.get("umgebung") or {}
    q = m.get("quelle") or {}
    t = m.get("teile") or {}
    konf = konfig_werte(konfig_text(repo, m))
    fehlend = []

    def wahl(name, *kandidaten):
        if name in setze:
            return setze[name]
        for k in kandidaten:
            if k not in (None, "", False, "False", "None"):
                return k
        fehlend.append(name)
        return VORGABEN.get(name)

    ben = u.get("benutzer") or {}
    kern = u.get("kern") or {}
    uk = u.get("konfig") or {}
    dienst = u.get("dienst") or {}
    py = u.get("python") or {}
    pg = u.get("postgres") or {}
    rolle = pg.get("rolle") or {}
    benutzer = wahl("benutzer", ben.get("name"))
    gruppe = setze.get("gruppe") or ben.get("gruppe") or benutzer
    home = wahl("home", ben.get("home"))
    kern_pfad = wahl("kern_pfad", kern.get("pfad"))
    data_dir = wahl("data_dir", uk.get("data_dir"), konf.get("data_dir"))
    konfig_pfad = wahl("konfig_pfad", uk.get("pfad"))
    name_dienst = wahl("dienst", dienst.get("name"))
    # The restored service reads the stored unit and configuration file, so these decide the
    # port. The value of the environment manifest is the port of the process that made the
    # backup, and a run started by hand (a shell with its own --http-port) records another one.
    http_port = _zahl(wahl("http_port", _unit_port(dienst), konf.get("http_port"), konf.get("xmlrpc_port"),
                           uk.get("http_port")),
                      VORGABEN["http_port"])
    venv = setze.get("venv") or py.get("venv")
    if not venv:
        # unknown, or the source ran on the system Python: the restore builds a venv of its own
        venv = os.path.join(home, "venv")
        if not u:
            fehlend.append("venv")
    addons = t.get("addons") or []
    gesichert = [a.get("pfad") for a in addons if a.get("pfad")]
    aus_backup = any(kern_pfad == g or kern_pfad.startswith(g.rstrip("/") + "/") for g in gesichert)
    commit = setze.get("kern_commit") or kern.get("commit") or ""
    version = q.get("odoo_version") or ""
    if not commit and not aus_backup:
        fehlend.append("kern_commit")
    pg_version = q.get("pg_version") or ""
    haupt = _zahl(re.split(r"[^0-9]", pg_version)[0] if pg_version else None, 0)
    pyv = py.get("version") or q.get("python") or ""
    erw = [e.get("name") for e in pg.get("erweiterungen") or [] if e.get("name")]
    addons_pfade = u.get("addons_pfade") or _liste(konf.get("addons_path")) or gesichert
    db = setze.get("db_name") or q.get("db_name") or (t.get("db") or {}).get("name") or ""
    plan = {
        "snapshot": m.get("snapshot"), "stand": m.get("stand"), "umgebung": bool(u),
        "werkzeug": m.get("werkzeug"), "odoo_version": version,
        "edition": u.get("edition") or "", "paket_installation": bool(u.get("paket_installation")),
        "os": u.get("os") or {"name": q.get("os")}, "zeitzone": u.get("zeitzone"),
        "locale": u.get("locale") or {},
        "pg_version": pg_version, "pg_haupt": haupt, "pg_rolle": rolle.get("name") or benutzer,
        "pg_createdb": bool(rolle.get("createdb", True)), "pg_superuser": bool(rolle.get("superuser")),
        "pg_erweiterungen": erw,
        "pg_pakete": sorted({ERWEITERUNG_PAKET[e] % haupt for e in erw
                             if ERWEITERUNG_PAKET.get(e) and haupt}),
        "pg_erweiterungen_unbekannt": [e for e in erw if e in ERWEITERUNG_PAKET
                                       and not ERWEITERUNG_PAKET[e]],
        "python_version": pyv, "python_kurz": ".".join(pyv.split(".")[:2]),
        "benutzer": benutzer, "gruppe": gruppe, "home": home, "venv": venv,
        "kern": {"pfad": kern_pfad, "remote": setze.get("kern_remote") or kern.get("remote")
                 or VORGABEN["kern_remote"], "commit": commit, "zweig": version,
                 "aus_backup": aus_backup, "gruende": list(kern.get("dateien_gruende") or []),
                 "patch": bool(kern.get("patch")),
                 "patch_fehlt": bool(kern.get("patch_fehlt")), "neu": int(kern.get("neu_dateien") or 0),
                 "dirty": bool(kern.get("dirty"))},
        "addons": [{"pfad": a.get("pfad"), "dateien": a.get("dateien"), "bytes": a.get("bytes"),
                    "commit": a.get("commit"), "remote": a.get("remote"), "dirty": a.get("dirty"),
                    "verweise": len(a.get("verweise") or [])} for a in addons],
        "addons_pfade": addons_pfade,
        "addons_nicht_gesichert": [p for p in addons_pfade if not _in(p, gesichert + [kern_pfad])],
        "konfig_pfad": konfig_pfad, "konfig_gesichert": bool((t.get("konfig") or {}).get("index")),
        "data_dir": data_dir, "logfile": setze.get("logfile") or uk.get("logfile") or konf.get("logfile") or "",
        "db_name": db, "db_bytes": (t.get("db") or {}).get("bytes") or 0,
        "filestore": os.path.join(data_dir, "filestore", db) if db else "",
        "filestore_bytes": (t.get("filestore") or {}).get("bytes") or 0,
        "dienst": name_dienst, "unit_pfad": dienst.get("unit_pfad")
        or "/etc/systemd/system/%s" % name_dienst,
        "unit_gesichert": bool(dienst.get("unit")), "dropins": [d["pfad"] for d in dienst.get("dropins") or []],
        "http_port": http_port,
        "gevent_port": _zahl(uk.get("gevent_port") or konf.get("gevent_port")
                             or konf.get("longpolling_port"), VORGABEN["gevent_port"]),
        "proxy_mode": bool(uk.get("proxy_mode")) or str(konf.get("proxy_mode")).lower() == "true",
        "workers": _zahl(uk.get("workers") if uk.get("workers") is not None else konf.get("workers"), 0),
        "wkhtmltopdf": u.get("wkhtmltopdf") or "", "node": u.get("node") or "", "rtlcss": u.get("rtlcss") or "",
        "apt_manuell": u.get("apt_manuell") or [],
        "module": len(m.get("module") or {}), "pakete": len(m.get("python_pakete") or {}),
        "fehlend": sorted(set(fehlend)), "unvollstaendig": u.get("unvollstaendig") or [],
    }
    return plan


def _in(pfad, wurzeln):
    return any(pfad == w or pfad.startswith(w.rstrip("/") + "/") for w in wurzeln if w)


def plan_shell(plan):
    """The plan as ``NAME='value'`` lines for the shell script (lists are
    separated by newlines)."""
    k, o, lo = plan["kern"], plan["os"], plan["locale"]
    werte = [
        ("SNAPSHOT", plan["snapshot"]), ("STAND", plan["stand"]), ("UMGEBUNG", int(plan["umgebung"])),
        ("ODOO_VERSION", plan["odoo_version"]), ("EDITION", plan["edition"]),
        ("PAKET_INSTALLATION", int(plan["paket_installation"])), ("KERN_GRUENDE", " ".join(k["gruende"])),
        ("Q_OS_ID", o.get("id")), ("Q_OS_VERSION", o.get("version_id")), ("Q_OS_NAME", o.get("name")),
        ("Q_ARCH", o.get("arch")), ("ZEITZONE", plan["zeitzone"]), ("Q_LANG", lo.get("LANG")),
        ("PG_VERSION", plan["pg_version"]), ("PG_HAUPT", plan["pg_haupt"]), ("PG_ROLLE", plan["pg_rolle"]),
        ("PG_CREATEDB", int(plan["pg_createdb"])), ("PG_SUPERUSER", int(plan["pg_superuser"])),
        ("PG_ERWEITERUNGEN", " ".join(plan["pg_erweiterungen"])),
        ("PG_PAKETE", " ".join(plan["pg_pakete"])),
        ("PG_ERW_UNBEKANNT", " ".join(plan["pg_erweiterungen_unbekannt"])),
        ("PY_VERSION", plan["python_version"]), ("PY_KURZ", plan["python_kurz"]),
        ("BENUTZER", plan["benutzer"]), ("GRUPPE", plan["gruppe"]), ("HEIM", plan["home"]),
        ("VENV", plan["venv"]),
        ("KERN_PFAD", k["pfad"]), ("KERN_REMOTE", k["remote"]), ("KERN_COMMIT", k["commit"]),
        ("KERN_ZWEIG", k["zweig"]), ("KERN_AUS_BACKUP", int(k["aus_backup"])),
        ("KERN_PATCH", int(k["patch"])), ("KERN_PATCH_FEHLT", int(k["patch_fehlt"])),
        ("KERN_NEU", k["neu"]), ("KERN_DIRTY", int(k["dirty"])),
        ("ADDONS_GESICHERT", "\n".join(a["pfad"] for a in plan["addons"])),
        ("ADDONS_PFADE", "\n".join(plan["addons_pfade"])),
        ("ADDONS_NICHT_GESICHERT", "\n".join(plan["addons_nicht_gesichert"])),
        ("KONFIG_PFAD", plan["konfig_pfad"]), ("KONFIG_GESICHERT", int(plan["konfig_gesichert"])),
        ("DATA_DIR", plan["data_dir"]), ("LOGFILE", plan["logfile"]),
        ("DB_NAME", plan["db_name"]), ("DB_BYTES", plan["db_bytes"]), ("FILESTORE", plan["filestore"]),
        ("FILESTORE_BYTES", plan["filestore_bytes"]),
        ("DIENST", plan["dienst"]), ("UNIT_PFAD", plan["unit_pfad"]),
        ("UNIT_GESICHERT", int(plan["unit_gesichert"])), ("DROPINS", "\n".join(plan["dropins"])),
        ("HTTP_PORT", plan["http_port"]), ("GEVENT_PORT", plan["gevent_port"]),
        ("PROXY_MODE", int(plan["proxy_mode"])), ("WORKERS", plan["workers"]),
        ("Q_WKHTMLTOPDF", plan["wkhtmltopdf"]), ("Q_NODE", plan["node"]), ("Q_RTLCSS", plan["rtlcss"]),
        ("APT_MANUELL", " ".join(plan["apt_manuell"])),
        ("MODULE_ANZAHL", plan["module"]), ("PAKETE_ANZAHL", plan["pakete"]),
        ("FEHLEND", " ".join(plan["fehlend"])), ("UNVOLLSTAENDIG", " ".join(plan["unvollstaendig"])),
    ]
    return "".join("P_%s=%s\n" % (n, shlex.quote("" if v is None else str(v))) for n, v in werte)


def plan_text(plan):
    """The plan for people."""
    k = plan["kern"]
    z = ["Snapshot %s (state of %s), written by %s" % (plan["snapshot"], plan["stand"], plan["werkzeug"]),
         "Environment manifest: %s" % ("yes" if plan["umgebung"] else
                                       "NO (snapshot of an older version; defaults are used)"),
         "Source system: %s, time zone %s, locale %s" % (
             plan["os"].get("name") or "?", plan["zeitzone"] or "?", plan["locale"].get("LANG") or "?"),
         "PostgreSQL %s (major %s), role %s%s, extensions: %s" % (
             plan["pg_version"] or "?", plan["pg_haupt"] or "?", plan["pg_rolle"],
             " (createdb)" if plan["pg_createdb"] else "", ", ".join(plan["pg_erweiterungen"]) or "-"),
         "Python %s, %d packages pinned, virtual environment %s" % (
             plan["python_version"] or "?", plan["pakete"], plan["venv"]),
         "System user %s:%s, home %s" % (plan["benutzer"], plan["gruppe"], plan["home"]),
         "Odoo %s%s core at %s: %s" % (
             plan["odoo_version"] or "?", " (%s edition)" % plan["edition"] if plan["edition"] else "", k["pfad"],
             "SOURCE: files of the backup%s" % (" (%s)" % ", ".join(k["gruende"]) if k["gruende"] else "")
             if k["aus_backup"] else "SOURCE: public Git, clone of %s at %s%s%s" % (
                 k["remote"], k["commit"] or "the head of branch %s (commit unknown)" % k["zweig"],
                 " + local changes as a patch" if k["patch"] else "",
                 " + %d untracked files" % k["neu"] if k["neu"] else ""))]
    if plan["edition"] == "enterprise" and not k["aus_backup"]:
        z.append("WARNING this is an Enterprise installation but its core is NOT in the backup: a clone "
                 "of the public repository does not contain the Enterprise code.")
    for a in plan["addons"]:
        if a["pfad"] == k["pfad"]:
            continue
        z.append("Addons %s: SOURCE: files of the backup, %s files, %s bytes%s%s" % (
            a["pfad"], a["dateien"], a["bytes"],
            ", git %s%s" % (a["commit"][:12], " with local changes" if a["dirty"] else "") if a.get("commit") else "",
            ", %d directory links" % a["verweise"] if a["verweise"] else ""))
    for p in plan["addons_nicht_gesichert"]:
        z.append("WARNING addons path of the configuration is NOT in the backup: %s" % p)
    z += ["Configuration %s (%s)" % (plan["konfig_pfad"], "from the backup" if plan["konfig_gesichert"]
                                     else "NOT in the backup: a minimal one is written"),
          "Data directory %s, database %s (%d MiB dump), filestore %d MiB" % (
              plan["data_dir"], plan["db_name"] or "-", plan["db_bytes"] >> 20, plan["filestore_bytes"] >> 20),
          "Service %s (%s, %d drop-ins), HTTP port %s" % (
              plan["dienst"], "unit from the backup" if plan["unit_gesichert"] else "unit is generated",
              len(plan["dropins"]), plan["http_port"]),
          "wkhtmltopdf: %s; node: %s; rtlcss: %s" % (plan["wkhtmltopdf"] or "-", plan["node"] or "-",
                                                     plan["rtlcss"] or "-"),
          "Installed modules: %d; system packages installed by hand on the source: %d" % (
              plan["module"], len(plan["apt_manuell"]))]
    if plan["fehlend"]:
        z.append("Taken from defaults or to be given (--setze name=value): %s" % ", ".join(plan["fehlend"]))
    if plan["unvollstaendig"]:
        z.append("The source could not record: %s" % ", ".join(plan["unvollstaendig"]))
    if k["patch_fehlt"]:
        z.append("WARNING the core had local changes that could NOT be stored as a patch.")
    return z


# ---------------------------------------------------------------- files

def unter(wurzel, pfad):
    """An absolute path of the source below the root prefix."""
    if not pfad or not os.path.isabs(pfad) or "\x00" in pfad:
        raise P.Endgueltig("unsafe path in manifest")
    if ".." in pfad.split("/"):
        raise P.Endgueltig("unsafe path in manifest")
    return os.path.join(wurzel, pfad.lstrip("/")) if wurzel and wurzel != "/" else pfad


def verweise_herstellen(wurzel, pfad, verweise, melde=None):
    """Bring back the directory symlinks an addons path had: the content that
    was read through a link goes to where the link pointed (unless that place
    was restored anyway), then the link is set again. Returns (set, problems)."""
    gesetzt, probleme, orte = 0, [], []
    for v in sorted(verweise or [], key=lambda x: x.get("p") or ""):
        try:
            rel, text, echt = v.get("p") or "", v["ziel"], v["echt"]
            ort = unter(wurzel, pfad) if not rel else RS.sicherer_pfad(unter(wurzel, pfad), rel)
            orte.append((rel, text, echt, ort, unter(wurzel, echt)))
        except (KeyError, P.BackupFehler):
            probleme.append(str(v.get("p")))
    # first the content to where the links pointed (two links may share a target and only
    # one of them carries the content), then the links
    for rel, text, echt, ort, ziel in orte:
        if os.path.isdir(ort) and not os.path.islink(ort):
            if os.path.lexists(ziel):
                shutil.rmtree(ort)      # the target has its content from its own path
            else:
                os.makedirs(os.path.dirname(ziel), exist_ok=True)
                shutil.move(ort, ziel)
    for rel, text, echt, ort, ziel in orte:
        if os.path.islink(ort):
            gesetzt += 1        # repeated restore: already done
            continue
        if not os.path.isdir(ziel):
            probleme.append(rel or pfad)
            if melde:
                melde("link %s: target %s is not in the backup" % (rel or pfad, echt))
            continue
        os.makedirs(os.path.dirname(ort), exist_ok=True)
        # below a test prefix an absolute link would point outside of it
        os.symlink(ziel if (os.path.isabs(text) and wurzel not in ("", "/")) else text, ort)
        gesetzt += 1
    return gesetzt, probleme


def konfig_anpassen(text, plan):
    """The stored odoo.conf for the new machine: PostgreSQL is local (peer
    authentication of the system user), blanked secrets get a value again.
    Returns (text, notes)."""
    hinweise = []
    neu = {"db_host": "False", "db_port": "False", "db_user": plan["benutzer"], "db_password": "False"}
    aus, gesehen, bereich = [], set(), False
    for zeile in (text or "[options]\n").splitlines():
        if zeile.strip().startswith("["):
            bereich = zeile.strip().lower() == "[options]"
        m = re.match(r"^(\s*)([A-Za-z0-9_.-]+)(\s*=\s*)(.*)$", zeile)
        if m and bereich:
            name, wert = m.group(2), m.group(4).strip()
            gesehen.add(name)
            if name in neu:
                if wert not in (neu[name], "", "None"):
                    hinweise.append("%s set to %s (was %s)" % (
                        name, neu[name], "a secret" if name == "db_password" else wert))
                zeile = "%s%s%s%s" % (m.group(1), name, m.group(3), neu[name])
            elif name == "admin_passwd" and wert == "********":
                zeile = "%s%s%s%s" % (m.group(1), name, m.group(3), secrets.token_urlsafe(24))
                hinweise.append("admin_passwd (master password) was blanked in the backup: a new random "
                                "one was written into the configuration file")
            elif wert == "********":
                hinweise.append("%s was blanked in the backup: set it again" % name)
        aus.append(zeile)
    if not text:
        aus += ["addons_path = %s" % ",".join(plan["addons_pfade"]), "data_dir = %s" % plan["data_dir"],
                "http_port = %s" % plan["http_port"], "admin_passwd = %s" % secrets.token_urlsafe(24)]
        gesehen.update(("addons_path", "data_dir", "http_port"))
        hinweise.append("no configuration in the backup: a minimal one was written")
    for name, wert in neu.items():
        if name not in gesehen:
            aus.append("%s = %s" % (name, wert))
    return "\n".join(aus) + "\n", hinweise


def unit_auf_venv(text, programm, venv):
    """Let ExecStart of a unit use the Python of the restored virtual
    environment (the source ran on the system Python, whose packages the new
    machine does not have). Returns (text, changed)."""
    neu = "%s/bin/python" % venv
    aus, geaendert = [], False
    for zeile in text.splitlines():
        m = re.match(r"^(\s*ExecStart\s*=\s*[-@:+!]*)(\S+)(.*)$", zeile)
        if m and neu not in zeile:
            befehl = m.group(2)
            if os.path.basename(befehl).startswith("python") or (programm and befehl == programm):
                zeile, geaendert = m.group(1) + neu + m.group(3), True
            elif os.path.basename(befehl) in ("odoo-bin", "odoo"):
                zeile, geaendert = "%s%s %s%s" % (m.group(1), neu, befehl, m.group(3)), True
        aus.append(zeile)
    return "\n".join(aus) + "\n", geaendert


def _schreiben(pfad, text, modus=0o644):
    os.makedirs(os.path.dirname(pfad), exist_ok=True)
    tmp = pfad + ".bbtmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, modus)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, modus)
    os.replace(tmp, pfad)


def anforderungen(m):
    """requirements text with the package versions of the source."""
    return "".join("%s==%s\n" % (n, v) for n, v in sorted((m.get("python_pakete") or {}).items())
                   if n.lower() not in PIP_NIE and re.match(r"^[A-Za-z0-9._-]+$", n)
                   and re.match(r"^[A-Za-z0-9._+!-]+$", str(v)))


def dateien_schreiben(repo, m, plan, wurzel, arbeit, teile=("addons", "konfig", "dienst", "pakete", "kern"),
                      melde=None, takt=None):
    """Write the files of a server restore below ``wurzel``. Idempotent:
    a repeated call overwrites what an interrupted one left."""
    melde = melde or (lambda t: None)
    t = m.get("teile") or {}
    u = m.get("umgebung") or {}
    erg = {"addons": [], "verweise": 0, "verweis_probleme": [], "konfig": None, "konfig_hinweise": [],
           "unit": None, "dropins": [], "anforderungen": None, "kern_patch": None, "kern_neu": 0}
    os.makedirs(arbeit, mode=0o700, exist_ok=True)
    if "addons" in teile:
        for a in t.get("addons") or []:
            ziel = unter(wurzel, a["pfad"])
            n, b, _s = RS.dateien_schreiben(repo, a["index"], ziel, takt)
            os.makedirs(ziel, exist_ok=True)
            erg["addons"].append({"pfad": a["pfad"], "dateien": n, "bytes": b})
            melde("addons %s: %d files" % (a["pfad"], n))
        for a in t.get("addons") or []:     # links last: their targets may be other addons paths
            g, p = verweise_herstellen(wurzel, a["pfad"], a.get("verweise"), melde)
            erg["verweise"] += g
            erg["verweis_probleme"] += p
    if "konfig" in teile:
        text, hinweise = konfig_anpassen(konfig_text(repo, m), plan)
        ziel = unter(wurzel, plan["konfig_pfad"])
        _schreiben(ziel, text, 0o640)
        erg["konfig"], erg["konfig_hinweise"] = plan["konfig_pfad"], hinweise
    if "dienst" in teile:
        d = u.get("dienst") or {}
        text = d.get("unit") or UNIT_VORLAGE % {
            "benutzer": plan["benutzer"], "gruppe": plan["gruppe"], "venv": plan["venv"],
            "kern_pfad": plan["kern"]["pfad"], "konfig_pfad": plan["konfig_pfad"]}
        if d.get("unit") and not (u.get("python") or {}).get("venv"):
            text, geaendert = unit_auf_venv(text, (u.get("python") or {}).get("programm"), plan["venv"])
            if geaendert:
                erg["unit_hinweis"] = ("the source ran on the system Python; ExecStart of the unit now "
                                       "uses %s/bin/python" % plan["venv"])
        _schreiben(unter(wurzel, plan["unit_pfad"]), text)
        erg["unit"] = plan["unit_pfad"]
        for e in d.get("dropins") or []:
            _schreiben(unter(wurzel, e["pfad"]), e.get("text") or "")
            erg["dropins"].append(e["pfad"])
    if "pakete" in teile:
        erg["anforderungen"] = os.path.join(arbeit, "requirements-restore.txt")
        _schreiben(erg["anforderungen"], anforderungen(m))
    kern = u.get("kern") or {}
    if "kern" in teile and kern.get("patch"):
        erg["kern_patch"] = os.path.join(arbeit, "kern.patch")
        with open(erg["kern_patch"], "wb") as f:
            for stueck in repo.chunks_lesen(kern["patch"]):
                f.write(stueck)
    if "kern_neu" in teile and kern.get("neu"):
        n, _b, _s = RS.dateien_schreiben(repo, kern["neu"], unter(wurzel, plan["kern"]["pfad"]), takt)
        erg["kern_neu"] = n
        melde("core: %d untracked files written" % n)
    return erg


# ---------------------------------------------------------------- final check

def _anzahl(db, sql, env):
    code, aus, _e = RS._psql(db, sql, env, timeout=300)
    try:
        return int(aus) if code == 0 else None
    except ValueError:
        return None


def db_vergleichen(db, manifest, env):
    """Compare a restored database with the figures of the manifest."""
    t = (manifest.get("teile") or {}).get("db") or {}
    z = {"tabellen_soll": int(t.get("tabellen") or 0),
         "tabellen_ist": _anzahl(db, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'", env) or 0,
         "module_soll": len(manifest.get("module") or {}), "module_ist": 0,
         "zeilen_geprueft": 0, "zeilen_abweichend": 0}
    odoo = _anzahl(db, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' "
                       "AND tablename IN ('ir_module_module', 'res_users')", env) == 2
    if odoo:
        z["module_ist"] = _anzahl(db, "SELECT count(*) FROM ir_module_module WHERE state = 'installed'",
                                  env) or 0
    for e in t.get("stichprobe") or []:
        name = str(e.get("t") or "")
        if not name.replace("_", "").isalnum():
            continue
        z["zeilen_geprueft"] += 1
        if _anzahl(db, 'SELECT count(*) FROM "%s"' % name, env) != e.get("n"):
            z["zeilen_abweichend"] += 1
    return z, odoo


def anhaenge_vergleichen(db, fs_dir, manifest, env, anzahl=40):
    """Hash a random sample of attachments of a restored copy against the
    checksum in its database. Returns (checked, wrong or missing)."""
    fehlend = set(((manifest.get("teile") or {}).get("filestore") or {}).get("fehlend") or [])
    code, aus, _e = RS._psql(
        db, "SELECT store_fname || ' ' || coalesce(checksum, '') FROM ir_attachment "
            "WHERE store_fname IS NOT NULL AND store_fname <> '' ORDER BY random() LIMIT %d"
            % int(anzahl), env)
    geprueft = falsch = 0
    if code != 0:
        return 0, 0
    for zeile in aus.splitlines():
        name, _l, summe = zeile.partition(" ")
        if not name or name in fehlend:
            continue
        geprueft += 1
        try:
            h = hashlib.sha1()
            with open(RS.sicherer_pfad(fs_dir, name), "rb") as f:
                for block in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(block)
            if summe and h.hexdigest() != summe:
                falsch += 1
        except (OSError, P.BackupFehler):
            falsch += 1
    return geprueft, falsch


def module_ohne_code(module, addons_pfade, wurzel=""):
    """Installed modules for which no addons path holds a manifest."""
    da = set()
    for p in addons_pfade:
        try:
            ordner = unter(wurzel, p)
            for name in os.listdir(ordner):
                if os.path.isfile(os.path.join(ordner, name, "__manifest__.py")):
                    da.add(name)
        except (OSError, P.BackupFehler):
            continue
    return sorted(n for n in module if n not in da)


def http_status(host, port, pfad="/", host_kopf=None, timeout=30):
    """Status code of a GET (redirects are not followed) or None."""
    try:
        c = http.client.HTTPConnection(host, int(port), timeout=timeout)
        try:
            c.request("GET", pfad, headers={"Host": host_kopf} if host_kopf else {})
            return c.getresponse().status
        finally:
            c.close()
    except (OSError, http.client.HTTPException, ValueError):
        return None


def pruefen(m, plan, db=None, wurzel="", env=None, http=None, kern_pfade=(), anhaenge=40,
            neutralisiert=True):
    """The final check of a server restore. Returns a list of
    {"name", "ok" (True | False | None = not checked), "text"}."""
    aus = []

    def punkt(name, ok, text, **werte):
        aus.append({"name": name, "ok": ok, "text": text, "werte": werte})
    module = m.get("module") or {}
    pfade = list(plan["addons_pfade"]) + [p for p in kern_pfade if p not in plan["addons_pfade"]]
    ohne = module_ohne_code(module, pfade, wurzel)
    punkt("module_code", not ohne if module else None,
          "code of all %d installed modules is present" % len(module) if not ohne else
          "installed modules WITHOUT code on this machine: %s" % ", ".join(ohne), ohne_code=ohne)
    if db:
        z, odoo = db_vergleichen(db, m, env)
        punkt("tabellen", z["tabellen_ist"] == z["tabellen_soll"] if z["tabellen_soll"] else None,
              "tables %s of %s" % (z["tabellen_ist"], z["tabellen_soll"]),
              ist=z["tabellen_ist"], soll=z["tabellen_soll"])
        if odoo:
            punkt("module", z["module_ist"] == z["module_soll"],
                  "installed modules %s of %s" % (z["module_ist"], z["module_soll"]),
                  ist=z["module_ist"], soll=z["module_soll"])
        punkt("zeilen", (z["zeilen_abweichend"] == 0) if z["zeilen_geprueft"] else None,
              "row counts of %d tables compared, %d different%s" % (
                  z["zeilen_geprueft"], z["zeilen_abweichend"],
                  " (a neutralised or running copy may differ in a few)" if z["zeilen_abweichend"] else ""),
              geprueft=z["zeilen_geprueft"], abweichend=z["zeilen_abweichend"])
        if plan.get("filestore") and (m.get("teile") or {}).get("filestore"):
            n, falsch = anhaenge_vergleichen(db, unter(wurzel, plan["filestore"]), m, env, anhaenge)
            punkt("anhaenge", falsch == 0 if n else None, "attachments hashed: %d, wrong or missing: %d" % (n, falsch))
        if odoo:
            code, text, _e = RS._psql(
                db, "SELECT count(*) FILTER (WHERE active) FROM ir_cron WHERE id NOT IN (SELECT res_id FROM "
                    "ir_model_data WHERE module = 'base' AND name = 'autovacuum_job')", env)
            aktiv = _zahl(text, None) if code == 0 else None
            # "odoo-bin neutralize" adds an ACTIVE server with the host "invalid" on purpose: it
            # swallows every mail (base/data/neutralize.sql). It is the neutralisation, not a leak.
            code, text, _e = RS._psql(db, "SELECT count(*) FROM ir_mail_server s WHERE active "
                                          "AND (to_jsonb(s) ->> 'smtp_host') IS DISTINCT FROM 'invalid'", env)
            mail = _zahl(text, None) if code == 0 else None
            if neutralisiert:
                punkt("neutralisiert", aktiv == 0 and mail in (0, None),
                      "neutralised: %s active crons, %s active mail servers" % (aktiv, mail))
            else:
                punkt("produktiv", None, "PRODUCTIVE restore: %s active crons, %s active mail servers"
                      % (aktiv, mail))
    if http:
        host, _d, port = http.rpartition(":")
        s = http_status(host or "127.0.0.1", port, "/web/login")
        punkt("login", s == 200, "/web/login answers %s" % s, status=s)
        seiten = []
        if db:
            code, text, _e = RS._psql(db, "SELECT coalesce(domain, '') FROM website ORDER BY id", env)
            seiten = text.splitlines() if code == 0 else []
        for domain in seiten:
            kopf = re.sub(r"^https?://", "", domain.strip()).split("/")[0]
            if not kopf:
                continue
            s = http_status(host or "127.0.0.1", port, "/", kopf)
            punkt("website %s" % kopf, s in (200, 301, 302, 303, 307, 308) if s else False,
                  "home page with Host %s answers %s" % (kopf, s), status=s)
    return aus


def ergebnis(m, plan, punkte, db=None, http=None, neutralisiert=True, dienst_aktiv=None):
    """The result of the final check for a program that goes on working with
    the restored instance (e.g. takes screenshots of it)."""
    nach = {p["name"]: p for p in punkte}
    k = plan["kern"]
    host, _d, port = (http or "").rpartition(":")
    return {
        "v": 1, "ok": not any(p["ok"] is False for p in punkte),
        "snapshot": plan["snapshot"], "stand": plan["stand"],
        "modus": "neutralisiert" if neutralisiert else "produktiv", "edition": plan["edition"] or None,
        "odoo_version": plan["odoo_version"], "db_name": db or plan["db_name"],
        "dienst": plan["dienst"], "dienst_aktiv": None if dienst_aktiv is None else dienst_aktiv == "1",
        "url": "http://%s:%s" % (host or "127.0.0.1", port or plan["http_port"]),
        "http_port": int(port or plan["http_port"]),
        "module_soll": plan["module"],
        "pruefungen": [{"name": p["name"], "ok": p["ok"], "text": p["text"],
                        **({"werte": p["werte"]} if p.get("werte") else {})} for p in punkte],
        "websites": [{"host": n[len("website "):], "ok": p["ok"], "status": (p.get("werte") or {}).get("status")}
                     for n, p in nach.items() if n.startswith("website ")],
        "pfade": {"kern": k["pfad"], "venv": plan["venv"], "konfig": plan["konfig_pfad"],
                  "data_dir": plan["data_dir"], "filestore": plan["filestore"],
                  "addons": [a["pfad"] for a in plan["addons"]], "unit": plan["unit_pfad"]},
    }


def pruefung_text(punkte):
    marke = {True: "OK     ", False: "FAILED ", None: "SKIPPED"}
    return ["%s %-14s %s" % (marke[p["ok"]], p["name"], p["text"]) for p in punkte]


def als_json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2)
