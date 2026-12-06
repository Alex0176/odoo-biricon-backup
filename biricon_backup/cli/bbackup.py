#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""bbackup - stand-alone tool of Biricon Backup. Runs WITHOUT Odoo.

Needs Python >= 3.10, the package ``cryptography`` and, for databases, the
PostgreSQL client programs (psql, pg_dump, pg_restore, createdb).

  bbackup init     create a repository and show the recovery key once
  bbackup backup   run a backup (full or difference)
  bbackup list     list the snapshots
  bbackup restore  restore a snapshot into a NEW database / folder
  bbackup verify   verify a snapshot (present | intact | content)
  bbackup prune    retention for self-managed targets
  bbackup key      check a recovery key, passphrase or repository key against the repository
  bbackup pitr     point-in-time recovery: check | base | wal | restore | drop-slot
  bbackup server   restore of a whole server: plan | dateien | pruefung
                   (used by restore_server.sh)
  bbackup run      run a job file (this is what Odoo starts)
  bbackup report   send the report of a finished job again

The database connection comes from the usual environment variables
(PGHOST, PGPORT, PGUSER, PGPASSWORD).  Exit codes: 0 ok, 3 wrong key or
passphrase, 4 snapshot not found, 2 any other error.  Secrets are best given in the
environment, not as arguments: BBACKUP_SCHLUESSEL (recovery key or
passphrase), BBACKUP_REPO_SCHLUESSEL (the repository key itself, as it stands
in the key file of the instance: 64 hexadecimal characters), BBACKUP_CODE (restore code of the cloud), BBACKUP_TOKEN (read
token of the cloud that was issued already), BBACKUP_ZIEL_GEHEIMNIS
(password of the target).
"""
import argparse
import getpass
import json
import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import bb_crypto as C     # noqa: E402
from lib import bb_lauf as L       # noqa: E402
from lib import bb_proto as P      # noqa: E402
from lib import bb_repo as R       # noqa: E402
from lib import bb_restore         # noqa: E402


def _zustand(a):
    return os.path.abspath(a.zustand or os.path.join(
        os.path.expanduser("~"), ".biricon_backup", getattr(a, "db", None) or "standard"))


def _benutzer(u):
    import urllib.parse
    return urllib.parse.unquote(u.username or "")


def _ziel_beschreibung(a):
    z = a.ziel
    if z.startswith("cloud:"):
        d = {"art": "cloud", "url": z[6:], "repo_id": a.repo, "instanz_id": a.instanz_id,
             "server_id": a.server_id}
        if getattr(a, "standort", None):
            d["standort"] = a.standort
        code = getattr(a, "code", None) or os.environ.get("BBACKUP_CODE")
        if code:
            d["code"] = code
        token = getattr(a, "token", None) or os.environ.get("BBACKUP_TOKEN")
        if token:       # a read token that was issued already (no restore code needed)
            d["token"] = token
        return d
    if z.startswith("sftp://"):
        import urllib.parse
        u = urllib.parse.urlsplit(z)
        return {"art": "sftp", "host": u.hostname, "port": u.port or 22, "benutzer": _benutzer(u),
                "pfad": u.path, "host_key": a.host_key,
                "mit_schluessel": bool(getattr(a, "sftp_schluessel", False))}
    if z.startswith(("ftp://", "ftps://")):
        import urllib.parse
        u = urllib.parse.urlsplit(z)
        return {"art": "ftp", "host": u.hostname, "port": u.port or 21, "benutzer": _benutzer(u),
                "pfad": u.path, "tls": u.scheme == "ftps", "ca_datei": getattr(a, "ca_datei", None)}
    if z.startswith("smb://"):
        import urllib.parse
        u = urllib.parse.urlsplit(z)
        freigabe, _t, pfad = u.path.lstrip("/").partition("/")
        return {"art": "smb", "host": u.hostname, "port": u.port or 445, "benutzer": _benutzer(u),
                "freigabe": freigabe, "pfad": pfad}
    return {"art": "lokal", "pfad": os.path.abspath(z),
            "nur_anhaengen": bool(getattr(a, "nur_anhaengen", False))}


def _mk_datei(a, repo_id):
    return a.schluesseldatei or os.path.join(_zustand(a), "repo-%s.key" % repo_id)


def _instanz_datei(a):
    pfad = getattr(a, "instanz_datei", None) or os.path.join(_zustand(a), "instanz.key")
    if not os.path.exists(pfad):
        C.datei_schreiben_geheim(pfad, P.schluessel_neu().hex().encode())
    return pfad


def _repo_schluessel(a):
    """The repository key given directly (not through the key file of the
    state folder): environment, --repo-schluessel or --repo-schluessel-datei.
    It is the very key of the key file, no other format."""
    text = os.environ.get("BBACKUP_REPO_SCHLUESSEL") or getattr(a, "repo_schluessel", None)
    datei = getattr(a, "repo_schluessel_datei", None)
    if text:
        return C.mk_aus_text(text)
    if datei:
        return C.mk_datei_lesen(datei)
    return None


def _repo_schluessel_setzen(repo, mk):
    repo.schluessel = C.Schluessel(mk, repo.repo_id)
    if repo.schluessel_passt() is False:
        raise C.SchluesselFehler("the repository key does not belong to this repository")
    return repo


def _repo(a, zweck="lesen"):
    """Open the repository with repository key, key file, recovery key or passphrase."""
    beschr = _ziel_beschreibung(a)
    seed = None
    if beschr["art"] == "cloud" and not beschr.get("code") and not beschr.get("token"):
        seed = bytes.fromhex(C.datei_lesen_geheim(_instanz_datei(a)).strip().decode())
    direkt = _repo_schluessel(a)        # before the target is opened: a malformed key costs no connection
    ziel = L.ziel_oeffnen(beschr, zweck, seed)
    repo = R.Repo.oeffnen(ziel)
    if direkt is not None:
        return _repo_schluessel_setzen(repo, direkt)
    datei = _mk_datei(a, repo.repo_id)
    if os.path.exists(datei):
        mk = C.mk_datei_lesen(datei)
    else:
        geheimnis = os.environ.get("BBACKUP_SCHLUESSEL") or getattr(a, "schluessel", None)
        if not geheimnis:
            if not sys.stdin.isatty():
                raise C.SchluesselFehler(
                    "no key file; give the recovery key or passphrase in BBACKUP_SCHLUESSEL")
            geheimnis = getpass.getpass("Recovery key or passphrase: ")
        mk = repo.mk_aus_geheimnis(geheimnis.strip())
    repo.schluessel = C.Schluessel(mk, repo.repo_id)
    return repo


def cmd_init(a):
    beschr = _ziel_beschreibung(a)
    repo_id = a.repo or P.neue_uuid()
    seed = None
    if beschr["art"] == "cloud":
        beschr["repo_id"] = repo_id
        seed = bytes.fromhex(C.datei_lesen_geheim(_instanz_datei(a)).strip().decode())
    ziel = L.ziel_oeffnen(beschr, "sichern", seed)
    ziel.pruefen()
    mk, wk = os.urandom(32), C.wk_neu()
    datei = _mk_datei(a, repo_id)
    C.datei_schreiben_geheim(datei, mk.hex().encode())
    modul = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        werkzeug = R.werkzeug_bauen(modul) if os.path.isdir(os.path.join(modul, "lib")) else None
    except OSError:
        werkzeug = None
    passphrase = os.environ.get("BBACKUP_PASSPHRASE") or None
    try:
        R.Repo.anlegen(ziel, repo_id, mk, a.db_kennung or "", a.kompression, wk, passphrase, werkzeug)
    except Exception:
        os.unlink(datei)
        raise
    print("Repository %s created." % repo_id)
    print("Key file: %s (never back this file up into the repository)" % datei)
    print()
    print("RECOVERY KEY - shown only once. Print it and keep it away from this server:")
    print()
    print("    " + C.wk_text(wk))
    print()
    print("Without key file, recovery key or passphrase the backups cannot be read by anybody.")
    return 0


def cmd_backup(a):
    beschr = _ziel_beschreibung(a)
    seed = bytes.fromhex(C.datei_lesen_geheim(_instanz_datei(a)).strip().decode())
    ziel = L.ziel_oeffnen(dict(beschr), "sichern", seed)
    repo_id = R.Repo.oeffnen(ziel).repo_id
    ziel.schliessen()
    job = {
        "art": "voll" if a.voll else "differenz", "db": a.db, "repo_id": repo_id,
        "plan_id": a.plan_id, "plan_name": a.plan_name or "bbackup",
        "ziel": beschr, "zustand_dir": _zustand(a),
        "schluessel": {"mk_datei": _mk_datei(a, repo_id), "instanz_datei": _instanz_datei(a)},
        "quellen": {"db": bool(a.db), "filestore": a.filestore,
                    "addons": [p for p in (a.addons or "").split(",") if p],
                    "konfig": a.konfig, "ohne_daten": a.ohne_daten or []},
        "grenzen": {"max_stunden": a.max_stunden, "bandbreite_kib_s": a.bandbreite,
                    "pause_last": a.pause_last, "pause_mem_mb": a.pause_mem,
                    "reserve_prozent": a.reserve_prozent, "reserve_mb": a.reserve_mb},
        "pruefung": {"stufe": a.pruefung, "prozent": a.stichprobe},
    }
    erg = L.Lauf(job).ausfuehren()
    _ausgabe(a, erg)
    return 0 if erg["status"] in ("ok", "warnung") else (3 if erg["status"] == "abgebrochen" else 2)


def _ausgabe(a, erg):
    if getattr(a, "json", False):
        print(json.dumps(erg, ensure_ascii=False, sort_keys=True))
        return
    b = erg.get("bericht") or {}
    print("status: %s%s" % (erg["status"], " (%s)" % erg["code"] if erg.get("code") else ""))
    if erg.get("snapshot"):
        print("snapshot: %s  state: %s  type: %s" % (erg["snapshot"], erg.get("stand"), erg.get("art")))
        print("logical: %d bytes, new stored: %d bytes, new chunks: %d of %d" % (
            b.get("bytes_logisch", 0), b.get("bytes_neu", 0), b.get("chunks_neu", 0),
            b.get("chunks_gesamt", 0)))
    if erg.get("pruefung"):
        p = erg["pruefung"]
        print("verification: %s %s (%d checked, %d errors)" % (p["stufe"], p["ergebnis"],
                                                              p["geprueft"], p["fehler"]))
    for w in erg.get("warnungen") or []:
        print("warning: %s x%d" % (w["code"], w["anzahl"]))
    if erg["status"] not in ("ok", "warnung"):
        for z in (erg.get("log") or [])[-8:]:
            print("  " + z)


def cmd_list(a):
    repo = _repo(a)
    snaps = repo.snapshots()
    if a.json:
        print(json.dumps(snaps, ensure_ascii=False, sort_keys=True))
        return 0
    print("%-26s %-20s %-10s %14s %8s" % ("snapshot", "state (UTC)", "type", "bytes", "chunks"))
    for s in snaps:
        print("%-26s %-20s %-10s %14d %8d" % (s["snapshot"], s["stand"], s.get("art") or "",
                                             s.get("bytes_logisch") or 0, s.get("refs_anzahl") or 0))
    return 0


def cmd_restore(a):
    repo = _repo(a)
    sid = bb_restore.snapshot_waehlen(repo, a.snapshot, a.datum)
    env = dict(os.environ)
    if a.ersetzen:
        if not a.db:
            raise P.Endgueltig("--ersetzen needs --db")
        if bb_restore.db_vorhanden(a.db, env):
            alt = bb_restore.db_ersetzen_vorbereiten(a.db, env)
            print("old database renamed to %s" % alt)
    teile = tuple(t for t in (a.teile or "db,filestore,addons,konfig").split(",") if t)
    r = bb_restore.wiederherstellen(
        repo, sid, neue_db=a.db, ziel_dir=os.path.abspath(a.zielordner) if a.zielordner else None,
        filestore_dir=a.filestore, test=a.test, teile=teile, env=env,
        melde=lambda t: print("  " + t, file=sys.stderr))
    if a.json:
        print(json.dumps(r, ensure_ascii=False, sort_keys=True))
    else:
        for z in r["naechste_schritte"]:
            print(z)
    return 0


def cmd_verify(a):
    repo = _repo(a)
    snaps = repo.snapshots()
    if a.alle:
        sids = [s["snapshot"] for s in snaps]
    else:
        sids = [bb_restore.snapshot_waehlen(repo, a.snapshot, a.datum)]
    stufe = "unversehrt" if a.schnell else a.stufe
    schlecht = 0
    aus = []
    for sid in sids:
        p = repo.pruefen(sid, stufe, a.stichprobe)
        aus.append(dict(p, snapshot=sid))
        if not a.json:
            print("%s  %s  %s  checked %d  errors %d" % (sid, p["stufe"], p["ergebnis"],
                                                        p["geprueft"], p["fehler"]))
            for d in p["details"]:
                print("    " + d)
        schlecht += p["ergebnis"] != "ok"
    if a.json:
        print(json.dumps(aus, ensure_ascii=False, sort_keys=True))
    return 1 if schlecht else 0


def cmd_prune(a):
    repo = _repo(a, "sichern")
    regel = {"letzte": a.letzte, "taeglich": a.taeglich, "woechentlich": a.woechentlich,
             "monatlich": a.monatlich, "jaehrlich": a.jaehrlich, "mindest_tage": a.mindest_tage}
    r = repo.aufraeumen(regel, trockenlauf=not a.ausfuehren)
    print(json.dumps(r, ensure_ascii=False, sort_keys=True) if a.json else
          "%s: %d snapshots, %d chunks, %d bytes" % (
              "dry run" if r["trockenlauf"] else "removed", len(r["snapshots_geloescht"]),
              r["chunks_geloescht"], r["bytes_frei"]))
    return 0


def cmd_key(a):
    beschr = _ziel_beschreibung(a)
    seed = None
    if beschr["art"] == "cloud" and not beschr.get("code"):
        seed = bytes.fromhex(C.datei_lesen_geheim(_instanz_datei(a)).strip().decode())
    mk = _repo_schluessel(a)
    repo = R.Repo.oeffnen(L.ziel_oeffnen(beschr, "lesen", seed))
    if mk is not None:
        _repo_schluessel_setzen(repo, mk)
    else:
        geheimnis = os.environ.get("BBACKUP_SCHLUESSEL") or getpass.getpass("Recovery key or passphrase: ")
        mk = repo.mk_aus_geheimnis(geheimnis.strip())
    print("OK - the key opens repository %s (fingerprint %s)." % (
        repo.repo_id, C.Schluessel(mk, repo.repo_id).fingerabdruck))
    if a.schluesseldatei_schreiben:
        C.datei_schreiben_geheim(_mk_datei(a, repo.repo_id), mk.hex().encode())
        print("key file written: %s" % _mk_datei(a, repo.repo_id))
    return 0


def cmd_pitr(a):
    """Point-in-time recovery: check | base | wal | restore | drop-slot."""
    from lib import bb_pitr
    env = dict(os.environ)
    if a.aktion == "check":
        v = bb_pitr.voraussetzungen(env, a.db or "postgres")
        if a.json:
            print(json.dumps(v, sort_keys=True))
        else:
            print("point-in-time recovery possible: %s" % ("yes" if v["ok"] else "NO"))
            for g in v["gruende"]:
                print("  - %s" % bb_pitr.GRUND_TEXT.get(g, g))
        return 0 if v["ok"] else 1
    if a.aktion == "drop-slot":
        ok = bb_pitr.slot_entfernen(a.slot, env)
        print("replication slot %s %s" % (a.slot, "dropped" if ok else "could not be dropped"))
        return 0 if ok else 2
    if not a.ziel:
        raise P.Endgueltig("--ziel is required")
    if a.aktion == "restore":
        if not a.zielordner:
            raise P.Endgueltig("restore needs --zielordner (a NEW, empty folder for the cluster)")
        repo = _repo(a)
        r = bb_pitr.wiederherstellen(repo, os.path.abspath(a.zielordner), a.zeit, a.snapshot,
                                     melde=lambda t: print("  " + t, file=sys.stderr))
        if a.json:
            print(json.dumps(r, ensure_ascii=False, sort_keys=True))
        else:
            for z in r["naechste_schritte"]:
                print(z)
        return 0
    beschr = _ziel_beschreibung(a)
    seed = bytes.fromhex(C.datei_lesen_geheim(_instanz_datei(a)).strip().decode())
    ziel = L.ziel_oeffnen(dict(beschr), "sichern", seed)
    repo_id = R.Repo.oeffnen(ziel).repo_id
    ziel.schliessen()
    job = {"art": "pitr_basis" if a.aktion == "base" else "pitr_wal", "db": a.db or "postgres",
           "repo_id": repo_id, "plan_id": a.plan_id, "plan_name": a.plan_name or "bbackup pitr",
           "ziel": beschr, "zustand_dir": _zustand(a),
           "schluessel": {"mk_datei": _mk_datei(a, repo_id), "instanz_datei": _instanz_datei(a)},
           "pitr": {"slot": a.slot, "db": a.db or "postgres"},
           "grenzen": {"pause_last": a.pause_last, "pause_mem_mb": a.pause_mem,
                       "reserve_prozent": a.reserve_prozent, "reserve_mb": a.reserve_mb}}
    erg = L.Lauf(job).ausfuehren()
    if a.json:
        print(json.dumps(erg, ensure_ascii=False, sort_keys=True))
    else:
        _ausgabe(a, erg)
        if erg.get("pitr"):
            print("pitr: base %(basis)s, %(wal_segmente)d WAL segments, restorable until %(wal_bis)s"
                  % erg["pitr"])
    return 0 if erg["status"] in ("ok", "warnung") else (3 if erg["status"] == "abgebrochen" else 2)


def cmd_server(a):
    """Restore of a whole server (see lib/bb_server.py and restore_server.sh)."""
    from lib import bb_server
    repo = _repo(a)
    sid = bb_restore.snapshot_waehlen(repo, a.snapshot, a.datum)
    m = repo.manifest(sid)
    setze = {}
    for paar in a.setze or []:
        name, gleich, wert = paar.partition("=")
        if not gleich:
            raise P.Endgueltig("--setze expects name=value")
        setze[name.strip()] = wert.strip()
    plan = bb_server.plan_bauen(repo, m, setze)
    wurzel = os.path.abspath(a.wurzel) if a.wurzel else "/"
    if a.aktion == "plan":
        if a.shell:
            sys.stdout.write(bb_server.plan_shell(plan))
        elif a.json:
            print(bb_server.als_json(plan))
        else:
            print("\n".join(bb_server.plan_text(plan)))
        return 0
    if a.aktion == "dateien":
        if not a.arbeit:
            raise P.Endgueltig("dateien needs --arbeit (a working folder)")
        teile = tuple(t for t in (a.teile or "addons,konfig,dienst,pakete,kern").split(",") if t)
        r = bb_server.dateien_schreiben(repo, m, plan, wurzel, os.path.abspath(a.arbeit), teile,
                                        melde=lambda t: print("  " + t, file=sys.stderr))
        if a.json:
            print(bb_server.als_json(r))
        else:
            print("addons paths: %d, directory links: %d, configuration: %s, unit: %s (%d drop-ins)" % (
                len(r["addons"]), r["verweise"], r["konfig"], r["unit"], len(r["dropins"])))
            for h in r["konfig_hinweise"] + ([r["unit_hinweis"]] if r.get("unit_hinweis") else []):
                print("note: %s" % h)
            for h in r["verweis_probleme"]:
                print("WARNING link not restored: %s" % h)
        return 0
    punkte = bb_server.pruefen(m, plan, a.db, wurzel, dict(os.environ), a.http,
                               [p for p in (a.kern_addons or "").split(",") if p],
                               neutralisiert=not a.produktiv)
    if a.ergebnis_datei:
        L.json_schreiben(a.ergebnis_datei, bb_server.ergebnis(m, plan, punkte, a.db, a.http,
                                                              not a.produktiv, a.dienst_aktiv))
    if a.json:
        print(bb_server.als_json(punkte))
    else:
        print("\n".join(bb_server.pruefung_text(punkte)))
    return 1 if any(p["ok"] is False for p in punkte) else 0


def cmd_run(a):
    return L.job_ausfuehren(a.job)


def cmd_report(a):
    job = L.json_lesen(a.job)
    if not isinstance(job, dict):
        raise P.Endgueltig("job file unreadable")
    datei = job.get("ergebnis_datei")
    erg = L.json_lesen(datei)
    if not isinstance(erg, dict) or "bericht" not in erg:
        raise P.Endgueltig("no result to report")
    L.bericht_senden(job, erg)
    L.json_schreiben(datei, erg)
    return 0 if erg.get("bericht_gesendet") else 2


def _parser(prog="bbackup"):
    p = argparse.ArgumentParser(prog=prog, description="Biricon Backup %s" % P.VERSION)
    p.add_argument("--version", action="version", version="%s %s" % (prog, P.VERSION))
    sub = p.add_subparsers(dest="cmd", required=True)

    def gemeinsam(s, ziel=True, pflicht=True):
        if ziel:
            s.add_argument("--ziel", required=pflicht,
                           help="target: /absolute/path | sftp://user@host[:port]/path | "
                                "ftps://user@host[:port]/path | ftp://... (no TLS) | "
                                "smb://user@host/share/path | cloud:https://server "
                                "(password of the target: BBACKUP_ZIEL_GEHEIMNIS)")
            s.add_argument("--ca-datei", dest="ca_datei", help="CA certificate file for FTPS")
            s.add_argument("--nur-anhaengen", dest="nur_anhaengen", action="store_true",
                           help="treat a local target as append-only (nothing is ever deleted)")
            s.add_argument("--standort", choices=("zweit",),
                           help="cloud: read from the second site (restore, list, verify)")
            s.add_argument("--repo", help="repository id (cloud)")
            s.add_argument("--instanz-id", dest="instanz_id", help="instance id (cloud)")
            s.add_argument("--server-id", dest="server_id", help="expected server id (cloud)")
            s.add_argument("--instanz-datei", dest="instanz_datei", help="instance key file")
            s.add_argument("--code", help="restore code from the portal (cloud, read only)")
            s.add_argument("--token", help="read token that was issued already (cloud; needs --repo)")
            s.add_argument("--host-key", dest="host_key", help="pinned SFTP host key fingerprint")
            s.add_argument("--sftp-schluessel", dest="sftp_schluessel", action="store_true",
                           help="BBACKUP_ZIEL_GEHEIMNIS holds a private key instead of a password")
            s.add_argument("--schluesseldatei", help="repository key file")
            s.add_argument("--repo-schluessel", dest="repo_schluessel", metavar="HEX",
                           help="the repository key itself, as it stands in the key file "
                                "(64 hexadecimal characters; better: BBACKUP_REPO_SCHLUESSEL)")
            s.add_argument("--repo-schluessel-datei", dest="repo_schluessel_datei", metavar="FILE",
                           help="file holding the repository key (a copy of the key file)")
        s.add_argument("--zustand", help="state folder (keys, jobs, locks)")
        s.add_argument("--json", action="store_true", help="machine readable output")

    s = sub.add_parser("init", help="create a repository")
    gemeinsam(s)
    s.add_argument("--db", help="database name (names the state folder)")
    s.add_argument("--db-kennung", dest="db_kennung", default="")
    s.add_argument("--kompression", choices=("zlib", "zstd", "keine"), default="zlib")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("backup", help="run a backup")
    gemeinsam(s)
    s.add_argument("--db", help="database to dump (stream, no temporary file)")
    s.add_argument("--filestore", help="filestore folder of the database")
    s.add_argument("--addons", help="addons paths, comma separated")
    s.add_argument("--konfig", help="odoo.conf (secrets are blanked)")
    s.add_argument("--voll", action="store_true", help="full run: read everything, check every chunk")
    s.add_argument("--ohne-daten", dest="ohne_daten", action="append",
                   help="table pattern whose data is not dumped (repeatable)")
    s.add_argument("--plan-id", dest="plan_id")
    s.add_argument("--plan-name", dest="plan_name")
    s.add_argument("--max-stunden", dest="max_stunden", type=float)
    s.add_argument("--bandbreite", type=int, help="upload limit in KiB/s")
    s.add_argument("--pause-last", dest="pause_last", type=float)
    s.add_argument("--pause-mem", dest="pause_mem", type=int)
    s.add_argument("--reserve-prozent", dest="reserve_prozent", type=float)
    s.add_argument("--reserve-mb", dest="reserve_mb", type=int)
    s.add_argument("--pruefung", choices=("keine", "vorhanden", "unversehrt", "inhalt"), default="inhalt")
    s.add_argument("--stichprobe", type=int, default=2, help="percent of chunks verified by content")
    s.set_defaults(fn=cmd_backup)

    s = sub.add_parser("list", help="list snapshots")
    gemeinsam(s)
    s.add_argument("--db")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser("restore", help="restore into a NEW database / folder")
    gemeinsam(s)
    s.add_argument("--snapshot")
    s.add_argument("--datum", help="YYYY-MM-DD or YYYY-MM-DDThh:mm:ssZ: youngest state at or before")
    s.add_argument("--db", help="name of the NEW database")
    s.add_argument("--filestore", help="target folder of the filestore (default <zielordner>/filestore/<db>)")
    s.add_argument("--zielordner", help="folder for addons, configuration and next steps")
    s.add_argument("--teile", help="db,filestore,addons,konfig (default all)")
    s.add_argument("--test", action="store_true", help="neutralised test copy")
    s.add_argument("--ersetzen", action="store_true",
                   help="replace an existing database (service stopped; the old one is renamed)")
    s.set_defaults(fn=cmd_restore)

    s = sub.add_parser("verify", help="verify snapshots")
    gemeinsam(s)
    s.add_argument("--db")
    s.add_argument("--snapshot")
    s.add_argument("--datum")
    s.add_argument("--alle", action="store_true")
    s.add_argument("--schnell", action="store_true", help="outer checksums only (no key needed by design)")
    s.add_argument("--stufe", choices=("vorhanden", "unversehrt", "inhalt"), default="inhalt")
    s.add_argument("--stichprobe", type=int, default=100)
    s.set_defaults(fn=cmd_verify)

    s = sub.add_parser("prune", help="retention (self-managed targets only)")
    gemeinsam(s)
    s.add_argument("--db")
    for n, v in (("letzte", 7), ("taeglich", 14), ("woechentlich", 8), ("monatlich", 12),
                 ("jaehrlich", 0), ("mindest-tage", 0)):
        s.add_argument("--" + n, dest=n.replace("-", "_"), type=int, default=v)
    s.add_argument("--ausfuehren", action="store_true", help="really delete (default: dry run)")
    s.set_defaults(fn=cmd_prune)

    s = sub.add_parser("key", help="check a recovery key, passphrase or repository key")
    gemeinsam(s)
    s.add_argument("--db")
    s.add_argument("--schluesseldatei-schreiben", dest="schluesseldatei_schreiben", action="store_true")
    s.set_defaults(fn=cmd_key)

    s = sub.add_parser("pitr", help="point-in-time recovery: base backup, WAL backup, restore")
    s.add_argument("aktion", choices=("check", "base", "wal", "restore", "drop-slot"))
    gemeinsam(s, pflicht=False)
    s.add_argument("--db", help="database used for the control connection (default postgres)")
    s.add_argument("--slot", default="bbackup", help="replication slot name")
    s.add_argument("--zeit", help="restore: target time in UTC, e.g. 2026-12-05T14:30:00Z")
    s.add_argument("--snapshot", help="restore: use this snapshot instead of choosing by time")
    s.add_argument("--zielordner", help="restore: NEW folder for the cluster")
    s.add_argument("--plan-id", dest="plan_id")
    s.add_argument("--plan-name", dest="plan_name")
    s.add_argument("--pause-last", dest="pause_last", type=float)
    s.add_argument("--pause-mem", dest="pause_mem", type=int)
    s.add_argument("--reserve-prozent", dest="reserve_prozent", type=float)
    s.add_argument("--reserve-mb", dest="reserve_mb", type=int)
    s.set_defaults(fn=cmd_pitr)

    s = sub.add_parser("server", help="restore of a whole server: plan, files, final check")
    s.add_argument("aktion", choices=("plan", "dateien", "pruefung"))
    gemeinsam(s)
    s.add_argument("--snapshot")
    s.add_argument("--datum", help="YYYY-MM-DD or YYYY-MM-DDThh:mm:ssZ: youngest state at or before")
    s.add_argument("--setze", action="append", metavar="NAME=VALUE",
                   help="override what the snapshot says: benutzer, gruppe, home, kern_pfad, kern_remote, "
                        "kern_commit, venv, konfig_pfad, data_dir, dienst, http_port, db_name, logfile")
    s.add_argument("--shell", action="store_true", help="plan: shell variables")
    s.add_argument("--wurzel", help="write below this folder instead of / (try-out)")
    s.add_argument("--arbeit", help="dateien: working folder (requirements, core patch)")
    s.add_argument("--teile", help="dateien: addons,konfig,dienst,pakete,kern,kern_neu")
    s.add_argument("--db", help="pruefung: the restored database")
    s.add_argument("--http", help="pruefung: host:port of the running Odoo")
    s.add_argument("--kern-addons", dest="kern_addons",
                   help="pruefung: addons folders of the core, comma separated")
    s.add_argument("--produktiv", action="store_true", help="pruefung: the copy is not neutralised")
    s.add_argument("--ergebnis-datei", dest="ergebnis_datei",
                   help="pruefung: also write the result as JSON into this file")
    s.add_argument("--dienst-aktiv", dest="dienst_aktiv", choices=("0", "1"),
                   help="pruefung: whether the service runs (for the result file)")
    s.set_defaults(fn=cmd_server)

    s = sub.add_parser("run", help="run a job file")
    s.add_argument("--job", required=True)
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("report", help="send the report of a finished job again")
    s.add_argument("--job", required=True)
    s.set_defaults(fn=cmd_report)
    return p


def main(argv=None, prog="bbackup"):
    a = _parser(prog).parse_args(argv)
    try:
        return a.fn(a)
    except C.SchluesselFehler as e:
        print("bbackup: %s [%s]" % (e, e.code), file=sys.stderr)
        return 3        # wrong key or passphrase, or it does not belong to this repository
    except P.NichtGefunden as e:
        print("bbackup: %s [%s]" % (e, e.code), file=sys.stderr)
        return 4        # no such snapshot
    except P.BackupFehler as e:
        print("bbackup: %s [%s]" % (e, e.code), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
