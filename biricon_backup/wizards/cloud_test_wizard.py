# SPDX-License-Identifier: AGPL-3.0-or-later
from odoo import _, fields, models
from odoo.exceptions import UserError

from ..lib import bb_crypto as C
from ..lib import bb_proto as P


class BackupCloudTestKeyWizard(models.TransientModel):
    _name = "biricon.backup.cloud.test.key.wizard"
    _description = "Deposit the Recovery Key for the Restore Test of the Biricon Cloud"

    repository_id = fields.Many2one("biricon.backup.repository", required=True, readonly=True)
    recovery_key = fields.Char(string="Recovery Key")
    consent = fields.Boolean(
        string="I allow Biricon to keep this recovery key, sealed for its test environment, and to "
               "restore backups of this repository there for testing. The report of a test contains "
               "screenshots with my business data; technicians of Biricon can read it to help me "
               "with questions, and I can switch that off in the customer portal. I can revoke "
               "this consent at any time.")

    def action_deposit(self):
        self.ensure_one()
        if not self.env.is_system():
            raise UserError(_("Only administrators may manage the key for the restore test."))
        repo = self.repository_id
        if repo.destination_id.type == "cloud" and not repo.test_booked:
            # the booking of a repository created a moment ago is only known after a sync
            self.env["biricon.backup.cloud.account"]._konto().action_sync()
        if repo.destination_id.type != "cloud" or not repo.test_booked:
            raise UserError(_("The restore test is an extra of the Biricon Cloud and is not booked for "
                              "this repository."))
        if not self.consent:
            raise UserError(_("Without your explicit consent the key is not deposited."))
        eingabe, self.recovery_key = self.recovery_key or "", False     # never keep it in the database
        try:
            roh = C.wk_bytes(eingabe)
        except C.SchluesselFehler:
            raise UserError(_("That is not a recovery key (11 groups of 5 characters)."))
        offen = repo._oeffnen()
        try:
            try:
                mk = offen.mk_aus_geheimnis(roh)
            except P.BackupFehler:
                mk = None
        finally:
            offen.ziel.schliessen()
        if mk is None or C.Schluessel(mk, repo.repo_uid).fingerabdruck != repo.key_fingerprint:
            raise UserError(_("This is not the recovery key of this repository. Nothing was sent."))
        self.env["biricon.backup.cloud.account"]._konto()._testschluessel_hinterlegen(repo, C.wk_text(roh))
        return {"type": "ir.actions.act_window_close"}
