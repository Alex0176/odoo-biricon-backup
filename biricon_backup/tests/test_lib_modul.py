# SPDX-License-Identifier: AGPL-3.0-or-later
"""Module distribution, library half: signature, sha256, archive rules, unpacking. No Odoo."""
import hashlib
import io
import os
import shutil
import sys
import tarfile
import tempfile
import unittest

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from lib import bb_modul as M, bb_proto as P
else:
    from ..lib import bb_modul as M, bb_proto as P


def archiv(dateien, name="web_rbl", extra=None):
    """tar.gz in memory. dateien: {path: bytes}; extra: list of ready TarInfo (with data or None)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for pfad, inhalt in dateien.items():
            ti = tarfile.TarInfo(pfad)
            ti.size = len(inhalt)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(inhalt))
        for ti, daten in extra or []:
            tf.addfile(ti, io.BytesIO(daten) if daten is not None else None)
    return buf.getvalue()


def gut(name="web_rbl", version="19.0.1.2.0", depends=("base",)):
    mf = repr({"name": name, "version": version, "depends": list(depends)}).encode()
    return archiv({"%s/__manifest__.py" % name: mf, "%s/__init__.py" % name: b"", "%s/models/a.py" % name: b"x=1\n"})


class TestModul(unittest.TestCase):

    def setUp(self):
        self.seed = P.schluessel_neu()
        self.pub = P.pub_roh(self.seed)
        self.tmp = tempfile.mkdtemp(prefix="bbmod-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def sig(self, daten, seed=None):
        import base64
        return base64.b64encode(P.signieren(seed or self.seed, daten)).decode()

    def code(self, fn, *a):
        with self.assertRaises(M.ModulFehler) as c:
            fn(*a)
        return c.exception.code

    def test_signature_ok_wrong_missing(self):
        d = gut()
        M.signatur_pruefen(d, self.sig(d), self.pub)
        self.assertEqual(self.code(M.signatur_pruefen, d, self.sig(d, P.schluessel_neu()), self.pub), "signatur")
        self.assertEqual(self.code(M.signatur_pruefen, d + b"x", self.sig(d), self.pub), "signatur")
        self.assertEqual(self.code(M.signatur_pruefen, d, "", self.pub), "signatur_fehlt")
        self.assertEqual(self.code(M.signatur_pruefen, d, None, self.pub), "signatur_fehlt")
        self.assertEqual(self.code(M.signatur_pruefen, d, "###", self.pub), "signatur")

    def test_sha256(self):
        d = gut()
        M.sha256_pruefen(d, hashlib.sha256(d).hexdigest())
        self.assertEqual(self.code(M.sha256_pruefen, d, hashlib.sha256(d + b"1").hexdigest()), "sha256")
        self.assertEqual(self.code(M.sha256_pruefen, d, None), "sha256")

    def test_release_key_placeholder_refuses(self):
        original = M.RELEASE_PUB
        M.RELEASE_PUB = ""
        try:
            self.assertEqual(self.code(M.release_schluessel, False, None), "release_schluessel_fehlt")
            # the parameter does not count outside test mode
            self.assertEqual(self.code(M.release_schluessel, False, P.b64u(self.pub)), "release_schluessel_fehlt")
            self.assertEqual(M.release_schluessel(True, P.b64u(self.pub)), self.pub)
            self.assertEqual(self.code(M.release_schluessel, True, "AAAA"), "release_schluessel_fehlt")
        finally:
            M.RELEASE_PUB = original

    def test_built_in_release_key_is_valid_and_ignores_the_parameter(self):
        self.assertTrue(M.RELEASE_PUB and M.RELEASE_KEY_ID)
        built_in = M.release_schluessel(False, None)
        self.assertEqual(len(built_in), 32)
        # a parameter must never replace the built-in key outside test mode
        self.assertEqual(M.release_schluessel(False, P.b64u(self.pub)), built_in)

    def test_names(self):
        self.assertTrue(M.namen_ok("web_rbl", "19.0.1.0.0"))
        for n in ("base", "web_rbl/../x", "", None, "WEB_RBL", "web_rbl; rm"):
            self.assertFalse(M.namen_ok(n))
        self.assertFalse(M.namen_ok("web_rbl", "../1"))
        # no closed list any more: a new name is fine, a blocked or foreign one is not
        self.assertTrue(M.namen_ok("biricon_new_thing", "19.0.1.0.0"))
        self.assertFalse(M.namen_ok("sale", "19.0.1.0.0"))
        self.assertFalse(M.namen_ok("biricon_new_thing", "19.0.1.0.0", fremd=lambda n: True))
        self.assertTrue(M.namen_ok("biricon_new_thing", "19.0.1.0.0", fremd=lambda n: False))
        self.assertTrue(M.namen_ok("web_rbl", "19.0.1.0.0", fremd=lambda n: True))     # came by git
        self.assertEqual(self.code(M.archiv_pruefen, gut("base"), "base", "19.0.1.2.0"), "modul_unbekannt")

    def test_good_archive(self):
        info = M.archiv_pruefen(gut(depends=("base", "mail")), "web_rbl", "19.0.1.2.0")
        self.assertEqual((info["dateien"], info["depends"]), (3, ["base", "mail"]))

    def test_evil_archives(self):
        mf = repr({"version": "19.0.1.2.0"}).encode()
        ok = {"web_rbl/__manifest__.py": mf}

        def mit(pfad=None, typ=tarfile.REGTYPE, link=""):
            ti = tarfile.TarInfo(pfad)
            ti.type = typ
            ti.linkname = link
            return ti
        faelle = {
            "archiv_pfad": [
                archiv(dict(ok, **{"web_rbl/../../evil.py": b"x"})),
                archiv(dict(ok, **{"/etc/evil.py": b"x"})),
                archiv(dict(ok, **{"other/x.py": b"x"})),
                archiv(ok, extra=[(mit("web_rbl/a/../../../x"), b"")]),
                archiv({"web_rbl.py": b"x"}),
            ],
            "archiv_link": [
                archiv(ok, extra=[(mit("web_rbl/l", tarfile.SYMTYPE, "/etc/passwd"), None)]),
                archiv(ok, extra=[(mit("web_rbl/h", tarfile.LNKTYPE, "web_rbl/__manifest__.py"), None)]),
            ],
            "archiv_geraet": [
                archiv(ok, extra=[(mit("web_rbl/dev", tarfile.CHRTYPE), None)]),
                archiv(ok, extra=[(mit("web_rbl/fifo", tarfile.FIFOTYPE), None)]),
            ],
            "archiv_version": [archiv({"web_rbl/__manifest__.py": repr({"version": "19.0.9.9.9"}).encode()})],
            "archiv_manifest": [archiv({"web_rbl/a.py": b"x"}),
                                archiv({"web_rbl/__manifest__.py": b"this is not python ("})],
            "archiv_format": [b"not a tarball"],
        }
        for erwartet, liste in faelle.items():
            for d in liste:
                self.assertEqual(self.code(M.archiv_pruefen, d, "web_rbl", "19.0.1.2.0"), erwartet, erwartet)

    def test_too_big(self):
        alt = (M.MAX_ARCHIV, M.MAX_ENTPACKT)
        self.addCleanup(setattr, M, "MAX_ENTPACKT", alt[1])
        self.addCleanup(setattr, M, "MAX_ARCHIV", alt[0])
        M.MAX_ENTPACKT = 1000
        mf = repr({"version": "19.0.1.2.0"}).encode()
        d = archiv({"web_rbl/__manifest__.py": mf, "web_rbl/big.bin": b"0" * 5000})
        self.assertEqual(self.code(M.archiv_pruefen, d, "web_rbl", "19.0.1.2.0"), "archiv_gross")
        M.MAX_ARCHIV = 10
        self.assertEqual(self.code(M.archiv_pruefen, gut(), "web_rbl", "19.0.1.2.0"), "archiv_gross")

    def test_unpack_into_staging_only(self):
        d = gut()
        wurzel = os.path.join(self.tmp, "bb_module_neu")
        ziel = M.entpacken(d, "web_rbl", "19.0.1.2.0", wurzel)
        self.assertEqual(ziel, os.path.join(wurzel, "web_rbl-19.0.1.2.0"))
        self.assertTrue(os.path.isfile(os.path.join(ziel, "web_rbl", "__manifest__.py")))
        self.assertEqual(oct(os.stat(os.path.join(ziel, "web_rbl", "models", "a.py")).st_mode & 0o777), "0o644")
        self.assertEqual(self.code(M.entpacken, d, "web_rbl", "19.0.1.2.0", wurzel), "ziel_vorhanden")

    def test_unpack_refuses_escaping_member(self):
        wurzel = os.path.join(self.tmp, "s")
        d = archiv({"web_rbl/../../escape.txt": b"x"})
        with self.assertRaises(M.ModulFehler):
            M.entpacken(d, "web_rbl", "19.0.1.2.0", wurzel)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "escape.txt")))
        self.assertFalse(os.path.exists(os.path.join(wurzel, "web_rbl-19.0.1.2.0")))

    def test_versions(self):
        self.assertTrue(M.neuer("19.0.1.3.0", "19.0.1.2.0"))
        self.assertTrue(M.neuer("19.0.1.10.0", "19.0.1.9.0"))
        self.assertFalse(M.neuer("19.0.1.2.0", "19.0.1.2.0"))
        self.assertFalse(M.neuer("19.0.1.1.0", "19.0.1.2.0"))
        self.assertTrue(M.neuer("19.0.1.0.0", ""))

    def test_compare_folders(self):
        a, n = os.path.join(self.tmp, "a"), os.path.join(self.tmp, "n")
        for w, dateien in ((a, {"x": "1", "y": "2"}), (n, {"x": "1", "y": "3", "z": "4"})):
            os.makedirs(w)
            for k, v in dateien.items():
                open(os.path.join(w, k), "w").write(v)
        self.assertEqual(M.ordner_vergleich(a, n), {"neu": 1, "entfernt": 0, "geaendert": 1})


if __name__ == "__main__":
    unittest.main()
