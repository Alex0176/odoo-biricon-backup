# SPDX-License-Identifier: AGPL-3.0-or-later
"""19.0.1.0.0 -> 19.0.2.0.0: the time window of a plan used to be in UTC and is
now in the time zone of the plan.  Existing plans keep their behaviour."""


def migrate(cr, version):
    if not version:
        return
    cr.execute("SELECT to_regclass('biricon_backup_plan')")
    if not cr.fetchone()[0]:
        return
    cr.execute("ALTER TABLE biricon_backup_plan ADD COLUMN IF NOT EXISTS tz varchar")
    cr.execute("UPDATE biricon_backup_plan SET tz = 'UTC' WHERE tz IS NULL")
