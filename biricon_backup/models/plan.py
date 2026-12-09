# SPDX-License-Identifier: AGPL-3.0-or-later
import hashlib
import json
import logging
import os
import time
import uuid
from datetime import timedelta

from odoo import _, api, fields, models, tools
from odoo.exceptions import UserError

from odoo.addons.base.models.res_partner import _tz_get

from ..lib import bb_lauf as L
from ..lib import bb_proto as P
from . import common

_logger = logging.getLogger(__name__)

EPOCHE = fields.Datetime.to_datetime("1970-01-01 00:00:00")
INTERVALL = {"minutes": 1 / 60.0, "hours": 1, "days": 24, "weeks": 168}
SICHERUNG = ("voll", "differenz", "pitr_basis", "pitr_wal")


class BackupPlan(models.Model):
    _name = "biricon.backup.plan"
    _description = "Backup Plan"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "name"

    name = fields.Char(required=True, tracking=True)
    active = fields.Boolean(default=True, tracking=True)
    plan_uid = fields.Char(string="Plan ID", readonly=True, copy=False,
                           default=lambda self: str(uuid.uuid4()))
    repository_id = fields.Many2one("biricon.backup.repository", required=True, ondelete="restrict",
                                    tracking=True)
    destination_type = fields.Selection(related="repository_id.destination_id.type")
    repository_ready = fields.Boolean(compute="_compute_repository_ready")
    extra_repository_ids = fields.Many2many(
        "biricon.backup.repository", "biricon_backup_plan_extra_repo_rel", "plan_id", "repository_id",
        string="Additional Targets",
        help="After the run to the main target the same backup is written to these repositories, one "
             "after the other (e.g. local disk first, then the cloud). Every target has its own "
             "repository and key.")
    rule_copies = fields.Integer(string="Copies", compute="_compute_rule")
    rule_media = fields.Integer(string="Storage Media", compute="_compute_rule")
    rule_offsite = fields.Boolean(string="Off-site Copy", compute="_compute_rule")
    rule_state = fields.Selection([("erfuellt", "3-2-1 fulfilled"), ("teilweise", "3-2-1 partly"),
                                   ("nicht", "3-2-1 not fulfilled")], string="3-2-1 Rule",
                                  compute="_compute_rule")
    rule_text = fields.Char(string="3-2-1 Details", compute="_compute_rule")
    mode = fields.Selection(
        [("odoo", "Odoo backup (database, filestore, addons, configuration)"),
         ("pitr", "Point-in-time recovery (whole PostgreSQL cluster, WAL)")],
        string="Kind of Plan", default="odoo", required=True,
        help="Point-in-time recovery stores a base backup and then the write-ahead log continuously, "
             "so that the cluster can be restored to any second. It needs the REPLICATION privilege "
             "and its own repository.")
    odoo_sh = fields.Boolean(string="Odoo.sh Mode", compute="_compute_odoo_sh")

    with_db = fields.Boolean(string="Database", default=True)
    with_filestore = fields.Boolean(string="Filestore", default=True)
    with_addons = fields.Boolean(string="Addons", default=True)
    addons_paths = fields.Text(
        string="Addons Paths", default=lambda self: "\n".join(common.addons_vorschlag()),
        help="One path per line. The Odoo core is not backed up by default, only its version.")
    addons_auto = fields.Boolean(
        string="All Addons Paths of the Configuration", default=True,
        help="Every addons path of the running configuration outside the Odoo core is backed up as "
             "files, in addition to the paths listed here - also modules that were bought or are "
             "linked in, with all local changes. A path added to odoo.conf later is included by itself.")
    edition = fields.Selection([("community", "Community"), ("enterprise", "Enterprise")],
                               string="Odoo Edition", compute="_compute_edition")
    core_files = fields.Selection(
        [("auto", "Automatic"), ("immer", "Always back up the core as files")],
        string="Odoo Core", default="auto", required=True,
        help="Automatic: the Odoo core is backed up as files whenever a restore could not fetch it "
             "again from the public repository - with Odoo Enterprise (the licensed code), without a "
             "Git checkout, with a package installation, with another Git remote or a commit that is "
             "not public, or with local changes that do not fit into a patch. Only a Community core at "
             "a public commit is noted by its commit (plus a patch of local changes). 'Always' backs "
             "the core up as files in every case.")
    with_config = fields.Boolean(string="Configuration", default=True)
    config_plain = fields.Boolean(
        string="Keep Passwords of the Configuration",
        help="By default passwords of odoo.conf are blanked in the backup. The backup is encrypted; "
             "tick this only if you want them back on restore.")
    exclude_table_data = fields.Char(
        string="Tables without Data",
        help="Comma separated table name patterns whose rows are not dumped (structure is kept).")

    interval_number = fields.Integer(string="Every", default=1, required=True)
    interval_type = fields.Selection([("minutes", "Minutes"), ("hours", "Hours"), ("days", "Days"),
                                      ("weeks", "Weeks")], default="days", required=True)
    tz = fields.Selection(
        _tz_get, string="Time Zone", required=True,
        default=lambda self: self.env.user.tz or "UTC",
        help="Time zone of the time window and of the bandwidth profile of this plan.")
    window_start = fields.Float(string="Window from", default=0.0,
                                help="Runs only start inside this daily window, in the time zone of "
                                     "the plan. 0 to 24 means no restriction.")
    window_end = fields.Float(string="Window until", default=24.0)
    full_every = fields.Integer(
        string="Full Run Every", default=7,
        help="Every n-th run reads everything again and checks every chunk on the target (self-healing). "
             "The runs in between only read what changed. Every snapshot is complete by itself either way.")
    run_counter = fields.Integer(readonly=True, copy=False)
    force_full = fields.Boolean(string="Next Run Full", copy=False)
    next_run = fields.Datetime(copy=False, tracking=True)
    suspended_until = fields.Datetime(
        copy=False, help="No run starts before this time (e.g. before a planned module update).")

    max_hours = fields.Float(string="Maximum Duration (h)", default=6.0)
    bandwidth_kib_s = fields.Integer(string="Upload Limit (KiB/s)", help="0 = unlimited")
    bandwidth_profile = fields.Text(
        string="Bandwidth Profile",
        help="One window per line: HH:MM-HH:MM <KiB/s> [week days]. Example:\n"
             "07:00-19:00 512 1-5\n19:00-07:00 0\n"
             "Inside a window its limit replaces the upload limit above (0 = unlimited); outside of "
             "all windows the upload limit above applies. Week days: 1 = Monday ... 7 = Sunday. "
             "Times are in the time zone of the plan. The Biricon Cloud may set a lower limit.")
    read_mib_s = fields.Integer(string="Read Limit (MiB/s)", help="For local targets. 0 = unlimited")
    pause_load = fields.Float(
        string="Pause above Load", help="1-minute load average above which the backup pauses. "
                                        "0 = 0.8 x number of CPU cores.")
    pause_mem_mb = fields.Integer(
        string="Pause below Free Memory (MiB)", default=800,
        help="The backup stops reading while the server has less available memory than this "
             "(MemAvailable), and does not start at all below it. After 20 minutes of pause in total "
             "the run gives up and is repeated later. 0 switches the check off. On a server with "
             "little memory a value that is too high means the backup never runs: compare it with "
             "the free memory shown here.")
    mem_available_mb = fields.Integer(string="Available Memory Now (MiB)", compute="_compute_mem_available")

    verify_policy = fields.Selection(
        [("keine", "None"), ("vorhanden", "All chunks present"), ("inhalt", "Content sample")],
        string="Verification after Run", default="inhalt", required=True)
    verify_percent = fields.Integer(string="Sample (%)", default=lambda self: common.parameter(
        self.env, "pruef_stichprobe_prozent", 2, int))
    retention = fields.Boolean(
        string="Apply Retention",
        help="For self-managed targets. In the Biricon Cloud the server applies the retention of the package.")
    keep_last = fields.Integer(default=7)
    keep_daily = fields.Integer(default=14)
    keep_weekly = fields.Integer(default=8)
    keep_monthly = fields.Integer(default=12)
    keep_yearly = fields.Integer(default=0)

    monitoring = fields.Boolean(
        string="Report to Biricon", default=False,
        help="Send a report of every run (numbers, codes and times only - never file names or content) "
             "to the Biricon monitoring. Always on for the Biricon Cloud target; for other targets it "
             "needs a package with monitoring.")
    overdue_hours = fields.Integer(default=26)
    notify_user_ids = fields.Many2many("res.users", string="Notify")
    notify_success = fields.Boolean(
        string="Notify on Success", default=True,
        help="Also tell the users above when a backup finished successfully. Failures are always "
             "reported. Nothing is sent to anybody else.")

    pitr_base_days = fields.Integer(
        string="New Base Backup Every (days)", default=7,
        help="A restore replays the WAL since the last base backup; a fresh base backup keeps that short.")
    pitr_slot = fields.Char(string="Replication Slot", compute="_compute_pitr_slot")
    pitr_base_on = fields.Datetime(string="Last Base Backup", readonly=True, copy=False)
    pitr_until = fields.Datetime(string="Restorable Until", readonly=True, copy=False)
    pitr_check = fields.Char(string="Prerequisites", readonly=True, copy=False)

    run_ids = fields.One2many("biricon.backup.run", "plan_id")
    last_run_id = fields.Many2one("biricon.backup.run", readonly=True, copy=False)
    last_state = fields.Selection(related="last_run_id.state", string="Last Run Status")
    last_finished = fields.Datetime(related="last_run_id.finished", string="Last Run Finished")
    last_ok = fields.Datetime(string="Last Successful Run", readonly=True, copy=False)
    last_size_display = fields.Char(related="last_run_id.size_display", string="Size")
    last_dedup_percent = fields.Float(related="last_run_id.dedup_percent", string="Deduplicated (%)")
    last_duration = fields.Float(related="last_run_id.duration_min", string="Duration (min)")
    running = fields.Boolean(compute="_compute_running")
    overdue = fields.Boolean(readonly=True, copy=False)
    retry_count = fields.Integer(readonly=True, copy=False)
    health = fields.Selection(
        [("ok", "OK"), ("warnung", "Warning"), ("fehler", "Failed"), ("ueberfaellig", "Overdue"),
         ("unbekannt", "No run yet")], compute="_compute_health", store=True)
    server_rating = fields.Char(string="Rating by Biricon", readonly=True, copy=False)
    server_findings = fields.Char(string="Findings by Biricon", readonly=True, copy=False)
    success_rate = fields.Float(string="Success Rate (%)", compute="_compute_success_rate")

    @api.depends("repository_id", "extra_repository_ids")
    def _compute_rule(self):
        """3-2-1: three copies (the original counts), two different storage
        media, one copy off-site."""
        for r in self:
            ziele = (r.repository_id | r.extra_repository_ids).filtered(
                lambda x: x.state == "bereit").mapped("destination_id")
            r.rule_copies = 1 + len(ziele)
            r.rule_media = 1 + len(set(ziele.mapped("medium_key")))
            r.rule_offsite = any(ziele.mapped("is_offsite"))
            erfuellt = [r.rule_copies >= 3, r.rule_media >= 2, r.rule_offsite]
            r.rule_state = "erfuellt" if all(erfuellt) else "teilweise" if any(erfuellt) else "nicht"
            r.rule_text = _(
                "%(copies)s copies (with the original), %(media)s storage media, off-site copy: %(off)s",
                copies=r.rule_copies, media=r.rule_media, off=_("yes") if r.rule_offsite else _("no"))

    def _compute_edition(self):
        wert = common.edition(self.env)
        for r in self:
            r.edition = wert

    def _compute_odoo_sh(self):
        aktiv = common.odoo_sh(self.env)
        for r in self:
            r.odoo_sh = aktiv

    def _compute_mem_available(self):
        from ..lib import bb_quelle
        frei = bb_quelle.speicher_info()[0] or 0
        for r in self:
            r.mem_available_mb = frei

    @api.depends("plan_uid")
    def _compute_pitr_slot(self):
        for r in self:
            r.pitr_slot = "bbackup_%s" % (r.plan_uid or "")[:8]

    @api.constrains("bandwidth_profile")
    def _check_profile(self):
        for r in self:
            try:
                L.profil_lesen(r.bandwidth_profile)
            except ValueError as e:
                raise UserError(_(
                    "Bandwidth profile, line %(line)s: expected 'HH:MM-HH:MM <KiB/s> [week days]', "
                    "e.g. '07:00-19:00 512 1-5'.", line=e.args[0]))

    @api.constrains("repository_id", "extra_repository_ids", "mode")
    def _check_targets(self):
        for r in self:
            if r.repository_id in r.extra_repository_ids:
                raise UserError(_("The main repository must not be listed again as an additional target."))
            if r.mode == "pitr" and r.extra_repository_ids:
                raise UserError(_("A point-in-time plan writes to exactly one repository."))
            if r.mode == "pitr" and self.search_count(
                    [("repository_id", "=", r.repository_id.id), ("id", "!=", r.id)]):
                raise UserError(_("Point-in-time recovery needs a repository of its own."))

    @api.depends("repository_id.state", "repository_id.recovery_confirmed")
    def _compute_repository_ready(self):
        for r in self:
            r.repository_ready = r.repository_id.state == "bereit" and r.repository_id.recovery_confirmed

    def _compute_running(self):
        Run = self.env["biricon.backup.run"]
        for r in self:
            r.running = bool(Run.search_count(
                [("plan_id", "=", r.id), ("state", "in", ("wartend", "laeuft"))], limit=1))

    @api.depends("last_run_id.state", "overdue", "last_ok")
    def _compute_health(self):
        for r in self:
            if r.overdue:
                r.health = "ueberfaellig"
            elif not r.last_run_id:
                r.health = "unbekannt"
            else:
                r.health = {"fertig": "ok", "warnung": "warnung", "fehler": "fehler",
                            "abgebrochen": "warnung"}.get(r.last_run_id.state, r.health or "unbekannt")

    def _compute_success_rate(self):
        Run = self.env["biricon.backup.run"]
        for r in self:
            letzte = Run.search([("plan_id", "=", r.id), ("kind", "in", SICHERUNG),
                                 ("state", "in", ("fertig", "warnung", "fehler", "abgebrochen"))],
                                order="id desc", limit=30)
            gut = len(letzte.filtered(lambda x: x.state in ("fertig", "warnung")))
            r.success_rate = 100.0 * gut / len(letzte) if letzte else 0.0

    @api.constrains("interval_number", "full_every", "window_start", "window_end")
    def _check_numbers(self):
        for r in self:
            if r.interval_number < 1 or r.full_every < 1:
                raise UserError(_("Interval and full-run rhythm must be at least 1."))
            if r.interval_type == "minutes" and r.interval_number < 5:
                raise UserError(_("The shortest interval is 5 minutes."))
            if not (0 <= r.window_start <= 24 and 0 <= r.window_end <= 24):
                raise UserError(_("The time window must be between 0 and 24 hours."))

    @api.model_create_multi
    def create(self, vals_list):
        plaene = super().create(vals_list)
        for p in plaene:
            if not p.next_run:
                p.next_run = fields.Datetime.now()
        return plaene

    # -- helpers

    def _intervall(self):
        self.ensure_one()
        return timedelta(hours=max(1, self.interval_number) * INTERVALL[self.interval_type])

    def _intervall_stunden(self):
        """Whole hours for the report to the monitoring (at least 1)."""
        self.ensure_one()
        return max(1, int(round(max(1, self.interval_number) * INTERVALL[self.interval_type])))

    def _toleranz_stunden(self):
        """Hours after one interval until the monitoring calls the plan overdue.

        It follows the plan's own "overdue after" setting, but never less than the width of the time
        window: a run at the start of the window on one day and at its end on the next is no delay."""
        self.ensure_one()
        intervall = self._intervall_stunden()
        toleranz = self.overdue_hours - intervall if self.overdue_hours > intervall else max(1, intervall // 4)
        a, b = self.window_start or 0.0, self.window_end or 24.0
        if not ((a <= 0 and b >= 24) or a == b):
            toleranz = max(toleranz, int(-(-((b - a) % 24) // 1)))
        return max(1, min(24 * 366, toleranz))

    def _naechster_start(self):
        """When the plan can start next: the planned date, moved to the next moment inside the window."""
        self.ensure_one()
        if not self.next_run:
            return False
        zeit = max(self.next_run, fields.Datetime.now())
        for _i in range(8 * 24 * 4):                       # quarter hours, a week and a bit
            if self._im_fenster(zeit):
                return zeit
            zeit += timedelta(minutes=15)
        return self.next_run

    def _naechster_start_text(self):
        start = self._naechster_start()
        return P.zeit_text(start.timestamp()) if start else None

    def _im_fenster(self, jetzt):
        """``jetzt``: naive UTC datetime. The window is in the plan's time zone."""
        self.ensure_one()
        a, b = self.window_start or 0.0, self.window_end or 24.0
        if (a <= 0 and b >= 24) or a == b:
            return True
        _tag, minuten = L.ortszeit(self.tz or "UTC", (jetzt - EPOCHE).total_seconds())
        h = minuten / 60.0
        return a <= h < b if a < b else (h >= a or h < b)

    def _repositories(self):
        """Main repository first, then the additional targets."""
        self.ensure_one()
        return self.repository_id | self.extra_repository_ids

    def _addons_liste(self):
        self.ensure_one()
        liste = [z.strip() for z in (self.addons_paths or "").splitlines() if z.strip()]
        if self.addons_auto:
            echt = {os.path.realpath(p) for p in liste}
            liste += [p for p in common.addons_vorschlag() if os.path.realpath(p) not in echt]
        return liste

    def _grenzen(self):
        self.ensure_one()
        p = lambda n, v, t: common.parameter(self.env, n, v, t)   # noqa: E731
        g = {"max_stunden": self.max_hours or 6.0, "bandbreite_kib_s": self.bandwidth_kib_s or 0,
             "leserate_mib_s": self.read_mib_s or 0, "pause_last": self.pause_load or None,
             "pause_mem_mb": self.pause_mem_mb, "max_pause_min": p("max_pause_min", 20, float),
             "ddl_wartezeit_s": p("ddl_wartezeit_s", 20, int),
             "upload_threads": p("upload_threads", 2, int),
             "reserve_prozent": p("reserve_prozent", None, float),
             "reserve_mb": p("reserve_mb", None, int),
             "stapel_mb": p("stapel_mb", None, int), "versuche": p("versuche", None, int),
             "bandbreite_profil": L.profil_lesen(self.bandwidth_profile) or None,
             "zeitzone": self.tz or "UTC"}
        if common.odoo_sh(self.env):
            # Odoo.sh: short time slices, one upload at a time, small batches. A run
            # that is cut off continues later: uploaded chunks are never sent twice.
            g.update(max_stunden=min(g["max_stunden"], p("sh_portion_min", 12, float) / 60.0),
                     upload_threads=1, stapel_mb=4, speicher_mb=p("sh_speicher_mb", 512, int))
        return g

    def _bericht_teil(self, repo=None):
        """Report settings of a job: where and whether to report (protocol §7)."""
        self.ensure_one()
        konto = self.env["biricon.backup.cloud.account"].sudo()._konto()
        cloud = (repo or self.repository_id).destination_id.type == "cloud"
        senden = bool(konto.instance_uid and konto.state == "aktiv" and (cloud or self.monitoring))
        return {"senden": senden, "url": konto.server_url, "server_id": konto.server_id or None,
                "instanz_id": konto.instance_uid or None,
                "intervall_stunden": self._intervall_stunden(),
                "toleranz_stunden": self._toleranz_stunden(),
                "naechster_lauf": self._naechster_start_text(),
                "ueberwachung": bool(cloud or self.monitoring)}

    def _job(self, run, kind):
        self.ensure_one()
        repo = run.repository_id or self.repository_id
        konf = tools.config
        zustand = common.zustand_dir(self.env)
        quellen = {
            "db": self.with_db,
            "filestore": konf.filestore(self.env.cr.dbname) if self.with_filestore else None,
            "addons": self._addons_liste() if self.with_addons else [],
            "konfig": konf["config"] if self.with_config and konf["config"] else None,
            "konfig_klartext": self.config_plain,
            "ohne_daten": [m.strip() for m in (self.exclude_table_data or "").split(",") if m.strip()],
            "kern": common.kern_quelle(self.core_files or "auto") if self.with_addons else None,
        }
        if quellen["filestore"] and not os.path.isdir(quellen["filestore"]):
            quellen["filestore"] = None
        return {
            "lauf_id": run.lauf_uid, "art": kind, "db": self.env.cr.dbname,
            "repo_id": repo.repo_uid, "plan_id": self.plan_uid, "plan_name": self.name,
            "zustand_dir": zustand, "ziel": repo.destination_id._beschreibung(repo),
            "instanz_id": self.env["biricon.backup.cloud.account"].sudo()._konto().instance_uid or None,
            "schluessel": repo._schluessel_dateien(), "quellen": quellen,
            "manifest": common.manifest_daten(), "umgebung": common.umgebung_daten(self.env),
            "grenzen": self._grenzen(),
            "pruefung": {"stufe": self.verify_policy, "prozent": max(0, min(100, self.verify_percent))},
            "bericht": self._bericht_teil(repo),
            "arbeitsverzeichnis": common.parameter(self.env, "arbeitsverzeichnis") or None,
            "wiederholung": self.retry_count,
            "sprache": "de" if (self.env.user.lang or "").startswith("de") else "en",
        }

    # -- starting runs (never does the work itself)

    def _start(self, kind, extra=None, repository=None, werte=None):
        """Create the run record, write the job file, start the process."""
        self.ensure_one()
        repo = repository or self.repository_id
        if common.odoo_sh(self.env):
            if repo.destination_id.type != "cloud":
                raise UserError(_("On Odoo.sh only the Biricon Cloud can be used as a target: there is "
                                  "no file system outside the container and no other host to reach."))
            if kind in ("pitr_basis", "pitr_wal"):
                raise UserError(_("Point-in-time recovery is not possible on Odoo.sh "
                                  "(no replication access to the database server)."))
        if kind in SICHERUNG:
            if repo.state != "bereit":
                raise UserError(_("The repository is not ready."))
            if not repo.recovery_confirmed:
                raise UserError(_("Confirm the recovery key of the repository first. "
                                  "Without it a lost key file means lost backups."))
            if self.env["ir.config_parameter"].sudo().get_param("biricon_backup.neutralisiert") == "1":
                raise UserError(_("This database is a neutralised copy. It must not write into a "
                                  "repository of the original."))
        Run = self.env["biricon.backup.run"]
        # a run whose process has just ended must not block the next action until the cron reads it
        if Run.search([("plan_id", "=", self.id), ("state", "in", ("wartend", "laeuft"))])._einlesen_wenn_fertig():
            raise UserError(_("A run of this plan is still active."))
        run = Run.create(dict(werte or {}, plan_id=self.id, repository_id=repo.id, kind=kind,
                              state="wartend", started=fields.Datetime.now()))
        job = self._job(run, kind)
        if kind in ("pitr_basis", "pitr_wal"):
            job["pitr"] = {"slot": self.pitr_slot, "db": self.env.cr.dbname}
            job["quellen"] = {"db": False}
        job.update(extra or {})
        if kind not in SICHERUNG + ("pruefung",):
            job["bericht"]["senden"] = False
        run._starten(job, repo.destination_id._job_geheimnis())
        if kind in SICHERUNG:
            self.last_run_id = run
        return run

    def _art(self, erzwingen_voll=False):
        """Kind of the next backup run of this plan."""
        self.ensure_one()
        if self.mode == "pitr":
            alt = not self.pitr_base_on or self.pitr_base_on < fields.Datetime.now() - timedelta(
                days=max(1, self.pitr_base_days))
            return "pitr_basis" if (erzwingen_voll or self.force_full or alt) else "pitr_wal"
        voll = erzwingen_voll or self.force_full or not self.last_ok
        return "voll" if voll else "differenz"

    def action_run_now(self):
        self.ensure_one()
        self._von_hand(self._start(self._art()))
        return True

    def action_run_full(self):
        self.ensure_one()
        self._von_hand(self._start(self._art(erzwingen_voll=True)))
        return True

    def _von_hand(self, run):
        """A run started by hand takes part in the rhythm of full runs: after a
        full one the count starts again, any other one counts as one run."""
        if run.kind == "voll":
            self.write({"run_counter": 1, "force_full": False})
        elif run.kind == "differenz":
            self.run_counter += 1

    def action_pitr_check(self):
        """Check what point-in-time recovery needs from the database server."""
        self.ensure_one()
        from ..lib import bb_pitr
        from odoo.tools.misc import exec_pg_environ
        if common.odoo_sh(self.env):
            v = {"ok": False, "gruende": ["odoo_sh"]}
        else:
            v = bb_pitr.voraussetzungen(exec_pg_environ(), self.env.cr.dbname)
        texte = {
            "werkzeug_fehlt": _("pg_basebackup / pg_receivewal are not installed on this server"),
            "nicht_erreichbar": _("the database server could not be asked"),
            "kein_replikationsrecht": _("the database user has no REPLICATION privilege"),
            "wal_level": _("wal_level must be 'replica' or 'logical'"),
            "keine_wal_sender": _("max_wal_senders is 0"),
            "keine_slots": _("max_replication_slots is 0"),
            "odoo_sh": _("not possible on Odoo.sh"),
        }
        self.pitr_check = _("possible") if v["ok"] else _(
            "not possible: %s", "; ".join(texte.get(g, g) for g in v["gruende"]))
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": _("Point-in-time recovery"), "message": self.pitr_check,
                           "type": "success" if v["ok"] else "warning", "sticky": not v["ok"],
                           "next": {"type": "ir.actions.act_window_close"}}}

    def action_pitr_drop_slot(self):
        """Remove the replication slot of this plan. Without it the server stops
        keeping WAL for the backup - do this when the plan is given up."""
        self.ensure_one()
        if not self.env.is_system():
            raise UserError(_("Only administrators may remove the replication slot."))
        if self.active:
            raise UserError(_("Archive the plan first. An active plan would create the slot again."))
        from ..lib import bb_pitr
        from odoo.tools.misc import exec_pg_environ
        ok = bb_pitr.slot_entfernen(self.pitr_slot, exec_pg_environ())
        self.message_post(body=_("Replication slot %(slot)s removed: %(ok)s", slot=self.pitr_slot,
                                 ok=_("yes") if ok else _("no")), subtype_xmlid="mail.mt_note")
        return True

    def action_verify_now(self):
        self.ensure_one()
        self._start("pruefung", {"pruefung": {"stufe": "inhalt", "prozent": 100}})
        return True

    def action_suspend(self):
        """Pause starts for two hours, e.g. before a module update."""
        self.write({"suspended_until": fields.Datetime.now() + timedelta(hours=2)})
        return True

    def action_resume(self):
        self.write({"suspended_until": False})
        return True

    def action_refresh_status(self):
        """Read the state of the runs now (the cron does the same every few minutes)."""
        self.env["biricon.backup.run"].search(
            [("plan_id", "in", self.ids), ("state", "in", ("wartend", "laeuft"))])._status_einlesen_jetzt()
        return True

    def action_open_runs(self):
        self.ensure_one()
        self.action_refresh_status()
        bereich = [("plan_id", "=", self.id)]
        return {"type": "ir.actions.act_window", "name": _("Runs"), "res_model": "biricon.backup.run",
                "view_mode": "list,form", "domain": bereich}

    # -- report of plan changes to the monitoring (protocol 7a)

    PLAN_FELDER = ("name", "active", "interval_number", "interval_type", "window_start", "window_end",
                   "tz", "overdue_hours", "suspended_until", "monitoring", "repository_id")

    def write(self, vals):
        res = super().write(vals)
        if any(f in vals for f in self.PLAN_FELDER) and not self.env.context.get("bb_kein_planbericht"):
            cron = self.env.ref("biricon_backup.cron_tick", raise_if_not_found=False)
            if cron:
                cron.sudo()._trigger()          # the change goes to the centre within a minute
        return res

    def _plan_nutzlast(self, konto):
        self.ensure_one()
        cloud = self.repository_id.destination_id.type == "cloud"
        jetzt = fields.Datetime.now()
        pausiert = bool(self.suspended_until and self.suspended_until > jetzt)
        return {"plan_id": self.plan_uid, "plan_name": (self.name or "")[:64],
                "intervall_stunden": self._intervall_stunden(), "toleranz_stunden": self._toleranz_stunden(),
                "aktiv": bool(self.active and not pausiert), "ueberwachung": bool(cloud or self.monitoring),
                "naechster_lauf": self._naechster_start_text()}

    @api.model
    def _plan_melden(self):
        """Tell the monitoring about a changed plan, so that it does not keep the old schedule until the
        next run. Never raises: the backup must not depend on this."""
        konto = self.env["biricon.backup.cloud.account"].sudo()._konto()
        if not (konto.instance_uid and konto.state == "aktiv" and konto.server_url):
            return 0
        param = self.env["ir.config_parameter"].sudo()
        if param.get_param("biricon_backup.neutralisiert") == "1":
            return 0
        jetzt = time.time()
        offen = []
        module = self.env["biricon.backup.modulupdate"]._meldung_module()
        for plan in self.sudo().with_context(active_test=False).search([("plan_uid", "!=", False)]):
            cloud = plan.repository_id.destination_id.type == "cloud"
            if not (plan.last_run_id and (cloud or plan.monitoring)):
                continue
            nutzlast = plan._plan_nutzlast(konto)
            if module:
                nutzlast["module"] = module
            stand = {k: v for k, v in nutzlast.items() if k != "naechster_lauf"}
            pruef = hashlib.sha1(json.dumps(stand, sort_keys=True).encode()).hexdigest()
            schluessel = "biricon_backup.plan_gemeldet.%s" % plan.id
            try:
                alt = json.loads(param.get_param(schluessel) or "{}")
            except ValueError:
                alt = {}
            if alt.get("h") == pruef or (alt.get("wieder") or 0) > jetzt:
                continue
            offen.append((schluessel, pruef, nutzlast))
        if not offen:
            return 0
        gemeldet = 0
        try:
            client = konto._client(timeout=15, versuche=1)
            try:
                if not client.faehig("plan_aendern"):
                    for schluessel, pruef, _n in offen:        # an older centre: ask again in a day
                        param.set_param(schluessel, json.dumps({"wieder": jetzt + 86400}))
                    return 0
                for schluessel, pruef, nutzlast in offen:
                    try:
                        if not (client.faehig("module")
                                or param.get_param("biricon_backup.modul_zentrale") == "1"):   # an older centre does not know the field
                            nutzlast = {k: v for k, v in nutzlast.items() if k != "module"}
                        client.signiert("POST", "/plan", nutzlast)
                        param.set_param(schluessel, json.dumps({"h": pruef}))
                        gemeldet += 1
                    except P.ServerFehler as e:
                        if e.server_code == "plan_unbekannt":      # not reported to the centre yet
                            param.set_param(schluessel, json.dumps({"wieder": jetzt + 3600}))
                        else:
                            param.set_param(schluessel, json.dumps({"wieder": jetzt + 1800}))
                            _logger.warning("biricon_backup: plan change not reported: %s", e.server_code)
            finally:
                client.schliessen()
        except (UserError, P.BackupFehler, OSError, ValueError) as e:
            _logger.info("biricon_backup: plan change cannot be reported now (%s)", type(e).__name__)
        return gemeldet

    # -- crons (short: start and read only)

    @api.model
    def _cron_tick(self):
        jetzt = fields.Datetime.now()
        self.env["biricon.backup.run"]._status_einlesen()
        for plan in self.search([("active", "=", True), ("next_run", "<=", jetzt)]):
            if plan.suspended_until and plan.suspended_until > jetzt:
                continue
            if not plan.repository_ready or plan.running or not plan._im_fenster(jetzt):
                continue
            voll = plan.mode == "odoo" and plan.run_counter % max(1, plan.full_every) == 0
            try:
                # the next regular date first, so that a failing start cannot loop
                naechster = plan.next_run
                schritt = plan._intervall()
                while naechster <= jetzt:
                    naechster += schritt
                plan.next_run = naechster
                plan._start(plan._art(erzwingen_voll=voll))
                plan.write({"run_counter": plan.run_counter + 1, "force_full": False})
            except UserError as e:
                _logger.warning("biricon_backup: plan %s not started: %s", plan.id, e)
            except Exception:
                _logger.exception("biricon_backup: plan %s could not be started", plan.id)
        self._tests_nachlesen()         # last: a slow server must not delay the start of a plan
        try:
            self._plan_melden()
        except Exception:               # noqa: BLE001 -- a report must never stop the cron
            _logger.exception("biricon_backup: report of plan changes failed")
        return True

    @api.model
    def _cron_overdue(self):
        jetzt = fields.Datetime.now()
        for plan in self.search([("active", "=", True)]):
            bezug = plan.last_ok or plan.create_date
            ueber = bool(plan.repository_ready and bezug
                         and bezug < jetzt - timedelta(hours=max(1, plan.overdue_hours)))
            if ueber and not plan.overdue:
                plan.overdue = True
                plan._alarm(_("Backup overdue"), _(
                    "No successful backup of plan '%(plan)s' for more than %(h)s hours.",
                    plan=plan.name, h=plan.overdue_hours))
            elif not ueber and plan.overdue:
                plan.overdue = False
        return True

    @api.model
    def _cron_verify(self):
        for plan in self.search([("active", "=", True), ("verify_policy", "!=", "keine"),
                                 ("mode", "=", "odoo")]):
            if plan.repository_ready and plan.last_ok and not plan.running:
                try:
                    plan._start("pruefung", {"pruefung": {
                        "stufe": "inhalt", "prozent": max(2, min(100, plan.verify_percent))}})
                except UserError as e:
                    _logger.info("biricon_backup: verification of plan %s not started: %s", plan.id, e)
        return True

    def _alarm(self, titel, text):
        """Internal notice for administrators: activity for the chosen users,
        otherwise a note on the plan. Never anything to customers."""
        self.ensure_one()
        for user in self.notify_user_ids:
            schon = self.activity_ids.filtered(lambda a: a.user_id == user and a.summary == titel)
            if not schon:
                self.activity_schedule("mail.mail_activity_data_todo", summary=titel, note=text,
                                       user_id=user.id)
        self.message_post(body=text, subject=titel, message_type="notification",
                          subtype_xmlid="mail.mt_note")
