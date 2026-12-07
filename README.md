# Biricon Backup for Odoo 19

🇩🇪 [Deutsche Fassung](README.de.md)

Encrypted, deduplicated backups of an Odoo instance – database, filestore,
addons and configuration – that do not block the running system.

* **Own process.** The backup is the stand-alone program `bbackup`; Odoo only
  starts it and reads its status. No worker is held, no Odoo time limit
  applies, and the same program restores your data without Odoo.
* **Database as a stream.** `pg_dump` is piped straight into the chunker. No
  temporary dump on disk.
* **Gives way.** Lowest CPU and I/O priority, memory limit, pause under load,
  maximum duration. It never takes exclusive locks, does not start during a
  module update and stops its dump when a structure change waits for it.
* **Deduplication and encryption on your server.** Content-defined chunks,
  AES-256-GCM, keys never leave the server unencrypted. A recovery key is
  shown once and must be confirmed.
* **Full and difference** runs; every snapshot is complete by itself.
* **Targets:** local path (also mounted NFS / SMB), SFTP (optional
  `paramiko`), FTP / FTPS, SMB directly (optional `smbprotocol`), Biricon
  Cloud (append-only storage with signed receipts, batch upload,
  immutability period, second site).
* **Several targets per plan** with a 3-2-1 overview (copies, media,
  off-site).
* **Restore** into a *new* database, optionally as a neutralised test copy,
  by date; never over the running database.
* **A whole server back onto an empty machine:** every snapshot carries an
  environment manifest (OS, PostgreSQL role and extensions, Python packages,
  commit of the Odoo core with local changes as a patch, all addons as
  files, service unit). `restore_server.sh` – part of the emergency kit –
  installs PostgreSQL, Python, wkhtmltopdf, the core, the addons, the
  virtual environment, the service, database and filestore on an empty
  Debian 12/13 or Ubuntu 22.04/24.04, neutralised by default, and checks
  the result. Carried out on empty machines with each of these four
  systems: every run without errors, Odoo starts, all final checks passed; a
  demo instance with 113 modules was rebuilt in 5½ minutes – see the manual,
  section 7.4.
* **Finished programs without Python:** `biricon-restore` for Linux (x86_64,
  arm64) and Windows (x64) as one single file from the
  [release page](https://github.com/Alex0176/odoo-biricon-backup/releases/latest),
  with `SHA256SUMS`. On Linux `biricon-restore server …` brings a whole
  server back (the script is inside the program), on Windows the program
  fetches the data (`list`, `restore`, `verify`, `key`). The emergency kit
  stays the way without network – manual, section 7.5.
* **The restore command is at every snapshot:** two lines for an empty Linux
  machine, with a placeholder for the key. Administrators can have the
  command shown **with** the repository key on request and print it as an
  emergency sheet; the key is stored nowhere in the process, and every time
  it is shown a note is left at the repository. Passwords of the targets are
  never shown – manual, section 7.6.
* **Odoo Enterprise:** recognised by `web_enterprise`; then – and whenever
  the core is not provably a Community checkout at a public commit – the
  core itself is backed up as files, so that a restore needs no foreign
  repository.
* **Verification** after every run and weekly (checks the stored chunks
  against their checksums). The **automatic restore test with a report** is
  a service of the Biricon Cloud, see below.
* **Point-in-time recovery:** base backup and continuous WAL backup of the
  PostgreSQL cluster into the same repository format, restore to any second
  (restore on the command line; needs the REPLICATION privilege).
* **Time window and bandwidth profile** in the time zone of the plan; a
  killed run is repeated by itself and uploads nothing twice.
* **In operation:** the module backs up five Odoo 19 instances of 0.5 to
  7.5 GB – first full run 2 to 8 minutes, follow-up runs transfer a few MB,
  response times stay in the usual range during the runs.
* **Dashboard and status symbol.** One card for each plan, a symbol in the
  title bar of Odoo (running, being transferred, being tested, OK or
  failed – with a link to the run), and all restore tests with their
  reports in one list. The views can be added to *My Dashboard* of Odoo.
* **Open format** with test vectors: [docs/FORMAT.md](docs/FORMAT.md).

## Supported environments

| Area | Supported |
|---|---|
| Odoo | 19, Community and Enterprise, on your own Linux server |
| Operating system | Debian 12 and 13, Ubuntu 22.04 and 24.04 |
| PostgreSQL | 17 and 18 |
| Server rebuild (`restore_server.sh`, `biricon-restore server`) | empty machine with Debian 12, Debian 13, Ubuntu 22.04 or Ubuntu 24.04 |
| Program `biricon-restore` | Linux x86_64 and arm64 (whole server and data), Windows x64 (data) |

## Biricon Cloud: storage in Austria, backups tested for you

The module works with any target you own. If you do not want to run backup
storage yourself, or you would like an additional off-site backup and a
tested solution, you can book it from us directly inside the module:

* **Backup storage as a service.** Biricon IT Services GmbH sells backup
  storage in its data centre in **Brunn am Gebirge, Austria**. You register
  and order in the module (*Backup → Biricon Cloud*); no separate tool, no
  second account.
* **Your data stays in Europe.** Backups are stored in Austria and do not
  leave Europe.
* **Encrypted before it leaves your server.** The storage only ever receives
  encrypted chunks. Without your recovery key we cannot read your data.
* **Append-only, with signed receipts.** A compromised Odoo server cannot
  delete or overwrite the backups it has written; every snapshot is
  acknowledged with a signed receipt.
* **Monitored by us.** We see whether every backup arrived complete and on
  time; if not, a technician gets a ticket.
* **Restore test by us (optional service).** On request we do not only store
  your backup, we *test* it: after a backup, the snapshot is restored in an
  isolated test environment in Austria, Odoo is started as a neutralised
  copy (no e-mails, no scheduled jobs), checked, and documented with
  screenshots. You get a signed report back in the module that shows three
  things at a glance: the backup **worked**, it **was tested**, and it is
  **up to date** – with the start and end time of the test and the time the
  restore took. Afterwards the test copy is deleted. This service needs your
  explicit consent, because your recovery key is deposited, sealed for the
  test environment only; without this option nobody but you can read the
  backups. The target system of the test follows the operating system of
  the backed-up instance. Conditions on request.

Conditions: on request, or in the order wizard of the module.
More: [www.biricon.eu/odoo-backup](https://www.biricon.eu/odoo-backup).

## Manual

| | Read online | PDF |
|---|---|---|
| English | [docs/MANUAL_EN.md](docs/MANUAL_EN.md) | [Biricon-Backup-Manual-EN.pdf](docs/Biricon-Backup-Manual-EN.pdf) |
| Deutsch | [docs/HANDBUCH_DE.md](docs/HANDBUCH_DE.md) | [Biricon-Backup-Handbuch-DE.pdf](docs/Biricon-Backup-Handbuch-DE.pdf) |

The manual explains the concept (full and difference runs, deduplication,
encryption on your server, recovery key, why the run does not block Odoo),
the set-up, the targets, every way to restore including the rebuild of a
whole server, monitoring, frequent questions, the supported environments and
measured figures. Product page and the manual as web pages:
[www.biricon.eu/odoo-backup](https://www.biricon.eu/odoo-backup).

The PDFs are built from the Markdown sources with `docs/build_manual.py`
(needs `wkhtmltopdf`); the diagrams come from `docs/img/make_diagrams.py`.

## Install

Copy `biricon_backup/` into an addons path and install the module
"Biricon Backup". Requirements: Odoo 19, Python ≥ 3.10 with `cryptography`
(already an Odoo dependency), PostgreSQL client programs (`pg_dump`,
`pg_restore`, `psql`, `createdb`) not older than the server. Optional:
`paramiko` for SFTP, `smbprotocol` for direct SMB; for point-in-time recovery
`pg_basebackup` and `pg_receivewal` plus the REPLICATION privilege.

## Command line (works without Odoo)

```
python3 biricon_backup/cli/bbackup.py init    --ziel /mnt/backup/odoo --db firma
python3 biricon_backup/cli/bbackup.py backup  --ziel /mnt/backup/odoo --db firma \
        --filestore /var/lib/odoo/filestore/firma --addons /opt/addons --konfig /etc/odoo/odoo.conf
python3 biricon_backup/cli/bbackup.py list    --ziel /mnt/backup/odoo --db firma
python3 biricon_backup/cli/bbackup.py restore --ziel /mnt/backup/odoo --db firma_test \
        --datum 2026-11-30 --zielordner /srv/restore --test
python3 biricon_backup/cli/bbackup.py verify  --ziel /mnt/backup/odoo --db firma --alle
python3 biricon_backup/cli/bbackup.py prune   --ziel /mnt/backup/odoo --db firma            # dry run
python3 biricon_backup/cli/bbackup.py key     --ziel /mnt/backup/odoo --db firma            # check a key
python3 biricon_backup/cli/bbackup.py pitr check
python3 biricon_backup/cli/bbackup.py pitr base    --ziel /mnt/backup/pitr --db firma
python3 biricon_backup/cli/bbackup.py pitr wal     --ziel /mnt/backup/pitr --db firma
python3 biricon_backup/cli/bbackup.py pitr restore --ziel /mnt/backup/pitr --db firma \
        --zeit 2026-12-05T14:30:00Z --zielordner /srv/pg-restored
```

Whole server onto an empty machine (as root; first with `--dry-run`):

```
biricon_backup/tools/restore_server.sh --ziel /mnt/backup/odoo --schluessel '<recovery key>' --dry-run
biricon_backup/tools/restore_server.sh --ziel /mnt/backup/odoo --schluessel '<recovery key>'
python3 biricon_backup/cli/bbackup.py server plan --ziel /mnt/backup/odoo     # what the snapshot knows
```

The same without Python, with the finished program (Linux x86_64 and arm64;
for Windows `biricon-restore-windows-x86_64.exe`, the data only):

```
B=https://github.com/Alex0176/odoo-biricon-backup/releases/latest/download
wget "$B/biricon-restore-linux-$(uname -m)" "$B/SHA256SUMS"
sha256sum -c --ignore-missing SHA256SUMS && chmod +x biricon-restore-linux-$(uname -m)
./biricon-restore-linux-$(uname -m) selftest
./biricon-restore-linux-$(uname -m) server --ziel /mnt/backup/odoo --schluessel '<recovery key>' --dry-run
```

Instead of `--schluessel` every reading command also takes the repository key
of the instance: `--repo-schluessel <hex>` or `--repo-schluessel-datei <file>`.
Odoo shows administrators the complete command including the key at the
snapshot (*Show Restore Command*). The programs are built and checked by
`.github/workflows/build-restore.yml`; its sources are in `packaging/`.

Targets: `/absolute/path`, `sftp://user@host/path`, `ftps://user@host/path`,
`ftp://…` (no TLS), `smb://user@host/share/path`, `cloud:https://server`;
the password of the target comes from `BBACKUP_ZIEL_GEHEIMNIS`. `prune`
deletes only with `--ausfuehren`.

The database connection comes from `PGHOST`, `PGPORT`, `PGUSER`,
`PGPASSWORD`.

## Tests

```
python -m unittest discover -s biricon_backup/tests -p 'test_lib_*.py'
odoo-bin -d <fresh db> -i biricon_backup --test-enable --test-tags /biricon_backup
```

## Sample report

A sample report of the restore test of the Biricon Cloud – with the three
statements, the times and screenshots – is shown on
[www.biricon.eu/odoo-backup](https://www.biricon.eu/odoo-backup).

## Licence

AGPL-3.0-or-later. © Biricon IT Services GmbH.
