# SPDX-License-Identifier: AGPL-3.0-or-later
"""Show the restore command of a snapshot - on request with the repository key.

Rules of this wizard:

* only administrators (``env.is_system()``) may open it;
* the key is read from the key file when the command is computed and is
  never written anywhere: the fields are computed and not stored, the record
  of the wizard holds no key, nothing is logged, posted or sent;
* showing the key is a deliberate step of its own, and every such step
  leaves a note at the repository: who, when, which snapshot - never the key.
"""
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..lib import bb_crypto as C
from ..models import common
from ..models.restore_command import PLATZHALTER


class BackupCommandWizard(models.TransientModel):
    _name = "biricon.backup.command.wizard"
    _description = "Restore Command of a Backup"

    repository_id = fields.Many2one("biricon.backup.repository", required=True, ondelete="cascade")
    allowed_repository_ids = fields.Many2many("biricon.backup.repository", compute="_compute_allowed")
    plan_id = fields.Many2one("biricon.backup.plan", ondelete="cascade")
    snapshot_id = fields.Many2one(
        "biricon.backup.snapshot", string="Snapshot", ondelete="cascade",
        domain="[('repository_id', '=', repository_id), ('state', '=', 'aktiv')]",
        help="Empty: the command restores the latest snapshot there is at the time it is run.")
    stand = fields.Datetime(related="snapshot_id.stand", string="State of")
    destination_id = fields.Many2one(related="repository_id.destination_id")
    productive = fields.Boolean(
        string="Productive Restore (not neutralised)",
        help="By default the restored copy is neutralised: no mail, scheduled actions off, payment "
             "providers off. Tick this only for the command of the real emergency, when the restored "
             "server shall take over the work of the lost one.")
    revealed = fields.Boolean(string="Key Shown", readonly=True, copy=False)
    command_program = fields.Text(string="With the Program (empty Linux machine)", compute="_compute_commands")
    command_kit = fields.Text(string="With the Emergency Kit: whole server", compute="_compute_commands")
    command_data = fields.Text(string="With the Emergency Kit: data only", compute="_compute_commands")
    command_windows = fields.Text(string="On Windows: data only", compute="_compute_commands")
    hints = fields.Text(compute="_compute_commands")

    @api.model
    def _nur_admin(self):
        if not self.env.is_system():
            raise AccessError(_("Only administrators may see the restore command with the key."))

    @api.model
    def _oeffnen(self, repository, snapshot=None, plan=None):
        self._nur_admin()
        satz = self.create({"repository_id": repository.id, "snapshot_id": snapshot.id if snapshot else False,
                            "plan_id": plan.id if plan else False})
        return satz._reopen()

    def _reopen(self):
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new", "name": _("Restore Command")}

    @api.depends("plan_id", "repository_id")
    def _compute_allowed(self):
        for r in self:
            r.allowed_repository_ids = r.plan_id._repositories() if r.plan_id else r.repository_id

    @api.onchange("repository_id")
    def _onchange_repository(self):
        for r in self:
            if r.snapshot_id.repository_id != r.repository_id:
                r.snapshot_id = False

    def _schluessel(self):
        """The repository key as text - read from the key file, kept nowhere."""
        self.ensure_one()
        self._nur_admin()
        if self.create_uid != self.env.user:
            raise AccessError(_("Only administrators may see the restore command with the key."))
        try:
            return C.mk_datei_lesen(common.repo_datei(self.env, self.repository_id.repo_uid)).hex()
        except C.SchluesselFehler:
            raise UserError(_(
                "The key file of this repository is missing or unreadable on this server. Without it "
                "this instance cannot name the key; use your recovery key or the passphrase "
                "(--schluessel) instead."))

    @api.depends("repository_id", "snapshot_id", "productive", "revealed")
    def _compute_commands(self):
        for r in self:
            if not r.repository_id or not r.repository_id.repo_uid:
                r.command_program = r.command_kit = r.command_data = r.command_windows = r.hints = False
                continue
            schluessel = r._schluessel() if r.revealed else PLATZHALTER
            snap = r.snapshot_id if r.snapshot_id.repository_id == r.repository_id else r.snapshot_id.browse()
            b = r.repository_id._wiederherstellungsbefehle(snap.snapshot_uid or None, schluessel, r.productive)
            r.command_program, r.command_kit = b["programm"], b["paket"]
            r.command_data, r.command_windows = b["daten"], b["windows"]
            r.hints = "\n".join(r.repository_id._befehl_hinweise())

    @api.model_create_multi
    def create(self, vals_list):
        self._nur_admin()
        for vals in vals_list:
            vals.pop("revealed", None)          # only action_reveal sets it
        return super().create(vals_list)

    def write(self, vals):
        if "revealed" in vals:
            raise UserError(_("The key is shown with the button of the wizard only."))
        if any(r.revealed for r in self) and {"repository_id", "snapshot_id", "plan_id"} & set(vals):
            raise UserError(_(
                "The key was shown for this snapshot. Close the wizard and open it again for another one."))
        return super().write(vals)

    def action_reveal(self):
        """Put the key into the commands. Leaves a note at the repository."""
        self.ensure_one()
        self._nur_admin()
        if self.revealed:
            return self._reopen()
        self._schluessel()                      # fails here if there is no key file - before the note
        if self.snapshot_id and self.snapshot_id.repository_id != self.repository_id:
            raise UserError(_("This snapshot does not belong to the repository."))
        self.repository_id.sudo()._message_log(body=_(
            "Restore command with the repository key shown to %(user)s (%(login)s). Snapshot: "
            "%(snapshot)s. The key itself is not recorded.",
            user=self.env.user.name, login=self.env.user.login,
            snapshot=self.snapshot_id.snapshot_uid or _("latest at the time of the restore")))
        super().write({"revealed": True})       # not through write() above: nobody else may set it
        return self._reopen()

    def action_print(self):
        self.ensure_one()
        self._nur_admin()
        return {"type": "ir.actions.act_url", "target": "new",
                "url": "/biricon_backup/ui/notfallblatt/%d" % self.id}

    def _blatt_werte(self):
        """Values of the printed emergency sheet."""
        self.ensure_one()
        self._nur_admin()
        repo = self.repository_id
        d = repo.destination_id
        return {
            "w": self, "repo": repo, "ziel": d,
            "ziel_art": dict(d._fields["type"]._description_selection(self.env)).get(d.type),
            "ziel_adresse": repo._ziel_adresse(),
            "datum": fields.Datetime.context_timestamp(self, fields.Datetime.now()).strftime("%Y-%m-%d %H:%M"),
            "stand": fields.Datetime.context_timestamp(self, self.stand).strftime("%Y-%m-%d %H:%M")
            if self.stand else False,
            "instanz": self.env.cr.dbname,
            "adresse": self.env["ir.config_parameter"].sudo().get_param("web.base.url") or "",
            "firma": self.env.company.name,
            "hinweise": (self.hints or "").split("\n"),
        }
