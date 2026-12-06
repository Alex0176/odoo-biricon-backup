# SPDX-License-Identifier: AGPL-3.0-or-later
"""A minimal FTP / FTPS server for the tests of the FTP target (standard
library only; ``cryptography`` for the self-signed test certificate).

Passive mode, binary only.  Commands: USER PASS SYST FEAT PWD CWD TYPE PASV
EPSV STOR RETR MLSD NLST SIZE MDTM MKD RNFR RNTO DELE NOOP QUIT and, with a
certificate, AUTH TLS / PBSZ / PROT.  Not a real server: one user, no ASCII
mode, no access control beyond the root folder.

Test hooks: ``ohne_mlsd`` (answer 500 to MLSD), ``stoerung`` (answer 421 and
drop the connection this many times at STOR), ``voll`` (answer 452 at STOR).
"""
import datetime
import os
import socket
import socketserver
import ssl
import threading
import time


def zertifikat(ordner):
    """Self-signed certificate for 127.0.0.1; returns (cert file, key file)."""
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    jetzt = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(jetzt - datetime.timedelta(days=1))
            .not_valid_after(jetzt + datetime.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                           critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    c, k = os.path.join(ordner, "ftp-cert.pem"), os.path.join(ordner, "ftp-key.pem")
    with open(c, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(k, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    return c, k


class MiniFtp:

    def __init__(self, wurzel, benutzer="backup", passwort="geheim", cert=None, key=None):
        self.wurzel = os.path.realpath(wurzel)
        self.benutzer, self.passwort = benutzer, passwort
        self.kontext = None
        if cert:
            self.kontext = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.kontext.load_cert_chain(cert, key)
        self.ohne_mlsd = False
        self.stoerung = 0
        self.voll = False
        self.befehle = []           # every command received (for assertions)
        self.sperre = threading.Lock()
        self.srv = None

    def start(self):
        mini = self

        class H(_Sitzung):
            m = mini
        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True, name="mini-ftp").start()
        return self

    def stop(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None


class _Sitzung(socketserver.StreamRequestHandler):

    def antworten(self, text):
        self.wfile.write((text + "\r\n").encode("utf-8"))
        self.wfile.flush()

    def pfad(self, arg):
        rel = arg if arg.startswith("/") else self.cwd.rstrip("/") + "/" + arg
        voll = os.path.realpath(os.path.join(self.m.wurzel, rel.lstrip("/")))
        if voll != self.m.wurzel and not voll.startswith(self.m.wurzel + os.sep):
            raise PermissionError(arg)
        return voll

    def daten(self):
        """Accept the passive data connection (wrapped in TLS after PROT P)."""
        s, _a = self.passiv.accept()
        self.passiv.close()
        self.passiv = None
        if self.schutz:
            s = self.m.kontext.wrap_socket(s, server_side=True)
        return s

    def handle(self):
        m = self.m
        self.cwd, self.passiv, self.schutz, self.von = "/", None, False, None
        angemeldet = name = False
        self.antworten("220 mini ftp")
        while True:
            try:
                zeile = self.rfile.readline()
            except (OSError, ssl.SSLError):
                return
            if not zeile:
                return
            teil = zeile.decode("utf-8", "replace").rstrip("\r\n")
            cmd, _l, arg = teil.partition(" ")
            cmd = cmd.upper()
            with m.sperre:
                m.befehle.append(cmd)
            try:
                if cmd == "AUTH":
                    if not m.kontext:
                        self.antworten("502 no TLS")
                        continue
                    self.antworten("234 ok")
                    self.connection = m.kontext.wrap_socket(self.connection, server_side=True)
                    self.rfile = self.connection.makefile("rb")
                    self.wfile = self.connection.makefile("wb")
                elif cmd == "USER":
                    name = arg == m.benutzer
                    self.antworten("331 password")
                elif cmd == "PASS":
                    angemeldet = bool(name and arg == m.passwort)
                    self.antworten("230 ok" if angemeldet else "530 login incorrect")
                elif cmd == "QUIT":
                    self.antworten("221 bye")
                    return
                elif cmd in ("PBSZ", "NOOP", "OPTS"):
                    self.antworten("200 ok")
                elif cmd == "PROT":
                    self.schutz = arg.upper() == "P"
                    self.antworten("200 ok")
                elif cmd == "FEAT":
                    self.antworten("211-features\r\n MLSD\r\n SIZE\r\n MDTM\r\n211 end")
                elif not angemeldet:
                    self.antworten("530 not logged in")
                elif cmd == "SYST":
                    self.antworten("215 UNIX Type: L8")
                elif cmd == "PWD":
                    self.antworten('257 "%s"' % self.cwd)
                elif cmd == "CWD":
                    if os.path.isdir(self.pfad(arg)):
                        self.cwd = "/" + os.path.relpath(self.pfad(arg), m.wurzel).strip(".")
                        self.antworten("250 ok")
                    else:
                        self.antworten("550 no such directory")
                elif cmd == "TYPE":
                    self.antworten("200 ok")
                elif cmd in ("PASV", "EPSV"):
                    self.passiv = socket.socket()
                    self.passiv.bind(("127.0.0.1", 0))
                    self.passiv.listen(1)
                    port = self.passiv.getsockname()[1]
                    if cmd == "PASV":
                        self.antworten("227 Entering Passive Mode (127,0,0,1,%d,%d)" % (port >> 8, port & 255))
                    else:
                        self.antworten("229 Entering Extended Passive Mode (|||%d|)" % port)
                elif cmd == "MKD":
                    try:
                        os.mkdir(self.pfad(arg))
                        self.antworten('257 "%s" created' % arg)
                    except FileExistsError:
                        self.antworten("550 exists")
                    except FileNotFoundError:
                        self.antworten("550 parent missing")
                elif cmd == "SIZE":
                    p = self.pfad(arg)
                    self.antworten("213 %d" % os.path.getsize(p) if os.path.isfile(p) else "550 not a file")
                elif cmd == "MDTM":
                    p = self.pfad(arg)
                    if os.path.isfile(p):
                        self.antworten("213 " + time.strftime("%Y%m%d%H%M%S", time.gmtime(os.path.getmtime(p))))
                    else:
                        self.antworten("550 not a file")
                elif cmd == "DELE":
                    try:
                        os.unlink(self.pfad(arg))
                        self.antworten("250 deleted")
                    except OSError:
                        self.antworten("550 not found")
                elif cmd == "RNFR":
                    self.von = self.pfad(arg)
                    self.antworten("350 ready" if os.path.exists(self.von) else "550 not found")
                elif cmd == "RNTO":
                    try:
                        os.replace(self.von, self.pfad(arg))
                        self.antworten("250 renamed")
                    except OSError:
                        self.antworten("550 rename failed")
                elif cmd == "STOR":
                    with m.sperre:
                        gestoert = m.stoerung > 0
                        m.stoerung -= 1 if gestoert else 0
                    if gestoert:
                        self.antworten("421 service not available")
                        return
                    if m.voll:
                        self.antworten("452 insufficient storage space")
                        continue
                    ziel = self.pfad(arg)
                    if not os.path.isdir(os.path.dirname(ziel)):
                        self.antworten("550 no such directory")
                        continue
                    self.antworten("150 send")
                    s = self.daten()
                    with open(ziel, "wb") as f:
                        for block in iter(lambda: s.recv(65536), b""):
                            f.write(block)
                    self._zu(s)
                    self.antworten("226 stored")
                elif cmd == "RETR":
                    p = self.pfad(arg)
                    if not os.path.isfile(p):
                        self.antworten("550 not found")
                        continue
                    self.antworten("150 here it comes")
                    s = self.daten()
                    with open(p, "rb") as f:
                        for block in iter(lambda: f.read(65536), b""):
                            s.sendall(block)
                    self._zu(s)
                    self.antworten("226 done")
                elif cmd in ("MLSD", "NLST"):
                    if cmd == "MLSD" and m.ohne_mlsd:
                        self.antworten("500 unknown command")
                        continue
                    p = self.pfad(arg or self.cwd)
                    if not os.path.isdir(p):
                        self.antworten("550 no such directory")
                        continue
                    self.antworten("150 listing")
                    s = self.daten()
                    zeilen = []
                    for e in sorted(os.scandir(p), key=lambda e: e.name):
                        if cmd == "MLSD":
                            zeilen.append("type=%s;size=%d; %s" % (
                                "dir" if e.is_dir() else "file", e.stat().st_size, e.name))
                        else:
                            zeilen.append(e.name)
                    s.sendall(("".join(z + "\r\n" for z in zeilen)).encode("utf-8"))
                    self._zu(s)
                    self.antworten("226 done")
                else:
                    self.antworten("502 not implemented")
            except PermissionError:
                self.antworten("550 outside the root")
            except (OSError, ssl.SSLError):
                return

    @staticmethod
    def _zu(s):
        try:
            if isinstance(s, ssl.SSLSocket):
                s.unwrap()
        except (OSError, ssl.SSLError):
            pass
        s.close()
