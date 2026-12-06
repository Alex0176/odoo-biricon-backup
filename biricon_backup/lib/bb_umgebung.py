# SPDX-License-Identifier: AGPL-3.0-or-later
"""Environment manifest of a backup: what a bare server needs to become the
same machine again.  No Odoo import.

It is stored inside the (encrypted) manifest of every snapshot under the key
``umgebung`` and read by ``bbackup server`` / ``restore_server.sh``:
operating system, PostgreSQL role and extensions, Python, the Odoo core
(path, Git remote and commit, local changes as a patch), all addons paths of
the configuration, the service unit with its drop-ins, system packages
installed by hand, locale, time zone, wkhtmltopdf and node tools.

Collecting never fails a backup: what cannot be read is left out and named
in ``unvollstaendig``.
"""
import os
import platform
import re
import shutil
import subprocess
import sys

from . import bb_quelle as Q

VERSION = 1
TEXT_MAX = 64 * 1024                # unit file, drop-in
PATCH_MAX = 64 * 1024 * 1024        # local changes of the core as a patch
NEU_MAX_DATEIEN = 5000              # untracked files of the core
NEU_MAX_BYTES = 256 * 1024 * 1024


def _lauf(befehl, timeout=30, env=None, roh=False):
    """stdout of a command or None."""
    try:
        r = subprocess.run(befehl, capture_output=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout if roh else r.stdout.decode("utf-8", "replace").strip()


def _datei(pfad, grenze=TEXT_MAX):
    try:
        with open(pfad, encoding="utf-8", errors="replace") as f:
            return f.read(grenze)
    except OSError:
        return None


def os_angaben(wurzel="/"):
    """Distribution from os-release."""
    aus = {"arch": platform.machine(), "kernel": platform.release()}
    text = _datei(os.path.join(wurzel, "etc/os-release")) or ""
    for zeile in text.splitlines():
        k, _g, v = zeile.partition("=")
        v = v.strip().strip('"')
        if k == "ID":
            aus["id"] = v
        elif k == "VERSION_ID":
            aus["version_id"] = v
        elif k == "VERSION_CODENAME":
            aus["codename"] = v
        elif k == "PRETTY_NAME":
            aus["name"] = v
    return aus


def zeitzone(wurzel="/"):
    text = (_datei(os.path.join(wurzel, "etc/timezone")) or "").strip()
    if text:
        return text
    try:
        ziel = os.path.realpath(os.path.join(wurzel, "etc/localtime"))
    except OSError:
        return None
    return ziel.split("zoneinfo/", 1)[1] if "zoneinfo/" in ziel else None


def locale_angaben(wurzel="/"):
    aus = {}
    for zeile in (_datei(os.path.join(wurzel, "etc/default/locale")) or "").splitlines():
        k, g, v = zeile.strip().partition("=")
        if g and re.match(r"^(LANG|LANGUAGE|LC_[A-Z]+)$", k):
            aus[k] = v.strip().strip('"')
    if not aus:
        aus = {k: v for k, v in os.environ.items() if k == "LANG" or k.startswith("LC_")}
    return aus


def apt_manuell():
    """Packages somebody asked for (not pulled in as a dependency)."""
    if not shutil.which("apt-mark"):
        return None
    text = _lauf(["apt-mark", "showmanual"], timeout=60)
    if text is None:
        return None
    return sorted(z.strip() for z in text.splitlines() if re.match(r"^[a-z0-9][a-z0-9+.:-]+$", z.strip()))


def programm_version(name, argument="--version"):
    pfad = shutil.which(name)
    if not pfad:
        return None
    text = _lauf([pfad, argument], timeout=15)
    return (text or "").splitlines()[0][:120] if text else "?"


def benutzer_angaben():
    aus = {"name": None, "gruppe": None, "home": os.path.expanduser("~")}
    try:
        import grp
        import pwd
        p = pwd.getpwuid(os.getuid())
        aus.update(name=p.pw_name, home=p.pw_dir, shell=p.pw_shell, uid=p.pw_uid,
                   gruppe=grp.getgrgid(p.pw_gid).gr_name,
                   gruppen=sorted(g.gr_name for g in grp.getgrall() if p.pw_name in g.gr_mem))
    except (ImportError, KeyError, OSError):
        pass
    return aus


def dienst_erkennen(cgroup_text=None):
    """Name of the systemd service this process belongs to, or None."""
    if cgroup_text is None:
        cgroup_text = _datei("/proc/self/cgroup") or ""
    for zeile in cgroup_text.splitlines():
        for teil in reversed(zeile.rsplit(":", 1)[-1].split("/")):
            if teil.endswith(".service") and not teil.startswith("user@"):
                return teil
    return None


UNIT_ORDNER = ("/etc/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system")
RE_DIENST = re.compile(r"^[A-Za-z0-9@_.:-]+\.service$")


def dienst_fluechtig(name):
    """A transient unit (``systemd-run``, a session scope): it exists only
    while its process runs and is never the service of an Odoo."""
    return (not name or name.endswith(".scope") or name.startswith(("run-", "session-", "user@"))
            or not RE_DIENST.match(name))


def _systemctl(argumente):
    return _lauf(["systemctl"] + list(argumente), timeout=20) if shutil.which("systemctl") else None


def _einheiten(text):
    """Output of ``systemctl show`` for one or many units -> {name: {key: value}}."""
    aus, block = {}, {}
    for zeile in (text or "").splitlines() + [""]:
        if not zeile.strip():
            if block.get("Id"):
                aus[block["Id"]] = block
            block = {}
            continue
        k, _g, v = zeile.partition("=")
        block.setdefault(k, v)
    return aus


def _start_woerter(text):
    """The words of the start command: from ``ExecStart={ ... argv[]=... ; ...}``
    as ``systemctl show`` prints it, or from the ExecStart lines of a unit file."""
    woerter = []
    for teil in re.findall(r"argv\[\]=(.*?) ; ", text or ""):
        woerter += teil.split()
    if not woerter:
        for zeile in (text or "").splitlines():
            z = zeile.strip()
            if z.startswith("ExecStart="):
                woerter += z[len("ExecStart="):].lstrip("-@+!:").split()
    return [w.strip("'\"") for w in woerter]


def _gleicher_pfad(a, b):
    try:
        return bool(a and b) and os.path.realpath(a) == os.path.realpath(b)
    except (OSError, ValueError):
        return False


def start_passt(text, konfig_pfad=None, odoo_bin=None):
    """Whether a start command is the one of THIS Odoo.  If it names a
    configuration file (``-c`` / ``--config``) and ours is known, that
    decides: another file is another instance, even with the same odoo-bin.
    Otherwise the same odoo-bin counts; if neither is known, any odoo-bin."""
    woerter = _start_woerter(text)
    genannt = []
    for i, w in enumerate(woerter):
        if w in ("-c", "--config") and i + 1 < len(woerter):
            genannt.append(woerter[i + 1])
        elif w.startswith("--config="):
            genannt.append(w[len("--config="):])
        elif w.startswith("-c") and len(w) > 2 and not w.startswith("--"):
            genannt.append(w[2:])
    if konfig_pfad and genannt:
        return any(_gleicher_pfad(g, konfig_pfad) for g in genannt)
    if odoo_bin:
        return any(_gleicher_pfad(w, odoo_bin) for w in woerter)
    return not konfig_pfad and any(os.path.basename(w) == "odoo-bin" for w in woerter)


def dienst_plausibel(name, konfig_pfad=None, odoo_bin=None, zeige=None, ordner=None):
    """A unit counts as the Odoo service only if it is no transient unit, has
    a unit file, and its ExecStart names this Odoo."""
    ordner = ordner or UNIT_ORDNER
    if dienst_fluechtig(name):
        return False
    e = _einheiten((zeige or _systemctl)(["show", name, "-p", "Id", "-p", "FragmentPath", "-p", "ExecStart"])
                   ).get(name) or {}
    pfad = e.get("FragmentPath") or next(
        (os.path.join(o, name) for o in ordner if os.path.isfile(os.path.join(o, name))), None)
    if not pfad or "/transient/" in pfad or pfad.startswith("/run/"):
        return False
    return start_passt(e.get("ExecStart") or _datei(pfad), konfig_pfad, odoo_bin)


def dienst_suchen(konfig_pfad=None, odoo_bin=None, zeige=None, ordner=None):
    """The service whose ExecStart names this configuration file or this
    odoo-bin: among the loaded units, then among the unit files.  None if
    there is none or the answer is not unique - a guess would be restored
    as the service of the new server."""
    if not konfig_pfad and not odoo_bin:
        return None
    ordner = ordner or UNIT_ORDNER
    treffer = set()
    alle = _einheiten((zeige or _systemctl)(
        ["show", "--type=service", "--all", "-p", "Id", "-p", "FragmentPath", "-p", "ExecStart", "*"]))
    for name, e in alle.items():
        pfad = e.get("FragmentPath") or ""
        if not dienst_fluechtig(name) and pfad and "/transient/" not in pfad and not pfad.startswith("/run/") \
                and start_passt(e.get("ExecStart"), konfig_pfad, odoo_bin):
            treffer.add(name)
    if not treffer:
        for o in ordner:
            try:
                namen = sorted(os.listdir(o))
            except OSError:
                continue
            for name in namen:
                if name not in treffer and not dienst_fluechtig(name) and os.path.isfile(os.path.join(o, name)) \
                        and start_passt(_datei(os.path.join(o, name)), konfig_pfad, odoo_bin):
                    treffer.add(name)
    if len(treffer) > 1 and konfig_pfad and odoo_bin:
        # several units start the same odoo-bin: only the configuration file tells them apart
        genau = {n for n in treffer if dienst_plausibel(n, konfig_pfad, None, zeige, ordner)}
        treffer = genau or treffer
    return treffer.pop() if len(treffer) == 1 else None


def dienst_bestimmen(kandidat, konfig_pfad=None, odoo_bin=None, gemerkt=None, zeige=None, ordner=None):
    """Which unit is the service of this Odoo -> (name or None, how it was
    found: 'cgroup', 'gemerkt', 'gesucht' or 'unbekannt').

    ``kandidat`` comes from the cgroup of the process that started the run.
    That is the service when Odoo itself started it - but a run started by
    hand (odoo shell, a script, systemd-run) sits in a transient unit like
    ``run-p22605-i22905.service``.  Such a name must never reach the manifest:
    the restore would write it back as the service of the server."""
    if dienst_plausibel(kandidat, konfig_pfad, odoo_bin, zeige, ordner):
        return kandidat, "cgroup"
    if gemerkt and gemerkt != kandidat and dienst_plausibel(gemerkt, konfig_pfad, odoo_bin, zeige, ordner):
        return gemerkt, "gemerkt"
    name = dienst_suchen(konfig_pfad, odoo_bin, zeige, ordner)
    return (name, "gesucht") if name else (None, "unbekannt")


def _merk_lesen(datei):
    try:
        with open(datei, encoding="utf-8") as f:
            name = f.read(300).strip()
        return name if RE_DIENST.match(name) else None
    except (OSError, UnicodeError, TypeError):
        return None


def _merk_schreiben(datei, name):
    try:
        with open(datei + ".tmp", "w", encoding="utf-8") as f:
            f.write(name + "\n")
        os.replace(datei + ".tmp", datei)
    except (OSError, TypeError):
        pass


def dienst_angaben(name):
    """Unit file and drop-ins of a service (text; may hold Environment= lines,
    which is why this only ever lives inside the encrypted manifest)."""
    if not name or not RE_DIENST.match(name):
        return None
    aus = {"name": name, "unit_pfad": None, "unit": None, "dropins": [], "aktiviert": None}
    text = _systemctl(["show", name, "-p", "FragmentPath", "-p", "DropInPaths", "-p", "UnitFileState"])
    pfade = []
    for zeile in (text or "").splitlines():
        k, _g, v = zeile.partition("=")
        if k == "FragmentPath" and v:
            aus["unit_pfad"] = v
        elif k == "DropInPaths" and v:
            pfade = v.split()
        elif k == "UnitFileState":
            aus["aktiviert"] = v == "enabled"
    if not aus["unit_pfad"]:
        for ordner in UNIT_ORDNER:
            if os.path.isfile(os.path.join(ordner, name)):
                aus["unit_pfad"] = os.path.join(ordner, name)
                break
    if aus["unit_pfad"]:
        aus["unit"] = _datei(aus["unit_pfad"])
        if not pfade and os.path.isdir(aus["unit_pfad"] + ".d"):
            pfade = sorted(os.path.join(aus["unit_pfad"] + ".d", n)
                           for n in os.listdir(aus["unit_pfad"] + ".d") if n.endswith(".conf"))
    for p in pfade:
        t = _datei(p)
        if t is not None:
            aus["dropins"].append({"pfad": p, "text": t})
    return aus


def postgres_angaben(sitzung):
    """Role and extensions through the open snapshot session."""
    aus = {}
    try:
        z = sitzung.abfrage("SELECT rolname, rolcreatedb, rolsuper, rolreplication FROM pg_roles "
                            "WHERE rolname = current_user")
        if z:
            aus["rolle"] = {"name": z[0][0], "createdb": z[0][1] == "t", "superuser": z[0][2] == "t",
                            "replication": z[0][3] == "t"}
        aus["erweiterungen"] = [{"name": e[0], "version": e[1]} for e in sitzung.abfrage(
            "SELECT extname, extversion FROM pg_extension WHERE extname <> 'plpgsql' ORDER BY 1")]
        aus["besitzer"] = sitzung.wert(
            "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()")
    except Exception:       # noqa: B902 - never fails the backup
        aus["unvollstaendig"] = True
    return aus


def _git(pfad, *a, roh=False, timeout=120):
    return _lauf(["git", "-C", pfad] + list(a), timeout=timeout, roh=roh,
                 env=dict(os.environ, GIT_OPTIONAL_LOCKS="0", LC_ALL="C"))


OEFFENTLICH = re.compile(r"^(https://|git://|ssh://git@|git@)github\.com[:/]odoo/odoo(\.git)?/?$")


def _neue_dateien(pfad):
    roh = _git(pfad, "ls-files", "--others", "--exclude-standard", "-z", roh=True, timeout=300)
    namen = [n.decode("utf-8", "surrogateescape") for n in (roh or b"").split(b"\0") if n]
    return [n for n in namen if not n.endswith(Q.AUSLASSEN_ENDUNG)
            and not any(t in Q.AUSLASSEN_ORDNER for t in n.split("/"))]


def kern_pruefen(pfad, edition="community", modus="auto", paket=False):
    """Decide how the Odoo core is backed up.

    Only a core that is provably the Community edition at a commit of the
    public repository (plus, at most, local changes that fit into a patch)
    may be fetched again with Git.  In every other case the whole core is
    backed up as files: Enterprise (the licensed code cannot be fetched by a
    restore), no Git checkout, a package installation, another remote, a
    commit that no branch of the remote contains, changes that cannot be
    stored as a patch - or because the plan says so.

    Returns {"dateien": bool, "gruende": [...], "patch": bytes or None}."""
    gruende, patch = [], None
    if modus == "immer":
        gruende.append("immer")
    if edition == "enterprise":
        gruende.append("enterprise")
    if paket:
        gruende.append("paket")
    stand = Q.git_stand(pfad)
    if not stand:
        gruende.append("kein_git")
    else:
        if not OEFFENTLICH.match(stand.get("remote") or ""):
            gruende.append("remote_nicht_oeffentlich")
        if not _git(pfad, "branch", "-r", "--contains", stand["commit"]):
            gruende.append("commit_nicht_oeffentlich")
        if stand["dirty"]:
            patch = _git(pfad, "diff", "HEAD", "--binary", "--no-color", "--no-ext-diff", roh=True, timeout=600)
            if patch is None or len(patch) > PATCH_MAX:
                gruende.append("patch_fehlt")
                patch = None
        neu, menge = _neue_dateien(pfad), 0
        for n in neu[:NEU_MAX_DATEIEN + 1]:
            try:
                menge += os.path.getsize(os.path.join(pfad, n))
            except OSError:
                pass
        if len(neu) > NEU_MAX_DATEIEN or menge > NEU_MAX_BYTES:
            gruende.append("aenderungen_zu_gross")
    return {"dateien": bool(gruende), "gruende": gruende, "patch": patch}


def kern_angaben(pfad, schreiber=None, arbeit=None, takt=None, gesichert=(), pruefung=None):
    """The Odoo core: where it is and which commit. Local changes of tracked
    files are stored as a binary patch, untracked files as files - so that a
    clone of exactly this commit plus both gives the core as it was."""
    if not pfad:
        return None
    aus = {"pfad": pfad, "git": False, "gesichert": any(
        pfad == g or pfad.startswith(g.rstrip("/") + "/") for g in gesichert)}
    if pruefung is not None:
        aus["dateien_gruende"] = list(pruefung.get("gruende") or [])
    stand = Q.git_stand(pfad)
    if not stand:
        return aus
    aus.update(git=True, commit=stand["commit"], remote=stand["remote"], dirty=stand["dirty"])
    aus["zweig"] = _git(pfad, "rev-parse", "--abbrev-ref", "HEAD")
    aus["flach"] = _git(pfad, "rev-parse", "--is-shallow-repository") == "true"
    if schreiber is None or aus["gesichert"]:
        return aus
    if stand["dirty"]:
        patch = pruefung["patch"] if pruefung and pruefung.get("patch") is not None else _git(
            pfad, "diff", "HEAD", "--binary", "--no-color", "--no-ext-diff", roh=True, timeout=600)
        if patch is None or len(patch) > PATCH_MAX:
            aus["patch_fehlt"] = True
        elif patch:
            g = schreiber.repo.chunker["fest"]
            aus["patch"] = [schreiber.hinzu(patch[i:i + g]) for i in range(0, len(patch), g)]
            aus["patch_bytes"] = len(patch)
    namen = _neue_dateien(pfad)
    if namen:
        eintraege, menge = [], 0
        for n in sorted(namen):
            voll = os.path.join(pfad, n)
            try:
                st = os.stat(voll)
                if not os.path.isfile(voll):
                    continue
                menge += st.st_size
                if len(eintraege) >= NEU_MAX_DATEIEN or menge > NEU_MAX_BYTES:
                    aus["neu_ausgelassen"] = True
                    break
                cids = [schreiber.hinzu(c) for c in Q.datei_chunks(voll, schreiber.repo.chunker["fest"], takt)]
                eintraege.append({"p": n, "s": st.st_size, "m": int(st.st_mtime),
                                  "x": st.st_mode & 0o7777, "c": cids})
            except (OSError, UnicodeError):
                aus["neu_ausgelassen"] = True
        if eintraege:
            aus["neu"] = schreiber.index_schreiben(eintraege, arbeit)
            aus["neu_dateien"] = len(eintraege)
    return aus


def erfassen(angaben=None, schreiber=None, arbeit=None, takt=None, addons=(), kern_pruefung=None,
             merk_datei=None):
    """Build the environment manifest.

    ``angaben``: what only the Odoo process knows (``kern_pfad``, ``odoo_bin``,
    ``addons_pfade``, ``konfig_pfad``, ``data_dir``, ``dienst``, ``http_port``,
    ``gevent_port``, ``proxy_mode``, ``logfile``, ``db_host``, ``edition``,
    ``paket``).
    ``addons``: the addons parts of the manifest (paths that are backed up as
    files).  The database part is added by the run (``postgres``).
    ``merk_datei``: where the service that was last recognised is remembered
    between runs (a run started by hand does not know it)."""
    a = dict(angaben or {})
    fehlt = []
    u = {"v": VERSION, "edition": a.get("edition") if a.get("edition") in ("community", "enterprise") else None,
         "paket_installation": bool(a.get("paket")), "os": os_angaben(), "zeitzone": zeitzone(), "locale": locale_angaben(),
         "python": {"version": platform.python_version(), "programm": sys.executable,
                    "venv": sys.prefix if sys.prefix != getattr(sys, "base_prefix", sys.prefix) else None},
         "benutzer": benutzer_angaben(),
         "wkhtmltopdf": programm_version("wkhtmltopdf"),
         "node": programm_version("node"), "rtlcss": programm_version("rtlcss"),
         "apt_manuell": apt_manuell(),
         "addons_pfade": list(a.get("addons_pfade") or []),
         "konfig": {"pfad": a.get("konfig_pfad"), "data_dir": a.get("data_dir"),
                    "http_port": a.get("http_port"), "gevent_port": a.get("gevent_port"),
                    "proxy_mode": bool(a.get("proxy_mode")), "logfile": a.get("logfile"),
                    "db_host": a.get("db_host") or None, "workers": a.get("workers")},
         "odoo_bin": a.get("odoo_bin")}
    gesichert = [x.get("pfad") for x in addons if x.get("pfad")]
    try:
        u["kern"] = kern_angaben(a.get("kern_pfad"), schreiber, arbeit, takt, gesichert, kern_pruefung)
    except Exception:       # noqa: B902
        u["kern"] = {"pfad": a.get("kern_pfad"), "git": False}
        fehlt.append("kern")
    try:
        name, herkunft = dienst_bestimmen(a.get("dienst"), a.get("konfig_pfad"), a.get("odoo_bin"),
                                          _merk_lesen(merk_datei) if merk_datei else None)
        u["dienst"] = dienst_angaben(name) if name else None
        u["dienst_herkunft"] = herkunft
        if name and merk_datei and herkunft != "gemerkt":
            _merk_schreiben(merk_datei, name)
        if not name and (a.get("dienst") or shutil.which("systemctl")):
            # (a machine without systemd has no service to name: nothing is missing there)
            u["dienst_verworfen"] = a.get("dienst") or None     # what the cgroup said, for the log only
            fehlt.append("dienst")
    except Exception:       # noqa: B902
        u["dienst"] = None
        fehlt.append("dienst")
    if a.get("kern_pfad") and not (u["kern"] or {}).get("git") and not (u["kern"] or {}).get("gesichert"):
        fehlt.append("kern_commit")
    if (u["kern"] or {}).get("patch_fehlt") or (u["kern"] or {}).get("neu_ausgelassen"):
        fehlt.append("kern_aenderungen")
    nicht = [p for p in u["addons_pfade"] if not _abgedeckt(p, gesichert, a.get("kern_pfad"))]
    if nicht:
        u["addons_nicht_gesichert"] = nicht
        fehlt.append("addons")
    if u["edition"] == "enterprise" and not (u["kern"] or {}).get("gesichert"):
        fehlt.append("enterprise_kern")       # licensed code that no restore can fetch
    u["unvollstaendig"] = fehlt
    return u


def _abgedeckt(pfad, gesichert, kern):
    """True if an addons path is backed up as files or belongs to the core."""
    echt = os.path.realpath(pfad)
    for g in list(gesichert) + ([kern] if kern else []):
        ge = os.path.realpath(g)
        if echt == ge or echt.startswith(ge.rstrip("/") + "/"):
            return True
    return False
