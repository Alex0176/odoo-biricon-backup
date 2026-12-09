# SPDX-License-Identifier: AGPL-3.0-or-later
"""19.0.2.4.0: module updates of the centre against a fake server on loopback."""
import base64
import hashlib
import json
import os
import re
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from odoo import tools
from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged

from ..lib import bb_modul as M
from ..lib import bb_proto as P
from .test_lib_modul import archiv, gut
from .test_odoo import BackupFall


class _Zentrale:
    """Fake centre: /info, /module, /modul/<n>/<v>. Does not check signatures of requests."""

    def __init__(self):
        self.liste, self.archive, self.zaehler = [], {}, {"module": 0, "modul": 0, "info": 0}
        self.kopf_fehlt, self.kopf_sha = None, None
        self.faehig, self.plaene = ["plan_aendern", "module"], []
        z = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _senden(self, status, daten, typ="application/json", kopf=None):
                self.send_response(status)
                self.send_header("Content-Type", typ)
                self.send_header("Content-Length", str(len(daten)))
                for k, v in (kopf or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(daten)

            def do_GET(self):
                pfad = self.path.split("?")[0].replace("/biricon_backup/v1", "")
                if pfad == "/info":
                    z.zaehler["info"] += 1
                    return self._senden(200, json.dumps({"proto": ["1"], "server_id": "fake-zentrale",
                                                         "faehigkeiten": z.faehig}).encode())
                if pfad == "/module":
                    z.zaehler["module"] += 1
                    return self._senden(200, json.dumps({"module": z.liste}).encode())
                m = re.match(r"^/modul/([^/]+)/([^/]+)$", pfad)
                if m and (m.group(1), m.group(2)) in z.archive:
                    z.zaehler["modul"] += 1
                    daten, sha, sig = z.archive[(m.group(1), m.group(2))]
                    kopf = {"X-Bbs-Sha256": z.kopf_sha or sha}
                    if z.kopf_fehlt != "signatur":
                        kopf["X-Bbs-Signatur"] = sig
                    return self._senden(200, daten, "application/octet-stream", kopf)
                self._senden(404, json.dumps({"code": "nicht_gefunden"}).encode())

            def do_POST(self):
                laenge = int(self.headers.get("Content-Length") or 0)
                z.plaene.append(json.loads(self.rfile.read(laenge) or b"{}"))
                self._senden(200, b'{"ok": true}')

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    def anbieten(self, name, version, daten, seed, sicherheit=False, hinweise="", sig_seed=None, sha=None):
        sha = sha or hashlib.sha256(daten).hexdigest()
        sig = base64.b64encode(P.signieren(sig_seed or seed, daten)).decode()
        self.archive[(name, version)] = (daten, sha, sig)
        self.liste.append({"name": name, "version": version, "sha256": sha, "groesse": len(daten),
                           "sicherheit": sicherheit, "hinweise": hinweise})


@tagged("post_install", "-at_install", "biricon_backup")
class TestModulUpdate(BackupFall):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.zentrale = _Zentrale()
        cls.addClassCleanup(cls.zentrale.stop)
        cls.seed = P.schluessel_neu()
        cls.admin = new_test_user(cls.env, "bb_modul_admin", groups="base.group_system")
        cls.param = cls.env["ir.config_parameter"].sudo()
        cls.Mod = cls.env["biricon.backup.modulupdate"]

    def setUp(self):
        super().setUp()
        z = self.zentrale
        z.liste.clear()
        z.archive.clear()
        z.kopf_fehlt = z.kopf_sha = None
        z.faehig, z.plaene = ["plan_aendern", "module"], []
        for k in z.zaehler:
            z.zaehler[k] = 0
        self.param.set_param("biricon_backup.modul_release_pub", P.b64u(P.pub_roh(self.seed)))
        self.param.set_param("biricon_backup.modul_updates", "an")
        konto = self.env["biricon.backup.cloud.account"]._konto()
        konto.write({"server_url": z.url, "instance_uid": "11111111-1111-4111-8111-111111111111",
                     "server_id": "fake-zentrale", "state": "aktiv"})
        self.Mod = self.env["biricon.backup.modulupdate"].with_user(self.admin)
        self.staging = tempfile.mkdtemp(prefix="data-", dir=self.tmp)
        p = mock.patch.dict(tools.config.options, {"data_dir": self.staging})
        p.start()
        self.addCleanup(p.stop)
        self.inst = self.Mod._installierte_versionen()["biricon_backup"]
        self.hoeher = "19.0.99.0.0"

    def _anbieten(self, name="qr_zubehoer", version="19.0.1.0.0", **kw):
        self.zentrale.anbieten(name, version, kw.pop("daten", None) or gut(name, version), self.seed, **kw)

    def _zeile(self, name="qr_zubehoer", version="19.0.1.0.0"):
        self.Mod.sudo()._cron_modulupdates()
        z = self.env["biricon.backup.modulupdate"].sudo().search([("name", "=", name), ("verfuegbar", "=", version)])
        self.assertTrue(z)
        return z.with_user(self.admin)

    # -- sync

    def test_cron_inactive_without_link_or_switch(self):
        self._anbieten()
        self.param.set_param("biricon_backup.modul_updates", "aus")
        self.Mod.sudo()._cron_modulupdates()
        self.assertEqual(self.zentrale.zaehler["module"], 0)
        self.param.set_param("biricon_backup.modul_updates", "an")
        self.env["biricon.backup.cloud.account"]._konto().instance_uid = False
        self.Mod.sudo()._cron_modulupdates()
        self.assertEqual(self.zentrale.zaehler["module"], 0)
        self.assertFalse(self.env["biricon.backup.modulupdate"].sudo().search([]))

    def test_sync_new_update_current_and_foreign_names(self):
        self._anbieten("qr_zubehoer")                                    # assigned, not installed: new
        self._anbieten("biricon_backup", self.hoeher, daten=gut("biricon_backup", self.hoeher),
                       sicherheit=True)                                   # installed, older: update
        self._anbieten("biricon_backup", self.inst, daten=gut("biricon_backup", self.inst))    # not newer
        for fremd in ("base", "sale", "../etc"):
            self.zentrale.liste.append({"name": fremd, "version": "19.0.1.0.0", "sha256": "0" * 64})
        self.Mod.sudo()._cron_modulupdates()
        zeilen = self.env["biricon.backup.modulupdate"].sudo().search([])
        self.assertEqual(sorted(zeilen.mapped("name")), ["biricon_backup", "qr_zubehoer"])
        neu = zeilen.filtered(lambda z: z.name == "qr_zubehoer")
        alt = zeilen.filtered(lambda z: z.name == "biricon_backup")
        self.assertEqual((neu.neu, neu.status, bool(neu.installiert)), (True, "verfuegbar", False))
        self.assertEqual((alt.neu, alt.sicherheit, alt.installiert), (False, True, self.inst))
        # withdrawn offers disappear, a second run duplicates nothing
        self.zentrale.liste[:] = [e for e in self.zentrale.liste if e["name"] != "qr_zubehoer"]
        self.Mod.sudo()._cron_modulupdates()
        self.assertEqual(self.env["biricon.backup.modulupdate"].sudo().search([]).mapped("name"), ["biricon_backup"])

    def test_new_names_are_accepted_foreign_modules_never(self):
        self._anbieten("biricon_brand_new")                       # unknown here: a new module
        for fremd in ("utm", "base", "web"):                      # code of Odoo itself
            self._anbieten(fremd, "19.0.99.0.0", daten=gut(fremd, "19.0.99.0.0"))
        self.Mod.sudo()._cron_modulupdates()
        zeilen = self.env["biricon.backup.modulupdate"].sudo().search([])
        self.assertEqual(zeilen.mapped("name"), ["biricon_brand_new"])
        self.assertTrue(self.Mod._fremdes_modul("utm"))
        self.assertFalse(self.Mod._fremdes_modul("biricon_backup"))      # Biricon as author
        self.assertFalse(self.Mod._fremdes_modul("biricon_brand_new"))   # no code here at all
        # a row for a foreign name (older client, changed folders) is refused at download too
        z = zeilen.with_user(self.admin)
        z.sudo().name = "utm"
        z.action_laden()
        self.assertEqual(z.sudo().status, "abgelehnt")
        self.assertEqual(self.zentrale.zaehler["modul"], 0)

    def test_report_follows_what_the_centre_offered(self):
        self.assertNotIn("utm", self.Mod._gemeldete_namen())
        self._anbieten("biricon_brand_new")
        self.Mod.sudo()._cron_modulupdates()
        self.assertIn("biricon_brand_new", self.Mod._gemeldete_namen())

    def test_offline_centre_is_no_crash(self):
        self.env["biricon.backup.cloud.account"]._konto().server_url = "http://127.0.0.1:9"
        self.assertFalse(self.Mod.sudo()._cron_modulupdates())
        res = self.Mod.action_pruefen()
        self.assertEqual(res["params"]["type"], "warning")

    def test_buttons_accept_the_id_list_the_web_client_sends(self):
        # call_button sends the selected ids as an extra positional argument (empty list in a list header)
        self.env["biricon.backup.cloud.account"]._konto().server_url = "http://127.0.0.1:9"
        res = self.Mod.action_pruefen([])
        self.assertEqual(res["params"]["type"], "warning")
        self.Mod.action_umschalten([])

    def test_no_work_for_a_neutralised_copy(self):
        self._anbieten()
        self.param.set_param("biricon_backup.neutralisiert", "1")
        self.Mod.sudo()._cron_modulupdates()
        self.assertEqual(self.zentrale.zaehler["module"], 0)

    def test_report_only_list_names_and_versions(self):
        m = self.Mod.sudo()._meldung_module()
        self.assertTrue(m and set(m) <= set(M.POSITIVLISTE))
        self.assertEqual(m["biricon_backup"], self.inst)
        self.param.set_param("biricon_backup.modul_updates", "aus")
        self.assertEqual(self.Mod.sudo()._meldung_module(), {})

    def test_other_series_is_ignored(self):
        self._anbieten("qr_zubehoer", "18.0.1.0.0")
        self.Mod.sudo()._cron_modulupdates()
        self.assertFalse(self.env["biricon.backup.modulupdate"].sudo().search([]))

    def _plan_mit_lauf(self):
        repo, plan = self.einrichten()
        plan = plan or self.env["biricon.backup.plan"].create({"name": "m", "repository_id": repo.id})
        lauf = self.env["biricon.backup.run"].create({"plan_id": plan.id, "repository_id": repo.id,
                                                       "kind": "differenz", "state": "fertig"})
        plan.write({"last_run_id": lauf.id, "monitoring": True})
        for k in self.param.search([("key", "like", "biricon_backup.plan_gemeldet.")]):
            k.unlink()
        return plan

    def test_plan_report_carries_module_versions_only_when_on_and_announced(self):
        self._plan_mit_lauf()
        Plan = self.env["biricon.backup.plan"]
        self.assertGreaterEqual(Plan._plan_melden(), 1)
        sendung = self.zentrale.plaene[-1]
        self.assertEqual(sendung["module"]["biricon_backup"], self.inst)
        self.assertTrue(set(sendung["module"]) <= set(M.POSITIVLISTE))
        # a centre that does not announce the field gets a plan report without it
        self.zentrale.plaene.clear()
        self.zentrale.faehig[:] = ["plan_aendern"]
        for k in self.param.search([("key", "like", "biricon_backup.plan_gemeldet.")]):
            k.unlink()
        Plan._plan_melden()
        self.assertTrue(self.zentrale.plaene)
        self.assertNotIn("module", self.zentrale.plaene[-1])
        # ... unless the centre already answered the module list
        self.zentrale.plaene.clear()
        self.param.set_param("biricon_backup.modul_zentrale", "1")
        for k in self.param.search([("key", "like", "biricon_backup.plan_gemeldet.")]):
            k.unlink()
        Plan._plan_melden()
        self.assertIn("module", self.zentrale.plaene[-1])
        self.param.set_param("biricon_backup.modul_zentrale", "")
        # switch off: nothing about modules
        self.zentrale.faehig[:] = ["plan_aendern", "module"]
        self.param.set_param("biricon_backup.modul_updates", "aus")
        self.zentrale.plaene.clear()
        for k in self.param.search([("key", "like", "biricon_backup.plan_gemeldet.")]):
            k.unlink()
        Plan._plan_melden()
        self.assertNotIn("module", self.zentrale.plaene[-1])

    # -- download and check

    def test_download_ok_goes_to_staging_not_to_addons(self):
        self._anbieten(version="19.0.1.0.0", daten=gut("qr_zubehoer", "19.0.1.0.0", depends=("base", "no_such_mod_x")),
                       hinweise="Breaking: x")
        z = self._zeile()
        with mock.patch("subprocess.Popen", side_effect=AssertionError("no process")), \
                mock.patch("subprocess.run", side_effect=AssertionError("no process")), \
                mock.patch("os.system", side_effect=AssertionError("no process")):
            z.action_laden()
        self.assertEqual(z.status, "bereit")
        self.assertEqual(z.bereit_pfad, os.path.join(self.staging, "bb_module_neu", "qr_zubehoer-19.0.1.0.0"))
        self.assertTrue(os.path.isfile(os.path.join(z.bereit_pfad, "qr_zubehoer", "__manifest__.py")))
        self.assertIn("no_such_mod_x", z.fehlende_abhaengigkeiten)
        self.assertIn("code missing", z.fehlende_abhaengigkeiten)
        text = z._anleitung_text()
        self.assertIn(" -i qr_zubehoer", text)
        self.assertIn("--workers=0", text)
        self.assertIn("Breaking: x", text)
        self.assertIn("ATTENTION", text)
        for a in tools.config.get("addons_path") or []:
            self.assertFalse(os.path.exists(os.path.join(a.strip(), "qr_zubehoer-19.0.1.0.0")))

    def test_update_text_uses_dash_u(self):
        self._anbieten("biricon_backup", self.hoeher, daten=gut("biricon_backup", self.hoeher))
        z = self._zeile("biricon_backup", self.hoeher)
        z.action_laden()
        self.assertIn(" -u biricon_backup", z._anleitung_text())
        self.assertFalse(z.neu)

    def test_wrong_signature_missing_signature_sha_mismatch(self):
        self._anbieten(version="19.0.1.0.0", sig_seed=P.schluessel_neu())
        z = self._zeile()
        z.action_laden()
        self.assertEqual((z.status, bool(z.bereit_pfad)), ("abgelehnt", False))
        self.assertIn("signatur", z.fehler)
        self.assertFalse(os.path.exists(os.path.join(self.staging, "bb_module_neu")))
        # missing signature header
        self.zentrale.liste.clear()
        self.zentrale.archive.clear()
        self.env["biricon.backup.modulupdate"].sudo().search([]).unlink()
        self._anbieten(version="19.0.1.0.0")
        self.zentrale.kopf_fehlt = "signatur"
        z = self._zeile()
        z.action_laden()
        self.assertEqual((z.status, z.fehler.split(":")[0]), ("abgelehnt", "signatur_fehlt"))
        # the list says another hash than the bytes have
        self.env["biricon.backup.modulupdate"].sudo().search([]).unlink()
        self.zentrale.kopf_fehlt = None
        self.zentrale.liste.clear()
        self._anbieten(version="19.0.1.0.0", sha="a" * 64)
        z = self._zeile()
        z.action_laden()
        self.assertEqual((z.status, z.fehler.split(":")[0]), ("abgelehnt", "sha256"))
        self.assertFalse(os.path.exists(os.path.join(self.staging, "bb_module_neu")))

    def test_signed_but_evil_archive_is_rejected(self):
        evil = archiv({"qr_zubehoer/../../../evil.py": b"x",
                       "qr_zubehoer/__manifest__.py": repr({"version": "19.0.1.0.0"}).encode()})
        self._anbieten(version="19.0.1.0.0", daten=evil)
        z = self._zeile()
        z.action_laden()
        self.assertEqual((z.status, z.fehler.split(":")[0]), ("abgelehnt", "archiv_pfad"))
        self.assertFalse(os.path.exists(os.path.join(self.staging, "bb_module_neu")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "evil.py")))

    def test_without_release_key_nothing_is_downloaded(self):
        self._anbieten()
        z = self._zeile()
        self.param.set_param("biricon_backup.modul_release_pub", "")
        with mock.patch.object(M, "RELEASE_PUB", ""):  # the built-in key is gone: nothing may be fetched
            z.action_laden()
        self.assertEqual((z.status, self.zentrale.zaehler["modul"]), ("verfuegbar", 0))
        self.assertTrue(z.fehler)

    def test_parameter_key_is_ignored_outside_test_mode(self):
        # outside test mode only the built-in key counts; the test key in the parameter must not help
        with mock.patch.dict(tools.config.options, {"test_enable": False}):
            self._anbieten()
            z = self._zeile()
            z.action_laden()
        self.assertEqual(z.status, "abgelehnt")
        self.assertTrue(z.fehler.startswith("signatur"))
        self.assertFalse(os.path.exists(os.path.join(self.staging, "bb_module_neu")))

    def test_only_administrators(self):
        self._anbieten()
        z = self._zeile()
        verwalter = new_test_user(self.env, "bb_modul_mgr", groups="biricon_backup.group_backup_manager")
        zz = z.with_user(verwalter)
        for aktion in (zz.action_laden, zz.action_anleitung, zz.action_bereitstellen, zz._bereitstellen):
            with self.assertRaises(AccessError):
                aktion()
        with self.assertRaises(AccessError):
            self.env["biricon.backup.modulupdate"].with_user(verwalter).action_pruefen()
        self.assertEqual(self.zentrale.zaehler["modul"], 0)

    def test_no_download_action_in_any_cron(self):
        self._anbieten()
        self.Mod.sudo()._cron_modulupdates()
        self.assertEqual(self.zentrale.zaehler["modul"], 0)
        crons = self.env["ir.cron"].sudo().search([("code", "like", "modulupdate")])
        self.assertTrue(crons)
        for c in crons:
            self.assertNotIn("laden", c.code)

    # -- placing

    def _ziel(self):
        ziel = tempfile.mkdtemp(prefix="addons-ziel-", dir=self.tmp)
        p = mock.patch.dict(tools.config.options, {"addons_path": [ziel]})
        p.start()
        self.addCleanup(p.stop)
        self.param.set_param("biricon_backup.modul_zielordner", ziel)
        return ziel

    def test_place_keeps_old_folder_and_runs_nothing(self):
        self._anbieten("biricon_backup", self.hoeher, daten=gut("biricon_backup", self.hoeher))
        z = self._zeile("biricon_backup", self.hoeher)
        z.action_laden()
        ziel = self._ziel()
        alt = os.path.join(ziel, "biricon_backup")
        os.makedirs(alt)
        with open(os.path.join(alt, "__manifest__.py"), "w") as f:
            f.write("{'version': 'ALT'}")
        w = self.env["biricon.backup.modulupdate.wizard"].with_user(self.admin).create({"update_id": z.id})
        self.assertTrue(w.kann_bereitstellen)
        self.assertIn("Changed", w.vergleich)
        with mock.patch("subprocess.Popen", side_effect=AssertionError), \
                mock.patch("subprocess.run", side_effect=AssertionError), \
                mock.patch("os.system", side_effect=AssertionError), \
                mock.patch("os.execv", side_effect=AssertionError), \
                mock.patch("os.kill", side_effect=AssertionError):
            w.action_bereitstellen()
        self.assertTrue(z.bereitgestellt)
        vorher = os.path.join(ziel, "biricon_backup.vorher-" + self.inst)
        self.assertTrue(os.path.isfile(os.path.join(vorher, "__manifest__.py.vorher")))
        self.assertFalse(os.path.exists(os.path.join(vorher, "__manifest__.py")))     # no second module
        self.assertIn(self.hoeher,
                      open(os.path.join(alt, "__manifest__.py")).read())
        self.assertEqual(z.status, "bereit")                                         # not yet "installed"
        # the staging copy stays
        self.assertTrue(os.path.isdir(os.path.join(z.bereit_pfad, "biricon_backup")))
        # a second time: the aside folder exists
        z.status = "bereit"
        with self.assertRaises(UserError):
            z._bereitstellen()
        self.assertTrue(os.path.isdir(alt))

    def test_target_must_be_an_addons_path(self):
        self._anbieten()
        z = self._zeile()
        z.action_laden()
        self.param.set_param("biricon_backup.modul_zielordner", self.tmp)
        with self.assertRaises(UserError):
            z._bereitstellen()
        self.param.set_param("biricon_backup.modul_zielordner", "")
        with self.assertRaises(UserError):
            z._bereitstellen()
        self.assertFalse(self.env["biricon.backup.modulupdate.wizard"].with_user(self.admin)
                         .create({"update_id": z.id}).kann_bereitstellen)

    def test_status_installed_only_when_db_version_matches(self):
        self._anbieten("biricon_backup", self.hoeher, daten=gut("biricon_backup", self.hoeher))
        z = self._zeile("biricon_backup", self.hoeher)
        z.action_laden()
        self.Mod.sudo()._status_lokal()
        self.assertEqual(z.status, "bereit")
        mod = self.env["ir.module.module"].sudo().search([("name", "=", "biricon_backup")])
        mod.latest_version = self.hoeher
        self.Mod.sudo()._status_lokal()
        self.assertEqual(z.status, "installiert")

    # -- display

    def test_systray_line_for_administrators_only(self):
        repo, plan = self.einrichten()
        plan = plan or self.env["biricon.backup.plan"].create({"name": "d", "repository_id": repo.id})
        run = self.env["biricon.backup.run"].create({"plan_id": plan.id, "repository_id": repo.id, "kind": "differenz",
                                                      "state": "laeuft"})
        self.assertTrue(run)
        self._anbieten()
        self.Mod.sudo()._cron_modulupdates()
        Plan = self.env["biricon.backup.plan"]
        info = Plan.with_user(self.admin).backup_systray()
        self.assertTrue([i for i in info["items"] if i["action"].get("res_model") == "biricon.backup.modulupdate"])
        self.assertEqual(info["state"], "laeuft")                  # the symbol itself is not changed
        self.assertFalse([i for i in Plan.with_user(self.verantwortlich).backup_systray()["items"]
                          if i["action"].get("res_model") == "biricon.backup.modulupdate"])

    def test_systray_interval_unchanged(self):
        js = open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "static/src/systray/backup_systray.js")).read()
        self.assertIn("setInterval(() => this.load(), 60000)", js)
        self.assertIn("if (document.hidden) {", js)
        self.assertNotIn("modulupdate", js)
