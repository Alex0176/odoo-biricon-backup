# SPDX-License-Identifier: AGPL-3.0-or-later
import uuid

from odoo import _, api, fields, models, tools
from odoo.exceptions import UserError

from ..lib import bb_proto as P


class BackupCloudWizardPackage(models.TransientModel):
    _name = "biricon.backup.cloud.wizard.package"
    _description = "Package Offered by the Biricon Cloud"
    _order = "sequence, id"

    wizard_id = fields.Many2one("biricon.backup.cloud.wizard", required=True, ondelete="cascade")
    sequence = fields.Integer()
    code = fields.Char(required=True)
    name = fields.Char()
    description = fields.Char()
    kind = fields.Selection([("neu", "New"), ("verlaengerung", "Renewal"), ("quota_plus", "More storage"),
                             ("ueberwachung", "Monitoring only")])
    quota_display = fields.Char(string="Storage")
    months = fields.Integer(string="Term (months)")
    price = fields.Char(string="Price (net)")
    tax_hint = fields.Char(string="Tax")
    monitoring = fields.Boolean()
    trial = fields.Boolean()
    retention = fields.Char()
    is_test_option = fields.Boolean()
    test_rhythm = fields.Selection([("aus", "Not included"), ("jedes_backup", "After every backup"),
                                    ("taeglich", "Daily"), ("woechentlich", "Weekly")],
                                   string="Restore Test", default="aus")

    @api.depends("name", "price", "quota_display")
    def _compute_display_name(self):
        for r in self:
            r.display_name = " - ".join(t for t in (r.name or r.code, r.quota_display, r.price) if t)


class BackupCloudWizard(models.TransientModel):
    _name = "biricon.backup.cloud.wizard"
    _description = "Biricon Cloud: Register, Link, Order"

    account_id = fields.Many2one(
        "biricon.backup.cloud.account", required=True, readonly=True,
        default=lambda self: self.env["biricon.backup.cloud.account"]._konto())
    server_url = fields.Char(related="account_id.server_url", readonly=False)
    state = fields.Selection(related="account_id.state")
    customer_name = fields.Char(related="account_id.customer_name")
    pairing_code = fields.Char(related="account_id.pairing_code")
    pairing_url = fields.Char(related="account_id.pairing_url")
    pairing_valid_until = fields.Char(related="account_id.pairing_valid_until")
    subscription_state = fields.Selection(related="account_id.subscription_state")
    package_code = fields.Char(related="account_id.package_code")
    usage_display = fields.Char(related="account_id.usage_display")
    usage_percent = fields.Float(related="account_id.usage_percent")
    valid_until = fields.Char(related="account_id.valid_until")
    order_number = fields.Char(related="account_id.order_number")
    order_state = fields.Char(related="account_id.order_state")
    payment_url = fields.Char(related="account_id.payment_url")
    hints = fields.Text(related="account_id.hints")

    package_ids = fields.One2many("biricon.backup.cloud.wizard.package", "wizard_id", string="Packages",
                                  domain=[("is_test_option", "=", False)])
    package_id = fields.Many2one("biricon.backup.cloud.wizard.package", string="Chosen Package",
                                 domain="[('wizard_id', '=', id), ('is_test_option', '=', False)]")
    # extra of the Biricon Cloud: restore test after the backup (only if the server offers it)
    test_available = fields.Boolean(readonly=True)
    test_wanted = fields.Boolean(
        string="Restore Test After the Backup",
        help="An extra of the Biricon Cloud: after a backup the provider restores it completely in a "
             "sealed-off test environment, starts Odoo neutralised, checks it and sends a report. "
             "Without this option the provider cannot read your data.")
    test_option_ids = fields.One2many("biricon.backup.cloud.wizard.package", "wizard_id",
                                      string="Restore Test Options", domain=[("is_test_option", "=", True)])
    test_option_id = fields.Many2one("biricon.backup.cloud.wizard.package", string="Restore Test Option",
                                     domain="[('wizard_id', '=', id), ('is_test_option', '=', True)]")
    test_included = fields.Selection(related="package_id.test_rhythm", string="Included in the Package")
    test_consent_text = fields.Text(string="Consent", readonly=True)
    test_consent_version = fields.Char(readonly=True)
    test_consent_url = fields.Char(readonly=True)
    test_consent = fields.Boolean(
        string="I have read the consent above and agree: my backups may be restored in the test "
               "environment of the provider for testing. I can revoke this at any time.")
    catalogue_loaded = fields.Boolean()
    payment_method = fields.Selection([("online", "Pay online"), ("rechnung", "On invoice (bank transfer)")],
                                      default="online", required=True)
    terms_version = fields.Char(readonly=True)
    terms_url = fields.Char(readonly=True)
    privacy_url = fields.Char(readonly=True)
    dpa_url = fields.Char(string="Data Processing Agreement", readonly=True)
    accept_terms = fields.Boolean(string="I accept the terms and conditions and the data processing agreement")
    idempotency = fields.Char(default=lambda self: str(uuid.uuid4()))

    b_company = fields.Char(string="Company", default=lambda self: self.env.company.name)
    b_name = fields.Char(string="Contact", default=lambda self: self.env.user.name)
    b_street = fields.Char(string="Street", default=lambda self: self.env.company.street)
    b_zip = fields.Char(string="ZIP", default=lambda self: self.env.company.zip)
    b_city = fields.Char(string="City", default=lambda self: self.env.company.city)
    b_country = fields.Char(string="Country Code", size=2,
                            default=lambda self: self.env.company.country_id.code)
    b_vat = fields.Char(string="VAT Number", default=lambda self: self.env.company.vat)
    b_email = fields.Char(string="Invoice Email",
                          default=lambda self: self.env.company.email or self.env.user.email)
    b_phone = fields.Char(string="Phone", default=lambda self: self.env.company.phone)
    notify_allowed = fields.Boolean(
        string="Biricon may send monitoring mails to this address",
        help="Explicit consent. Without it Biricon sends no mails about your backups.")
    notify_email = fields.Char(string="Monitoring Email")

    def _reopen(self):
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new", "name": _("Biricon Cloud")}

    def _nur_admin(self):
        if not self.env.is_system():
            raise UserError(_("Only administrators may manage the cloud connection."))

    def action_register(self):
        self._nur_admin()
        self.account_id.action_register()
        return self._reopen()

    def action_new_pairing(self):
        self._nur_admin()
        self.account_id.action_new_pairing()
        return self._reopen()

    def action_open_pairing(self):
        return self.account_id.action_open_pairing()

    def action_sync(self):
        self._nur_admin()
        self.account_id.action_sync()
        return self._reopen()

    def action_load_catalogue(self):
        self._nur_admin()
        k = self.account_id.action_catalogue()
        self.package_ids.unlink()
        zeilen = []
        for n, p in enumerate(k.get("pakete") or []):
            a = p.get("aufbewahrung") or {}
            zeilen.append({
                "wizard_id": self.id, "sequence": n, "code": p.get("code"), "name": p.get("name"),
                "description": p.get("beschreibung"),
                "kind": p.get("art") if p.get("art") in ("neu", "verlaengerung", "quota_plus", "ueberwachung")
                else False,
                "quota_display": tools.human_size(p["quota_bytes"]) if p.get("quota_bytes") else "",
                "months": p.get("laufzeit_monate") or 0,
                "price": "%s %s" % (p.get("preis_netto") or "", p.get("waehrung") or ""),
                "tax_hint": p.get("steuer_hinweis"), "monitoring": bool(p.get("ueberwachung")),
                "trial": bool(p.get("test")),
                "test_rhythm": p.get("wiederherstellungstest") if p.get("wiederherstellungstest") in (
                    "jedes_backup", "taeglich", "woechentlich") else "aus",
                "retention": _("last %(l)s, daily %(d)s, weekly %(w)s, monthly %(m)s, yearly %(y)s",
                               l=a.get("letzte", 0), d=a.get("taeglich", 0), w=a.get("woechentlich", 0),
                               m=a.get("monatlich", 0), y=a.get("jaehrlich", 0)) if a else False,
            })
        # the restore test of the Biricon Cloud: shown only if the server announces it
        angebot = k.get("wiederherstellungstest") if isinstance(k.get("wiederherstellungstest"), dict) else None
        verfuegbar = bool(angebot) and bool(self.account_id._ruf(lambda c: c.faehig("wiederherstellungstest")))
        for n, p in enumerate((angebot or {}).get("optionen") or [] if verfuegbar else []):
            zeilen.append({
                "wizard_id": self.id, "sequence": 1000 + n, "code": p.get("code"), "name": p.get("name"),
                "description": p.get("beschreibung"), "months": p.get("laufzeit_monate") or 0,
                "price": "%s %s" % (p.get("preis_netto") or "", p.get("waehrung") or ""),
                "is_test_option": True,
                "test_rhythm": p.get("rhythmus") if p.get("rhythmus") in (
                    "jedes_backup", "taeglich", "woechentlich") else "aus"})
        self.env["biricon.backup.cloud.wizard.package"].create(zeilen)
        agb = k.get("agb") or {}
        ein = (angebot or {}).get("einwilligung") or {}
        self.write({"catalogue_loaded": True, "terms_version": agb.get("version"),
                    "terms_url": agb.get("url"), "privacy_url": k.get("datenschutz_url"),
                    "dpa_url": k.get("avv_url"), "package_id": False,
                    "test_available": verfuegbar, "test_wanted": False, "test_option_id": False,
                    "test_consent": False, "test_consent_text": ein.get("text") if verfuegbar else False,
                    "test_consent_version": ein.get("version") if verfuegbar else False,
                    "test_consent_url": ein.get("url") if verfuegbar else False})
        return self._reopen()

    def action_order(self):
        self._nur_admin()
        self.ensure_one()
        test = None
        if self.test_wanted:
            if not self.test_available:
                raise UserError(_("This server does not offer the restore test."))
            if not self.test_consent:
                raise UserError(_("The restore test needs your explicit consent."))
            enthalten = self.package_id and self.package_id.test_rhythm != "aus"
            if not enthalten and not self.test_option_id:
                raise UserError(_("Choose a restore test option, or a package that includes the test."))
            test = {"gewuenscht": True,
                    "option": None if enthalten else self.test_option_id.code,
                    "einwilligung_version": self.test_consent_version or "",
                    "einwilligung_zeit": P.zeit_text()}
        paket = self.package_id.code or (self.test_option_id.code if test else None)
        if not paket:
            raise UserError(_("Choose a package first."))
        if not self.accept_terms:
            raise UserError(_("Please accept the terms and conditions."))
        rechnung = None
        if self.state != "aktiv":       # not linked yet: the order carries the billing data
            pflicht = {"name": self.b_name, "strasse": self.b_street, "plz": self.b_zip,
                       "ort": self.b_city, "land": (self.b_country or "").upper(), "email": self.b_email}
            if not all(pflicht.values()):
                raise UserError(_("Contact, street, ZIP, city, country code and invoice email are required."))
            rechnung = dict(pflicht, firma=self.b_company or "", uid=self.b_vat or "",
                            telefon=self.b_phone or "")
        if test and not self.package_id:
            test["option"] = None       # the option is the ordered package itself
        self.account_id.action_order(
            paket, self.payment_method, rechnung, self.terms_version or "",
            self.notify_email or self.b_email, self.notify_allowed, self.idempotency, test=test)
        self.account_id.action_sync()
        return self._reopen()

    def action_open_payment(self):
        return self.account_id.action_open_payment()
