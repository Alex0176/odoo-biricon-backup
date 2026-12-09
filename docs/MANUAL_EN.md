# Biricon Backup – Manual

Encrypted, deduplicated backups of an Odoo 19 instance: database, filestore,
addons and configuration. The backup runs as its own process, never inside
an Odoo worker, and gives way to the running instance instead of blocking it.

This manual covers the module `biricon_backup`, version 19.0.2.2.0 (as of
December 2026). It is also available as a PDF:
[English](Biricon-Backup-Manual-EN.pdf) · [Deutsch](Biricon-Backup-Handbuch-DE.pdf).

## 1. At a glance

* **What:** a module for Odoo 19 that backs up and restores database,
  filestore, addons and configuration. Open source (AGPL-3).
* **Where to:** a local path (also a mounted NFS or SMB share), SFTP,
  FTP/FTPS or SMB directly, or the Biricon Cloud. One plan can write to
  several targets one after the other.
* **How:** the data is cut into chunks, deduplicated, compressed and
  **encrypted on your server**. The target only ever sees encrypted chunks.
* **No downtime:** the backup is a separate program at lowest priority. It
  pauses under load and gives way to module updates.
* **Back again:** a restore always goes into a **new** database, optionally
  as a neutralised test copy, by date, to a point in time (PITR), or in an
  emergency without Odoo at all, using a command line tool. A whole server
  can be rebuilt from a snapshot on an empty machine (section 7.4).
* **Proof:** verification after every run and weekly: the stored chunks are
  read back and checked against their checksums. An automatic restore test
  with a report is a service of the Biricon Cloud (section 11.1).

> **Important:** the recovery key is shown **once** during set-up. If the
> key file on the server, the recovery key and the passphrase are all lost,
> the backups cannot be read by anybody – not by Biricon either.

**In operation.** The module backs up five Odoo 19 instances of 0.5 to
7.5 GB: the first full run takes 2 to 8 minutes, follow-up runs transfer a
few MB, and the response times of the instances stay in the usual range
during the runs. Rebuilding a whole server on an empty machine has been
carried out on Debian 12, Debian 13, Ubuntu 22.04 and Ubuntu 24.04
(section 7.4). The figures are in section 14 and in section 17.

## 2. How the backup works

### 2.1 What is backed up

| Part | How |
|---|---|
| Database | `pg_dump --format=custom --compress=0` as a stream straight into the chunker. No temporary dump on disk. |
| Filestore | The files the database refers to at the instant of the dump. Each file is checked against its SHA-1 name. |
| Addons | **Every addons path of the configuration outside the Odoo core, as files** – also bought modules without Git, modules linked in through symlinks (the content is backed up, the link is noted) and uncommitted changes in Git checkouts. Without caches and `.git`; commit, remote and "dirty" are noted as additional information only and never used as the source. Further paths can be added in the plan. |
| Odoo core | Path, Git remote and **commit**. If the working tree differs from the commit, the changes are stored as a patch and untracked files as files. The core itself is not backed up (it can be fetched from the public repository at exactly that commit), unless you list its path in the plan. |
| Configuration | `odoo.conf` with passwords blanked (`********`), plus a manifest: Odoo version, installed modules with versions, Python packages, PostgreSQL version, encoding and collation. |
| Environment | The **environment manifest** (from 19.0.2.1.0): operating system, time zone, locale, Python version and virtual environment, system user, database role and its privileges, PostgreSQL extensions, addons paths, path of the configuration and of the data directory, the systemd unit with its drop-ins, system packages installed by hand, versions of wkhtmltopdf, node and rtlcss. It lives only inside the encrypted snapshot and is never sent to the monitoring. `restore_server.sh` rebuilds an empty server from it (section 7.4). |

### 2.2 The sequence

![How a backup runs: sources, cutting, deduplication, encryption, targets](img/ablauf-sicherung-en.svg)

1. **Cut.** The database stream and the files are cut into chunks. The
   database stream is cut at line ends, so that a change only alters the
   chunks near it.
2. **Deduplicate.** Every chunk gets a name computed from its content and a
   secret key. If the target already holds a chunk of that name, it is not
   transferred again.
3. **Compress and encrypt.** New chunks are compressed (zlib) and encrypted
   with AES-256-GCM – on your server, before they leave it.
4. **Store.** The chunks go to the target. Finally the *snapshot* is
   written: a signed list of all chunks from which exactly this state can be
   put together again.

### 2.3 Full and difference

Every snapshot is **complete by itself**; there is no chain that can break.
The difference is only in how much is read and checked:

* A **difference run** does not read filestore files and addons that are
  unchanged and only asks the target about new chunks.
* A **full run** reads everything and checks every chunk on the target,
  which also repairs gaps.

The database is dumped completely in both (that is the only way to get a
consistent state); unchanged parts deduplicate.

### 2.4 Deduplication in figures

Measured on PostgreSQL 18 with a 53 MB database dump (line chunking 256 KiB /
1 MiB / 4 MiB): unchanged database 98.3 % of the bytes re-used, 320 rows
appended to two tables 87.7 %, 50 updates at the end of a table 94.6 %,
50 updates scattered over a whole table 50.9 %. Fixed 4 MiB chunks would
re-use 7.8 % after an append. Scattered updates hit every chunk of a table;
that follows from the chunk size of 1 MiB. The figures are a guide; the rate of your
database depends on how your data changes.

### 2.5 Encryption on your server, and the keys

* The **repository key** is created on your server during set-up. It is a
  file in `<data_dir>/biricon_backup/<database>/` (mode 0600), never in the
  database, and that folder is never backed up.
* The target – the Biricon Cloud included – only receives encrypted chunks.
  Because chunk names are computed with a secret key, nobody at the target
  can test whether a certain known file was backed up.
* The **recovery key** is your spare key in case the server with the key
  file is lost. It is shown once (11 groups of 5 characters). Print it and
  keep it away from the server. During set-up you can also set a passphrase
  (at least 12 characters).
* Every chunk carries an outer checksum, so damage at the target can be
  detected even without a key.

### 2.6 Layout of the repository

A *repository* is the folder at the target that holds the backups of one
database. The format is documented openly ([FORMAT.md](FORMAT.md)),
including test vectors.

![Layout of a repository: folders at the target and snapshots sharing chunks](img/aufbau-repository-en.svg)

Objects are written completely and then renamed; there are no half objects
at the target. Chunks, key slots and snapshots are never changed after they
were written.

### 2.7 Why Odoo keeps running

The backup is the stand-alone program `bbackup`. Odoo only writes a job
file, starts the process and later reads its status. The run holds no Odoo
worker, has the lowest CPU and I/O priority, pauses under load and takes no
exclusive locks. Details and settings are in section 6, the measurements in
section 17.

### 2.8 Odoo Enterprise, and cores that cannot be fetched from the network

The module recognises the edition: it is **Enterprise** if the module
`web_enterprise` is installed or lies in any addons path (also in the addons
folder of the core). The edition is shown on the plan and noted in the
environment manifest.

With Enterprise the **whole runnable code is backed up as files**: all addons
paths (as always) **and the Odoo core itself** – not just its commit. The
licensed code of your installation is then in the backup, encrypted; a
restore needs no foreign repository and no access to the vendor for it. The
storage need grows once by the size of the code (a few hundred MB,
deduplicated; later runs take unchanged files over).

The same applies **whatever the edition** whenever the core could not
provably be restored from the public repository. The log of the run names
the reason:

| Reason | Meaning |
|---|---|
| `enterprise` | Enterprise edition |
| `kein_git` | the core is not a Git checkout |
| `paket` | package installation (deb/rpm/pip) |
| `remote_nicht_oeffentlich` | the Git remote is not github.com/odoo/odoo |
| `commit_nicht_oeffentlich` | no branch of the remote contains the running commit (e.g. local commits) |
| `patch_fehlt`, `aenderungen_zu_gross` | local changes that cannot be stored as a patch or file list |
| `immer` | the plan says *Odoo Core: Always back up the core as files* |

Only a core that is provably **Community at a public commit** (at most with
local changes, which are stored as a patch) is still noted by its commit only
and fetched with Git on restore. A data directory and a virtual environment
that live inside the core folder are left out, as are `.git` and caches.

`restore_server.sh` restores a core that was backed up this way from the
backup to its original path and asks no repository for the Odoo code;
`--dry-run` names the source of every part (*files of the backup* or *public
Git*).

**Neutralised copies of Enterprise databases.** A test copy gets a new
`database.uuid` as before. In addition the neutralisation of this module
removes the subscription code (`database.enterprise_code`), so that the copy
does not report to the vendor with the subscription of the production
database; the scheduled action of the update notification is off, like all
scheduled actions. The expiration date (`database.expiration_date`) is
**not** changed. In `--produktiv` mode everything stays as it was.

## 3. Requirements and installation

**Requirements**

* Odoo 19 (Community or Enterprise) on your own Linux server; the supported
  environments are listed in section 12.
* Python 3.10 or newer with `cryptography` (an Odoo dependency anyway).
* The PostgreSQL client programs `pg_dump`, `pg_restore`, `psql` and
  `createdb`, not older than the database server.
* Optional: `paramiko` for SFTP, `smbprotocol` for direct SMB; for
  point-in-time backup `pg_basebackup`, `pg_receivewal` and the
  `REPLICATION` privilege.
* For a restore from Odoo the database user needs the `CREATEDB` privilege.

**Installation**

1. Get the source: clone the repository
   [github.com/Alex0176/odoo-biricon-backup](https://github.com/Alex0176/odoo-biricon-backup)
   (branch `19.0`) or download it as a
   [ZIP file](https://github.com/Alex0176/odoo-biricon-backup/archive/refs/heads/19.0.zip)
   and unpack it.

   ```
   git clone -b 19.0 https://github.com/Alex0176/odoo-biricon-backup.git
   ```

2. Put the folder `biricon_backup/` into an addons path of your instance
   (or add the path of the clone to `addons_path`) and restart Odoo.
3. In Odoo choose *Apps → Update Apps List*, then install **Biricon
   Backup**.

After that there is the menu **Backup** with *Dashboard*, *Runs*,
*Snapshots*, *Restore Tests*, *Restore*, *Biricon Cloud* and *Configuration* (*Set Up
Repository*, *Targets*, *Repositories*).

**Installing while Odoo runs.** If the module is installed without
restarting Odoo, the other workers and the cron process load the new models
a moment later. A single log message such as "Missing model" at that
moment has no meaning. For that reason the scheduled actions of the module
run for the first time about ten minutes after the installation. Restarting
Odoo after the installation is recommended.

**Updating to 19.0.2.1.0.** Replace the files, `-u biricon_backup`, restart
Odoo. There is no data migration; existing plans get the option *All Addons
Paths of the Configuration* switched on. Snapshots of older versions stay
readable and restorable.

**19.0.2.1.1** changes the restore of a whole server only
(`restore_server.sh` and the programs `biricon-restore`): the port of the
restored service is taken from the stored service unit and `odoo.conf`
instead of the process that ran the backup, a login page that answers with
an error is reported as a check of its own (`login_page`) instead of as a
service that does not answer, and missing system packages are recognised
reliably. Nothing changes in the database; `-u` is not needed.

**19.0.2.2.0** brings the dashboard, the menu *Restore Tests* with the
reports and the status symbol in the title bar (section 10). The result of
a restore test no longer arrives with the hourly sync only, but within a
few minutes. Replace the files, `-u biricon_backup`, restart Odoo; there is
no data migration.

## 4. Setting up, step by step

**The Biricon Cloud needs another order of steps:** first *Backup → Biricon
Cloud* – register, then order or link the instance to your customer account
(section 11) – and only then create target and repository. Before that the
server refuses the repository; the assistant then names the missing step.

1. **Create a target.** *Backup → Configuration → Targets → New*. Choose the
   type and fill in the details (section 5). *Check Target* tests whether
   the module can write there.
2. **Set up the repository.** *Backup → Configuration → Set Up Repository*.
   The repository key is created on your server.
3. **Store the recovery key.** You get the recovery key **once**. Print it
   and confirm it by typing its last two groups (*I Have Stored the Key*).
   No plan runs before that.
4. **Adjust the plan.** A daily plan is created. In the plan you set what is
   backed up (filestore, addon paths, configuration), when (interval, time
   window, time zone), the limits (maximum duration, upload limit, load
   thresholds), the verification after the run and who is notified.
5. **Start the first run.** *Back Up Now* on the plan. The first run is a
   full run. *Backup → Runs* shows progress and result, *Backup → Snapshots*
   the finished snapshots. A run started by hand counts as the run of the
   current period: *Next Run* moves on by the interval of the plan and the
   scheduled action does not start another one right behind it. If you do
   not start a run by hand, a new plan begins at the next tick of the
   scheduled action inside its time window.
6. **Practise a restore.** Restore a test copy once (section 7). A backup
   that was never restored is only an assumption.
7. **Put the emergency kit aside.** Download the *Emergency Kit* from the
   repository form and keep it together with the recovery key. It contains
   the restore tool `bbackup.pyz` and the script `restore_server.sh` that
   rebuilds a whole server (section 7.4), but no keys.

## 5. Backup targets

| Target | Extra package | Features |
|---|---|---|
| Local path (also a mounted NFS/SMB share) | none | marker file protects against writing into an empty mount point; space reserve |
| FTP / FTPS | none | FTPS with a verified certificate by default |
| SFTP | `paramiko` | pinned host key |
| SMB direct | `smbprotocol` | SMB 2/3 with signing |
| Biricon Cloud | none | append-only storage in Austria; signed receipts |

After creating a target: *Check Target*, a full run, *Verify Now* and a
restore into a test copy.

### 5.1 Local path, mounted NFS and SMB

Mount the share (NFS with `hard`) and enter the folder. The repository holds
a marker file; if the share is not mounted, the backup refuses to write into
the empty mount point. A path inside the Odoo data directory or an addons
path is refused, a path on the same disk only with an explicit tick. A local
target with too little free space aborts the run (parameters
`reserve_prozent`, `reserve_mb`).

### 5.2 FTP / FTPS

No extra package (`ftplib`). FTPS is the default (explicit TLS, the
certificate is verified); plain FTP only with the box *Encrypted Connection*
unticked – the backup data stays encrypted, user name and password then do
not. The server must support passive mode and renaming (`RNFR`/`RNTO`).

### 5.3 SFTP

Needs the Python package `paramiko`. Without it the type is shown as
unavailable. The host key is fetched once (*Fetch Host Key*), shown, and
pinned. Login is by password or private key.

### 5.4 SMB direct

Needs the Python package `smbprotocol` (SMB 2/3 with signing). Without it
the type is shown as not available. The share can equally be mounted and
used as a *Local path* (section 5.1).

### 5.5 Biricon Cloud

Storage in the data centre in Brunn am Gebirge (Austria). Registration and
ordering happen directly from the module; terms on request. Details in
section 11.
Order of steps: **register and order or link first, then create the
repository.**

### 5.6 Several targets per plan and the 3-2-1 rule

A plan has a main target and any number of **additional targets** (e.g. the
disk in the building first, then an off-site target). Every target has its
own repository with its own key. One round writes the targets one after the
other, each as its own process. If one target fails, the others still run;
the plan counts as backed up only when **all** targets were written, and
there is one success notice per round, not per target.

The plan shows the **3-2-1 rule**: 3 copies (the original counts), 2
different storage media, 1 copy off-site. Whether a target is off-site is set
on the target (*Location*; the cloud always, SFTP and FTP by default). Two
local paths on the same disk honestly count as **one** medium.

## 6. The run in operation: the backup does not block the instance

* The run is the program `cli/bbackup.py` in its own process. The scheduled
  action only writes a job file, starts the process and returns (well under
  two seconds). Odoo's time and memory limits do not apply to it.
* `pg_dump` reads one snapshot and holds only `ACCESS SHARE` locks. Reading
  and writing in Odoo is not blocked by that.
* It does conflict with structure changes (`ALTER TABLE`, module install and
  update). Therefore:
  * no run starts while a module is marked "to install / upgrade / remove"
    or a session holds an exclusive table lock (`modul_update_laeuft`);
  * `pg_dump` uses `--lock-wait-timeout=10s` (`ddl_laeuft`);
  * a guard looks every 5 s for sessions waiting on the backup. If one waits
    longer than 20 s (parameter `biricon_backup.ddl_wartezeit_s`), the dump
    is stopped (`ddl_wartet`). The run is repeated 15 minutes later, at most
    four times; what was uploaded is not lost.
  * Still: do not start a module update during a backup. Use *Suspend for
    2 Hours* on the plan before a planned update. While a run is active the
    file `<data_dir>/biricon_backup/<database>/laeuft` exists; your own
    update scripts can check it.
* Priority: `nice 19`, I/O class idle, address space limit 1.5 GiB,
  `oom_score_adj` +500 – under memory pressure the backup dies, not Odoo.
  If `systemd-run --user --scope` works for the Odoo user, the run goes into
  its own scope with `MemoryMax=512M`.
* Pause under load: 1-minute load above the threshold (default 0.8 × cores),
  free memory below the threshold (default 800 MiB) or swap growing fast →
  the backup stops reading, which slows `pg_dump` and the PostgreSQL backend
  through back pressure. After 20 minutes of pause in total it aborts
  (`last_zu_hoch`). An empty file `<data_dir>/biricon_backup/<database>/pause`
  pauses by hand.
* Maximum duration per plan (default 6 h), upload limit in KiB/s, daily time
  window. The window is in the **time zone of the plan** (field *Time Zone*,
  default: that of the user who creates it; up to version 19.0.1 it was UTC –
  existing plans keep UTC on update).
* **Bandwidth profile** per plan: one window per line,
  `HH:MM-HH:MM <KiB/s> [week days]`, e.g.

  ```
  07:00-19:00 512 1-5
  19:00-07:00 0
  ```

  Inside a window its limit replaces the fixed upload limit (`0` =
  unlimited); outside of all windows the fixed limit applies. Week days:
  1 = Monday … 7 = Sunday; a window over midnight belongs to the day it
  starts on. The run recalculates every 10 s, so a change takes effect in the
  middle of a run. The Biricon Cloud may set a lower limit; the smaller one
  applies.
* **Memory threshold** (*Pause below Free Memory*, default 800 MiB): the form
  shows next to it how much memory the server has available right now and
  warns when the threshold is above that – no run would ever start. `0`
  switches the check off.

**What was measured.** In a load measurement (database 818 MB, filestore
427 MB) the median response times of Odoo during a full run were at most 7 %
longer than without a backup; the complete table is in section 17. In the
operation of five Odoo 19 instances of up to 7.5 GB the response times stay
in the usual range during the runs (section 14).

**Odoo restart.** Whether a running backup survives a restart of the Odoo
service depends on how it was started. The field *Started with* of the run
tells:

| Started with | When | On a restart of the service |
|---|---|---|
| `systemd` | `systemd-run --user --scope` is possible. That needs a **user bus** for the Odoo user, i.e. `loginctl enable-linger <user>` (and `XDG_RUNTIME_DIR` in the service unit). | The run lives in a control group of its own and **keeps running**. |
| `popen` | no user bus (the normal case for a system service) | The run belongs to the control group of the service. With the default `KillMode=control-group` **systemd stops it together with Odoo.** It survives only with `KillMode=process` or `mixed`. |

If the run is stopped, the module notices (`prozess_gestorben`) 30 s after
the last sign of life and **repeats the run by itself** after 15 minutes (at
most four times; only then an alarm is raised). The repeat takes over the
stale lock, reads the sources again and asks the target which chunks it
already has: **what the interrupted run uploaded is not transferred again.**
Half a run leaves no snapshot – a snapshot only exists with the signed
envelope at the end. Still, plan restarts outside the backup window, or
pause the plan with *Suspend for 2 Hours* first.

**When Odoo sees the result.** The run is a process of its own; Odoo reads
its state with the scheduled action every five minutes – and at once when
you look at the run in its form, press *Read Status Now* on the plan or
start a new action on the plan. *Finished* and *Duration* of the run are the
times of the process, not the moment of reading. The log of the run ends
with a line `phase times` that shows how long every phase took.

## 7. Restore

![Ways to restore: from Odoo into a new database or a test copy, in an emergency without Odoo, to a point in time](img/wiederherstellung-en.svg)

| Way | Where | What for |
|---|---|---|
| New database (*Move*) | Odoo, *Backup → Restore* | moving, going back to an earlier state |
| Neutralised *test copy* | Odoo, *Backup → Restore* | looking things up, testing, practising – without the copy sending mails |
| Snapshot by date | both ways above and the command line | "what did it look like on 30 November?" |
| Whole server onto an empty machine | `restore_server.sh` as root (section 7.4) | server lost: packages, PostgreSQL, Odoo, addons, service, data in one go |
| The same without Python | program `biricon-restore` (section 7.5) | one single file instead of emergency kit and Python; for Windows a version that fetches the data |
| Ready-made command of a snapshot | Odoo, at the snapshot: *Show Restore Command* (section 7.6) | the complete command for the new machine, on request with the key, printable as an emergency sheet |
| Emergency without Odoo | command line, `bbackup.pyz` | new server, Odoo does not start any more |
| Point in time, to the second (PITR) | command line only | "just before the mistake" (section 8) |

### 7.1 From Odoo into a new database

*Backup → Restore* (administrators only): choose the latest snapshot, a
**date** (the youngest snapshot at or before the end of that day) or a
specific snapshot, and enter a name for the **new** database. The running
database is never overwritten.

* **Test copy:** after `pg_restore` and before any Odoo process can load the
  copy, it is neutralised: mail servers, scheduled actions, payment
  providers, webhooks, the `neutralize.sql` of every installed module, a new
  database UUID, empty `web.base.url`, and the backup plans and cloud
  identity of this module.
* **Move:** without neutralisation; needs the database name typed twice.

Addons and the configuration go into
`<data_dir>/biricon_backup/<database>/restore/<new database>/`, never over
running code. The database user needs `CREATEDB`.

The precision of "state at a date" is the interval of your plan. For
second-exact recovery there is the point-in-time backup (section 8).

### 7.2 Emergency without Odoo (command line)

For the new server, or when Odoo does not start any more. You need: the tool
`bbackup.pyz`, access to the target and the recovery key (or the
passphrase).

```
export BBACKUP_SCHLUESSEL='<recovery key or passphrase>'
python3 bbackup.pyz list    --ziel /mnt/backup/odoo
python3 bbackup.pyz restore --ziel /mnt/backup/odoo --datum 2026-11-30 \
        --db firma --zielordner /srv/restore --test
python3 bbackup.pyz verify  --ziel /mnt/backup/odoo --alle
```

`bbackup.pyz` lies in the repository (`werkzeug/`) and in the *Emergency Kit*
you can download from the repository form (it contains no keys). It needs
Python ≥ 3.10, `cryptography` and the PostgreSQL client programs. Targets:
`/absolute/path`, `sftp://user@host/path --host-key SHA256:…` (password or
key in `BBACKUP_ZIEL_GEHEIMNIS`), `cloud:https://server --code <restore
code>`. With `--test` the tool never ends without neutralisation; run
`odoo-bin neutralize -d <db>` afterwards to apply the SQL of every module.

**With the repository key instead of the recovery key.** Every instance
keeps the key of its repository in a key file outside the database (64
hexadecimal characters). The tool also takes exactly this key directly:
`--repo-schluessel <hex>`, `--repo-schluessel-datei <file>` (a copy of the
key file) or the environment variable `BBACKUP_REPO_SCHLUESSEL`. It is no new
format and no second key – whoever has it reads every backup of the
repository. A key that does not belong to this repository ends with exit code
`3`, like a wrong recovery key. Section 7.6 tells where you get the key.

Replacing an existing database is only possible with this tool, with
`--ersetzen` and Odoo stopped: the tool checks that no connection is open
and **renames** the old database instead of dropping it.

### 7.3 From the second site of the Biricon Cloud

If the repository has a second site (repository form, *Read Snapshot List*),
the assistant offers *Read from the Second Site*; in the tool `--standort
zweit`. Only snapshots that are complete there are offered; a snapshot that
is not synchronised yet is refused instead of mixing sites.

### 7.4 Restoring a whole server onto an empty machine

For the case that the server is gone. The script `restore_server.sh`
rebuilds the whole environment from a snapshot – on an **empty** Debian
12/13 or Ubuntu 22.04/24.04 with internet access, started as `root`. It is
in the emergency kit next to `bbackup.pyz` and can also be downloaded on its
own from the repository form (*Server Restore Script*). It holds no keys and
nothing about your server: everything it does is read from the environment
manifest of the snapshot (section 2.1).

**Confirmed target systems and duration.** The rebuild has been carried out
on empty machines with **Debian 12, Debian 13, Ubuntu 22.04 and Ubuntu
24.04**: each run without errors, Odoo starts, all final checks passed. A
demo instance with 113 modules was rebuilt in 5½ minutes on its own, and in
7½ to 9½ minutes with six runs at the same time. Guide values per phase,
measured in two runs of about 8 minutes each on Debian 13 (one from a local
target, one from the Biricon Cloud):

| Phase | Duration |
|---|---|
| Preparation | about 20 s |
| `umgebung` – packages, PostgreSQL, Python, Odoo core, virtual environment | about 5½ min |
| `daten_holen` | up to 2 s |
| `datenbank` | 1½ to 2 min |
| `filestore` | 2 to 15 s |
| `odoo_start` | about 1 s |
| `pruefung` | 12 to 18 s |

Most of the time goes into installing the environment. Your duration depends
on the amount of data, the network and the hardware.

**What you need:** the emergency kit, access to the target and the recovery
key or the passphrase; for the Biricon Cloud also a restore code from the
customer portal.

```
unzip biricon-backup-notfallpaket.zip && chmod +x restore_server.sh

# 1. Look at the plan only - changes nothing
 ./restore_server.sh --ziel /mnt/backup/odoo --schluessel 'XXXXX-XXXXX-…' --dry-run

# 2. Restore (neutralised copy, with confirmations)
 ./restore_server.sh --ziel /mnt/backup/odoo --schluessel 'XXXXX-XXXXX-…'

# Biricon Cloud, without questions, for the real emergency
 ./restore_server.sh --server https://<server> --code '<restore code>' \
        --schluessel 'XXXXX-XXXXX-…' --produktiv --ja
```

**What the script does, in order**

1. Reads the snapshot and shows the plan: source system, PostgreSQL version,
   Python version, Odoo commit, addons paths, service, database.
2. Checks that the machine is empty. If it finds an Odoo core, the service
   unit, the configuration, an addons path or the database, **it stops** –
   unless `--force` is given (files are then overwritten, an existing
   database is renamed, never dropped).
3. Installs the system packages: build dependencies (`libpq-dev`,
   `libxml2`/`libxslt`, `libldap`/`libsasl`, `libjpeg`, `zlib` …), fonts,
   Python in the version of the source if the distribution has it (otherwise
   the default Python, with a warning).
4. Installs the **PostgreSQL server in the major version of the dump** –
   from the distribution, otherwise from the repository of the PostgreSQL
   project (apt.postgresql.org) –, starts it, creates the database role with
   the privileges of the source (`CREATEDB` yes/no) and checks that the
   extensions used by the dump are available. The settings of the new server
   are only logged, not changed.
5. Installs **wkhtmltopdf**: if the source ran the build with patched Qt,
   the official package 0.12.6.1-3 from the wkhtmltopdf releases (address
   and SHA-256 are in the log; `--wkhtmltopdf-sha256` enforces a checksum),
   otherwise the package of the distribution. On Debian 13 the script takes
   the official package of the wkhtmltopdf releases for this by itself.
   `node`/`rtlcss` only if the source had them.
6. Sets locale and time zone of the source, creates system user, group,
   data and log folders.
7. Fetches the **Odoo core** from the Git remote of the source at exactly
   the commit that was backed up (or from github.com/odoo/odoo) and applies
   stored local changes as a patch. If the core is in the backup, it comes
   from there.
8. Builds the **virtual environment** with the package versions of the
   source. If a package does not build in that version on the new machine,
   the others are installed one by one and the missing ones are named in the
   report.
9. Writes **all addons from the files of the backup** to their original
   paths, restores directory symlinks, writes the configuration, the service
   unit and its drop-ins.
10. Restores **database and filestore**. In neutralised mode the copy is
    neutralised before any Odoo process can load it; then `odoo-bin
    neutralize` applies the SQL of every module.
11. Sets up logrotate for the Odoo log, enables and starts the service.
12. **Final check** and text report: the service runs, `/web/login` answers
    200, number of tables and of installed modules as in the snapshot, row
    count sample, checksums of a sample of attachments, the home page of
    every website (with its Host header) – and **every installed module
    whose code is missing on the machine is named.**

**Neutralised or productive.** The default is `--neutralisieren`: mail
servers, scheduled actions and payment providers are off, the copy cannot
send anything out. For the real emergency use `--produktiv`: nothing is
switched off. Make sure the old server is really off before two systems
fetch the same mailboxes and send mail.

**Keys.** You give the keys as parameters (`--schluessel` or `--passphrase`,
for the cloud `--code`, for SFTP/FTP/SMB `--ziel-passwort`); a call with all
parameters and `--ja` runs through without a question. The script takes
secrets out of the process list at once (it restarts itself without them and
passes them on in the environment only) and never writes them to the log.
**They still end up in the history of your shell:** start the command with a
space (with `HISTCONTROL=ignorespace`) or remove the line afterwards with
`history -d <number>`. Without a trace in the history: `--schluessel-datei`
/ `--ziel-passwort-datei` (a file with mode 0600), or no parameter at all –
then the script asks.

**Passwords of the configuration.** The stored `odoo.conf` holds no
passwords (unless the plan has *Keep Passwords of the Configuration*). The
script points the database connection to the local PostgreSQL (the system
user logs in through the socket, no password) and writes a new random master
password into the file. Other blanked values are named in the log; set them
again.

**Repeatable.** If the script stops (network gone, package missing), start
it again with the same parameters: finished steps are skipped, a half
restored database is renamed and restored again. The log is at
`/var/log/biricon-restore-<time>.log`, the report in
`/var/lib/biricon-restore/`.

**More switches**

| Switch | Effect |
|---|---|
| `--stand` (also `--snapshot`), `--datum` | exactly this snapshot, or the youngest up to a date, instead of the latest |
| `--token <token> --server <url> --repo <id>` | Biricon Cloud: a read token that was issued already, instead of a restore code |
| `--ergebnis-datei <path>` | writes the values of the final check as JSON (modules, tables, row count sample, websites, address and port of the restored instance, database name, paths) |
| `--db <name>` | another name for the database |
| `--setze name=value` | override a value of the snapshot: `benutzer`, `gruppe`, `home`, `kern_pfad`, `kern_remote`, `kern_commit`, `venv`, `konfig_pfad`, `data_dir`, `dienst`, `http_port`, `logfile` |
| `--pakete-wie-vorher` | also installs the system packages that were installed by hand on the source (as far as the distribution has them); without it the report only lists them |
| `--nginx --domain <name>` | a simple nginx reverse proxy for Odoo (with `/websocket` and the proxy headers for `proxy_mode`) |
| `--tls-email <address>` | with `--nginx`: certificate by certbot – only if the domain already points to the machine, otherwise a note |
| `--ohne-start` | do not start the service at the end |
| `--repo-schluessel <hex>`, `--repo-schluessel-datei <file>` | the repository key itself instead of recovery key or passphrase (sections 7.2 and 7.6) |

**For programs that call the script.** Standard output carries one line
`BB-PHASE <name>` at the start of every phase: `umgebung`, `daten_holen`,
`datenbank`, `filestore`, `odoo_start`, `pruefung`, and `fertig` at the end.
Exit codes: `0` ok, `3` key or passphrase wrong or not of this repository,
`4` snapshot not found, `5` final check not passed, `64` unknown switch;
anything else is an error of the environment (see the log). In neutralised
mode the service keeps running after the script has ended.

**What the script does not do.** Without `--nginx` it sets up no reverse
proxy, no TLS and no DNS; it never touches the firewall. Both are listed at
the end of the report. PostgreSQL runs with the defaults of the package –
adjust `shared_buffers` and friends to the machine. A database on **another**
host than Odoo is not rebuilt: the script always installs PostgreSQL
locally.

**Snapshots of older versions.** A snapshot of 19.0.2.0.0 or older has no
environment manifest. The script then reads what the stored `odoo.conf`
tells (addons paths, data directory, port), asks for the missing values (or
takes them from `--setze`) and otherwise uses these defaults: user `odoo`,
home `/opt/odoo`, core `/opt/odoo/odoo`, virtual environment
`/opt/odoo/venv`, configuration `/etc/odoo/odoo.conf`, data directory
`/var/lib/odoo`, service `odoo.service`. The commit of the core is unknown
then: the head of the branch of the Odoo version is fetched, and a simple
service unit is generated.

**Which service unit a snapshot holds.** The run records the systemd unit the
Odoo belongs to – but only if it is plausible: no transient unit
(`run-….service`, `….scope`, as they arise when a run is started by hand
from `odoo shell`, a script or `systemd-run`), with a unit file, and its
`ExecStart` names the configuration file of this instance (`-c` /
`--config`) or its `odoo-bin`. If the unit of the starting process does not
fit, the run looks among the services of the machine for the one with the
same configuration file; it remembers the service it recognised last. If
there is none, the service stays empty in the snapshot, the log of the run
holds a warning, and the restore generates the simple service unit
`odoo.service` from user, virtual environment, `odoo-bin` and configuration
(another name: `--setze dienst=…`).

**Trying it out without root.** `--dry-run` shows every step without
changing anything. With `RESTORE_ROOT=/some/prefix ./restore_server.sh …`
the script writes all files below that prefix and only logs system commands
(`apt`, `systemctl`, `useradd` …).

Practise the rebuild once on a throw-away machine; then you know your own
time.

### 7.5 The program `biricon-restore`: without Python, for Linux and Windows

An empty machine has nothing – not even Python and the package
`cryptography` that `bbackup.pyz` needs. So the tool also exists as a
**finished program in one single file**:

| File | System | Can do |
|---|---|---|
| `biricon-restore-linux-x86_64` | Linux, Intel/AMD 64 bit | everything: `server` (whole server), `list`, `restore`, `verify`, `key` … |
| `biricon-restore-linux-aarch64` | Linux, ARM 64 bit | as above |
| `biricon-restore-windows-x86_64.exe` | Windows x64 | the data only: `list`, `restore` (into a folder or an existing PostgreSQL), `verify`, `key` |

The program holds `bbackup`, the libraries for SFTP, SMB and zstd and – on
Linux – the script `restore_server.sh`. `biricon-restore server …` unpacks
the script into a private temporary folder (readable by the calling user
only), runs it and cleans up afterwards; the script then reads the repository
with the program itself and installs neither Python nor packages for that.
All switches are those of section 7.4. On Windows `server` says that it runs
only under Linux.

**Fetch and check.** The programs are on the release page of the module,
together with the file `SHA256SUMS`:

```
B=https://github.com/Alex0176/odoo-biricon-backup/releases/latest/download
wget "$B/biricon-restore-linux-$(uname -m)" "$B/SHA256SUMS"
sha256sum -c --ignore-missing SHA256SUMS        # must say "OK"
chmod +x biricon-restore-linux-$(uname -m)
./biricon-restore-linux-$(uname -m) selftest    # checks the cryptography of the program against the test vectors
```

On Windows (PowerShell): `curl.exe -fLO $B/biricon-restore-windows-x86_64.exe`,
then `Get-FileHash .\biricon-restore-windows-x86_64.exe -Algorithm SHA256`
and compare with `SHA256SUMS`. A checksum from the same source protects
against a damaged download; against a replaced file only the comparison with
a value you noted beforehand helps. The address is the system parameter
`biricon_backup.programm_url` (for a mirror of your own).

**Restore.**

```
./biricon-restore-linux-x86_64 server --ziel /mnt/backup/odoo --schluessel 'XXXXX-XXXXX-…' --dry-run
./biricon-restore-linux-x86_64 server --ziel /mnt/backup/odoo --schluessel 'XXXXX-XXXXX-…'
./biricon-restore-linux-x86_64 list   --ziel /mnt/backup/odoo
```

The **emergency kit** (`bbackup.pyz` + `restore_server.sh`) stays the way
that works without network access to the release page: it lies with you, not
on the Internet. Best keep both with your emergency documents.

The programs are built from the source by the workflow
`.github/workflows/build-restore.yml` (PyInstaller, fixed versions of Python
and of every package used directly). It checks every **finished** program
before it is published: version, self test, restore of a freshly created test
repository with the repository key, refusal of a wrong key, on Linux also
`server --dry-run` – also in containers of the four supported systems without
Python. The Linux programs need at least the C library of Ubuntu 22.04 (glibc
2.35). If `/tmp` is on a file system mounted `noexec`, set `TMPDIR` to
another folder.

If you start the Python entry point `packaging/biricon_restore.py` from the
source instead of the finished program, you need the package
`python3-cryptography`; the finished program brings it along.

### 7.6 The restore command at every snapshot

In an emergency nobody should have to collect switches. So **every snapshot**
shows the finished command for an empty Linux machine – two lines: fetch the
program, restore the server.

```
U="https://github.com/Alex0176/odoo-biricon-backup/releases/latest/download/biricon-restore-linux-$(uname -m)"; (wget -qO biricon-restore "$U" || curl -fsSLo biricon-restore "$U") && chmod +x biricon-restore
./biricon-restore server --ziel /mnt/backup/odoo --stand 20261205T010203Z-0a1b2c3d --repo-schluessel '<SCHLUESSEL>' --neutralisieren
```

* **At the snapshot** (form and – as a column you can show – list) and in the
  internal success notice of a run the command always carries the placeholder
  `<SCHLUESSEL>`.
* **Show Restore Command** – at the snapshot, at the repository and at the
  plan – opens an assistant with four versions: with the program (above),
  with the emergency kit (`./restore_server.sh …`), the data only with
  `python3 bbackup.pyz restore …`, and the data only on Windows. Each has a
  copy button. At the repository and at the plan the command restores the
  latest snapshot unless you choose one.
* **Show with Key** puts in the repository key (`--repo-schluessel`,
  section 7.2). **Print Emergency Sheet** opens a print view of one page: date,
  instance, repository, target, snapshot and the commands.
* The default is the **neutralised** copy (`--neutralisieren`). For the real
  emergency tick *Productive Restore* or replace the switch by `--produktiv`.

**What the command does not contain.** The password of an SFTP, FTP or SMB
target is never shown: the command says `--ziel-passwort '<ZIEL-KENNWORT>'`
(with a private key login `--sftp-schluessel-datei
'<DATEI-MIT-PRIVATEM-SCHLUESSEL>'`); the stored fingerprint of the SFTP
server is there as `--host-key`. For the Biricon Cloud the command names
server and repository, but `--code '<WIEDERHERSTELLUNGSCODE>'` for the
restore code: the customer portal issues the code when it is needed; it is
valid for a limited time and cannot be printed in advance. A local path must
be mounted at the same place on the new machine.

**Safety of the key.**

* Only administrators (group *Settings*) see the command **with** the key,
  and only after the deliberate step *Show with Key*.
* The key is read from the key file for that and **stored nowhere**: not in
  the database (the field is computed, the record of the assistant does not
  hold it), not in messages, notifications or the log; it never goes to the
  server of the Biricon Cloud. The print view is not cached and loads nothing
  from elsewhere.
* **Every time the key is shown, a note is left at the repository:** who,
  when, which snapshot – without the key.
* **Whoever has this command can read every backup of this repository.** Keep
  it like the recovery key: in a password manager or printed in a safe, away
  from the server. Do not send it by e-mail or chat.
* A secret given as an argument ends up in the history of the shell and is
  visible in the process list of the machine while the command runs: the
  script restarts itself without the secrets at once, but the program
  `biricon-restore` itself keeps its command line until it ends. On a fresh
  machine that only you work on this does not matter; otherwise put the key
  into a file (`--repo-schluessel-datei`, mode 0600) and delete it afterwards.

The recovery key and the passphrase stay valid besides: instead of
`--repo-schluessel` each of the commands also takes `--schluessel`.

## 8. Point-in-time backup (PITR through WAL)

> **Prerequisite:** the backup needs the `REPLICATION` privilege for the
> database user; recovery to a point in time runs on the command line.

A plan of the kind *Point-in-time* backs up the **whole PostgreSQL cluster**
(all databases of the server, not only Odoo's):

* **Base run:** `pg_basebackup` as a tar stream through a pipe straight into
  the chunker (nothing temporary on disk). The stream is cut along the files
  of the cluster, so unchanged table files deduplicate from base to base.
* **WAL run** (e.g. every 15 minutes): `pg_receivewal` fetches everything up
  to the current position through a replication slot; finished segments and
  the unfinished one are stored as chunks. Local segments are removed only
  after the snapshot is confirmed at the target.
* Every snapshot refers to the base backup **and** to all segments since its
  start – it is complete by itself. Everything is in the same repository
  format (encrypted, deduplicated, any target including the cloud). After
  *New Base Backup Every n days* (default 7) the segment list starts again.
* If a segment is missing in the sequence, the run fails and asks for a new
  base backup instead of storing a chain with a gap.
* **Retention:** because every snapshot is complete by itself, retention
  (also that of the Biricon Cloud) may remove older WAL snapshots: the newest
  snapshot of a base covers every moment since the end of that base. How far
  you can go back **before** the current base depends only on how long
  snapshots of the older bases are kept (choose the daily / weekly levels
  accordingly).

**Prerequisites** (button *Check Prerequisites* on the plan, or
`bbackup pitr check`): the database user needs the `REPLICATION` privilege
(`ALTER ROLE odoo REPLICATION;`) and a `replication` entry in `pg_hba.conf`;
`wal_level` at least `replica`, a free WAL sender and a free replication
slot; `pg_basebackup` and `pg_receivewal` on the Odoo server. If something is
missing the plan says exactly what, and a run ends cleanly with `rechte`
without writing anything. The plan needs a repository of its own.

> **Caution:** the replication slot keeps WAL on the database server until
> the backup has fetched it. If the WAL runs stop, `pg_wal` grows. Set
> `max_slot_wal_keep_size` as an upper bound, and remove the slot when you
> give the plan up: archive the plan, then *Remove Replication Slot* (or
> `bbackup pitr drop-slot --slot …`).

**Restoring to a point in time** – with the tool, into a **new** folder, on a
machine with the same PostgreSQL major version:

```
export BBACKUP_SCHLUESSEL='<recovery key or passphrase>'
python3 bbackup.pyz pitr restore --ziel /mnt/backup/pitr \
        --zeit 2026-12-05T14:30:00Z --zielordner /srv/pg-restored
pg_ctl -D /srv/pg-restored -o "-p 5433 -c listen_addresses=127.0.0.1" -w start
```

The tool unpacks the base backup, puts the segments next to it
(`<zielordner>.wal`), writes `restore_command` and `recovery_target_time`
and the next steps into `NEXT-STEPS.txt`. PostgreSQL replays the WAL up to
the time and then opens for writing. After that, dump the database you need
with `pg_dump` or switch the service over. Without `--zeit` everything up to
the end of the saved WAL is replayed. The time is UTC. The earliest possible
time is the end of the oldest base backup, the latest the end of the newest
WAL run. Base backups with additional tablespaces are not supported. On
Debian/Ubuntu `postgresql.conf` lives outside the data directory and must be
copied in before the start.

## 9. Verification and retention

### 9.1 Verification

After every run (plan setting): *all chunks present* or *content sample*
(default 2 % plus manifest and all indexes: download, decrypt, recompute the
name). Weekly, the scheduled action verifies the latest snapshot again.
*Verify Now* checks 100 %. A failed verification raises an activity and makes
the next run a full run.

`bbackup verify --schnell` checks the outer checksums only (no decryption).

### 9.2 Automatic restore test with a report

Automatic restore test with a report: a service of the Biricon Cloud. It is
booked in the order assistant and its reports are shown in the module, see
section 11.1. To check a restore yourself, restore a neutralised test copy
(section 7.1) or rebuild a whole server on a spare machine (section 7.4).

### 9.3 Retention

Retention (last / daily / weekly / monthly / yearly) can be switched on for
self-managed targets. Snapshots are removed first, then chunks no remaining
snapshot refers to – only chunks older than 24 h, so a running backup is
never hurt. In the Biricon Cloud the client cannot delete anything; there
the server applies the agreed retention.

## 10. Monitoring and notification

* **Dashboard.** *Backup → Dashboard* shows one card for each plan: the
  health, the time, duration and size of the last run, the deduplication
  rate, the success rate, the state of the 3-2-1 rule and the next scheduled
  run. If the restore test of the Biricon Cloud is booked, the three
  statements of the latest test and its restore time follow; *Report*
  downloads the signed PDF report, *Tests* opens the series of tests, *Runs*
  the runs of the plan.

![Dashboard: card of a plan with the last run, the three statements of the restore test and the buttons Report, Tests and Runs](img/dashboard-en.png)

* **Symbol in the title bar.** Next to the messages and the activities
  symbol there is a shield with the state of the backups: **Running**,
  **Being transferred** (with progress), **Being tested**, **OK** – or a red
  dot after a failure. A click opens the list of plans with their state; a
  click on a plan leads to the run or test behind it, after a failure
  straight to the run that failed. Only users with access to the backups see
  the symbol, and only once a plan has run.

![Symbol in the title bar in three states: being transferred, being tested, OK and tested](img/titelleiste-en.png)

* **Restore tests and reports.** *Backup → Restore Tests* lists every test
  of the Biricon Cloud with its result, the three statements, the end of the
  test, the restore time and the number of screenshots; *Report (PDF)* in
  the row downloads the report. Filters: passed, failed or missed, scheduled
  or running, with report; the graph view shows the restore time over time.
  The reports contain screenshots with business data, so only users who may
  manage backups can open them.

![List of the restore tests with result, the three statements, restore time and the report as PDF](img/wiederherstellungstests-en.png)

* **Put it into your own dashboard.** The dashboard, the list and the graph
  of the restore tests and the graph of the runs can be added to
  *Dashboards → My Dashboard* of Odoo: open the view, choose the filters,
  then *Favorites → Add to my dashboard* in the menu next to the search
  field. This needs the Odoo app *Dashboards* (`board`); the module itself
  does not depend on it.
* **Notify.** On the plan you enter under *Notify* the users who receive
  notices. Notices are internal activities and notes on the plan; the module
  never writes to your customers.
* **Alarms.** There is a notice when a run fails (*Backup failed*, with
  target and error code), when the verification finds errors and when a
  backup is **overdue**, i.e. no successful
  run for longer than the number of hours set on the plan. A run that gave
  way on purpose (load, module update, restart) is repeated first and only
  reports after the repeats.
* **Success notice.** If you wish, every successful round posts a short note
  with size, newly stored amount and targets; it can be switched off.
* **Monitoring by Biricon.** Runs to the Biricon Cloud are reported to the
  Biricon monitoring (numbers, codes and times – never file names, paths
  below the filestore or contents). For other targets this is a separate
  service (on request) and needs the tick *Report to Biricon*.

## 11. Biricon Cloud

The Biricon Cloud is a backup target operated by Biricon: storage in its
data centre in **Brunn am Gebirge, Austria**. The
backups are stored in Austria and **do not leave Europe**; they are
encrypted on your server before they leave it, the storage only ever
receives encrypted chunks. You order directly in the module – no second
tool, no second account; conditions on request or in the order assistant.
On request, and only with your explicit consent, Biricon additionally tests
the backups by restoring them in a sealed-off test environment in Austria
(section 11.1).

*Backup → Biricon Cloud → Register / Order*:

1. **Register** – sends the public key of this instance, company name, Odoo
   version and your e-mail address. Nothing of your database.
2. **Link** – open the pairing link, log in to the portal, confirm.
3. **Order** – the assistant shows the offer of the server and guides you
   through the order. *Refresh Status* asks the server for the state of the
   activation.

**Only then** create a target of type *Biricon Cloud* and set up a
repository (section 4). A repository needs a registered instance with a
package; if something is missing, the assistant says which step is open. The
server only ever sees encrypted chunks, the list of chunk names of each
snapshot, sizes and times. It confirms each snapshot with a signed receipt.
The module cannot delete anything in the cloud.

Emergency without the old server: a restore code from the customer portal
plus your recovery key (`--code`). Biricon alone cannot read anything.

The server address is the system parameter `biricon_backup.cloud_url`
(only `https://`).

What the module uses when the server offers it (it asks for the capabilities
and otherwise works as before):

* **Batch upload:** chunks below 1 MiB travel bundled in one request instead
  of one by one; a refused batch is delivered one by one.
* **Own address of the data plane:** if the server names an upload service,
  data goes there, control stays with the main address.
* **Bandwidth profile of the server:** is obeyed (the smaller limit applies).
* **Immutability:** the repository shows for how many days a snapshot cannot
  be deleted on the server and until when the newest one is protected; every
  snapshot shows its own date.
* **Second site:** the repository shows whether there is one, when it was
  last synchronised and how many snapshots are still missing there. A restore
  can read from it (section 7.3).

The display is refreshed with *Read Snapshot List* on the repository.

### 11.1 Extra of the Biricon Cloud: restore test after the backup

An extra that runs **at the provider only**: after a backup a sealed-off
test environment fetches the snapshot, restores it completely, starts Odoo
neutralised, checks the result and delivers a PDF report. The module itself
runs no such tests and does not offer them for other targets; it books the
extra, deposits the key and shows the reports. Scope and conditions come
from the server and are shown in the order assistant.

The test runs after the backup in a sealed-off test environment in Austria.
The target system of the test follows the operating system of the backed-up
instance. The signed report with screenshots comes back into the module.

**Without this option the provider cannot read your data** – that does not
change. With it you explicitly allow backups to be restored in the test
environment of the provider for testing; the report contains screenshots
with business data. The consent can be revoked.

1. **Book.** In the order assistant (*Backup → Biricon Cloud*) tick the
   option under *Extra: restore test after the backup*, read the consent of
   the provider and confirm it. If the chosen package does not include the
   test, also choose a test option.
2. **Deposit the key.** On the repository, *Deposit Key for the Restore
   Test*: enter the recovery key and confirm the consent. The module checks
   that it is the key of this repository and **seals it on your server** for
   the public key of the test environment before it is sent. The cloud
   server and its storage cannot open the seal; the key is not stored in
   the database and appears in no log. Without a deposited key no test takes
   place.
3. **Revoke.** *Revoke Key for the Restore Test* on the repository deletes
   the seal on the server at once.
4. **Reports.** While the result of a test is still to come after a backup,
   the module asks every five minutes, otherwise with the hourly sync (or
   *Refresh Status*). All tests with their reports are listed under
   *Backup → Restore Tests*. The repository and the dashboard show three statements with status and evidence – **backup worked**,
   **backup was tested**, **backup is current** –, the start and end of the
   test, the restore time and the total duration; below them the PDF report
   and the list of all tests. The restore time was measured in the test
   environment; other hardware differs. The module verifies the signature of
   the server over every report and shows the result (*Proof*). A failed
   test raises the same internal alarm as a failed run. Only users who may
   manage backups see the reports.

### 11.2 Module updates from the backup centre

Instances often cannot reach the Git repository. The backup centre can
therefore distribute signed module archives, **only for modules the centre
has explicitly assigned to your instance** (default: none). The module fetches
them, checks them and puts them aside. **Nothing is ever installed by itself:**
no auto-update, no `-u`, no restart by the module.

* **Switch on:** *Backup > Module Updates > Switch On/Off* (parameter
  `biricon_backup.modul_updates`, default `aus` = off). Only when it is `an` (on)
  and the instance is linked does a daily job read the list (*Check Now*
  works at any time).
* **Data economy:** only the names and versions of the installed Biricon
  modules from a fixed list are sent (as part of the plan report) - no other
  modules, no data. An assigned module that is not installed yet appears as a
  *New Installation*.
* **Download and Check** (administrators only, never from a job): SHA-256,
  Ed25519 signature against the release key built into the module, and archive
  rules (exactly one folder `<module>/`, no `..`, no absolute paths, no links
  or device files, size limits, manifest version). On any deviation nothing is
  unpacked. As long as no release key is built in, the module refuses every
  archive.
* On success the folder lies under
  `<data_dir>/bb_module_neu/<module>-<version>/<module>/`, never in an addons
  path. A dialog shows the steps as copyable text: backup, replace the folder,
  `odoo-bin ... --workers=0 -u <module>` (`-i` for a new installation, with the
  dependencies of the manifest; missing ones are clearly marked) first on a
  copy, then productive, restart by you.
* **Optionally** `biricon_backup.modul_zielordner` (must be an addons path)
  enables *Place Folder*: after a second confirmation with a difference
  summary the old folder is set aside as `<module>.vorher-<version>` (its
  manifest becomes `__manifest__.py.vorher` so that Odoo does not see a second
  module) and the new folder is put in place. No `-u`, no restart. The status
  becomes *Installed* only when the version in the database matches after your
  `-u`.
* A line "N module updates available" appears in the menu of the title bar
  symbol (administrators only, no extra request); no popup, no mail.

## 12. Supported environments

| Area | Supported |
|---|---|
| Odoo | 19, Community and Enterprise, on your own Linux server |
| Operating system | Debian 12 and 13, Ubuntu 22.04 and 24.04 |
| PostgreSQL | 17 and 18 |
| Python | 3.10 or newer |
| Backup targets | local path, mounted NFS/SMB share, FTP/FTPS, SFTP, SMB direct, Biricon Cloud |
| Server rebuild (`restore_server.sh`, `biricon-restore server`) | empty machine with Debian 12, Debian 13, Ubuntu 22.04 or Ubuntu 24.04 |
| Program `biricon-restore` | Linux x86_64 and aarch64 (whole server and data), Windows x64 (data) |

With Odoo Enterprise the whole code is backed up as well (section 2.8). For
reading backups on a Windows computer there is the program
`biricon-restore-windows-x86_64.exe` (section 7.5).

## 13. Frequently asked questions

**Does Odoo stay usable during the backup?**
Yes. The backup runs as its own process at lowest priority, holds only
reading locks and pauses under load. In our load measurement the median
response times were at most 7 % longer (section 17); in the operation of
five instances of up to 7.5 GB they stay in the usual range during the runs.

**What happens if a module update starts during the backup?**
The backup does not start at all while an update is pending. If a structure
change waits longer than 20 seconds during the dump, the backup stops its
dump and tries again 15 minutes later. Better: use *Suspend for 2 Hours*
before a planned update.

**Can Biricon or the operator of the target read my data?**
No. Encryption happens on your server; the keys never leave it unencrypted.
The target sees encrypted chunks, their sizes and times.

**What if I lose the recovery key?**
As long as the key file is on the server, backup and restore keep working.
If the server is lost as well and there is neither a recovery key nor a
passphrase, the backups cannot be read any more – by anybody.

**Do I need the Biricon Cloud?**
No. The module works completely with your own targets. The cloud is one more
target, for example for the off-site copy.

**How much space does the backup need at the target?**
That depends on how much your data changes. In a measurement 947 MB became 217 MB
at the target; a difference run after 500 inserted rows stored 4 of 436
chunks anew. On the Odoo server itself a run needs no space for a temporary
dump.

**Can I get back a single table or a single record?**
Not directly from the user interface. Restore a test copy and take the data
from there; on the command line `pg_restore -t` fetches single tables from
the stream.

**How do I restore when the server is gone completely?**
With access to the target and the recovery key. The script
`restore_server.sh` from the emergency kit or the program `biricon-restore`
rebuilds environment, Odoo, addons, database and filestore on an empty
machine with Debian or Ubuntu and checks the result (section 7.4 and
section 7.5). Odoo shows the finished command at every snapshot
(section 7.6). `bbackup.pyz` fetches the data only (section 7.2).

**Does a restore overwrite my running database?**
No. From Odoo, a restore always creates a new database. Only the command
line tool can replace a database with `--ersetzen` while Odoo is stopped,
and it renames the old one instead of dropping it.

**On which systems does the module run?**
On Odoo 19 on your own Linux server, with Community and Enterprise
(section 12). It needs an installation into which you can install your own
modules.

**Does the module replace a backup of the whole server?**
No. It backs up the Odoo instance (database, filestore, addons,
configuration), not the operating system, other services or other
databases. The one exception is the point-in-time backup: it covers the
whole PostgreSQL cluster.

## 14. Figures from operation

* **Backup.** The module backs up five Odoo 19 instances of 0.5 to 7.5 GB.
  The first full run takes 2 to 8 minutes. Follow-up runs store new chunks
  only and transfer a few MB. The response times of the instances stay in
  the usual range during the runs.
* **Restore.** Into a new database, as a neutralised test copy and to the
  state of a date; with the recovery key as well as with the repository key
  of the instance.
* **Server rebuild.** With `restore_server.sh` on empty machines with Debian
  12, Debian 13, Ubuntu 22.04 and Ubuntu 24.04: each run without errors,
  Odoo starts, all final checks passed. A demo instance with 113 modules:
  5½ minutes on its own, 7½ to 9½ minutes with six runs at the same time
  (phases in section 7.4).
* **Restore test of the Biricon Cloud.** In operation: test after the backup
  in a sealed-off test environment in Austria, signed report with
  screenshots back into the module, with the three statements and the times
  of the test (section 11.1).
* **Memory need of the run.** It grows with the number of chunks and
  attachments (about 100 bytes per chunk, 250 bytes per attachment);
  measured memory peaks are in section 17.

## 15. Command line

The tool works without Odoo. In the source it is
`biricon_backup/cli/bbackup.py`, in the emergency kit `bbackup.pyz`.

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

Targets: `/absolute/path`, `sftp://user@host/path`, `ftps://user@host/path`,
`ftp://…` (no TLS), `smb://user@host/share/path`, `cloud:https://server`;
the password of the target comes from `BBACKUP_ZIEL_GEHEIMNIS`. `prune`
deletes only with `--ausfuehren`. The database connection comes from
`PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD`.

The same tool exists as a finished program without Python (`biricon-restore`,
section 7.5): `biricon-restore list …`, `biricon-restore restore …` and so on
with the same switches, plus `biricon-restore server …` (whole server, Linux
only) and `biricon-restore selftest`. Every reading command takes the key as
recovery key or passphrase (`BBACKUP_SCHLUESSEL`) or as repository key
(`--repo-schluessel`, `--repo-schluessel-datei`, `BBACKUP_REPO_SCHLUESSEL`).
`--version` names the version.

## 16. System parameters and tests

System parameters (`biricon_backup.*`):

| Parameter | Default | Meaning |
|---|---|---|
| `cloud_url` | `https://www.biricon.eu` | default server address |
| `upload_threads` | `2` | parallel uploads |
| `ddl_wartezeit_s` | `20` | how long a structure change may wait before the dump gives way |
| `max_pause_min` | `20` | total pause under load before the run aborts |
| `pruef_stichprobe_prozent` | `2` | default sample of the verification |
| `systemd_run` | `auto` | `0` = never use `systemd-run` |
| `modul_updates` | `aus` | `an` = read the module list of the centre daily (section 11.2); `modul_zielordner`: addons path for *Place Folder* |
| `arbeitsverzeichnis` | – | working folder for index files (default below the state folder) |
| `reserve_prozent`, `reserve_mb` | `10`, `2048` | a local target with less free space aborts the run |
| `neutralisiert` | `0` | `1` on neutralised copies: no backup, no cloud calls |
| `stapel_mb` | `24` | at most this much plain text waits for the existence check |
| `programm_url` | `https://github.com/Alex0176/odoo-biricon-backup/releases/latest/download` | the restore command fetches the programs `biricon-restore` from there (sections 7.5 and 7.6); no slash at the end |

Tests:

```
python -m unittest discover -s biricon_backup/tests -p 'test_lib_*.py'   # without Odoo
odoo-bin -d <fresh db> -i biricon_backup --test-enable --test-tags /biricon_backup
```

The tests need no access to a foreign server. `test_lib_pitr.py` creates its
own PostgreSQL cluster with `initdb` in a temporary folder (own port,
127.0.0.1 only) and is skipped when the server programs are missing.

## 17. Measurements

Measured with PostgreSQL 18 on a server that ran other services at the same
time. The figures are a guide; your times depend on the amount of data, the
hardware and the target. Figures from operation are in section 14, the
duration of a server rebuild in section 7.4.

### 17.1 Response times of the instance during a backup

Measured with `tools/abnahme_last.py` (every second: login page, a list view
through RPC, home page) on an Odoo 19 instance (threaded server, 28 modules)
with a database of **818 MB** (dump stream 520 MB) and a filestore of
**427 MB** in 4,015 files; meanwhile `pgbench` wrote into the same database
with 2 clients and 15 transactions per second.

| | without backup | full run (87 s) |
|---|---|---|
| Login page: median / 95 % | 8 ms / 9 ms | −1 % / ×1.13 |
| List view (RPC): median / 95 % | 8 ms / 11 ms | +5 % / ×0.97 |
| Home page: median / 95 % | 26 ms / 32 ms | +7 % / ×1.03 |
| slowest single request | 0.31 s | 0.14 s |
| worker timeouts / OOM in the Odoo log | 0 | 0 |
| Odoo transactions older than 5 s (sampled every 5 s) | 0 of 17 | 0 of 17 |
| peak memory of the run including child processes | – | 183 MiB |
| priority (run and children `pg_dump`/`pg_restore`/Odoo) | – | nice 19, I/O idle |

In addition: 947 MB logical became 217 MB at the target (4,438 chunks); the
database snapshot was open for 17 to 28 s; the scheduled action that starts
the run and reads its status took 0.01 s on average and 0.74 s at most.

### 17.2 Further measurements

| What | Result |
|---|---|
| Database 164 MB (stream 137 MB) + filestore 60 MB, full run | 14 s, 13 MB/s at `nice 19`, peak memory of run and `pg_dump` together 94 MiB |
| Database 320 MB (stream 275 MB), full run | 24 s, peak memory 92 MiB – no growth with size |
| The same database after 500 inserted rows, difference run | 4 of 436 chunks new, 99.1 % deduplicated, 4.6 s |
| Temporary disk space during the run | 0 bytes (no temporary dump) |
| Upload limit 2 MiB/s | 1.875 MiB/s on average over 48 s (−6 %) |
| `ALTER TABLE … ADD COLUMN` during the dump, default 20 s | done after 22.4 s; the run ended with `ddl_wartet`, no database session was left behind |
| Odoo database with base + mail (59 MB): full / difference | 9.9 MB stored / 4 of 127 chunks new |
| Start of a run from Odoo (button or scheduled action) | 0.03 s |

## 18. Licence and contact

Biricon Backup is free software under the AGPL-3.0-or-later.
© Biricon IT Services GmbH. Source code, bug reports and suggestions:
[github.com/Alex0176/odoo-biricon-backup](https://github.com/Alex0176/odoo-biricon-backup).
Product page and online manual:
[www.biricon.eu/odoo-backup](https://www.biricon.eu/odoo-backup).

Odoo is a trademark of Odoo S.A. Biricon Backup is a product of Biricon IT
Services GmbH, not a product of Odoo S.A., and is neither supported nor
endorsed by Odoo S.A.
