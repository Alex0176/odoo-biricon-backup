# SPDX-License-Identifier: AGPL-3.0-or-later
"""Format tests without Odoo: protocol vectors V1-V14, chunker, helpers.

Run:  python -m unittest discover -s biricon_backup/tests -p 'test_lib_*.py'
"""
import hashlib
import io
import os
import random
import sys
import unittest

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from lib import bb_chunker as K, bb_crypto as C, bb_proto as P
    from lib.ziele.base import Drossel
    from lib import bb_quelle as Q, bb_repo as R, bb_restore, bb_lauf as L
else:
    from ..lib import bb_chunker as K, bb_crypto as C, bb_proto as P
    from ..lib.ziele.base import Drossel
    from ..lib import bb_quelle as Q, bb_repo as R, bb_restore, bb_lauf as L

SEED = bytes(range(32))
REPO = "0f8fad5b-d9cb-469f-a165-70867728950e"
MK = bytes(range(0x20, 0x40))
KT = b"Biricon Backup Testvektor 1\n" * 3
V6 = ("42424331008c7aa2a63dbac45494dee97f4e5aec512b7cf0c07622a5681d30db5ee7ed41b296de7738f62c0cc4f8c277"
      "f8f5a5dc738ab1f62d26a395273658e86f7af5cb3868aebe70988143ba911444f3825c3689fd146a2d925632ae5a6539"
      "7d48e725c9480d0946edbbb0b82edef7e299c46a3fbc6cbe6c16b76ae7262ee43eeca5ad974d44e03556995d05397ab7"
      "7855340e62")
V7 = ("424243310080d07718c8fa425b902bed08c0511041bf7d6884402625c613ce84a9ad303fc7cc5dbd310a504350275be1"
      "f0a20f647846ce83eab73d3405315a5dee")
V8 = ("42424331018d1e2df76d8b82bf724bef8601d19ea09675f392707b30cdae1764c3114b89b8c8b861e22a991e8127d4eb"
      "eaa7b38d7d8edcec83b1c56ec2df7cbcdea3e5f4edfdbeeb856a6e08624eef45e41a7eb522b688470b37a48733bc6613"
      "f82fc5f478d6f077")
ID6 = "4dc65af3d36cc1eb5c5c0fb12079d0797d67ae5514e462e5ab3a23c96a0d02d8"
ID7 = "4adb639fb7ec6591d8c31fd4834381b0982a72ff4dbe660e1e43b6a7d47d7363"
REFS_SHA = "81b28006d60960245f50959592a523af1a0c3e6f72e53d1ff354e3c6f0a12814"


class TestVektoren(unittest.TestCase):

    def test_v1_instanzschluessel(self):
        pub = P.pub_roh(SEED)
        self.assertEqual(P.b64u(pub), "A6EHv_POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg")
        self.assertEqual(P.key_id(pub), "56475aa75463474c")

    def test_v2_bb1_mit_body(self):
        body = b'{"laufzeit_monate":12,"paket":"cloud-100"}'
        self.assertEqual(hashlib.sha256(body).hexdigest(),
                         "1aac6444ab40afd391f41e60480670f9fc1839693e0791c33ab1f24897b18955")
        sig = P.bb1_signatur(SEED, "bbs-test-0001", 1796000000, "00112233445566778899aabbccddeeff",
                             "POST", "/biricon_backup/v1/bestellung", body)
        self.assertEqual(sig, "jPAze-HOovvtYnvFmiPVhryfqfjqT_SfQ_vLuj1Ju00rzMEZb3hnwSU9Z-FQqZvEnRHgCCvHAbGNsSr4hIhoCQ")
        # and the verifying side
        kopf = P.bb1_kopf(SEED, "7c9e6679-7425-40de-944b-e07fc1f90ae7", "bbs-test-0001", "post",
                          "/biricon_backup/v1/bestellung", body, 1796000000,
                          "00112233445566778899aabbccddeeff")
        self.assertEqual(kopf["Authorization"].split(":")[1], sig)
        self.assertEqual(P.bb1_pruefen(P.pub_roh(SEED), "bbs-test-0001", kopf["Authorization"],
                                       kopf["X-BB-Time"], kopf["X-BB-Nonce"], "POST",
                                       "/biricon_backup/v1/bestellung", body)[1], 1796000000)
        with self.assertRaises(ValueError):
            P.bb1_pruefen(P.pub_roh(SEED), "bbs-test-0001", kopf["Authorization"], kopf["X-BB-Time"],
                          kopf["X-BB-Nonce"], "POST", "/biricon_backup/v1/bestellung", body + b" ")

    def test_v3_bb1_ohne_body(self):
        self.assertEqual(
            P.bb1_signatur(SEED, "bbs-test-0001", 1796000123, "ffeeddccbbaa99887766554433221100",
                           "GET", "/biricon_backup/v1/instanz?x=1"),
            "bMpyfAzL-8KFA1hdQ6xTbJhubH0E5k1Rnit_uSVW4GIMBvXWNok484l3EDYnScQ1DljZV8SgzRE6KAapfxfLCg")
        self.assertEqual(P.LEER_SHA256[:8] + P.LEER_SHA256[-4:], "e3b0c442b855")

    def test_v4_registrierung(self):
        body = P.kanonisch({
            "pub": "A6EHv_POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg", "name": "Testfirma Produktiv",
            "odoo_version": "19.0", "modul_version": "19.0.1.0.0",
            "db_kennung": "00112233445566778899aabbccddeeff", "kontakt_email": "admin@example.com",
            "sprache": "de"})
        self.assertEqual(hashlib.sha256(body).hexdigest(),
                         "70a146208a7ca537d94a38c8b77e9e1e609ed2fc1f8f7478589e2b2be314c1cc")
        self.assertEqual(
            P.bb1_signatur(SEED, "bbs-test-0001", 1796000200, "0123456789abcdef0123456789abcdef",
                           "POST", "/biricon_backup/v1/instanz/registrieren", body),
            "E9Hvzr6hn_0Q-Sx6fpsG3h5j2QVuSDCGvC9WxzXqYwbkYcTuXtGb1MlFdpppigU1iUTzOjgGWLloNoDhW2N-Bw")

    def test_v5_schluesselableitung(self):
        s = C.Schluessel(MK, REPO)
        self.assertEqual(s.k_enc.hex(), "42576b6bd89e7381741870f4687e31fd250d0c4e2f6f37191f04369aebb63ad3")
        self.assertEqual(s.k_id.hex(), "be00778cc54e905b7600afb55fa6212894d2d14d7162df4e81ec9db1aaafa214")
        self.assertEqual(s.k_nonce.hex(), "4433d96a6f08a8915f05ea8474ad97359e3de283efd38f3de7adb1ff9f5a36fd")

    def test_v6_blob_roh(self):
        s = C.Schluessel(MK, REPO)
        cid, blob = s.blob(KT, "keine")
        self.assertEqual(cid, ID6)
        self.assertEqual(blob[5:17].hex(), "8c7aa2a63dbac45494dee97f")
        self.assertEqual(len(blob), 149)
        self.assertEqual(blob.hex(), V6)
        self.assertEqual(s.oeffnen(cid, blob), KT)

    def test_v7_blob_leer(self):
        s = C.Schluessel(MK, REPO)
        cid, blob = s.blob(b"", "zlib")
        self.assertEqual(cid, ID7)
        self.assertEqual(len(blob), 65)
        self.assertEqual(blob.hex(), V7)
        self.assertEqual(s.oeffnen(cid, blob), b"")

    def test_v8_blob_zlib(self):
        s = C.Schluessel(MK, REPO)
        # a reader must accept the published blob whatever our own zlib writes
        self.assertEqual(s.oeffnen(ID6, bytes.fromhex(V8)), KT)
        cid, blob = s.blob(KT, "zlib")
        self.assertEqual((cid, blob[4]), (ID6, 1))
        self.assertEqual(s.oeffnen(cid, blob), KT)

    def test_v9_aeussere_pruefung(self):
        b = bytearray.fromhex(V6)
        C.aussen_pruefen(bytes(b))
        b[-1] ^= 1
        self.assertFalse(C.aussen_ok(bytes(b)))
        b = bytearray.fromhex(V6)
        b[4] = 3
        b[-32:] = hashlib.sha256(bytes(b[:-32])).digest()
        self.assertFalse(C.aussen_ok(bytes(b)))
        self.assertFalse(C.aussen_ok(bytes(64)))

    def test_v10_refs_umschlag(self):
        refs = P.refs_bytes([ID6, ID7])
        self.assertEqual(refs.hex(), ID7 + ID6)
        self.assertEqual(hashlib.sha256(refs).hexdigest(), REFS_SHA)
        self.assertTrue(P.refs_ok(refs))
        self.assertFalse(P.refs_ok(bytes.fromhex(ID6 + ID7)))
        self.assertFalse(P.refs_ok(bytes.fromhex(ID6 + ID6)))
        self.assertTrue(P.refs_enthaelt(refs, ID6) and P.refs_enthaelt(refs, ID7))
        self.assertFalse(P.refs_enthaelt(refs, "00" * 32))
        u = P.umschlag(REPO, "20261205T020000Z-3f9a1c2b", "2026-12-05T02:00:00Z", "differenz",
                       "20261204T020000Z-77aa0b1c", ID6, REFS_SHA, 2, 84,
                       "7c9e6679-7425-40de-944b-e07fc1f90ae7", "56475aa75463474c")
        self.assertEqual(P.kanonisch(u).decode(), (
            '{"art":"differenz","bytes_logisch":84,"instanz":"7c9e6679-7425-40de-944b-e07fc1f90ae7",'
            '"key_id":"56475aa75463474c","manifest":"%s","refs_anzahl":2,"refs_sha256":"%s",'
            '"repo":"%s","snapshot":"20261205T020000Z-3f9a1c2b","stand":"2026-12-05T02:00:00Z","v":1,'
            '"vorgaenger":"20261204T020000Z-77aa0b1c"}') % (ID6, REFS_SHA, REPO))
        sig = P.umschlag_signieren(SEED, u)
        self.assertEqual(sig, "laZjeeSd5hW-rqnEgQfVAvQZLgdWZf1VS6Q01Rt0J5EbefRggbfiAMlmA0jqc_-hmceJYCr2Rn8j19t2oJJkCA")
        self.assertTrue(P.umschlag_pruefen(P.pub_roh(SEED), u, sig))
        self.assertTrue(P.umschlag_form_ok(u))
        u2 = dict(u, bytes_logisch=85)
        self.assertFalse(P.umschlag_pruefen(P.pub_roh(SEED), u2, sig))

    def test_v11_quittung(self):
        seed = bytes(range(0x80, 0xa0))
        pub = P.pub_roh(seed)
        self.assertEqual(P.b64u(pub), "zRSzf5VulTGU_3-3Oz2B3MVh1hp1OAlLfD4aZD7l86o")
        self.assertEqual(P.key_id(pub), "519cae93e93ad011")
        d = {"v": 1, "server_id": "bbs-test-0001", "key_id": "519cae93e93ad011", "repo": REPO,
             "snapshot": "20261205T020000Z-3f9a1c2b", "manifest": ID6, "refs_sha256": REFS_SHA,
             "refs_anzahl": 2, "empfangen": "2026-12-05T02:07:41Z"}
        sig = P.quittung_signieren(seed, d)
        self.assertEqual(sig, "IL8TMaLs2WlZ3oYMgVlc6vRGb3BBpKVDsTY7q_Ca1a0XzlhZM2MwM0gNgFPcRy3lGugh80cCmV6dQMeNUxhNCA")
        schl = [{"key_id": "519cae93e93ad011", "alg": "ed25519", "pub": P.b64u(pub)}]
        self.assertTrue(P.quittung_pruefen(schl, {"daten": d, "signatur": sig}))
        self.assertFalse(P.quittung_pruefen(schl, {"daten": dict(d, refs_anzahl=3), "signatur": sig}))
        self.assertFalse(P.quittung_pruefen([], {"daten": d, "signatur": sig}))

    def test_v12_schluesselfach(self):
        wk = bytes(range(0x40, 0x60))
        text = "810M4-GT48N-34EJ2-9995M-RKAE9-X852M-JKAHA-NCNTR-B5D5P-Q2XBS-FTPHG"
        self.assertEqual(C.wk_text(wk), text)
        self.assertEqual(C.wk_bytes(text), wk)
        self.assertEqual(C.wk_bytes(text.lower().replace("-", " ").replace("0", "o")), wk)
        with self.assertRaises(C.SchluesselFehler):     # typo is caught by the check characters
            C.wk_bytes(text[:-1] + "H")
        with self.assertRaises(C.SchluesselFehler):
            C.wk_bytes(text[:-6])
        f = C.fach_wiederherstellung(MK, REPO, wk, bytes(range(16)), bytes(range(100, 112)))
        self.assertEqual(f["wrapped"], "DpXGAeHFLILRFx6OtTCuvCCL_nqv-SVC-iIQuLmnS0aglqD268dcCFNpXA0pfynB")
        self.assertEqual(C.fach_oeffnen(f, REPO, wk), MK)
        self.assertEqual(C.fach_oeffnen(f, REPO, text), MK)
        with self.assertRaises(C.SchluesselFehler):
            C.fach_oeffnen(f, REPO, bytes(32))
        with self.assertRaises(C.SchluesselFehler):     # bound to the repository (AAD)
            C.fach_oeffnen(f, "1f8fad5b-d9cb-469f-a165-70867728950e", wk)
        pf = C.fach_passphrase(MK, REPO, "Korrekt Pferd Batterie Heftklammer",
                               bytes(range(16)), bytes(range(100, 112)))
        self.assertEqual(pf["wrapped"], "dRuXE-9lsQK5fQxAFMu9Ow-7GdrdBH1vRI8ijQEQml1M-60Rh2utf0RTcHdBY8gY")
        self.assertEqual((pf["n"], pf["r"], pf["p"]), (131072, 8, 1))
        self.assertEqual(C.fach_oeffnen(pf, REPO, "Korrekt Pferd Batterie Heftklammer"), MK)
        with self.assertRaises(C.SchluesselFehler):
            C.fach_oeffnen(pf, REPO, "falsch")

    def test_v13_wiederherstellungscode(self):
        self.assertEqual(C.wcode_text(bytes(range(200, 212))), "S34WNJYCSQ7CZM6HTB9RP")
        self.assertEqual(C.wcode_normal("s34wn-jycsq-7czm6-htb9rp"), "S34WNJYCSQ7CZM6HTB9RP")

    def test_v14_zeilen_chunking(self):
        zeilen = [b"%d\t%s\n" % (i, (hashlib.sha256(str(i).encode()).hexdigest() * (1 + i % 7)).encode())
                  for i in range(30000)]
        alles = b"".join(zeilen)
        self.assertEqual(len(alles), 7878570)
        self.assertEqual(hashlib.sha256(alles).hexdigest(),
                         "da79d34c5f651249066a1dcb0aec2f6d95ac9b1390e8949f335d66122f27d782")
        ch = list(K.zeilen_chunks(zeilen))
        self.assertEqual([len(c) for c in ch], [494070, 806506, 1712622, 376687, 320334, 1199664, 2968687])
        self.assertEqual([hashlib.sha256(c).hexdigest()[:16] for c in ch],
                         ["5b489b47c41c4a7d", "394e3b3f427f5494", "bfefa3096184dad8", "3fb76006e465cb9c",
                          "591d561b893e1b30", "f47122e4c36727e9", "b007bff8bd418f45"])
        self.assertEqual(list(K.strom_zeilen_chunks(io.BytesIO(alles).read)), ch)
        z2 = zeilen[:15000] + [b"EINGEFUEGT\tzeile\n"] + zeilen[15000:]
        ch2 = list(K.strom_zeilen_chunks(io.BytesIO(b"".join(z2)).read))
        self.assertEqual(len(set(ch) & set(ch2)), 6)
        self.assertEqual(len(ch2), 7)


class TestVektorenE11(unittest.TestCase):
    """Protocol extension E11: seal for the restore test runner, proof of a test."""

    def test_v16_testschluessel_versiegeln(self):
        runner_sk = bytes(range(0x20, 0x40))
        runner_pub = P.b64u_dec("NYBy1jZYgNGu6jKa35EhODhR7SGijjt16WXQ0s0WYlQ")
        repo = "11111111-2222-4333-8444-555555555555"
        k = "ABCDE-FGHJK-MNPQR-STVWX-YZ012-34567-89ABC-DEFGH-JKMNP-QRSTV-WXYZ0"
        v = C.testschluessel_versiegeln(k, runner_pub, repo, bytes(range(0x40, 0x60)), bytes(range(0x60, 0x6c)))
        self.assertEqual(v, {
            "v": 1, "alg": "x25519-hkdf-sha256-aes256gcm", "runner_key_id": "a0289810032eb417",
            "epk": "eaYx7t4b-cmPEgMs3q3Q56B5OY_HhriMyEbsia-FpRo", "nonce": "YGFiY2RlZmdoaWpr",
            "ct": "6SVZZgenAtZ7kY_37DSQnjbuESF6f1DGywzSrwPzlFKS8jIN7DYzUWHQ6lwPeNuZEp59PR2N9KcHBtGFCSkdEueq6HV8"
                  "cptmqL-cHb1IGgTW"})
        # the runner (and only it) opens the seal; it is bound to the repository
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        epk = P.b64u_dec(v["epk"])
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=epk + runner_pub,
                   info=b"biricon-backup/v1/testschluessel").derive(
            X25519PrivateKey.from_private_bytes(runner_sk).exchange(X25519PublicKey.from_public_bytes(epk)))
        aad = b"BBT1\n" + P.kanonisch({"repo": repo, "runner_key_id": v["runner_key_id"], "v": 1})
        self.assertEqual(AESGCM(key).decrypt(P.b64u_dec(v["nonce"]), P.b64u_dec(v["ct"]), aad).decode(), k)
        with self.assertRaises(Exception):
            AESGCM(key).decrypt(P.b64u_dec(v["nonce"]), P.b64u_dec(v["ct"]), aad.replace(b"1111", b"2222"))
        # a fresh seal differs every time and never contains the key
        a, b = (C.testschluessel_versiegeln(k, runner_pub, repo) for _i in (0, 1))
        self.assertNotEqual((a["epk"], a["ct"]), (b["epk"], b["ct"]))
        self.assertNotIn(k.encode(), P.b64u_dec(a["ct"]))
        for schlecht in ("", "x" * 1025):
            with self.assertRaises(C.SchluesselFehler):
                C.testschluessel_versiegeln(schlecht, runner_pub, repo)
        with self.assertRaises(C.SchluesselFehler):
            C.testschluessel_versiegeln(k, b"short", repo)

    def test_nachweis_bbp1(self):
        seed = bytes(range(32))
        pub = P.pub_roh(seed)
        schluessel = [{"key_id": P.key_id(pub), "alg": "ed25519", "pub": P.b64u(pub)}]
        pdf = b"%PDF-1.4 test"
        daten = {"v": 1, "key_id": P.key_id(pub), "test_id": "t", "ergebnis": "bestanden",
                 "pdf_sha256": hashlib.sha256(pdf).hexdigest()}
        n = {"daten": daten, "signatur": P.b64u(P.signieren(seed, b"BBP1\n" + P.kanonisch(daten)))}
        self.assertEqual(P.nachweis_pruefen(schluessel, n), "gueltig")
        self.assertEqual(P.nachweis_pruefen(schluessel, n, pdf), "gueltig")
        self.assertEqual(P.nachweis_pruefen(schluessel, n, pdf + b"x"), "pdf_abweichend")
        self.assertEqual(P.nachweis_pruefen(schluessel, dict(n, daten=dict(daten, ergebnis="x"))), "ungueltig")
        self.assertEqual(P.nachweis_pruefen([], n), "ungueltig")
        self.assertEqual(P.nachweis_pruefen(schluessel, None), "ungueltig")
        # a receipt signature (BBQ1) is not a proof
        q = {"daten": daten, "signatur": P.b64u(P.signieren(seed, b"BBQ1\n" + P.kanonisch(daten)))}
        self.assertEqual(P.nachweis_pruefen(schluessel, q), "ungueltig")


class TestChunker(unittest.TestCase):

    @staticmethod
    def _zeilen(daten):
        teile = daten.split(b"\n")
        aus = [t + b"\n" for t in teile[:-1]]
        if teile[-1]:
            aus.append(teile[-1])
        return aus

    def test_strom_gleich_referenz(self):
        rnd = random.Random(20261205)
        for _t in range(1500):
            mn = rnd.choice([1, 8, 50, 200])
            d = rnd.choice([16, 64, 256])
            mx = max(mn, rnd.choice([mn, mn + 5, 300, 1000]))
            teile = []
            for _i in range(rnd.randint(0, 60)):
                gr = rnd.choice([0, 1, 3, 10, 40, 150, 400, 1500, 3000]) if rnd.random() < .5 \
                    else rnd.randint(0, 30)
                teile.append(bytes(rnd.choice(b"abcdefgh") for _ in range(rnd.randint(0, gr))))
            daten = b"\n".join(teile) + (b"\n" if rnd.random() < .5 else b"")
            ref = list(K.zeilen_chunks(self._zeilen(daten), mn, d, mx))
            ist = list(K.strom_zeilen_chunks(io.BytesIO(daten).read, mn, d, mx, rnd.choice([1, 7, 100, 5000])))
            self.assertEqual(ref, ist)
            self.assertEqual(b"".join(ist), daten)
            self.assertTrue(all(0 < len(c) <= mx for c in ist))

    def test_ohne_zeilenende(self):
        daten = os.urandom(300000).replace(b"\n", b"x")
        ch = list(K.strom_zeilen_chunks(io.BytesIO(daten).read, 1000, 4000, 65536))
        self.assertEqual(b"".join(ch), daten)
        self.assertEqual([len(c) for c in ch[:-1]], [65536] * (len(ch) - 1))

    def test_fest(self):
        daten = os.urandom(10000)
        klein = io.BytesIO(daten)
        ch = list(K.feste_chunks(lambda n: klein.read(min(n, 333)), 4096))
        self.assertEqual([len(c) for c in ch], [4096, 4096, 1808])
        self.assertEqual(b"".join(ch), daten)
        self.assertEqual(list(K.feste_chunks(io.BytesIO(b"").read)), [])
        self.assertEqual(list(K.feste_chunks(io.BytesIO(b"x" * 8).read, 4)), [b"xxxx", b"xxxx"])

    def test_leer(self):
        self.assertEqual(list(K.strom_zeilen_chunks(io.BytesIO(b"").read)), [])


class TestHelfer(unittest.TestCase):

    def test_kanonisch(self):
        self.assertEqual(P.kanonisch({"b": 1, "a": "ä", "c": [True, None]}),
                         '{"a":"ä","b":1,"c":[true,null]}'.encode("utf-8"))
        with self.assertRaises(ValueError):
            P.kanonisch({"a": 1.5})

    def test_b64u(self):
        for n in range(0, 40):
            d = os.urandom(n)
            t = P.b64u(d)
            self.assertNotIn("=", t)
            self.assertEqual(P.b64u_dec(t), d)

    def test_kennungen(self):
        self.assertTrue(P.RE_UUID.match(P.neue_uuid()))
        s = P.snapshot_name(1796000000, bytes.fromhex("3f9a1c2b"))
        self.assertTrue(P.RE_SNAPSHOT.match(s))
        self.assertEqual(s[-8:], "3f9a1c2b")
        self.assertEqual(P.zeit_wert(P.zeit_text(1796000000)), 1796000000)
        self.assertEqual(len(P.db_kennung("abc")), 32)

    def test_blob_manipulation(self):
        s = C.Schluessel(MK, REPO)
        cid, blob = s.blob(os.urandom(5000) + b"a" * 5000, "zlib")
        for stelle in (5, 20, len(blob) - 40):
            b = bytearray(blob)
            b[stelle] ^= 0x40
            with self.assertRaises(C.BlobFehler):       # outer checksum
                s.oeffnen(cid, bytes(b))
            b[-32:] = hashlib.sha256(bytes(b[:-32])).digest()
            with self.assertRaises(C.BlobFehler):       # authentication
                s.oeffnen(cid, bytes(b))
        with self.assertRaises(C.BlobFehler):           # stored under a wrong name
            s.oeffnen(ID6, blob)
        anderer = C.Schluessel(bytes(32), REPO)
        with self.assertRaises(C.BlobFehler):
            anderer.oeffnen(cid, blob)
        # deterministic: same plain text, same blob; other repository, other name
        self.assertEqual(s.blob(b"abc", "zlib"), s.blob(b"abc", "zlib"))
        self.assertNotEqual(s.chunk_id(b"abc"),
                            C.Schluessel(MK, "1f8fad5b-d9cb-469f-a165-70867728950e").chunk_id(b"abc"))

    def test_unkomprimierbar_bleibt_roh(self):
        s = C.Schluessel(MK, REPO)
        _cid, blob = s.blob(os.urandom(4096), "zlib")
        self.assertEqual(blob[4], 0)
        self.assertEqual(len(blob), 4096 + 65)

    def test_geheimnis_ruhend(self):
        k = os.urandom(32)
        t = C.geheim_verschluesseln(k, "pass wörd")
        self.assertNotIn("pass", t)
        self.assertEqual(C.geheim_entschluesseln(k, t), "pass wörd")
        with self.assertRaises(C.SchluesselFehler):
            C.geheim_entschluesseln(os.urandom(32), t)

    def test_konfig_schwaerzen(self):
        text = ("[options]\nadmin_passwd = geheim\ndb_password=pw123\nsmtp_password = False\n"
                "db_user = odoo\napi_key = abc\n; comment\n")
        aus, n = Q.konfig_schwaerzen(text)
        self.assertEqual(n, 3)
        for wort in ("geheim", "pw123", "abc"):
            self.assertNotIn(wort, aus)
        self.assertIn("db_user = odoo", aus)
        self.assertIn("smtp_password = False", aus)

    def test_bereinigen(self):
        z = L.bereinigen("open failed: /var/lib/odoo/filestore/db/ab/abcdef and more " + "x" * 300)
        self.assertNotIn("/var/lib", z)
        self.assertLessEqual(len(z), 200)

    def test_sicherer_pfad(self):
        self.assertEqual(bb_restore.sicherer_pfad("/w", "a/b.txt"), "/w/a/b.txt")
        for boese in ("../x", "a/../../x", "/etc/passwd", "a//b", "", "a/./b", "a\x00b"):
            with self.assertRaises(P.Endgueltig):
                bb_restore.sicherer_pfad("/w", boese)

    def test_aufbewahrung(self):
        jetzt = P.zeit_wert("2026-12-31T12:00:00Z")
        snaps = [{"snapshot": "s%03d" % i, "stand": P.zeit_text(jetzt - i * 86400)} for i in range(400)]
        h = R.aufbewahrung_waehlen(snaps, {"letzte": 3, "taeglich": 7, "woechentlich": 4,
                                           "monatlich": 6, "jaehrlich": 2}, jetzt)
        self.assertTrue({"s000", "s001", "s002", "s006"} <= h)
        self.assertNotIn("s007", h)
        self.assertLessEqual(len(h), 3 + 7 + 4 + 6 + 2)
        self.assertIn("s365", h)      # last snapshot of the previous year
        self.assertEqual(R.aufbewahrung_waehlen(snaps[:1], {}, jetzt), {"s000"})    # never the newest
        h = R.aufbewahrung_waehlen(snaps, {"letzte": 1, "mindest_tage": 10}, jetzt)
        self.assertEqual(len(h), 10)

    def test_drossel(self):
        uhr, geschlafen = [0.0], []

        def warten(s):
            geschlafen.append(s)
            uhr[0] += s
        d = Drossel(1000, warten, lambda: uhr[0])
        for _i in range(20):
            d.nehmen(500)
        # 10000 bytes at 1000 B/s take 10 s (a burst is only granted after idling)
        self.assertAlmostEqual(uhr[0], 10.0, delta=0.1)
        Drossel(0, warten, lambda: uhr[0]).nehmen(10 ** 9)
        self.assertAlmostEqual(uhr[0], 10.0, delta=0.1)
        uhr[0] += 30                    # idle
        d.nehmen(1000)
        self.assertAlmostEqual(uhr[0], 40.0, delta=0.1)


if __name__ == "__main__":
    unittest.main()
