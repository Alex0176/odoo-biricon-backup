# SPDX-License-Identifier: AGPL-3.0-or-later
import json
import logging
import os
import time
import uuid
from datetime import timedelta

from markupsafe import Markup

from odoo import _, api, fields, models, tools
from odoo.exceptions import UserError

from ..lib import bb_lauf as L
from ..lib import bb_proto as P
from . import common

_logger = logging.getLogger(__name__)

SICHERUNG = ("voll", "differenz", "pitr_basis", "pitr_wal")
# waiting times between report attempts in minutes (protocol §7)
BERICHT_ABSTAENDE = (1, 5, 15, 60)


class BackupRun(models.Model):
    _name = "biricon.backup.run"
    _description = "Backup Run"
    _order = "id desc"
    _rec_name = "display_name"

    plan_id = fields.Many2one("biricon.backup.plan", ondelete="cascade", index=True)
    repository_id = fields.Many2one("biricon.backup.repository", ondelete="cascade", index=True)
    lauf_uid = fields.Char(string="Run ID", readonly=True, copy=False, index=True,
                           default=lambda self: str(uuid.uuid4()))
    kind = fields.Selection([("voll", "Full"), ("differenz", "Difference"), ("restore", "Restore"),
                             ("pruefung", "Verification"), ("prune", "Retention"),
                             ("pitr_basis", "PITR Base Backup"),
                             ("pitr_wal", "PITR WAL Backup")],
                            required=True, readonly=True)
    chain_failed = fields.Boolean(readonly=True, help="An earlier target of the same backup round failed.")
    destination_name = fields.Char(related="repository_id.destination_id.name", string="Target")
    state = fields.Selection([("wartend", "Waiting"), ("laeuft", "Running"), ("fertig", "Done"),
                              ("warnung", "Done with Warnings"), ("fehler", "Failed"),
                              ("abgebrochen", "Aborted")], default="wartend", readonly=True, index=True)
    phase = fields.Char(readonly=True)
    progress = fields.Integer(readonly=True)
    bytes_done = fields.Float(readonly=True, digits=(20, 0))
    bytes_total = fields.Float(readonly=True, digits=(20, 0))
    bytes_logical = fields.Float(string="Size (bytes)", readonly=True, digits=(20, 0))
    bytes_new = fields.Float(string="Newly Stored (bytes)", readonly=True, digits=(20, 0))
    bytes_dedup = fields.Float(string="Deduplicated (bytes)", readonly=True, digits=(20, 0))
    chunks_new = fields.Integer(readonly=True)
    chunks_total = fields.Integer(readonly=True)
    size_display = fields.Char(string="Size", compute="_compute_display")
    new_display = fields.Char(string="Newly Stored", compute="_compute_display")
    dedup_percent = fields.Float(string="Deduplicated (%)", compute="_compute_display")
    started = fields.Datetime(readonly=True)
    finished = fields.Datetime(readonly=True)
    duration_min = fields.Float(string="Duration (min)", compute="_compute_duration")
    heartbeat = fields.Datetime(readonly=True)
    pid = fields.Integer(string="Process ID", readonly=True)
    variant = fields.Char(string="Started with", readonly=True,
                          help="systemd = own systemd scope with memory limit; popen = detached process.")
    job_file = fields.Char(readonly=True, groups="base.group_system")
    error_code = fields.Char(readonly=True)
    error_text = fields.Char(compute="_compute_error_text")
    log = fields.Text(readonly=True, help="Shortened. Never contains file content or secrets.")
    snapshot_id = fields.Many2one("biricon.backup.snapshot", readonly=True, ondelete="set null")
    restore_db = fields.Char(string="Restored Database", readonly=True)
    verify_result = fields.Char(string="Verification", readonly=True)
    warnings = fields.Char(readonly=True)
    rss_max_mb = fields.Integer(string="Peak Memory (MiB)", readonly=True)
    pause_s = fields.Integer(string="Paused (s)", readonly=True)
    report_state = fields.Selection(
        [("nicht_noetig", "Not required"), ("offen", "Pending"), ("gesendet", "Sent"),
         ("endgueltig", "Refused")], default="nicht_noetig", readonly=True, index=True)
    report_tries = fields.Integer(readonly=True)
    report_next = fields.Datetime(readonly=True)
    server_rating = fields.Char(string="Rating by Biricon", readonly=True)

    @api.depends("kind", "started", "plan_id.name")
    def _compute_display_name(self):
        arten = dict(self._fields["kind"]._description_selection(self.env))
        for r in self:
            r.display_name = "%s %s %s" % (r.plan_id.name or r.repository_id.name or "",
                                           arten.get(r.kind, ""), r.started or "")

    @api.depends("bytes_logical", "bytes_new", "bytes_dedup")
    def _compute_display(self):
        for r in self:
            r.size_display = tools.human_size(r.bytes_logical) if r.bytes_logical else ""
            r.new_display = tools.human_size(r.bytes_new) if r.kind in SICHERUNG \
                and r.state in ("fertig", "warnung") else ""
            r.dedup_percent = 100.0 * r.bytes_dedup / r.bytes_logical if r.bytes_logical else 0.0

    @api.depends("started", "finished")
    def _compute_duration(self):
        for r in self:
            ende = r.finished or (fields.Datetime.now() if r.state in ("wartend", "laeuft") else None)
            r.duration_min = (ende - r.started).total_seconds() / 60.0 if r.started and ende else 0.0

    @api.depends("error_code")
    def _compute_error_text(self):
        # the texts are listed here so that they are translatable
        texte = {
            "modul_update_laeuft": _("A module update is in progress; the backup was not started."),
            "ddl_laeuft": _("The database structure was being changed; the backup did not wait."),
            "ddl_wartet": _("A structure change was waiting for the backup; the backup gave way."),
            "zeit_ueberschritten": _("The maximum duration was exceeded."),
            "last_zu_hoch": _("The server was under load for too long."),
            "kein_arbeitsplatz": _("Not enough free working space."),
            "kein_platz_ziel": _("Not enough free space on the target."),
            "pg_dump_fehlt": _("pg_dump was not found."),
            "pg_dump_version": _("pg_dump is older than the database server."),
            "pg_dump_fehler": _("pg_dump failed."),
            "rechte": _("Missing permissions."),
            "ziel_nicht_erreichbar": _("The target is not reachable."),
            "ziel_anmeldung": _("The target refused the login."),
            "quota_ueberschritten": _("The storage quota is used up."),
            "abo_abgelaufen": _("There is no active subscription."),
            "schluessel_fehlt": _("The key file is missing."),
            "fremde_datenbank": _("The repository belongs to another database or this is a neutralised copy."),
            "pruefung_fehlgeschlagen": _("The verification failed."),
            "wiederherstellung_fehlgeschlagen": _("The restore failed."),
            "speicher_grenze": _("The memory limit of the backup process was reached."),
            "abgebrochen_benutzer": _("Stopped by a user."),
            "prozess_gestorben": _("The backup process died."),
            "intern": _("Internal error."),
        }
        for r in self:
            r.error_text = texte.get(r.error_code, r.error_code or "")

    # -- files of a run

    def _dateien(self):
        self.ensure_one()
        basis = os.path.join(common.zustand_dir(self.env), "jobs", self.lauf_uid)
        return {"job": basis + ".json", "status": basis + ".status.json",
                "ergebnis": basis + ".ergebnis.json", "stopp": basis + ".stop"}

    def _starten(self, job, geheimnis=None):
        """Write the job file and start the detached process. Returns at once."""
        self.ensure_one()
        d = self._dateien()
        job.update({"lauf_id": self.lauf_uid, "status_datei": d["status"],
                    "ergebnis_datei": d["ergebnis"], "stopp_datei": d["stopp"]})
        common.job_schreiben(d["job"], job)
        pid, variante = common.prozess_starten(self.env, "run", d["job"], geheimnis)
        self.write({"state": "laeuft", "pid": pid, "variant": variante, "job_file": d["job"],
                    "heartbeat": fields.Datetime.now(), "phase": "vorbereitung",
                    "report_state": "offen" if (job.get("bericht") or {}).get("senden") else "nicht_noetig"})
        return pid

    def action_abort(self):
        """Ask the process to stop (it checks for the stop file every second)."""
        for r in self.filtered(lambda x: x.state in ("wartend", "laeuft")):
            with open(r._dateien()["stopp"], "w"):
                pass
        return True

    def action_refresh(self):
        self._status_einlesen(self)
        return True

    def _status_einlesen_jetzt(self):
        if self:
            self._status_einlesen(self)
        return True

    def _einlesen_wenn_fertig(self):
        """Take over runs whose process has written its result (or is gone)
        right now instead of at the next cron tick. Cheap: one file test per
        active run. Returns the runs that are still active."""
        aktiv = self.filtered(lambda r: r.state in ("wartend", "laeuft"))
        reif = aktiv.filtered(lambda r: os.path.exists(r._dateien()["ergebnis"]) or not L.pid_lebt(r.pid))
        if reif:
            self._status_einlesen(reif)
        return aktiv.filtered(lambda r: r.state in ("wartend", "laeuft"))

    def fortschritt(self):
        """Live status for the user interface, straight from the status file."""
        self.ensure_one()
        st = L.json_lesen(self._dateien()["status"]) or {}
        return {"state": self.state, "phase": st.get("phase") or self.phase,
                "progress": st.get("fortschritt", self.progress),
                "bytes_done": st.get("bytes_done", 0), "bytes_total": st.get("bytes_total", 0),
                "bytes_new": st.get("bytes_neu", 0), "pause": bool(st.get("pause")),
                "heartbeat": st.get("heartbeat")}

    # -- reading status and results (called from the tick; short)

    @api.model
    def _status_einlesen(self, laeufe=None):
        laeufe = laeufe if laeufe is not None else self.search([("state", "in", ("wartend", "laeuft"))])
        jetzt = time.time()
        for run in laeufe:
            if run.state not in ("wartend", "laeuft"):
                continue
            d = run._dateien()
            erg = L.json_lesen(d["ergebnis"])
            if isinstance(erg, dict) and erg.get("status"):
                # the process writes the result first and sends the report afterwards;
                # wait for that (bounded) so that the answer of the server is not missed
                if run.report_state == "offen" and "bericht_gesendet" not in erg \
                        and L.pid_lebt(run.pid) and jetzt - os.path.getmtime(d["ergebnis"]) < 120:
                    continue
                run._abschliessen(erg)
                continue
            st = L.json_lesen(d["status"]) or {}
            if st:
                run.write({
                    "phase": st.get("phase"), "progress": st.get("fortschritt") or 0,
                    "bytes_done": st.get("bytes_done") or 0, "bytes_total": st.get("bytes_total") or 0,
                    "heartbeat": fields.Datetime.to_datetime(
                        time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(st.get("heartbeat") or jetzt)))})
            herzschlag = st.get("heartbeat") or (run.started.timestamp() if run.started else jetzt)
            if not L.pid_lebt(run.pid) and jetzt - herzschlag > 30:
                run._abschliessen({"status": "fehler", "code": "prozess_gestorben",
                                   "log": ["process %s is gone without a result" % run.pid]})
            elif jetzt - herzschlag > 900 and not L.pid_lebt(run.pid):
                run._abschliessen({"status": "fehler", "code": "prozess_gestorben", "log": []})

    def _abschliessen(self, erg):
        """Take the result of the process into the database."""
        self.ensure_one()
        b = erg.get("bericht") or {}
        zustand = {"ok": "fertig", "warnung": "warnung", "fehler": "fehler",
                   "abgebrochen": "abgebrochen"}.get(erg.get("status"), "fehler")
        # the process may have ended minutes before this tick reads its result: the
        # run ends when the process says so, not when Odoo notices
        jetzt = fields.Datetime.now()
        ende = _zeit(erg.get("ende")) or jetzt
        if ende > jetzt or (self.started and ende < self.started):
            ende = jetzt
        werte = {
            "state": zustand, "finished": ende, "progress": 100, "phase": "fertig",
            "error_code": erg.get("code") or False,
            "log": "\n".join(erg.get("log") or [])[-20000:],
            "bytes_logical": b.get("bytes_logisch") or 0, "bytes_new": b.get("bytes_neu") or 0,
            "bytes_dedup": b.get("bytes_dedup") or 0, "chunks_new": b.get("chunks_neu") or 0,
            "chunks_total": b.get("chunks_gesamt") or 0,
            "rss_max_mb": erg.get("rss_max_mb") or 0, "pause_s": erg.get("pause_s") or 0,
            "warnings": ", ".join("%s x%s" % (w["code"], w["anzahl"]) for w in erg.get("warnungen") or [])
            or False,
            "server_rating": erg.get("bewertung") or False,
        }
        if (erg.get("prio") or {}).get("variante"):
            werte["variant"] = erg["prio"]["variante"]
        pr = erg.get("pruefung")
        if pr:
            werte["verify_result"] = "%s: %s (%s / %s)" % (pr.get("stufe"), pr.get("ergebnis"),
                                                           pr.get("geprueft"), pr.get("fehler"))
        if self.report_state == "offen":
            if erg.get("bericht_gesendet"):
                werte["report_state"] = "gesendet"
            elif erg.get("bericht_endgueltig"):
                werte["report_state"] = "endgueltig"
            else:
                werte.update(report_tries=1,
                             report_next=fields.Datetime.now() + timedelta(minutes=BERICHT_ABSTAENDE[0]))
            if not b:
                werte["report_state"] = "nicht_noetig"
        w = erg.get("wiederherstellung") or {}
        if (w.get("db") or {}).get("name"):
            werte["restore_db"] = w["db"]["name"]
        self.write(werte)
        repo, plan = self.repository_id, self.plan_id
        if self.kind in SICHERUNG and erg.get("snapshot") and zustand in ("fertig", "warnung"):
            snap = self.env["biricon.backup.snapshot"].create({
                "repository_id": repo.id, "snapshot_uid": erg["snapshot"],
                "stand": fields.Datetime.to_datetime(erg["stand"].replace("T", " ").rstrip("Z")),
                "kind": erg.get("art") or self.kind, "bytes_logical": b.get("bytes_logisch") or 0,
                "bytes_new": b.get("bytes_neu") or 0, "run_id": self.id,
                "receipt": json.dumps(erg["quittung"], sort_keys=True) if erg.get("quittung") else False,
                "verified_on": fields.Datetime.now() if pr and pr.get("ergebnis") == "ok" else False,
                "verify_level": pr.get("stufe") if pr and pr.get("ergebnis") == "ok" else False,
                "verify_result": pr.get("ergebnis") if pr else False,
            })
            self.snapshot_id = snap
            repo.write({"last_snapshot_id": snap.id,
                        "stored_bytes": repo.stored_bytes + (b.get("bytes_neu") or 0),
                        "chunk_count": repo.chunk_count + (b.get("chunks_neu") or 0)})
            if erg.get("art") and erg["art"] != self.kind and self.kind in ("voll", "differenz"):
                self.kind = erg["art"]
        if self.kind == "pruefung" and pr and erg.get("snapshot"):
            snap = self.env["biricon.backup.snapshot"].search(
                [("repository_id", "=", repo.id), ("snapshot_uid", "=", erg["snapshot"])], limit=1)
            snap.write({"verified_on": fields.Datetime.now(), "verify_level": pr.get("stufe"),
                        "verify_result": pr.get("ergebnis")})
        if plan:
            plan._nach_lauf(self, erg)
        return True

    # -- reports (protocol §7): the process sends the first one itself,
    #    repeats are started here as their own short process

    @api.model
    def _cron_report(self):
        jetzt = fields.Datetime.now()
        grenze = jetzt - timedelta(days=7)
        for run in self.search([("report_state", "=", "offen"),
                                ("state", "in", ("fertig", "warnung", "fehler", "abgebrochen")),
                                ("report_next", "<=", jetzt)], limit=20):
            d = run._dateien()
            erg = L.json_lesen(d["ergebnis"]) or {}
            if erg.get("bericht_gesendet"):
                run.write({"report_state": "gesendet", "server_rating": erg.get("bewertung") or False})
                if run.plan_id:
                    run.plan_id._bewertung(erg)
                continue
            if erg.get("bericht_endgueltig"):
                run.report_state = "endgueltig"
                if erg.get("bericht_fehler") == "ueberwachung_nicht_gebucht" and run.plan_id \
                        and run.plan_id.destination_type != "cloud":
                    run.plan_id.monitoring = False
                    run.plan_id.message_post(body=_(
                        "Reports were switched off for this plan: the monitoring is not part of the "
                        "booked package."), subtype_xmlid="mail.mt_note")
                continue
            if not erg.get("bericht") or not os.path.exists(d["job"]) or (run.finished and run.finished < grenze):
                run.report_state = "endgueltig"
                continue
            n = run.report_tries
            abstand = BERICHT_ABSTAENDE[n] if n < len(BERICHT_ABSTAENDE) else 60
            run.write({"report_tries": n + 1, "report_next": jetzt + timedelta(minutes=abstand)})
            common.prozess_starten(self.env, "report", d["job"])
        return True

    @api.model
    def _cron_cleanup(self):
        """Old job files and runs; retention for self-managed targets."""
        jobs = os.path.join(common.zustand_dir(self.env), "jobs")
        grenze = time.time() - 8 * 86400
        offen = set(self.search([("state", "in", ("wartend", "laeuft"))]).mapped("lauf_uid"))
        try:
            for e in os.scandir(jobs):
                if e.is_file() and e.stat().st_mtime < grenze and e.name[:36] not in offen:
                    os.unlink(e.path)
        except OSError:
            _logger.info("biricon_backup: job folder could not be cleaned")
        self.search([("finished", "<", fields.Datetime.now() - timedelta(days=400))]).unlink()
        tag = fields.Date.today().toordinal()
        for plan in self.env["biricon.backup.plan"].search([("active", "=", True), ("retention", "=", True),
                                                            ("mode", "=", "odoo")]):
            # one repository per plan and day (a plan runs one process at a time)
            repos = plan._repositories().filtered(
                lambda r: r.state == "bereit" and r.destination_id.type != "cloud"
                and not r.destination_id.append_only)
            if not repos or plan.running:
                continue
            try:
                plan._start("prune", repository=repos[tag % len(repos)], extra={"aufbewahrung": {
                    "letzte": plan.keep_last, "taeglich": plan.keep_daily,
                    "woechentlich": plan.keep_weekly, "monatlich": plan.keep_monthly,
                    "jaehrlich": plan.keep_yearly}})
            except UserError as e:
                _logger.info("biricon_backup: retention of plan %s not started: %s", plan.id, e)
        return True


class BackupPlanResult(models.Model):
    _inherit = "biricon.backup.plan"

    def _bewertung(self, erg):
        self.ensure_one()
        self.write({"server_rating": erg.get("bewertung") or False,
                    "server_findings": ", ".join(erg.get("befunde") or []) or False})

    def _nach_lauf(self, run, erg):
        """Bookkeeping on the plan after a run ended."""
        self.ensure_one()
        werte = {}
        if run.kind in SICHERUNG and (not self.last_run_id or self.last_run_id.id <= run.id):
            werte["last_run_id"] = run.id
        if erg.get("bewertung"):
            self._bewertung(erg)
        if run.kind in SICHERUNG:
            sh = common.odoo_sh(self.env)
            grenze = common.parameter(self.env, "sh_wiederholungen", 24, int) if sh else 4
            gut = run.state in ("fertig", "warnung")
            wiederholen = not gut and self.retry_count < grenze and (
                (run.state == "abgebrochen" and run.error_code in P.WIEDERHOLBARE_CODES)
                or run.error_code == "prozess_gestorben")
            weitere = self._repositories().filtered(lambda r: r.state == "bereit" and r.recovery_confirmed)
            ids = weitere.ids
            naechstes = weitere.browse(ids[ids.index(run.repository_id.id) + 1:][:1]) \
                if run.repository_id.id in ids else weitere.browse()
            if run.kind in ("pitr_basis", "pitr_wal") and gut:
                p = erg.get("pitr") or {}
                werte["pitr_until"] = _zeit(p.get("wal_bis"))
                if run.kind == "pitr_basis":
                    werte["pitr_base_on"] = run.finished
            if wiederholen:
                # gave way on purpose or was killed (host restart): try again soon; the
                # chunks that were uploaded are not sent again
                werte.update(retry_count=self.retry_count + 1,
                             next_run=fields.Datetime.now() + timedelta(minutes=5 if sh else 15),
                             run_counter=max(0, self.run_counter - 1))
            else:
                if not gut:
                    self._alarm(_("Backup failed"), _(
                        "Run of plan '%(plan)s' to target '%(target)s' ended with '%(code)s'. %(text)s",
                        plan=self.name, target=run.repository_id.destination_id.name or "",
                        code=run.error_code or run.state, text=run.error_text or ""))
                fehlgeschlagen = run.chain_failed or not gut
                gestartet = False
                if naechstes:
                    # the same backup to the next target; one target failing does not stop the others
                    try:
                        art = "voll" if run.kind == "voll" or not naechstes.last_snapshot_id else "differenz"
                        self._start(art, repository=naechstes, werte={"chain_failed": fehlgeschlagen})
                        gestartet = True
                    except UserError as e:
                        _logger.warning("biricon_backup: plan %s, next target not started: %s", self.id, e)
                        fehlgeschlagen = True
                if not gestartet:
                    werte["retry_count"] = 0
                    if gut:
                        # a run that was started by hand (also the first one of a new plan)
                        # counts as the run of the current period: the scheduler must not
                        # start another one right behind it
                        werte.update(self._naechster_termin())
                    if not fehlgeschlagen:
                        werte.update(last_ok=run.finished, overdue=False)
                        self.activity_ids.filtered(lambda a: a.summary == _("Backup failed")).unlink()
                        self._erfolg_melden(run)
                    elif gut and len(ids) > 1:
                        # this target is fine, an earlier one was not: keep the plan red
                        werte["last_run_id"] = self.env["biricon.backup.run"].search(
                            [("plan_id", "=", self.id), ("kind", "in", SICHERUNG),
                             ("state", "in", ("fehler", "abgebrochen"))], order="id desc", limit=1).id \
                            or run.id
            if erg.get("naechster_voll"):
                werte["force_full"] = True
        elif run.kind == "pruefung" and run.state == "fehler":
            werte["force_full"] = True      # a full run re-uploads missing or damaged chunks
            self._alarm(_("Backup verification failed"), _(
                "The verification of plan '%(plan)s' found errors. The next run is a full run, "
                "which uploads missing chunks again.", plan=self.name))
        if werte:
            self.write(werte)

    def _naechster_termin(self, jetzt=None):
        """Values that move ``next_run`` behind now, in steps of the interval
        (the rhythm of the plan is kept). Empty if it already is."""
        self.ensure_one()
        jetzt = jetzt or fields.Datetime.now()
        naechster = self.next_run
        if not naechster or naechster > jetzt:
            return {}
        schritt = self._intervall()
        if (jetzt - naechster) > schritt * 1000:      # far in the past: do not loop
            naechster = jetzt
        while naechster <= jetzt:
            naechster += schritt
        return {"next_run": naechster}

    def _erfolg_melden(self, run):
        """Internal notice of a successful backup round (can be switched off)."""
        self.ensure_one()
        if not self.notify_success or not self.notify_user_ids:
            return
        ziele = ", ".join(self._repositories().mapped("destination_id.name"))
        text = _("Backup of plan '%(plan)s' finished: %(size)s, %(new)s newly stored, target(s): "
                 "%(targets)s.", plan=self.name, size=run.size_display or "0",
                 new=run.new_display or "0", targets=ziele)
        snap = run.snapshot_id
        if snap and snap.repository_id.repo_uid:
            # the command of this very snapshot - always with the placeholder, never with the key
            befehl = snap.repository_id._wiederherstellungsbefehle(snap.snapshot_uid)["programm"]
            text = Markup("%s<br/>%s<br/><code>%s</code>") % (
                text, _("Restore on an empty Linux machine (<SCHLUESSEL> stands for the key of the "
                        "repository; administrators get the complete command at the snapshot):"),
                Markup("<br/>").join(befehl.split("\n")))
        self.message_post(
            body=text,
            subject=_("Backup successful"), message_type="notification", subtype_xmlid="mail.mt_note",
            partner_ids=self.notify_user_ids.partner_id.ids)


def _zeit(text):
    """Protocol time text -> naive UTC datetime (or False)."""
    try:
        return fields.Datetime.to_datetime(text.replace("T", " ").rstrip("Z")) if text else False
    except (AttributeError, ValueError):
        return False
