# SPDX-License-Identifier: AGPL-3.0-or-later
# The library tests (test_lib_*.py) run without Odoo:
#   python -m unittest discover -s biricon_backup/tests -p 'test_lib_*.py'
from . import test_odoo
from . import test_odoo_stufe2
from . import test_odoo_v21
from . import test_odoo_befehl
from . import test_odoo_dashboard
from . import test_odoo_modulupdate
