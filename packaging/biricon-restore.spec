# -*- mode: python ; coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# PyInstaller: ONE file "biricon-restore" (Linux x86_64 / arm64) or
# "biricon-restore.exe" (Windows x64).  Build on the OLDEST system the program
# shall run on (the C library of the build machine is the lower limit):
#
#   pip install -r packaging/requirements-build.txt
#   pyinstaller --noconfirm --clean packaging/biricon-restore.spec
#
# The result is dist/biricon-restore[.exe].  It holds bbackup (lib/ and cli/
# of the module as top level packages, exactly like bbackup.pyz) and, as a
# data file, tools/restore_server.sh for "biricon-restore server".
import os
import sys

from PyInstaller.utils.hooks import collect_submodules

HIER = os.path.abspath(SPECPATH)                                # noqa: F821 - set by PyInstaller
MODUL = os.path.join(os.path.dirname(HIER), "biricon_backup")
sys.path.insert(0, MODUL)

# the targets and the larger parts are imported only when they are used
versteckt = collect_submodules("lib") + collect_submodules("cli")
# optional parts: taken along when they are installed in the build environment
for paket in ("paramiko", "smbclient", "smbprotocol", "spnego", "zstandard"):
    try:
        versteckt += collect_submodules(paket)
    except Exception:      # noqa: BLE001 - not installed: the program then says so in its self test
        pass

a = Analysis(                                                   # noqa: F821
    [os.path.join(HIER, "biricon_restore.py")],
    pathex=[MODUL],
    binaries=[],
    datas=[(os.path.join(MODUL, "tools", "restore_server.sh"), ".")],
    hiddenimports=versteckt,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pydoc_data", "odoo"],
    noarchive=False,
)
pyz = PYZ(a.pure)                                               # noqa: F821
exe = EXE(                                                      # noqa: F821
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="biricon-restore",
    debug=False,
    strip=False,
    upx=False,                      # no packer: fewer false alarms of virus scanners
    console=True,
    runtime_tmpdir=None,
)
