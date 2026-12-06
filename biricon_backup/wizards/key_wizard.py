# SPDX-License-Identifier: AGPL-3.0-or-later
from odoo import _, fields, models
from odoo.exceptions import UserError

from ..lib import bb_crypto as C
from ..lib import bb_lauf as L
from ..lib import bb_proto as P
from ..lib import bb_repo as R
from ..models import common


class BackupKeyWizard(models.TransientModel):
    _name = "biricon.backup.key.wizard"
    _description = "Check Keys of a Backup Repository"

    repository_id = fields.Many2one("biricon.backup.repository", required=True)
    mode = fields.Selection([("pruefen", "Check the recovery key or passphrase"),
                             ("passphrase", "Add a passphrase")], default="pruefen", required=True)
    key_input = fields.Char(string="Recovery Key or Passphrase")
    passphrase = fields.Char(string="New Passphrase")
    passphrase2 = fields.Char(string="Repeat Passphrase")
    result = fields.Char(readonly=True)

    def _reopen(self):
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new", "name": _("Keys")}

    def action_apply(self):
        self.ensure_one()
        if not self.env.is_system():
            raise UserError(_("Only administrators may handle keys."))
        satz = self.repository_id
        try:
            ziel = satz.destination_id._ziel(satz, "sichern" if self.mode == "passphrase" else "lesen")
            try:
                repo = R.Repo.oeffnen(ziel)
                datei_mk = C.mk_datei_lesen(common.repo_datei(self.env, satz.repo_uid))
                if self.mode == "pruefen":
                    mk = repo.mk_aus_geheimnis((self.key_input or "").strip())
                    if mk != datei_mk:
                        raise UserError(_("The key opens the repository but does not match the key file."))
                    satz.write({"recovery_checked_on": fields.Date.today(), "recovery_confirmed": True})
                    self.write({"key_input": False, "result": _("The key opens the repository.")})
                else:
                    if not self.passphrase or self.passphrase != self.passphrase2:
                        raise UserError(_("The two passphrases differ."))
                    if len(self.passphrase) < 12:
                        raise UserError(_("The passphrase must have at least 12 characters."))
                    vorhanden = set(ziel.faecher())
                    n = 1
                    while "passphrase-%d" % n in vorhanden:
                        n += 1
                    repo.fach_setzen("passphrase-%d" % n,
                                     C.fach_passphrase(datei_mk, satz.repo_uid, self.passphrase))
                    satz.passphrase_slot = True
                    self.write({"passphrase": False, "passphrase2": False,
                                "result": _("The passphrase was added.")})
            finally:
                ziel.schliessen()
        except C.SchluesselFehler:
            self.key_input = False
            raise UserError(_("This key or passphrase does not open the repository."))
        except P.BackupFehler as e:
            raise UserError(_("The repository could not be read: %s", L.bereinigen(e)))
        return self._reopen()
