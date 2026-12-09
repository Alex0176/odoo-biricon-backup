#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Create the release key pair for module distribution.

Writes the PRIVATE key (seed, hex) to a file with mode 0600 (never overwrites) and prints
ONLY the public key (base64url) and its key id.  The public half goes into
biricon_backup/lib/bb_modul.py (RELEASE_PUB, RELEASE_KEY_ID) and into the centre's
parameter biricon_backup_server.modul_pubkey.  The private file never goes into a repository
or a database.

    python3 tools/modul_schluessel_erzeugen.py /pfad/release.key
"""
import base64
import hashlib
import os
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    seed = os.urandom(32)
    pub = Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    fd = os.open(argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(seed.hex() + "\n")
    print("RELEASE_PUB    =", base64.urlsafe_b64encode(pub).decode().rstrip("="))
    print("RELEASE_KEY_ID =", hashlib.sha256(pub).hexdigest()[:16])
    print("private key written to %s (0600)" % argv[1])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
