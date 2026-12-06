# SPDX-License-Identifier: AGPL-3.0-or-later
"""Restore of a snapshot. No Odoo import.

Always into a NEW database and a new filestore folder; an existing database
is only replaced by the command line tool with ``--ersetzen`` (the old one
is renamed, never dropped).  A test copy is neutralised before any Odoo
process can load it.
"""
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time

from . import bb_proto as P
from . import bb_quelle as Q
from . import bb_repo as R

RE_DB = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}$")

# Emergency neutralisation: what base, mail, payment and others do in their
# data/neutralize.sql; every statement tolerates missing tables or columns.
NOT_NEUTRALISIERUNG = [
    "UPDATE ir_mail_server SET active = false",
    "UPDATE ir_mail_server SET smtp_user = NULL, smtp_pass = NULL",
    "UPDATE ir_cron SET active = false WHERE id NOT IN ("
    " SELECT res_id FROM ir_model_data WHERE module = 'base' AND name = 'autovacuum_job')",
    "UPDATE fetchmail_server SET active = false",
    "UPDATE payment_provider SET state = 'disabled' WHERE state NOT IN ('test', 'disabled')",
    "UPDATE delivery_carrier SET prod_environment = false",
    "UPDATE ir_actions_server SET webhook_url = 'neutralization - disable webhook' "
    "WHERE state = 'webhook'",
    "UPDATE ir_config_parameter SET value = 'neutralization - disable iap' WHERE key = 'iap.endpoint'",
    # Enterprise: the copy must not report to the vendor with the subscription of the original.
    # The standard neutralisation switches the update notification cron off (all crons but the
    # vacuum) and leaves database.enterprise_code in place; the code is removed here. The
    # expiration date is NOT touched: the licence state of a copy is not this tool's to change.
    "DELETE FROM ir_config_parameter WHERE key = 'database.enterprise_code'",
    "UPDATE ir_cron SET active = false WHERE id IN (SELECT res_id FROM ir_model_data "
    "WHERE module = 'mail' AND name = 'ir_cron_module_update_notification' AND model = 'ir.cron')",
    "DELETE FROM ir_config_parameter WHERE key IN ('web.base.url.freeze', 'report.url')",
    "UPDATE ir_config_parameter SET value = '' WHERE key = 'web.base.url'",
    "INSERT INTO ir_config_parameter (key, value) VALUES ('database.is_neutralized', 'true') "
    "ON CONFLICT (key) DO UPDATE SET value = 'true'",
    "INSERT INTO ir_config_parameter (key, value) VALUES ('biricon_backup.neutralisiert', '1') "
    "ON CONFLICT (key) DO UPDATE SET value = '1'",
    "UPDATE biricon_backup_plan SET active = false",
    "UPDATE biricon_backup_cloud_account SET state = 'neu', instance_uid = NULL",
    "UPDATE biricon_backup_destination SET secret_enc = NULL",
]
# every copy gets its own identity (as Odoo does for copies)
NEUE_IDENTITAET = [
    "UPDATE ir_config_parameter SET value = gen_random_uuid()::text WHERE key = 'database.uuid'",
    "UPDATE ir_config_parameter SET value = gen_random_uuid()::text WHERE key = 'database.secret'",
]


def _psql(db, sql, env=None, stopp=True, timeout=600):
    r = subprocess.run(
        [Q.werkzeug("psql"), "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=%d" % (1 if stopp else 0),
         "-d", db, "-c", sql], capture_output=True, text=True, env=env, timeout=timeout)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def db_vorhanden(name, env=None):
    code, aus, _err = _psql("postgres", "SELECT 1 FROM pg_database WHERE datname = '%s'"
                            % name.replace("'", ""), env)
    if code != 0:
        raise P.Endgueltig("database server not reachable", code="rechte")
    return aus == "1"


def sicherer_pfad(wurzel, rel):
    """Join an index path below ``wurzel``; refuse anything that escapes."""
    if not rel or rel.startswith(("/", "\\")) or "\x00" in rel:
        raise P.Endgueltig("unsafe path in index")
    teile = rel.replace("\\", "/").split("/")
    if any(t in ("", ".", "..") for t in teile):
        raise P.Endgueltig("unsafe path in index")
    return os.path.join(wurzel, *teile)


def platz_pruefen(pfad, bedarf, was):
    p = pfad
    while p and not os.path.exists(p):
        p = os.path.dirname(p)
    frei = shutil.disk_usage(p or "/").free
    noetig = int(bedarf * 1.3) + 512 * 1024 * 1024
    if frei < noetig:
        raise P.Endgueltig("not enough space for %s: %d MiB needed, %d MiB free"
                           % (was, noetig >> 20, frei >> 20), code="kein_arbeitsplatz")


def snapshot_waehlen(repo, snapshot=None, datum=None):
    """By name, by date (youngest with stand <= date) or the latest."""
    if snapshot:
        if not P.RE_SNAPSHOT.match(snapshot):
            raise P.Endgueltig("invalid snapshot name")
        return snapshot
    if datum:
        if re.match(r"^\d{4}-\d{2}-\d{2}$", datum):
            datum += "T23:59:59Z"
        return repo.snapshot_zum_datum(datum)["snapshot"]
    snaps = repo.snapshots()
    if not snaps:
        raise P.NichtGefunden("the repository has no snapshot")
    return snaps[-1]["snapshot"]


def dateien_schreiben(repo, index_cids, wurzel, takt=None, sha1_pruefen=False):
    """Write the files of an index below ``wurzel``. Returns (count, bytes, bad)."""
    n = b = schlecht = 0
    for e in repo.index_lesen(index_cids):
        ziel = sicherer_pfad(wurzel, e["p"])
        os.makedirs(os.path.dirname(ziel), exist_ok=True)
        if "l" in e:
            try:
                os.symlink(e["l"], ziel)
            except OSError:
                pass
            continue
        sha1 = hashlib.sha1() if sha1_pruefen else None
        tmp = ziel + ".bbtmp"
        with open(tmp, "wb") as f:
            for stueck in repo.chunks_lesen(e["c"]):
                if takt:
                    takt()
                f.write(stueck)
                if sha1:
                    sha1.update(stueck)
                b += len(stueck)
        if e.get("x"):
            try:
                os.chmod(tmp, e["x"] & 0o777)
            except OSError:
                pass
        if e.get("m"):
            try:
                os.utime(tmp, (e["m"], e["m"]))
            except OSError:
                pass
        os.replace(tmp, ziel)
        n += 1
        name = os.path.basename(e["p"])
        if sha1 and re.match(r"^[0-9a-f]{40}$", name) and sha1.hexdigest() != name:
            schlecht += 1
    return n, b, schlecht


def db_einspielen(repo, teil, neue_db, quelle, env=None, takt=None, melde=None):
    """createdb + pg_restore from a pipe. No temporary dump on disk."""
    if not RE_DB.match(neue_db):
        raise P.Endgueltig("invalid database name")
    if db_vorhanden(neue_db, env):
        raise P.Endgueltig("database %s already exists; restore never overwrites" % neue_db,
                           code="rechte")
    befehl = [Q.werkzeug("createdb"), "-T", "template0",
              "-E", quelle.get("encoding") or "UTF8"]
    if quelle.get("collate"):
        befehl += ["--lc-collate", quelle["collate"]]
    if quelle.get("ctype"):
        befehl += ["--lc-ctype", quelle["ctype"]]
    r = subprocess.run(befehl + [neue_db], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        # locale of the old server may not exist here: fall back to the default
        r = subprocess.run([Q.werkzeug("createdb"), "-T", "template0", "-E", "UTF8", neue_db],
                           capture_output=True, text=True, env=env)
        if r.returncode != 0:
            raise P.Endgueltig("createdb failed (does the database user have CREATEDB?)",
                               code="rechte")
        if melde:
            melde("database created with default locale (original locale not available)")
    err = tempfile.TemporaryFile(prefix="bb-pgrestore-")
    p = subprocess.Popen([Q.werkzeug("pg_restore"), "--no-owner", "--no-privileges",
                          "--exit-on-error", "-d", neue_db],
                         stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err, env=env)
    sha, n = hashlib.sha256(), 0
    try:
        for cid in repo.liste_lesen(teil["liste"]):
            if takt:
                takt()
            stueck = repo.chunk_lesen(cid)
            sha.update(stueck)
            n += len(stueck)
            p.stdin.write(stueck)
        p.stdin.close()
        code = p.wait()
    except BrokenPipeError:
        code = p.wait()
    except BaseException:
        p.kill()
        p.wait()
        raise
    finally:
        err.seek(0)
        fehler = err.read()[-2000:].decode("utf-8", "replace")
        err.close()
    if code != 0:
        if melde:
            melde("pg_restore: %s" % fehler.strip().splitlines()[-1:] )
        raise P.Endgueltig("pg_restore failed with exit code %d" % code, code="wiederherstellung_fehlgeschlagen")
    if teil.get("sha256") and sha.hexdigest() != teil["sha256"]:
        raise P.Endgueltig("database stream does not match its checksum",
                           code="pruefung_fehlgeschlagen")
    return n


def neutralisieren(db, env=None, zusatz_sql=(), melde=None):
    """Neutralise a restored copy. ``zusatz_sql``: the neutralize.sql contents
    of the installed modules (handed over by Odoo). Returns statements run."""
    code, aus, _e = _psql(db, "SELECT to_regclass('public.ir_config_parameter') IS NOT NULL", env)
    if code != 0:
        raise P.Endgueltig("neutralisation failed: database not reachable",
                           code="wiederherstellung_fehlgeschlagen")
    if aus != "t":
        return 0        # not an Odoo database
    n = fehler = 0
    for sql in list(zusatz_sql) + NOT_NEUTRALISIERUNG + NEUE_IDENTITAET:
        c, _a, _e = _psql(db, sql, env, stopp=True)
        n += 1
        if c != 0:
            fehler += 1     # table or column does not exist in this database
    # the essential ones must have worked
    c, aus, _e = _psql(db, "SELECT (SELECT count(*) FROM ir_mail_server s WHERE active "
                       "AND (to_jsonb(s) ->> 'smtp_host') IS DISTINCT FROM 'invalid') + "
                       "(SELECT count(*) FROM ir_cron WHERE active AND id NOT IN ("
                       " SELECT res_id FROM ir_model_data WHERE module = 'base' "
                       " AND name = 'autovacuum_job'))", env)
    if c != 0 or aus not in ("0",):
        raise P.Endgueltig("neutralisation incomplete; do not start Odoo on this copy",
                           code="wiederherstellung_fehlgeschlagen")
    if melde:
        melde("neutralised: %d statements, %d not applicable" % (n, fehler))
    return n


def db_ersetzen_vorbereiten(db, env=None):
    """For ``--ersetzen``: no open connection, then rename the old database."""
    code, aus, _e = _psql("postgres", "SELECT count(*) FROM pg_stat_activity WHERE datname = '%s'"
                          % db.replace("'", ""), env)
    if code != 0 or aus != "0":
        raise P.Endgueltig("database %s still has open connections; stop Odoo first" % db,
                           code="rechte")
    alt = "%s_alt_%s" % (db[:40], time.strftime("%Y%m%d%H%M%S"))
    code, _a, err = _psql("postgres", 'ALTER DATABASE "%s" RENAME TO "%s"' % (db, alt), env)
    if code != 0:
        raise P.Endgueltig("renaming the old database failed", code="rechte")
    return alt


def wiederherstellen(repo, sid, neue_db=None, ziel_dir=None, filestore_dir=None, test=False,
                     teile=("db", "filestore", "addons", "konfig"), env=None, takt=None,
                     melde=None, zusatz_sql=(), platz=True, nach_db=None):
    """Restore snapshot ``sid``. Returns a summary dict."""
    melde = melde or (lambda t: None)
    m = repo.manifest(sid)
    t = m.get("teile") or {}
    quelle = m.get("quelle") or {}
    erg = {"snapshot": sid, "stand": m.get("stand"), "db": None, "filestore": None,
           "addons": [], "naechste_schritte": []}
    will_db = "db" in teile and t.get("db") and neue_db
    will_fs = "filestore" in teile and t.get("filestore") and (filestore_dir or ziel_dir)
    if will_fs:
        fs_ziel = filestore_dir or os.path.join(ziel_dir, "filestore", neue_db or "restored")
        if os.path.isdir(fs_ziel) and os.listdir(fs_ziel):
            raise P.Endgueltig("filestore folder exists and is not empty", code="rechte")
        if platz:
            platz_pruefen(fs_ziel, t["filestore"].get("bytes", 0), "the filestore")
    if will_db:
        if not RE_DB.match(neue_db):
            raise P.Endgueltig("invalid database name")
        if db_vorhanden(neue_db, env):
            raise P.Endgueltig("database %s already exists; restore never overwrites" % neue_db,
                               code="rechte")
    if will_db:
        melde("restoring database (%d MiB stream)" % (t["db"].get("bytes", 0) >> 20))
        n = db_einspielen(repo, t["db"], neue_db, quelle, env, takt, melde)
        erg["db"] = {"name": neue_db, "bytes": n}
        try:
            if nach_db:
                nach_db(neue_db)        # checks on the pristine copy, before neutralisation
            if test:
                erg["db"]["neutralisiert"] = neutralisieren(neue_db, env, zusatz_sql, melde)
            else:
                for sql in NEUE_IDENTITAET if neue_db != quelle.get("db_name") else []:
                    _psql(neue_db, sql, env, stopp=False)
        except BaseException:
            # a copy that could not be neutralised must not stay around
            subprocess.run([Q.werkzeug("dropdb"), "--if-exists", neue_db], env=env,
                           capture_output=True)
            raise
    if will_fs:
        n, b, schlecht = dateien_schreiben(repo, t["filestore"]["index"], fs_ziel, takt, True)
        erg["filestore"] = {"pfad": fs_ziel, "dateien": n, "bytes": b, "beschaedigt": schlecht}
        melde("filestore: %d files" % n)
        if schlecht:
            raise P.Endgueltig("%d restored attachments do not match their SHA-1" % schlecht,
                               code="pruefung_fehlgeschlagen")
    if ziel_dir and "addons" in teile:
        for a in t.get("addons") or []:
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", a.get("name") or "addons")
            wohin = os.path.join(ziel_dir, "addons", name)
            i = 1
            while os.path.exists(wohin):
                i += 1
                wohin = os.path.join(ziel_dir, "addons", "%s-%d" % (name, i))
            n, b, _s = dateien_schreiben(repo, a["index"], wohin, takt)
            erg["addons"].append({"pfad": wohin, "original": a.get("pfad"), "dateien": n,
                                  "commit": a.get("commit"), "remote": a.get("remote")})
        melde("addons: %d paths" % len(erg["addons"]))
    if ziel_dir and "konfig" in teile:
        os.makedirs(ziel_dir, exist_ok=True)
        if t.get("konfig") and t["konfig"].get("index"):
            for e in repo.index_lesen(t["konfig"]["index"]):
                with open(os.path.join(ziel_dir, "odoo.conf.wiederhergestellt"), "wb") as f:
                    for stueck in repo.chunks_lesen(e["c"]):
                        f.write(stueck)
        with open(os.path.join(ziel_dir, "requirements-wiederherstellung.txt"), "w") as f:
            for name, version in sorted((m.get("python_pakete") or {}).items()):
                f.write("%s==%s\n" % (name, version))
        erg["naechste_schritte"] = naechste_schritte(m, erg, test)
        with open(os.path.join(ziel_dir, "NEXT-STEPS.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(erg["naechste_schritte"]) + "\n")
    else:
        erg["naechste_schritte"] = naechste_schritte(m, erg, test)
    return erg


def naechste_schritte(m, erg, test):
    q = m.get("quelle") or {}
    z = ["Restored snapshot %s (state of %s)." % (m.get("snapshot"), m.get("stand")),
         "Odoo version: %s; PostgreSQL of the source: %s." % (q.get("odoo_version", "?"),
                                                             q.get("pg_version", "?"))]
    if erg.get("db"):
        z.append("Database: %s." % erg["db"]["name"])
        if test:
            z.append("The copy is neutralised (mail servers, crons, payment providers off). "
                     "Run 'odoo-bin neutralize -d %s' before the first start to apply the "
                     "neutralisation of every installed module." % erg["db"]["name"])
        else:
            z.append("NOT neutralised: crons and mail servers are active as in the original.")
    if erg.get("filestore"):
        z.append("Filestore: %s (must be <data_dir>/filestore/<database>)." % erg["filestore"]["pfad"])
    for a in erg.get("addons") or []:
        z.append("Addons: %s (was %s%s)." % (a["pfad"], a.get("original"),
                                             ", git %s" % a["commit"][:12] if a.get("commit") else ""))
    if (m.get("teile") or {}).get("konfig"):
        z.append("odoo.conf.wiederhergestellt: passwords are blanked (********); set them again "
                 "and adjust addons_path.")
    z.append("Python packages of the source: requirements-wiederherstellung.txt (%d packages)."
             % len(m.get("python_pakete") or {}))
    return z


def lauf_wiederherstellen(lauf, erg):
    """Restore job inside a run process (same limits as a backup)."""
    job = lauf.job
    repo, _seed = lauf._repo_oeffnen("lesen")
    w = job.get("wiederherstellung") or {}
    sid = snapshot_waehlen(repo, w.get("snapshot"), w.get("datum"))
    lauf.phase_setzen("wiederherstellung", 10)
    grund = lauf.last_zu_hoch()
    if grund and grund != "swap":
        raise P.Abbruch("load too high before start (%s)" % grund, code="last_zu_hoch")
    r = wiederherstellen(
        repo, sid, neue_db=w.get("neue_db"), ziel_dir=w.get("ziel_dir"),
        filestore_dir=w.get("filestore_dir"), test=bool(w.get("test", True)),
        teile=tuple(w.get("teile") or ("db", "filestore", "addons", "konfig")),
        env=dict(os.environ), takt=lauf.takt, melde=lauf.melde,
        zusatz_sql=w.get("neutralize_sql") or ())
    erg.update({"snapshot": sid, "stand": r["stand"], "wiederherstellung": r})
    return r
