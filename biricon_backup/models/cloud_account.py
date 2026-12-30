# SPDX-License-Identifier: AGPL-3.0-or-later
import logging

import psycopg2.errors

from odoo import _, api, fields, models, release, tools
from odoo.exceptions import UserError

from ..lib import bb_lauf as L
from ..lib import bb_proto as P
from ..lib.ziele.cloud import CloudClient
from . import common

_logger = logging.getLogger(__name__)

GLEICHZEITIG = (psycopg2.errors.SerializationFailure, psycopg2.errors.DeadlockDetected,
                psycopg2.errors.LockNotAvailable)


class BackupCloudAccount(models.Model):
    _name = "biricon.backup.cloud.account"
    _description = "Biricon Cloud Connection"

    name = fields.Char(default="Biricon Cloud", readonly=True)
    server_url = fields.Char(
        string="Server Address", required=True,
        default=lambda self: common.parameter(self.env, "cloud_url", "https://www.biricon.eu"))
    server_id = fields.Char(string="Server ID", readonly=True, copy=False,
                            help="Remembered at registration. If the server answers with another "
                                 "identity later, the module stops and warns.")
    instance_uid = fields.Char(string="Instance ID", readonly=True, copy=False)
    key_id = fields.Char(string="Key ID", readonly=True, copy=False)
    state = fields.Selection([("neu", "Not registered"), ("unbestaetigt", "Registered, not linked"),
                              ("aktiv", "Active"), ("gesperrt", "Blocked"), ("ersetzt", "Replaced")],
                             default="neu", readonly=True, copy=False)
    pairing_code = fields.Char(readonly=True, copy=False)
    pairing_url = fields.Char(readonly=True, copy=False)
    pairing_valid_until = fields.Char(readonly=True, copy=False)
    customer_name = fields.Char(string="Customer", readonly=True, copy=False)
    subscription_state = fields.Selection(
        [("keins", "None"), ("uebergang", "Provisional"), ("aktiv", "Active"),
         ("karenz", "Grace period (read only)"), ("abgelaufen", "Expired")],
        string="Subscription", default="keins", readonly=True, copy=False)
    package_code = fields.Char(string="Package", readonly=True, copy=False)
    quota_bytes = fields.Float(readonly=True, copy=False, digits=(20, 0))
    used_bytes = fields.Float(readonly=True, copy=False, digits=(20, 0))
    usage_display = fields.Char(string="Usage", compute="_compute_usage")
    usage_percent = fields.Float(string="Used (%)", compute="_compute_usage")
    valid_until = fields.Char(readonly=True, copy=False)
    grace_until = fields.Char(readonly=True, copy=False)
    monitoring = fields.Boolean(string="Monitoring Included", readonly=True, copy=False)
    order_ref = fields.Char(string="Open Order", readonly=True, copy=False)
    order_number = fields.Char(readonly=True, copy=False)
    order_state = fields.Char(readonly=True, copy=False)
    payment_url = fields.Char(string="Payment Link", readonly=True, copy=False)
    last_sync = fields.Datetime(readonly=True, copy=False)
    last_error = fields.Char(readonly=True, copy=False)
    hints = fields.Text(readonly=True, copy=False)

    @api.depends("quota_bytes", "used_bytes")
    def _compute_usage(self):
        for r in self:
            r.usage_percent = 100.0 * r.used_bytes / r.quota_bytes if r.quota_bytes else 0.0
            r.usage_display = _("%(used)s of %(quota)s", used=tools.human_size(r.used_bytes or 0),
                                quota=tools.human_size(r.quota_bytes)) if r.quota_bytes else ""

    @api.model
    def _konto(self):
        """The one connection record of this database."""
        konto = self.search([], limit=1)
        if not konto:
            konto = self.create({})
        return konto

    @api.constrains("server_url")
    def _check_url(self):
        for r in self:
            try:
                CloudClient(r.server_url)
            except P.BackupFehler:
                raise UserError(_("The server address must start with https://"))

    def _client(self, timeout=10, versuche=1):
        """Client for short calls from the user interface: one try, short timeout."""
        self.ensure_one()
        if self.env["ir.config_parameter"].sudo().get_param("biricon_backup.neutralisiert") == "1":
            raise UserError(_("This database is a neutralised copy and does not talk to the cloud."))
        return CloudClient(self.server_url, seed=common.instanz_seed(self.env),
                           instanz_id=self.instance_uid or None, server_id=self.server_id or None,
                           timeout=timeout, versuche=versuche, warten=lambda s: None)

    def _ruf(self, fn):
        """Run a cloud call and turn library errors into messages for people."""
        self.ensure_one()
        client = self._client()
        try:
            return fn(client)
        except P.ServerFehler as e:
            self.last_error = "%s %s" % (e.status, e.server_code)
            raise UserError(self._fehlertext(e))
        except P.BackupFehler as e:
            if e.mehr.get("server_gewechselt"):
                raise UserError(_(
                    "The server answers with another identity than at registration. Nothing was "
                    "sent. Check the server address before you continue."))
            self.last_error = L.bereinigen(e)
            raise UserError(_("The Biricon Cloud is not reachable right now: %s", L.bereinigen(e)))
        finally:
            client.schliessen()

    def _bereit_fuer_repository(self):
        """A repository in the Biricon Cloud needs a registered instance with
        a package. Say what to do next instead of passing on a bare refusal."""
        self.ensure_one()
        wo = _("Backup > Biricon Cloud")
        if self.state != "neu" and not (self.state == "aktiv" and self.subscription_state in ("aktiv", "uebergang")):
            try:
                self.action_sync()      # the order may have been activated meanwhile
            except UserError:
                pass
        if self.state == "neu":
            raise UserError(_(
                "This instance is not registered with the Biricon Cloud yet. Next step: open "
                "%(menu)s, register the instance and order a package (or link the instance to "
                "your customer account). Then create the repository.", menu=wo))
        if self.state == "unbestaetigt" and self.subscription_state in ("keins", False):
            raise UserError(_(
                "This instance is registered but has no package yet. Next step: open %(menu)s "
                "and order a package, or link the instance to your customer account with the "
                "pairing code shown there. Then create the repository.", menu=wo))
        if self.state in ("gesperrt", "ersetzt"):
            raise UserError(_("This instance is blocked or was replaced. Open %(menu)s and read the "
                              "status; contact Biricon if it is not expected.", menu=wo))
        if self.subscription_state in ("karenz", "abgelaufen"):
            raise UserError(_("The package has expired, the cloud is read only. Next step: renew the "
                              "package in %(menu)s. Then create the repository.", menu=wo))

    def _fehlertext(self, e):
        texte = {
            "agb_fehlt": _("Please accept the terms and conditions."),
            "paket_unbekannt": _("This package is not available any more. Reload the catalogue."),
            "kopplung_erforderlich": _("This package needs a linked customer account first."),
            "bestellungen_limit": _("There are already three open orders for this instance."),
            "uid_ungueltig": _("The VAT number is not valid."),
            "instanz_gesperrt": _("This instance is blocked. Please contact Biricon."),
            "instanz_unbestaetigt": _("This instance is not linked to a customer account yet. Next "
                                      "step: Backup > Biricon Cloud, link it with the pairing code."),
            "abo_fehlt": _("There is no active package yet. Next step: Backup > Biricon Cloud, order a "
                           "package or wait until the order is activated; then repeat this."),
            "abo_abgelaufen": _("The package has expired."),
            "repo_limit": _("The package does not allow another repository."),
            "repo_vergeben": _("This repository ID cannot be used."),
            "schon_gekoppelt": _("The instance is linked already."),
            "quota_ueberschritten": _("The storage quota is used up."),
            "rate": _("Too many requests. Please try again in a few minutes."),
            "einwilligung_fehlt": _("The consent for the restore test is missing or out of date. Load "
                                    "the catalogue again and confirm it."),
            "test_nicht_gebucht": _("The restore test is not part of the booked package."),
            "runner_fehlt": _("The Biricon Cloud has no test environment set up yet. Try again later."),
            "runner_schluessel": _("The key of the test environment changed. Please repeat the step."),
            "signatur": _("The server did not accept the signature of this instance."),
            "ungueltig": _("The server refused the data (field: %s).", e.antwort.get("feld") or "?"),
        }
        return texte.get(e.server_code) or _("The server answered: %(status)s %(code)s",
                                             status=e.status, code=e.server_code)

    # -- protocol §4

    def action_register(self):
        self.ensure_one()
        firma = self.env.company

        def tun(c):
            info = c.info()
            r = c.registrieren(
                name=(firma.name or self.env.cr.dbname)[:64], odoo_version=release.major_version,
                db_kennung=common.db_kennung(self.env),
                kontakt_email=self.env.user.email or firma.email or "unknown@example.invalid",
                sprache="de" if (self.env.lang or "").startswith("de") else "en")
            return info, r, c
        info, r, c = self._ruf(tun)
        self.write({"server_id": c.server_id, "instance_uid": r["instanz_id"],
                    "key_id": P.key_id(P.pub_roh(common.instanz_seed(self.env))),
                    "state": r.get("status") if r.get("status") in ("unbestaetigt", "aktiv", "gesperrt")
                    else "unbestaetigt", "last_error": False})
        self._kopplung_merken(r.get("kopplung"))
        return True

    def _kopplung_merken(self, k):
        k = k or {}
        if isinstance(k.get("kopplung"), dict):     # both shapes are accepted
            k = k["kopplung"]
        self.write({"pairing_code": k.get("code") or False, "pairing_url": k.get("url") or False,
                    "pairing_valid_until": k.get("gueltig_bis") or False})

    def action_new_pairing(self):
        self.ensure_one()
        self._kopplung_merken(self._ruf(lambda c: c.kopplung_neu()))
        return True

    def action_sync(self):
        """GET /instanz: status, subscription, usage, hints."""
        self.ensure_one()
        if not self.instance_uid:
            return False
        self._uebernehmen(self._ruf(lambda c: c.instanz()))
        if self.order_ref:
            self._bestellung_uebernehmen(self._ruf(lambda c: c.bestellung_status(self.order_ref)))
        try:
            self._tests_abrufen()
        except P.BackupFehler as e:
            self.last_error = L.bereinigen(e)
        return True

    def _uebernehmen(self, i):
        abo = i.get("abo") or {}
        werte = {
            "state": i.get("status") if i.get("status") in dict(self._fields["state"].selection) else self.state,
            "customer_name": (i.get("kunde") or {}).get("name") or False,
            "subscription_state": abo.get("status") if abo.get("status") in dict(
                self._fields["subscription_state"].selection) else "keins",
            "package_code": abo.get("paket") or False,
            "quota_bytes": abo.get("quota_bytes") or 0, "used_bytes": abo.get("belegt_bytes") or 0,
            "valid_until": abo.get("gueltig_bis") or False, "grace_until": abo.get("karenz_bis") or False,
            "monitoring": bool(abo.get("ueberwachung")),
            "hints": "\n".join("%s: %s" % (h.get("code"), h.get("meldung")) for h in i.get("hinweise") or [])
            or False,
            "last_sync": fields.Datetime.now(), "last_error": False,
        }
        self.write(werte)
        self._kopplung_merken(i.get("kopplung"))
        # immutability and second site as far as the hourly call tells them
        # (protocol extension E10; details come with "Read Snapshot List")
        for r in i.get("repos") or []:
            repo = self.env["biricon.backup.repository"].sudo().search(
                [("repo_uid", "=", r.get("repo_id"))], limit=1)
            if not repo:
                continue
            neu = {}
            if "unveraenderlich_tage" in r:
                neu["immutable_days"] = int(r.get("unveraenderlich_tage") or 0)
            if "zweitstandort" in r:
                if not r["zweitstandort"]:
                    neu["second_site_state"] = "keiner"
                elif repo.second_site_state == "keiner":
                    neu["second_site_state"] = "unbekannt"
            if neu:
                repo.write(neu)
            if "wiederherstellungstest" in r:
                repo._test_uebernehmen(r["wiederherstellungstest"])
        self._test_uebernehmen(i)
        for p in i.get("plaene") or []:
            plan = self.env["biricon.backup.plan"].sudo().search([("plan_uid", "=", p.get("plan_id"))], limit=1)
            if plan:
                plan.write({"server_rating": p.get("zustand") or False,
                            "server_findings": ", ".join(p.get("befunde") or []) or False})

    def action_order(self, paket, zahlweg, rechnung, agb_version, benachrichtigung_email=None,
                     benachrichtigung=False, idempotenz=None, test=None):
        self.ensure_one()
        body = {"idempotenz": idempotenz or P.neue_uuid(), "paket": paket, "zahlweg": zahlweg,
                "agb_version": agb_version, "agb_akzeptiert": True,
                "benachrichtigung": {"email": benachrichtigung_email or "",
                                     "erlaubt": bool(benachrichtigung)}}
        if rechnung:
            body["rechnung"] = rechnung
        if test:
            body["wiederherstellungstest"] = test       # extension E11: the booked restore test
        b = self._ruf(lambda c: c.bestellung(body))
        self._bestellung_uebernehmen(b)
        return b

    def _bestellung_uebernehmen(self, b):
        fertig = b.get("status") in ("freigeschaltet", "storniert")
        self.write({"order_ref": False if fertig else b.get("bestellung_id"),
                    "order_number": b.get("nummer") or False, "order_state": b.get("status") or False,
                    "payment_url": False if fertig else (b.get("zahlungs_url") or b.get("rechnung_url") or False)})
        if b.get("abo"):
            self._uebernehmen({"status": self.state, "abo": b["abo"],
                               "kunde": {"name": self.customer_name}})

    def action_catalogue(self):
        """GET /pakete. Prices come from the server; nothing is hard coded here."""
        self.ensure_one()
        sprache = "de" if (self.env.lang or "").startswith("de") else "en"
        land = self.env.company.country_id.code or ""
        return self._ruf(lambda c: c.pakete(sprache, land))

    def action_open_payment(self):
        self.ensure_one()
        if not self.payment_url:
            raise UserError(_("There is no payment link."))
        return {"type": "ir.actions.act_url", "url": self.payment_url, "target": "new"}

    def action_open_pairing(self):
        self.ensure_one()
        if not self.pairing_url:
            raise UserError(_("There is no pairing link."))
        return {"type": "ir.actions.act_url", "url": self.pairing_url, "target": "new"}

    def action_wizard(self):
        return {"type": "ir.actions.act_window", "name": _("Biricon Cloud"),
                "res_model": "biricon.backup.cloud.wizard", "view_mode": "form", "target": "new"}

    @api.model
    def _cron_cloud_sync(self):
        """Hourly status; short timeout, one try, never raises."""
        konto = self.search([("instance_uid", "!=", False)], limit=1)
        if not konto or self.env["ir.config_parameter"].sudo().get_param(
                "biricon_backup.neutralisiert") == "1":
            return True
        client = CloudClient(konto.server_url, seed=common.instanz_seed(self.env),
                             instanz_id=konto.instance_uid, server_id=konto.server_id or None,
                             timeout=3, versuche=1, warten=lambda s: None)
        try:
            # the savepoint writes at its end; a run that changes the same rows meanwhile wins,
            # and this status is read again in an hour
            with self.env.cr.savepoint():
                try:
                    konto._uebernehmen(client.instanz())
                    if konto.order_ref:
                        konto._bestellung_uebernehmen(client.bestellung_status(konto.order_ref))
                    konto._tests_abrufen(client=client)
                except P.BackupFehler as e:     # inside: what was taken over before the error stays
                    konto.last_error = L.bereinigen(e)
        except GLEICHZEITIG:
            self.env.invalidate_all()
            _logger.info("biricon_backup: cloud status skipped, the rows were changed meanwhile")
        finally:
            client.schliessen()
        return True
