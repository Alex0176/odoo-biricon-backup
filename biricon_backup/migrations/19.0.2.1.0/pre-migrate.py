# SPDX-License-Identifier: AGPL-3.0-or-later
"""19.0.2.0.0 -> 19.0.2.1.0: remove an obsolete run kind and plan options."""


def migrate(cr, version):
    if not version:
        return
    cr.execute("SELECT to_regclass('biricon_backup_run')")
    if not cr.fetchone()[0]:
        return
    for tabelle, spalten in (
            ("biricon_backup_plan", ("probe_enabled", "probe_interval_days", "probe_registry", "probe_next",
                                     "probe_last", "probe_result", "probe_run_id")),
            ("biricon_backup_run", ("probe_pdf_name", "probe_summary"))):
        for spalte in spalten:
            cr.execute('ALTER TABLE %s DROP COLUMN IF EXISTS "%s"' % (tabelle, spalte))
    cr.execute("DELETE FROM biricon_backup_run WHERE kind = 'probe'")
    cr.execute("UPDATE biricon_backup_snapshot SET verify_level = 'inhalt' WHERE verify_level = 'probe'")
    cr.execute("DELETE FROM ir_model_data WHERE module = 'biricon_backup' AND name = 'param_probe_db_aufraeumen'")
    cr.execute("DELETE FROM ir_config_parameter WHERE key LIKE 'biricon\\_backup.probe\\_%'")
