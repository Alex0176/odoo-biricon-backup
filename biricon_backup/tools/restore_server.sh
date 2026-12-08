#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# restore_server.sh - bring a whole Odoo server back from a Biricon Backup
# snapshot onto an EMPTY Debian 12/13 or Ubuntu 22.04/24.04 machine.
#
# It installs what the machine needs to run (PostgreSQL in the major version
# of the dump, Python, build dependencies, wkhtmltopdf, fonts), creates the
# system user, fetches the Odoo core at the commit that was running, restores
# ALL addons from the files of the backup to their original paths, rebuilds
# the virtual environment with the package versions of the source, restores
# configuration, service unit, database and filestore, starts the service and
# checks the result.  Everything it does is driven by the environment manifest
# inside the snapshot; nothing about a particular host is built in.
#
# Run as root, next to bbackup.pyz (both are in the emergency kit):
#
#   ./restore_server.sh --ziel /mnt/backup/repo --schluessel 'XXXXX-...'
#   ./restore_server.sh --server https://backup.example.com --code 'ABCD-...' \
#                       --schluessel 'XXXXX-...' --ja
#   ./restore_server.sh --ziel sftp://user@host/path --host-key SHA256:... \
#                       --ziel-passwort-datei /root/pw --schluessel-datei /root/key --dry-run
#
# The copy is NEUTRALISED by default (no mail, crons off, payment providers
# off).  For the real emergency use --produktiv.  See --help and the manual.
#
# Try-out without root: RESTORE_ROOT=/some/prefix makes the script write all
# files below that prefix and only log system commands (apt, systemctl, ...).
#
# For programs that call this script:
#   --stand NAME           restore exactly this snapshot (default: the latest)
#   --token TOKEN          Biricon Cloud: a read token that was issued already,
#                          with --server URL and --repo ID (instead of --code)
#   --ergebnis-datei FILE  write the values of the final check as JSON (modules,
#                          tables, row counts, websites, URL and port of the
#                          restored instance, database name, paths)
#   stdout carries one line "BB-PHASE <name>" at the start of every phase:
#     umgebung, daten_holen, datenbank, filestore, odoo_start, pruefung, fertig
#   Exit codes: 0 ok | 3 key or passphrase wrong or not of this repository |
#     4 snapshot not found | 5 final check not passed | 64 unknown option |
#     anything else: an error of the environment (see the log).
#   In neutralised mode the service keeps running after the script ends.

set -Eeuo pipefail
umask 077

VERSION="19.0.2.3.0"
SELBST="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WURZEL="${RESTORE_ROOT:-}"
TESTMODUS=0
[ -n "$WURZEL" ] && TESTMODUS=1

# ---------------------------------------------------------------- options

ZIEL="" REPO="" HOST_KEY="" STANDORT="" SNAPSHOT="" DATUM="" DB_NEU=""
MODUS="neutral" TROCKEN=0 JA=0 FORCE=0 PAKETE_WIE_VORHER=0 OHNE_START=0
NGINX=0 DOMAIN="" TLS_EMAIL="" PROTOKOLL="" ARBEIT="" BBACKUP="" WK_SHA256=""
SCHLUESSEL_DATEI="" ZIEL_PASSWORT_DATEI="" SFTP_SCHLUESSEL=0 ERGEBNIS_DATEI=""
REPO_SCHLUESSEL_DATEI=""
SETZE=()
GEHEIM_IN_ARGV=0

hilfe() {
    cat <<'EOF'
restore_server.sh - restore a whole Odoo server from a Biricon Backup snapshot

Where the backup is:
  --ziel TARGET            /absolute/path | sftp://user@host[:port]/path |
                           ftps://user@host/path | ftp://... | smb://user@host/share/path |
                           cloud:https://server
  --server URL             Biricon Cloud: same as --ziel cloud:URL
  --code CODE              Biricon Cloud: restore code from the customer portal
  --token TOKEN            Biricon Cloud: a read token issued already (needs --repo)
  --repo ID                repository id (cloud, if the code covers several)
  --host-key FINGERPRINT   pinned SFTP host key (SHA256:...)
  --ziel-passwort PW       password of the target (SFTP, FTP, SMB)
  --ziel-passwort-datei F  ... read from a file (mode 0600)
  --sftp-schluessel-datei F  private key for SFTP instead of a password
  --standort zweit         cloud: read from the second site

The key of the repository (one of them; asked for if none is given):
  --schluessel KEY         recovery key
  --passphrase TEXT        passphrase of the repository
  --schluessel-datei F     file holding the recovery key or passphrase (0600)
  --repo-schluessel HEX    the repository key itself, as it stands in the key file of the
                           instance (64 hexadecimal characters)
  --repo-schluessel-datei F  ... read from a file (a copy of the key file, 0600)

Which state:
  --snapshot NAME, --stand NAME   this snapshot (default: the latest)
  --datum YYYY-MM-DD       youngest state at or before this day
  --db NAME                name of the restored database (default: as in the backup)
  --setze NAME=VALUE       override what the snapshot says (repeatable): benutzer, gruppe, home,
                           kern_pfad, kern_remote, kern_commit, venv, konfig_pfad, data_dir,
                           dienst, http_port, logfile

Mode:
  --neutralisieren         neutralised copy: no mail, crons off, payment providers off (DEFAULT)
  --produktiv              the real thing: nothing is switched off
  --dry-run                show the plan and every step, change nothing
  --ja, --yes              answer every confirmation with yes
  --force                  go on although an Odoo or the database already exists
                           (an existing database is renamed, never dropped)
  --ohne-start             do not start the service at the end
  --pakete-wie-vorher      also install the system packages that were installed by hand
                           on the source (as far as this distribution has them)

Optional:
  --nginx --domain NAME    simple nginx reverse proxy for Odoo
  --tls-email ADDRESS      with --nginx: certificate by certbot, if the domain points here
  --wkhtmltopdf-sha256 H   refuse the downloaded wkhtmltopdf package unless it has this checksum
  --ergebnis-datei FILE    write the result of the final check as JSON
  --protokoll FILE         log file (default /var/log/biricon-restore-<time>.log)
  --arbeit DIR             working folder (default /var/lib/biricon-restore)
  --bbackup FILE           bbackup.pyz (default: next to this script)
                           (environment BBACKUP_BEFEHL: another command that runs bbackup,
                           split at blanks; set by the program biricon-restore)

Exit codes: 0 ok, 3 key or passphrase wrong, 4 snapshot not found, 5 final check not
passed, 64 unknown option, anything else: an error of the environment. The line
"BB-PHASE <name>" on stdout marks the start of every phase.

Secrets given as arguments are taken out of the process list at once (the script
restarts itself without them) and never written to the log.  They still end up in
the history of your shell: start the command with a space or remove the line with
"history -d" afterwards - or use the --...-datei options or let the script ask.
EOF
}

geheim() {      # geheim NAME VALUE: move a secret from argv into the environment
    export "$1=$2"
    GEHEIM_IN_ARGV=1
}

SAUBER=()
while [ $# -gt 0 ]; do
    case "$1" in
        --schluessel|--passphrase) geheim BBACKUP_SCHLUESSEL "${2:?$1 needs a value}"; shift 2; continue ;;
        --schluessel=*|--passphrase=*) geheim BBACKUP_SCHLUESSEL "${1#*=}"; shift; continue ;;
        --repo-schluessel) geheim BBACKUP_REPO_SCHLUESSEL "${2:?$1 needs a value}"; shift 2; continue ;;
        --repo-schluessel=*) geheim BBACKUP_REPO_SCHLUESSEL "${1#*=}"; shift; continue ;;
        --code) geheim BBACKUP_CODE "${2:?--code needs a value}"; shift 2; continue ;;
        --code=*) geheim BBACKUP_CODE "${1#*=}"; shift; continue ;;
        --token) geheim BBACKUP_TOKEN "${2:?--token needs a value}"; shift 2; continue ;;
        --token=*) geheim BBACKUP_TOKEN "${1#*=}"; shift; continue ;;
        --ziel-passwort) geheim BBACKUP_ZIEL_GEHEIMNIS "${2:?--ziel-passwort needs a value}"; shift 2; continue ;;
        --ziel-passwort=*) geheim BBACKUP_ZIEL_GEHEIMNIS "${1#*=}"; shift; continue ;;
    esac
    SAUBER+=("$1")
    case "$1" in
        --ziel) ZIEL="${2:?}"; SAUBER+=("$2"); shift ;;
        --server) ZIEL="cloud:${2:?}"; SAUBER+=("$2"); shift ;;
        --repo) REPO="${2:?}"; SAUBER+=("$2"); shift ;;
        --host-key) HOST_KEY="${2:?}"; SAUBER+=("$2"); shift ;;
        --standort) STANDORT="${2:?}"; SAUBER+=("$2"); shift ;;
        --ziel-passwort-datei) ZIEL_PASSWORT_DATEI="${2:?}"; SAUBER+=("$2"); shift ;;
        --sftp-schluessel-datei) ZIEL_PASSWORT_DATEI="${2:?}"; SFTP_SCHLUESSEL=1; SAUBER+=("$2"); shift ;;
        --schluessel-datei) SCHLUESSEL_DATEI="${2:?}"; SAUBER+=("$2"); shift ;;
        --repo-schluessel-datei) REPO_SCHLUESSEL_DATEI="${2:?}"; SAUBER+=("$2"); shift ;;
        --snapshot|--stand) SNAPSHOT="${2:?}"; SAUBER+=("$2"); shift ;;
        --ergebnis-datei) ERGEBNIS_DATEI="${2:?}"; SAUBER+=("$2"); shift ;;
        --datum) DATUM="${2:?}"; SAUBER+=("$2"); shift ;;
        --db) DB_NEU="${2:?}"; SAUBER+=("$2"); shift ;;
        --setze) SETZE+=("${2:?}"); SAUBER+=("$2"); shift ;;
        --neutralisieren) MODUS="neutral" ;;
        --produktiv) MODUS="produktiv" ;;
        --dry-run) TROCKEN=1 ;;
        --ja|--yes|-y) JA=1 ;;
        --force) FORCE=1 ;;
        --ohne-start) OHNE_START=1 ;;
        --pakete-wie-vorher) PAKETE_WIE_VORHER=1 ;;
        --nginx) NGINX=1 ;;
        --domain) DOMAIN="${2:?}"; SAUBER+=("$2"); shift ;;
        --tls-email) TLS_EMAIL="${2:?}"; SAUBER+=("$2"); shift ;;
        --wkhtmltopdf-sha256) WK_SHA256="${2:?}"; SAUBER+=("$2"); shift ;;
        --protokoll) PROTOKOLL="${2:?}"; SAUBER+=("$2"); shift ;;
        --arbeit) ARBEIT="${2:?}"; SAUBER+=("$2"); shift ;;
        --bbackup) BBACKUP="${2:?}"; SAUBER+=("$2"); shift ;;
        -h|--help) hilfe; exit 0 ;;
        --version) echo "restore_server.sh $VERSION"; exit 0 ;;
        *) echo "restore_server.sh: unknown option: $1 (see --help)" >&2; exit 64 ;;
    esac
    shift
done

# Secrets were given as arguments: start again without them, so that they are no
# longer visible in the process list (the environment is readable by root only).
if [ "$GEHEIM_IN_ARGV" = 1 ] && [ -z "${RESTORE_NEUSTART:-}" ]; then
    export RESTORE_NEUSTART=1
    exec "$BASH" "${BASH_SOURCE[0]}" ${SAUBER[@]+"${SAUBER[@]}"}
fi
unset RESTORE_NEUSTART

# ---------------------------------------------------------------- basics

unter() { printf '%s%s' "$WURZEL" "$1"; }      # a system path, below the prefix in try-out mode

ZEIT="$(date -u +%Y%m%d-%H%M%SZ)"
if [ "$TROCKEN" = 1 ] && [ "$TESTMODUS" = 0 ] && [ "$(id -u)" != 0 ]; then
    # a dry run without root keeps its plan and log away from the system folders
    [ -n "$ARBEIT" ] || ARBEIT="${TMPDIR:-/tmp}/biricon-restore-$(id -u)"
    [ -n "$PROTOKOLL" ] || PROTOKOLL="$ARBEIT/dry-run-$ZEIT.log"
fi
[ -n "$ARBEIT" ] || ARBEIT="$(unter /var/lib/biricon-restore)"
[ -n "$PROTOKOLL" ] || PROTOKOLL="$(unter "/var/log/biricon-restore-$ZEIT.log")"
mkdir -p "$ARBEIT" "$(dirname "$PROTOKOLL")"
chmod 700 "$ARBEIT"
: >>"$PROTOKOLL"
chmod 600 "$PROTOKOLL"
BERICHT="$ARBEIT/bericht-$ZEIT.txt"
HINWEISE=()
SCHRITT_NR=0

# times always in UTC: step 7 sets the time zone of the source, local times would jump
log()     { printf '%s %s\n' "$(date -u +%H:%M:%SZ)" "$*" | tee -a "$PROTOKOLL"; }
warnung() { log "WARNING: $*"; HINWEISE+=("$*"); }
hinweis() { HINWEISE+=("$*"); }
ende()    { log "ABORT: $*"; log "log file: $PROTOKOLL"; exit 1; }
schritt() { SCHRITT_NR=$((SCHRITT_NR + 1)); log ""; log "== step $SCHRITT_NR: $*"; }
phase()   { echo "BB-PHASE $1"; echo "BB-PHASE $1" >>"$PROTOKOLL"; }

trap 'log "ABORT: command failed in line $LINENO (see $PROTOKOLL)"' ERR

# tu: a command that changes the system. Only logged in a dry run and in try-out mode.
tu() {
    if [ "$TROCKEN" = 1 ]; then log "   would run: $*"; return 0; fi
    if [ "$TESTMODUS" = 1 ]; then log "   try-out, not run: $*"; return 0; fi
    log "   run: $*"
    "$@" >>"$PROTOKOLL" 2>&1
}

# schreibe FILE MODE: write stdin to a (prefixed) system file. Only logged in a dry run.
schreibe() {
    local datei
    datei="$(unter "$1")"
    if [ "$TROCKEN" = 1 ]; then log "   would write: $1"; cat >/dev/null; return 0; fi
    log "   write: $datei"
    mkdir -p "$(dirname "$datei")"
    cat >"$datei"
    chmod "$2" "$datei"
}

frage() {       # frage TEXT: confirmation before a step that changes or destroys something
    [ "$TROCKEN" = 1 ] && return 0
    if [ "$JA" = 1 ]; then log "   confirmed by --ja: $1"; return 0; fi
    if [ ! -t 0 ]; then ende "confirmation needed ($1) but there is no terminal; use --ja"; fi
    local antwort
    read -r -p "$1 [y/N] " antwort
    case "$antwort" in y|Y|yes|j|J|ja) log "   confirmed: $1" ;; *) ende "not confirmed: $1" ;; esac
}

fertig()     { [ "$TROCKEN" = 1 ] || : >"$ARBEIT/schritt.$1"; }
# Folders and restored files of the instance are created with umask 022: under the umask
# 077 of this script a parent folder that does not exist yet (e.g. /etc/odoo for the
# configuration, /srv/odoo for a data_dir /srv/odoo/data) would become root 0700 and the
# service user could not reach what is below it. Secrets get their modes explicitly.
ordner() { (umask 022; mkdir -p "$@"); }
ist_fertig() { [ -e "$ARBEIT/schritt.$1" ]; }

log "restore_server.sh $VERSION - mode: $MODUS$([ "$TROCKEN" = 1 ] && echo ', DRY RUN')$([ "$TESTMODUS" = 1 ] && echo ", TRY-OUT below $WURZEL")"
log "log file: $PROTOKOLL"

if [ "$TESTMODUS" = 0 ] && [ "$TROCKEN" = 0 ] && [ "$(id -u)" != 0 ]; then
    ende "run this script as root (or with --dry-run to see the plan)"
fi
[ -n "$ZIEL" ] || ende "where is the backup? give --ziel or --server (see --help)"
if [ "$NGINX" = 1 ] && [ -z "$DOMAIN" ]; then ende "--nginx needs --domain"; fi

# ---------------------------------------------------------------- operating system

OS_DATEI="${RESTORE_OS_RELEASE:-/etc/os-release}"
OS_ID="" OS_VERSION="" OS_CODENAME=""
if [ -r "$OS_DATEI" ]; then
    OS_ID="$(. "$OS_DATEI"; echo "${ID:-}")"
    OS_VERSION="$(. "$OS_DATEI"; echo "${VERSION_ID:-}")"
    OS_CODENAME="$(. "$OS_DATEI"; echo "${VERSION_CODENAME:-}")"
fi
ARCH="$(dpkg --print-architecture 2>/dev/null || uname -m)"
log "this machine: ${OS_ID:-?} ${OS_VERSION:-?} (${OS_CODENAME:-?}), $ARCH"
case "$OS_ID:$OS_VERSION" in
    debian:12|debian:13|ubuntu:22.04|ubuntu:24.04) ;;
    *) warnung "this script is written for Debian 12/13 and Ubuntu 22.04/24.04; ${OS_ID:-?} ${OS_VERSION:-?} is untested"
       frage "Go on with an untested distribution?" ;;
esac

export DEBIAN_FRONTEND=noninteractive
APT_AKTUELL=0
apt_installieren() {
    [ $# -gt 0 ] || return 0
    if [ "$APT_AKTUELL" = 0 ]; then tu apt-get update; APT_AKTUELL=1; fi
    tu apt-get install -y --no-install-recommends "$@"
}
apt_hat() {      # a fresh machine may have empty package lists: read them first
    if [ "$APT_AKTUELL" = 0 ]; then tu apt-get update; APT_AKTUELL=1; fi
    apt-cache show "$1" >/dev/null 2>&1
}

# ---------------------------------------------------------------- keys and the tool

if [ -n "$SCHLUESSEL_DATEI" ]; then
    [ -r "$SCHLUESSEL_DATEI" ] || ende "cannot read $SCHLUESSEL_DATEI"
    BBACKUP_SCHLUESSEL="$(head -n 1 "$SCHLUESSEL_DATEI")"
    export BBACKUP_SCHLUESSEL
fi
if [ -n "$ZIEL_PASSWORT_DATEI" ]; then
    [ -r "$ZIEL_PASSWORT_DATEI" ] || ende "cannot read $ZIEL_PASSWORT_DATEI"
    BBACKUP_ZIEL_GEHEIMNIS="$(cat "$ZIEL_PASSWORT_DATEI")"
    export BBACKUP_ZIEL_GEHEIMNIS
fi
if [ -n "$REPO_SCHLUESSEL_DATEI" ]; then
    [ -r "$REPO_SCHLUESSEL_DATEI" ] || ende "cannot read $REPO_SCHLUESSEL_DATEI"
    BBACKUP_REPO_SCHLUESSEL="$(head -n 1 "$REPO_SCHLUESSEL_DATEI")"
    export BBACKUP_REPO_SCHLUESSEL
fi
if [ -z "${BBACKUP_SCHLUESSEL:-}" ] && [ -z "${BBACKUP_REPO_SCHLUESSEL:-}" ]; then
    [ -t 0 ] || ende "no key: give --schluessel, --passphrase, --schluessel-datei or --repo-schluessel"
    read -r -s -p "Recovery key or passphrase of the repository: " BBACKUP_SCHLUESSEL
    echo
    export BBACKUP_SCHLUESSEL
fi
case "$ZIEL" in
    cloud:*) if [ -n "${BBACKUP_TOKEN:-}" ]; then
                 [ -n "$REPO" ] || ende "--token needs --repo (the repository the token was issued for)"
             elif [ -z "${BBACKUP_CODE:-}" ]; then
                 [ -t 0 ] || ende "the Biricon Cloud needs --code (restore code from the customer portal)"
                 read -r -s -p "Restore code from the customer portal: " BBACKUP_CODE
                 echo
                 export BBACKUP_CODE
             fi ;;
esac

if [ -z "$BBACKUP" ] && [ -z "${BBACKUP_BEFEHL:-}" ]; then
    for kandidat in "$SELBST/bbackup.pyz" "$SELBST/../cli/bbackup.py"; do
        if [ -f "$kandidat" ]; then BBACKUP="$kandidat"; break; fi
    done
fi
[ -n "${BBACKUP_BEFEHL:-}" ] || { [ -n "$BBACKUP" ] && [ -f "$BBACKUP" ]; } || ende "bbackup.pyz not found next to this script; give --bbackup FILE"

schritt "what is needed to read the backup"
LESE_PAKETE=(python3 python3-cryptography ca-certificates)
case "$ZIEL" in
    sftp:*) LESE_PAKETE+=(python3-paramiko) ;;
    smb:*) LESE_PAKETE+=(python3-smbprotocol) ;;
esac
if [ -n "${BBACKUP_BEFEHL:-}" ]; then
    log "   the program brings what is needed to read the backup: $BBACKUP_BEFEHL"
elif python3 -c 'import cryptography' 2>/dev/null; then
    log "   python3 with cryptography is there"
    case "$ZIEL" in
        sftp:*) python3 -c 'import paramiko' 2>/dev/null || apt_installieren python3-paramiko ;;
        smb:*) python3 -c 'import smbprotocol' 2>/dev/null || apt_installieren python3-smbprotocol ;;
    esac
else
    if [ "$TROCKEN" = 1 ] || [ "$TESTMODUS" = 1 ]; then
        ende "python3 with the package 'cryptography' is needed to read the backup, also for a dry run (apt-get install ${LESE_PAKETE[*]})"
    fi
    frage "Install ${LESE_PAKETE[*]} to read the backup?"
    apt_installieren "${LESE_PAKETE[@]}"
fi

ZIEL_ARGS=(--ziel "$ZIEL" --zustand "$ARBEIT/zustand")
[ -n "$REPO" ] && ZIEL_ARGS+=(--repo "$REPO")
[ -n "$HOST_KEY" ] && ZIEL_ARGS+=(--host-key "$HOST_KEY")
[ -n "$STANDORT" ] && ZIEL_ARGS+=(--standort "$STANDORT")
[ "$SFTP_SCHLUESSEL" = 1 ] && ZIEL_ARGS+=(--sftp-schluessel)
WAHL_ARGS=()
[ -n "$SNAPSHOT" ] && WAHL_ARGS+=(--snapshot "$SNAPSHOT")
[ -n "$DATUM" ] && WAHL_ARGS+=(--datum "$DATUM")
SETZ_ARGS=()
for s in ${SETZE[@]+"${SETZE[@]}"}; do SETZ_ARGS+=(--setze "$s"); done
[ -n "$DB_NEU" ] && SETZ_ARGS+=(--setze "db_name=$DB_NEU")

# BBACKUP_BEFEHL is the one place that says how bbackup is run (default: python3 bbackup.pyz).
# The secrets travel in the environment, never as arguments.
# shellcheck disable=SC2086
bb() { if [ -n "${BBACKUP_BEFEHL:-}" ]; then $BBACKUP_BEFEHL "$@"; else python3 "$BBACKUP" "$@"; fi; }
bb_server() {
    local aktion="$1"; shift
    bb server "$aktion" "${ZIEL_ARGS[@]}" ${WAHL_ARGS[@]+"${WAHL_ARGS[@]}"} ${SETZ_ARGS[@]+"${SETZ_ARGS[@]}"} "$@"
}

# ---------------------------------------------------------------- the plan

schritt "read the snapshot and build the plan"
PLAN_RC=0
bb_server plan --shell >"$ARBEIT/plan.sh" 2>>"$PROTOKOLL" || PLAN_RC=$?
case "$PLAN_RC" in
    0) ;;
    3) log "ABORT: the key or passphrase is wrong or does not belong to this repository"; log "log file: $PROTOKOLL"; exit 3 ;;
    4) log "ABORT: snapshot not found: ${SNAPSHOT:-${DATUM:-latest}}"; log "log file: $PROTOKOLL"; exit 4 ;;
    *) ende "the snapshot could not be read (target, token or code wrong, target not reachable?) - see the log" ;;
esac
chmod 600 "$ARBEIT/plan.sh"
# shellcheck disable=SC1091
. "$ARBEIT/plan.sh"
bb_server plan 2>>"$PROTOKOLL" | while IFS= read -r zeile; do log "   $zeile"; done

[ -n "$P_SNAPSHOT" ] || ende "no snapshot found"
if [ -e "$ARBEIT/snapshot" ] && [ "$(cat "$ARBEIT/snapshot")" != "$P_SNAPSHOT" ] && [ "$TROCKEN" = 0 ]; then
    log "   an earlier run in $ARBEIT restored another snapshot: its step markers are dropped"
    rm -f "$ARBEIT"/schritt.*
fi
[ "$TROCKEN" = 1 ] || printf '%s' "$P_SNAPSHOT" >"$ARBEIT/snapshot"

if [ "$P_UMGEBUNG" = 0 ]; then
    warnung "the snapshot has no environment manifest (written before 19.0.2.1.0): documented defaults are used for: ${P_FEHLEND:-nothing}"
    if [ "$JA" = 0 ] && [ "$TROCKEN" = 0 ] && [ -t 0 ]; then
        for name in $P_FEHLEND; do
            case "$name" in benutzer|home|kern_pfad|konfig_pfad|data_dir|dienst|kern_commit)
                read -r -p "   $name (empty = default): " wert
                [ -n "$wert" ] && SETZ_ARGS+=(--setze "$name=$wert") ;;
            esac
        done
        bb_server plan --shell >"$ARBEIT/plan.sh" 2>>"$PROTOKOLL"
        # shellcheck disable=SC1091
        . "$ARBEIT/plan.sh"
    fi
elif [ -n "$P_FEHLEND" ]; then
    warnung "not in the snapshot, defaults are used: $P_FEHLEND (override with --setze name=value)"
fi
[ -n "$P_DB_NAME" ] || warnung "the snapshot holds no database"
if [ -n "$P_ADDONS_NICHT_GESICHERT" ]; then
    warnung "addons paths of the configuration that are NOT in the backup: $(echo "$P_ADDONS_NICHT_GESICHERT" | tr '\n' ' ')"
fi
if [ "$P_KERN_AUS_BACKUP" = 0 ] && [ -z "$P_KERN_COMMIT" ]; then
    warnung "the commit of the Odoo core is unknown: the head of branch $P_KERN_ZWEIG is used (give --setze kern_commit=...)"
fi
if [ -n "$P_Q_OS_ID" ] && [ "$P_Q_OS_ID:$P_Q_OS_VERSION" != "$OS_ID:$OS_VERSION" ]; then
    hinweis "the source ran on $P_Q_OS_NAME, this machine is $OS_ID $OS_VERSION: package versions of the system differ"
fi

for name in "$P_BENUTZER" "$P_GRUPPE" "$P_DB_NAME" "$P_PG_ROLLE"; do
    case "$name" in *[!A-Za-z0-9_.-]*) ende "the snapshot names a user, group, role or database with unexpected characters: $name" ;; esac
done
case "$P_DIENST" in *[!A-Za-z0-9_.@:-]*|"") ende "the snapshot names a service with unexpected characters: $P_DIENST" ;; esac
if [ "$P_EDITION" = enterprise ]; then
    log "   this is an Odoo ENTERPRISE installation: its code comes from the files of the backup only"
    if [ "$P_KERN_AUS_BACKUP" = 0 ]; then
        warnung "Enterprise installation, but the core is NOT in this snapshot (written by an older version or without addons). The public repository does not contain the Enterprise code: installed Enterprise modules will be reported as missing"
        frage "Go on with a core from the public repository although the Enterprise code will be missing?"
    fi
fi
[ "$P_PAKET_INSTALLATION" = 1 ] && warnung "the source was a package installation (deb/rpm/pip): its code is restored from the backup, but the start script of the package is not part of it - check ExecStart of the service unit"

KERN_ADDONS="$P_KERN_PFAD/addons,$P_KERN_PFAD/odoo/addons"
NEUTRAL_TEXT="NEUTRALISED copy (no mail, crons off, payment providers off)"
[ "$MODUS" = produktiv ] && NEUTRAL_TEXT="PRODUCTIVE restore (mail, crons and payment providers stay active)"
log "   result will be a $NEUTRAL_TEXT"

# ---------------------------------------------------------------- is the machine empty?

schritt "is this machine empty?"
BELEGT=()
[ -e "$(unter "$P_KERN_PFAD")/odoo-bin" ] && BELEGT+=("Odoo core at $P_KERN_PFAD")
[ -e "$(unter "$P_UNIT_PFAD")" ] && BELEGT+=("service unit $P_UNIT_PFAD")
[ -e "$(unter "$P_KONFIG_PFAD")" ] && BELEGT+=("configuration $P_KONFIG_PFAD")
if [ -n "$P_FILESTORE" ] && [ -d "$(unter "$P_FILESTORE")" ] && [ -n "$(ls -A "$(unter "$P_FILESTORE")" 2>/dev/null)" ]; then
    BELEGT+=("filestore $P_FILESTORE")
fi
while IFS= read -r pfad; do
    [ -n "$pfad" ] || continue
    if [ -d "$(unter "$pfad")" ] && [ -n "$(ls -A "$(unter "$pfad")" 2>/dev/null)" ]; then BELEGT+=("addons $pfad"); fi
done <<<"$P_ADDONS_GESICHERT"
if [ ${#BELEGT[@]} -gt 0 ]; then
    for b in "${BELEGT[@]}"; do log "   exists: $b"; done
    if [ -e "$ARBEIT/schritt.begonnen" ]; then
        log "   left by an earlier run of this script for the same snapshot: going on where it stopped"
    elif [ "$FORCE" = 1 ]; then
        frage "This machine is NOT empty (see above). Files are overwritten, an existing database is renamed. Go on?"
    elif [ "$TROCKEN" = 1 ]; then
        warnung "this machine is not empty: a real run would stop here (or needs --force)"
    else
        ende "this machine is not empty (${BELEGT[*]}). Use an empty machine, or --force."
    fi
else
    log "   nothing of the restore exists here yet"
fi
frage "Restore snapshot $P_SNAPSHOT onto this machine as a $NEUTRAL_TEXT?"
fertig begonnen

# ---------------------------------------------------------------- system packages

phase umgebung
schritt "system packages"
PAKETE=(git curl ca-certificates gnupg locales tzdata logrotate build-essential pkg-config
        libpq-dev libxml2-dev libxslt1-dev libldap2-dev libsasl2-dev libssl-dev libffi-dev
        libjpeg-dev zlib1g-dev libfreetype-dev liblcms2-dev libwebp-dev libtiff-dev libopenjp2-7-dev
        libharfbuzz-dev libfribidi-dev fonts-dejavu fonts-liberation xfonts-75dpi xfonts-base)
PYTHON="python3"
if [ -n "$P_PY_KURZ" ] && apt_hat "python$P_PY_KURZ-venv"; then
    PYTHON="python$P_PY_KURZ"
    PAKETE+=("python$P_PY_KURZ" "python$P_PY_KURZ-venv" "python$P_PY_KURZ-dev")
else
    PAKETE+=(python3 python3-venv python3-dev)
    [ -n "$P_PY_KURZ" ] && warnung "Python $P_PY_KURZ of the source is not packaged for this distribution: the default python3 is used; pinned packages that do not build for it are reported below"
fi
if ist_fertig pakete; then
    log "   done in an earlier run"
else
    apt_installieren "${PAKETE[@]}"
    fertig pakete
fi

schritt "PostgreSQL ${P_PG_HAUPT:-?} server"
PG_PAKET="postgresql"
if [ "${P_PG_HAUPT:-0}" -gt 0 ]; then
    PG_PAKET="postgresql-$P_PG_HAUPT"
    if ! apt_hat "$PG_PAKET"; then
        log "   $PG_PAKET is not in the distribution: adding the PostgreSQL project repository (apt.postgresql.org)"
        if ! ist_fertig pgdg; then
            tu install -d /usr/share/postgresql-common/pgdg
            tu curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc
            # apt checks signatures as the user _apt: under the umask 077 of this script the
            # key would be root 0600 and every update of the repository "is not signed"
            tu chmod 644 /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc
            schreibe /etc/apt/sources.list.d/pgdg.list 644 <<EOF
deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt ${OS_CODENAME}-pgdg main
EOF
            APT_AKTUELL=0
            fertig pgdg
        fi
    fi
else
    warnung "the PostgreSQL version of the source is unknown: the version of the distribution is installed; a dump of a newer server may not load"
fi
if ist_fertig postgres; then
    log "   done in an earlier run"
else
    # shellcheck disable=SC2086
    apt_installieren "$PG_PAKET" postgresql-client-common $P_PG_PAKETE
    tu systemctl enable --now postgresql
    fertig postgres
fi
[ -n "$P_PG_ERW_UNBEKANNT" ] && warnung "extensions of the source without a known package: $P_PG_ERW_UNBEKANNT - install them by hand before the database is restored"

als_postgres() { tu runuser -u postgres -- "$@"; }
ROLLE_ARGS=(--login)
if [ "$P_PG_CREATEDB" = 1 ]; then ROLLE_ARGS+=(--createdb); else ROLLE_ARGS+=(--no-createdb); fi
if [ "$TESTMODUS" = 0 ] && [ "$TROCKEN" = 0 ]; then
    if runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_roles WHERE rolname = '$P_BENUTZER'" 2>/dev/null | grep -q 1; then
        log "   database role $P_BENUTZER exists"
    else
        als_postgres createuser "${ROLLE_ARGS[@]}" "$P_BENUTZER"
    fi
    log "   settings of the new server (not tuned by this script):"
    runuser -u postgres -- psql -tAc "SELECT name || ' = ' || setting || coalesce(unit, '') FROM pg_settings WHERE name IN ('shared_buffers', 'work_mem', 'max_connections', 'effective_cache_size', 'maintenance_work_mem')" 2>/dev/null \
        | while IFS= read -r zeile; do log "      $zeile"; done || true
    FEHLT_ERW=""
    for e in $P_PG_ERWEITERUNGEN; do
        runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_available_extensions WHERE name = '$e'" 2>/dev/null | grep -q 1 || FEHLT_ERW="$FEHLT_ERW $e"
    done
    [ -n "$FEHLT_ERW" ] && warnung "extensions used by the database that this server does not offer:$FEHLT_ERW"
else
    als_postgres createuser "${ROLLE_ARGS[@]}" "$P_BENUTZER"
    log "   extensions the dump needs: ${P_PG_ERWEITERUNGEN:-none}"
fi
if [ "$P_PG_SUPERUSER" = 1 ]; then
    hinweis "the database role was a SUPERUSER on the source; here it is created without (grant it by hand if a module needs it: ALTER ROLE $P_BENUTZER SUPERUSER)"
fi
hinweis "PostgreSQL runs with the default settings of the package; tune shared_buffers, work_mem and max_connections for the size of this machine"

schritt "wkhtmltopdf, fonts, node tools"
wkhtmltopdf_installieren() {
    if [ -z "$P_Q_WKHTMLTOPDF" ]; then log "   the source had no wkhtmltopdf: not installed"; return 0; fi
    if command -v wkhtmltopdf >/dev/null 2>&1 && [ "$TESTMODUS" = 0 ]; then log "   wkhtmltopdf is there: $(wkhtmltopdf --version 2>/dev/null | head -n 1)"; return 0; fi
    log "   the source ran: $P_Q_WKHTMLTOPDF"
    case "$P_Q_WKHTMLTOPDF" in
        *"patched qt"*)
            local basis="" paket url datei summe
            case "$OS_ID:$OS_VERSION" in
                debian:12|debian:13) basis="bookworm" ;;
                ubuntu:22.04|ubuntu:24.04) basis="jammy" ;;
            esac
            case "$ARCH" in amd64|arm64) ;; *) basis="" ;; esac
            if [ -n "$basis" ]; then
                paket="wkhtmltox_0.12.6.1-3.${basis}_${ARCH}.deb"
                url="https://github.com/wkhtmltopdf/packaging/releases/download/0.12.6.1-3/$paket"
                datei="$ARBEIT/$paket"
                log "   official package with patched Qt: $url"
                if [ "$TROCKEN" = 1 ] || [ "$TESTMODUS" = 1 ]; then
                    tu curl -fsSL -o "$datei" "$url"
                    tu apt-get install -y "$datei"
                    return 0
                fi
                if curl -fsSL -o "$datei" "$url" >>"$PROTOKOLL" 2>&1; then
                    summe="$(sha256sum "$datei" | cut -d' ' -f1)"
                    log "   downloaded $paket, sha256 $summe"
                    if [ -n "$WK_SHA256" ] && [ "$WK_SHA256" != "$summe" ]; then
                        warnung "wkhtmltopdf package has another checksum than --wkhtmltopdf-sha256: NOT installed"
                        return 0
                    fi
                    if tu apt-get install -y "$datei"; then
                        hinweis "wkhtmltopdf came from $url (sha256 $summe); compare the checksum with the release page"
                        return 0
                    fi
                fi
                warnung "the official wkhtmltopdf package could not be installed: falling back to the package of the distribution (no patched Qt: headers and footers of reports may differ)"
            fi ;;
    esac
    if apt_hat wkhtmltopdf; then
        apt_installieren wkhtmltopdf
        hinweis "wkhtmltopdf is the package of the distribution; the source ran: $P_Q_WKHTMLTOPDF"
    else
        warnung "no wkhtmltopdf package for this machine: PDF reports will not work until it is installed"
    fi
}
if ist_fertig wkhtmltopdf; then log "   done in an earlier run"; else wkhtmltopdf_installieren; fertig wkhtmltopdf; fi
if [ -n "$P_Q_NODE$P_Q_RTLCSS" ] && ! ist_fertig node; then
    apt_installieren nodejs npm
    [ -n "$P_Q_RTLCSS" ] && tu npm install -g rtlcss
    fertig node
else
    log "   node/rtlcss: $([ -n "$P_Q_NODE$P_Q_RTLCSS" ] && echo 'done in an earlier run' || echo 'not on the source, not installed')"
fi

schritt "locale and time zone"
if [ -n "$P_Q_LANG" ] && [ "$P_Q_LANG" != C ] && [ "$P_Q_LANG" != POSIX ] && [ "$P_Q_LANG" != C.UTF-8 ]; then
    if [ "$OS_ID" = debian ]; then
        tu sed -i "s/^# *\\(${P_Q_LANG%%.*}\\.UTF-8 UTF-8\\)/\\1/" /etc/locale.gen
        tu locale-gen
    else
        tu locale-gen "$P_Q_LANG"
    fi
    tu update-locale "LANG=$P_Q_LANG"
else
    log "   locale of the source: ${P_Q_LANG:-unknown} - nothing to do"
fi
if [ -n "$P_ZEITZONE" ] && [ -e "/usr/share/zoneinfo/$P_ZEITZONE" ]; then
    tu timedatectl set-timezone "$P_ZEITZONE"
else
    log "   time zone of the source: ${P_ZEITZONE:-unknown} - nothing to do"
fi

if [ -n "$P_APT_MANUELL" ]; then
    schritt "system packages that were installed by hand on the source"
    ZUSATZ=()
    for p in $P_APT_MANUELL; do
        case "$p" in linux-*|grub*|postgresql*|python3*|libc6*|ubuntu-*|debian-*|base-*|systemd*|openssh*|nginx*|apache2*|certbot*|cloud-*|snapd*) continue ;; esac
        if [ "$TESTMODUS" = 0 ] && dpkg -s "$p" >/dev/null 2>&1; then continue; fi
        apt_hat "$p" && ZUSATZ+=("$p")
    done
    if [ ${#ZUSATZ[@]} -eq 0 ]; then
        log "   nothing to add"
    elif [ "$PAKETE_WIE_VORHER" = 1 ]; then
        log "   --pakete-wie-vorher: ${ZUSATZ[*]}"
        ist_fertig zusatz || { apt_installieren "${ZUSATZ[@]}"; fertig zusatz; }
    else
        log "   not installed (use --pakete-wie-vorher): ${ZUSATZ[*]}"
        hinweis "packages installed by hand on the source and not here: ${ZUSATZ[*]} (install them with --pakete-wie-vorher if a module needs one)"
    fi
fi

# ---------------------------------------------------------------- user and folders

schritt "system user $P_BENUTZER and folders"
if [ "$TESTMODUS" = 0 ] && getent group "$P_GRUPPE" >/dev/null 2>&1; then log "   group $P_GRUPPE exists"; else tu groupadd --system "$P_GRUPPE"; fi
if [ "$TESTMODUS" = 0 ] && id "$P_BENUTZER" >/dev/null 2>&1; then
    log "   user $P_BENUTZER exists"
else
    tu useradd --system --gid "$P_GRUPPE" --home-dir "$P_HEIM" --create-home --shell /bin/bash "$P_BENUTZER"
fi
ORDNER=("$P_HEIM" "$P_DATA_DIR" "$(dirname "$P_KERN_PFAD")" "$(dirname "$P_VENV")")
[ -n "$P_LOGFILE" ] && ORDNER+=("$(dirname "$P_LOGFILE")")
for o in "${ORDNER[@]}"; do
    if [ "$TROCKEN" = 1 ]; then log "   would create: $o (owner $P_BENUTZER:$P_GRUPPE)"; continue; fi
    ordner "$(unter "$o")"
    case "$o" in /|/opt|/srv|/var|/var/lib|/var/log|/usr|/usr/local|/home|/etc) continue ;; esac
    tu chown "$P_BENUTZER:$P_GRUPPE" "$o"
done
[ "$TROCKEN" = 1 ] || { chmod 750 "$(unter "$P_DATA_DIR")"; }

als_benutzer() { tu runuser -u "$P_BENUTZER" -- "$@"; }

# ---------------------------------------------------------------- Odoo core

schritt "Odoo core at $P_KERN_PFAD"
if [ "$P_KERN_AUS_BACKUP" = 1 ]; then
    log "   the core is part of the backup (${P_KERN_GRUENDE:-listed in the plan}): it is restored from its files, no repository is asked"
elif ist_fertig kern; then
    log "   done in an earlier run"
else
    if [ "$TROCKEN" = 0 ]; then ordner "$(unter "$P_KERN_PFAD")"; tu chown "$P_BENUTZER:$P_GRUPPE" "$P_KERN_PFAD"; fi
    kern_holen() {      # kern_holen REMOTE
        als_benutzer git -C "$P_KERN_PFAD" init -q || return 1
        als_benutzer git -C "$P_KERN_PFAD" remote remove origin || true
        als_benutzer git -C "$P_KERN_PFAD" remote add origin "$1" || return 1
        if [ -n "$P_KERN_COMMIT" ]; then
            als_benutzer git -C "$P_KERN_PFAD" fetch -q --depth 1 origin "$P_KERN_COMMIT" || return 1
        else
            als_benutzer git -C "$P_KERN_PFAD" fetch -q --depth 1 origin "$P_KERN_ZWEIG" || return 1
        fi
        als_benutzer git -C "$P_KERN_PFAD" checkout -q -f FETCH_HEAD
    }
    STANDARD_REMOTE="https://github.com/odoo/odoo.git"
    log "   clone of $P_KERN_REMOTE at ${P_KERN_COMMIT:-head of $P_KERN_ZWEIG}"
    if ! kern_holen "$P_KERN_REMOTE"; then
        if [ "$P_KERN_REMOTE" != "$STANDARD_REMOTE" ]; then
            warnung "the remote of the source ($P_KERN_REMOTE) did not deliver the commit: trying $STANDARD_REMOTE"
            kern_holen "$STANDARD_REMOTE" || ende "the Odoo core could not be fetched"
        else
            ende "the Odoo core could not be fetched"
        fi
    fi
    fertig kern
fi

# ---------------------------------------------------------------- virtual environment

schritt "virtual environment $P_VENV ($P_PAKETE_ANZAHL packages of the source)"
ANF="$ARBEIT/requirements-restore.txt"
if [ "$TROCKEN" = 0 ]; then      # the list of packages comes from the snapshot
    bb_server dateien --arbeit "$ARBEIT" --teile pakete >>"$PROTOKOLL" 2>&1
fi
PIP_FEHLER="$ARBEIT/pip-fehlgeschlagen.txt"
if ist_fertig venv; then
    log "   done in an earlier run"
elif [ "$TROCKEN" = 1 ] || [ "$TESTMODUS" = 1 ]; then
    tu "$PYTHON" -m venv "$P_VENV"
    tu "$P_VENV/bin/pip" install --upgrade pip wheel
    tu "$P_VENV/bin/pip" install -r "$ANF"
    [ -f "$ANF" ] && log "   pinned packages: $(wc -l <"$ANF")"
else
    ordner "$P_VENV"; chown "$P_BENUTZER:$P_GRUPPE" "$P_VENV"
    cp "$ANF" "$P_VENV/requirements-restore.txt"; chown "$P_BENUTZER:$P_GRUPPE" "$P_VENV/requirements-restore.txt"
    als_benutzer "$PYTHON" -m venv "$P_VENV"
    als_benutzer "$P_VENV/bin/pip" install -q --upgrade pip wheel
    if ! als_benutzer "$P_VENV/bin/pip" install -q -r "$P_VENV/requirements-restore.txt"; then
        warnung "not every pinned package installs on this machine: installing them one by one"
        : >"$PIP_FEHLER"
        [ -f "$P_KERN_PFAD/requirements.txt" ] && { als_benutzer "$P_VENV/bin/pip" install -q -r "$P_KERN_PFAD/requirements.txt" || true; }
        while IFS= read -r paket; do
            [ -n "$paket" ] || continue
            runuser -u "$P_BENUTZER" -- "$P_VENV/bin/pip" install -q "$paket" >>"$PROTOKOLL" 2>&1 </dev/null || echo "$paket" >>"$PIP_FEHLER"
        done <"$P_VENV/requirements-restore.txt"
        if [ -s "$PIP_FEHLER" ]; then
            warnung "$(wc -l <"$PIP_FEHLER") Python packages of the source could not be installed in the pinned version (list: $PIP_FEHLER)"
        fi
    fi
    fertig venv
fi

# ---------------------------------------------------------------- files from the backup

phase daten_holen
schritt "addons, configuration and service unit from the backup"
DATEI_ARGS=(--arbeit "$ARBEIT")
[ -n "$WURZEL" ] && DATEI_ARGS+=(--wurzel "$WURZEL")
if [ "$TROCKEN" = 1 ]; then
    log "   would write every addons path to its original place:"
    while IFS= read -r pfad; do [ -n "$pfad" ] && log "      $pfad"; done <<<"$P_ADDONS_GESICHERT"
    log "   would write: $P_KONFIG_PFAD, $P_UNIT_PFAD$([ -n "$P_DROPINS" ] && echo ", $(echo "$P_DROPINS" | tr '\n' ' ')")"
elif ist_fertig dateien; then
    log "   done in an earlier run"
else
    (umask 022; bb_server dateien "${DATEI_ARGS[@]}") 2>&1 | while IFS= read -r zeile; do log "   $zeile"; done
    while IFS= read -r pfad; do
        [ -n "$pfad" ] && tu chown -R "$P_BENUTZER:$P_GRUPPE" "$pfad"
    done <<<"$P_ADDONS_GESICHERT"
    tu chown "root:$P_GRUPPE" "$P_KONFIG_PFAD"
    chmod 640 "$(unter "$P_KONFIG_PFAD")"
    fertig dateien
fi
if [ "$P_KERN_AUS_BACKUP" = 0 ] && [ "$P_KERN_PATCH" = 1 ]; then
    log "   the core of the source had local changes: applying them as a patch"
    if [ "$TROCKEN" = 1 ]; then
        log "   would run: git -C $P_KERN_PFAD apply $ARBEIT/kern.patch"
    elif ist_fertig kern_patch; then
        log "   done in an earlier run"
    elif [ "$TESTMODUS" = 1 ]; then
        log "   try-out, not run: git -C $P_KERN_PFAD apply $ARBEIT/kern.patch ($(wc -c <"$ARBEIT/kern.patch") bytes)"
    elif runuser -u "$P_BENUTZER" -- git -C "$P_KERN_PFAD" apply --check --whitespace=nowarn "$ARBEIT/kern.patch" >>"$PROTOKOLL" 2>&1 </dev/null; then
        cp "$ARBEIT/kern.patch" "$P_KERN_PFAD/.biricon-restore-kern.patch"
        tu git -C "$P_KERN_PFAD" apply --whitespace=nowarn "$P_KERN_PFAD/.biricon-restore-kern.patch"
        tu chown -R "$P_BENUTZER:$P_GRUPPE" "$P_KERN_PFAD"
        fertig kern_patch
    else
        warnung "the local changes of the core could NOT be applied; the patch is kept at $ARBEIT/kern.patch"
    fi
fi
if [ "$P_KERN_AUS_BACKUP" = 0 ] && [ "${P_KERN_NEU:-0}" -gt 0 ] && [ "$TROCKEN" = 0 ] && ! ist_fertig kern_neu; then
    (umask 022; bb_server dateien "${DATEI_ARGS[@]}" --teile kern_neu) 2>&1 | while IFS= read -r zeile; do log "   $zeile"; done
    tu chown -R "$P_BENUTZER:$P_GRUPPE" "$P_KERN_PFAD"
    fertig kern_neu
fi
[ "$P_KERN_PATCH_FEHLT" = 1 ] && warnung "the core of the source had local changes that were too large to store: compare by hand"

# ---------------------------------------------------------------- database and filestore

phase datenbank
schritt "database $P_DB_NAME and filestore"
RESTORE_ARGS=(--teile db)
[ "$MODUS" = neutral ] && RESTORE_ARGS+=(--test)
filestore_holen() {     # filestore_holen TARGET_FOLDER
    phase filestore
    [ "$P_FILESTORE_BYTES" -gt 0 ] || { log "   the snapshot holds no filestore"; return 0; }
    bb restore "${ZIEL_ARGS[@]}" --snapshot "$P_SNAPSHOT" --filestore "$1" --teile filestore 2>&1 \
        | while IFS= read -r zeile; do log "   $zeile"; done
}
db_da() { runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_database WHERE datname = '$P_DB_NAME'" 2>/dev/null | grep -q 1; }
if [ -z "$P_DB_NAME" ]; then
    log "   nothing to restore"
elif [ "$TROCKEN" = 1 ]; then
    phase filestore
    log "   would restore the database $P_DB_NAME ($((P_DB_BYTES / 1048576)) MiB dump) and the filestore to $P_FILESTORE ($((P_FILESTORE_BYTES / 1048576)) MiB)"
    [ "$MODUS" = neutral ] && log "   would neutralise the copy before any Odoo process sees it"
elif ist_fertig datenbank; then
    log "   done in an earlier run"
elif [ "$TESTMODUS" = 1 ]; then
    if [ "${RESTORE_TEST_DB:-0}" = 1 ]; then
        log "   try-out with a real database restore as $(id -un)"
        bb restore "${ZIEL_ARGS[@]}" --snapshot "$P_SNAPSHOT" --db "$P_DB_NAME" "${RESTORE_ARGS[@]}" 2>&1 \
            | while IFS= read -r zeile; do log "   $zeile"; done
        filestore_holen "$(unter "$P_FILESTORE")"
        fertig datenbank
    else
        log "   try-out, not run: bbackup restore --db $P_DB_NAME --filestore $P_FILESTORE ${RESTORE_ARGS[*]}"
    fi
else
    if db_da; then
        if ist_fertig datenbank_begonnen; then
            log "   an earlier run of this script left an unfinished database $P_DB_NAME: it is renamed, not dropped"
        else
            [ "$FORCE" = 1 ] || ende "the database $P_DB_NAME already exists. Use --db for another name, or --force (the old one is renamed)."
            frage "The database $P_DB_NAME exists. Rename it and restore the backup under its name?"
        fi
        RESTORE_ARGS+=(--ersetzen)
    fi
    fertig datenbank_begonnen
    if [ -d "$P_FILESTORE" ] && [ -n "$(ls -A "$P_FILESTORE" 2>/dev/null)" ]; then
        ALT="$P_FILESTORE.alt-$ZEIT"
        log "   the existing filestore is moved to $ALT"
        mv "$P_FILESTORE" "$ALT"
    fi
    # The restore runs as root through a temporary superuser role, so that it can read a
    # repository only root may read and create extensions; then everything is handed to the
    # role of the service.
    WER="$(id -un)"
    als_postgres psql -qc "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '$WER') THEN CREATE ROLE \"$WER\" LOGIN SUPERUSER; END IF; END \$\$"
    bb restore "${ZIEL_ARGS[@]}" --snapshot "$P_SNAPSHOT" --db "$P_DB_NAME" "${RESTORE_ARGS[@]}" 2>&1 \
        | while IFS= read -r zeile; do log "   $zeile"; done
    filestore_holen "$P_FILESTORE"
    als_postgres psql -q -d "$P_DB_NAME" -c "REASSIGN OWNED BY \"$WER\" TO \"$P_BENUTZER\""
    als_postgres psql -qc "ALTER DATABASE \"$P_DB_NAME\" OWNER TO \"$P_BENUTZER\""
    als_postgres psql -qc "DROP ROLE IF EXISTS \"$WER\"" || warnung "the temporary database role $WER could not be dropped (it owns something else)"
    tu chown -R "$P_BENUTZER:$P_GRUPPE" "$P_DATA_DIR"
    if [ "$MODUS" = neutral ]; then
        log "   neutralisation of every installed module (odoo-bin neutralize)"
        als_benutzer "$P_VENV/bin/python" "$P_KERN_PFAD/odoo-bin" neutralize -c "$P_KONFIG_PFAD" -d "$P_DB_NAME" \
            || warnung "odoo-bin neutralize failed; the basic neutralisation (mail servers, crons, payment providers) was done before"
    fi
    fertig datenbank
fi

# ---------------------------------------------------------------- service, log rotation

phase odoo_start
schritt "service $P_DIENST"
DIENST_KURZ="${P_DIENST%.service}"
if [ -n "$P_LOGFILE" ]; then
    schreibe "/etc/logrotate.d/$DIENST_KURZ" 644 <<EOF
$P_LOGFILE {
    weekly
    rotate 12
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
    su $P_BENUTZER $P_GRUPPE
}
EOF
else
    log "   Odoo logs to the journal (no logfile in the configuration): no logrotate rule"
fi
tu systemctl daemon-reload
if [ "$OHNE_START" = 1 ]; then
    tu systemctl enable "$P_DIENST"
    hinweis "the service was not started (--ohne-start): systemctl start $P_DIENST"
else
    tu systemctl enable "$P_DIENST"
    tu systemctl restart "$P_DIENST"
fi

# ---------------------------------------------------------------- optional reverse proxy

if [ "$NGINX" = 1 ]; then
    schritt "nginx reverse proxy for $DOMAIN"
    frage "Install nginx and write a site for $DOMAIN?"
    apt_installieren nginx
    WS_PORT="$P_HTTP_PORT"
    [ "${P_WORKERS:-0}" -gt 0 ] && WS_PORT="$P_GEVENT_PORT"
    schreibe "/etc/nginx/sites-available/$DIENST_KURZ.conf" 644 <<EOF
# written by restore_server.sh (Biricon Backup)
map \$http_upgrade \$connection_upgrade {
    default upgrade;
    ''      close;
}
upstream ${DIENST_KURZ}_http { server 127.0.0.1:$P_HTTP_PORT; }
upstream ${DIENST_KURZ}_ws   { server 127.0.0.1:$WS_PORT; }
server {
    listen 80;
    listen [::]:80;
    server_name $DOMAIN;
    client_max_body_size 512m;
    proxy_read_timeout 720s;
    proxy_connect_timeout 720s;
    proxy_send_timeout 720s;
    proxy_set_header Host \$host;
    proxy_set_header X-Forwarded-Host \$host;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
    proxy_set_header X-Real-IP \$remote_addr;
    location /websocket {
        proxy_pass http://${DIENST_KURZ}_ws;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$connection_upgrade;
    }
    location / {
        proxy_pass http://${DIENST_KURZ}_http;
        proxy_redirect off;
    }
    gzip on;
    gzip_types text/css text/plain application/json application/javascript image/svg+xml;
}
EOF
    tu ln -sf "/etc/nginx/sites-available/$DIENST_KURZ.conf" "/etc/nginx/sites-enabled/$DIENST_KURZ.conf"
    tu nginx -t
    tu systemctl reload nginx
    if [ "$P_PROXY_MODE" = 0 ]; then
        warnung "proxy_mode is not set in $P_KONFIG_PFAD: set 'proxy_mode = True' and restart the service, or Odoo sees every visitor as 127.0.0.1"
    fi
    if [ -n "$TLS_EMAIL" ]; then
        ZEIGT=0
        if [ "$TESTMODUS" = 0 ] && [ "$TROCKEN" = 0 ]; then
            for ip in $(getent ahosts "$DOMAIN" 2>/dev/null | awk '{print $1}' | sort -u); do
                hostname -I 2>/dev/null | tr ' ' '\n' | grep -qxF "$ip" && ZEIGT=1
            done
        fi
        if [ "$ZEIGT" = 1 ]; then
            apt_installieren certbot python3-certbot-nginx
            tu certbot --nginx -n --agree-tos -m "$TLS_EMAIL" -d "$DOMAIN" --redirect \
                || warnung "certbot failed; the site answers on port 80 only"
        else
            warnung "$DOMAIN does not point to an address of this machine (yet): no certificate was requested. Afterwards: certbot --nginx -d $DOMAIN -m $TLS_EMAIL --agree-tos"
        fi
    else
        hinweis "no TLS: the proxy answers on port 80 only (use --tls-email, or put your own certificate in place)"
    fi
fi

# ---------------------------------------------------------------- final check

phase pruefung
schritt "final check"
PRUEF_ARGS=(--kern-addons "$KERN_ADDONS")
DIENST_AKTIV=0
if [ -n "$ERGEBNIS_DATEI" ] && [ "$TROCKEN" = 0 ]; then PRUEF_ARGS+=(--ergebnis-datei "$ERGEBNIS_DATEI"); fi
[ -n "$WURZEL" ] && PRUEF_ARGS+=(--wurzel "$WURZEL")
[ "$MODUS" = produktiv ] && PRUEF_ARGS+=(--produktiv)
PRUEF_OK=1
{
    echo "Biricon Backup - restore of a server"
    echo "===================================="
    echo "finished:  $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    echo "snapshot:  $P_SNAPSHOT (state of $P_STAND)"
    echo "mode:      $NEUTRAL_TEXT"
    echo "machine:   $OS_ID $OS_VERSION, $ARCH"
    echo
} >"$BERICHT"
if [ "$TROCKEN" = 1 ]; then
    log "   would check: service active, /web/login answers 200, tables, installed modules and their code, row counts, attachment hashes, home page of every website"
    echo "DRY RUN - nothing was changed. The steps are in $PROTOKOLL" >>"$BERICHT"
else
    if [ "$TESTMODUS" = 1 ]; then
        echo "SKIPPED service        try-out mode: the service was not started" >>"$BERICHT"
        if [ "${RESTORE_TEST_DB:-0}" = 1 ] && [ -n "$P_DB_NAME" ]; then PRUEF_ARGS+=(--db "$P_DB_NAME"); fi
    else
        AKTIV=0
        if [ "$OHNE_START" = 0 ]; then
            HTTP_CODE=000; HTTP_FEHLER=0
            for _ in $(seq 1 60); do
                # an answer with an error status is a running service with a page that fails:
                # that is reported as what it is, not as "does not answer"
                HTTP_CODE=000
                if systemctl is-active --quiet "$P_DIENST"; then
                    HTTP_CODE=$(curl -sS -o /dev/null -m 60 -w '%{http_code}' "http://127.0.0.1:$P_HTTP_PORT/web/login" 2>/dev/null) || HTTP_CODE=000
                fi
                case "$HTTP_CODE" in
                    2??|3??) AKTIV=1; break ;;
                    4??|5??) HTTP_FEHLER=$((HTTP_FEHLER + 1)); [ "$HTTP_FEHLER" -ge 10 ] && break ;;
                    *) HTTP_FEHLER=0 ;;
                esac
                if systemctl is-failed --quiet "$P_DIENST"; then
                    log "   $P_DIENST has failed:"
                    journalctl -u "$P_DIENST" -n 15 --no-pager 2>/dev/null | while IFS= read -r zeile; do log "      $zeile"; done || true
                    break
                fi
                sleep 3
            done
            if [ "$AKTIV" = 1 ]; then
                echo "OK      service        $P_DIENST is active and answers on port $P_HTTP_PORT" >>"$BERICHT"
                PRUEF_ARGS+=(--http "127.0.0.1:$P_HTTP_PORT")
                DIENST_AKTIV=1
            elif [ "$HTTP_FEHLER" -gt 0 ]; then
                URSACHE=$(journalctl -u "$P_DIENST" -n 400 --no-pager -o cat 2>/dev/null | grep -E '^[A-Za-z_.]*(Error|Exception): ' | tail -n 1 | sed 's/:.*//' | cut -c1-80 || true)   # the class only: the text may quote data
                echo "OK      service        $P_DIENST is active and answers on port $P_HTTP_PORT" >>"$BERICHT"
                echo "FAILED  login_page     /web/login answers with HTTP $HTTP_CODE: a module fails while it renders the page${URSACHE:+ ($URSACHE)} (journalctl -u $P_DIENST)" >>"$BERICHT"
                PRUEF_OK=0
            else
                echo "FAILED  service        $P_DIENST does not answer on port $P_HTTP_PORT (journalctl -u $P_DIENST)" >>"$BERICHT"
                PRUEF_OK=0
            fi
        else
            echo "SKIPPED service        not started (--ohne-start)" >>"$BERICHT"
        fi
        [ -n "$P_DB_NAME" ] && PRUEF_ARGS+=(--db "$P_DB_NAME")
    fi
    if [ "$TESTMODUS" = 0 ] && [ -n "$P_DB_NAME" ]; then
        # root reads the database for the comparison through a temporary role
        runuser -u postgres -- psql -qc "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '$(id -un)') THEN CREATE ROLE \"$(id -un)\" LOGIN SUPERUSER; END IF; END \$\$" >>"$PROTOKOLL" 2>&1 || true
    fi
    bb_server pruefung "${PRUEF_ARGS[@]}" --dienst-aktiv "$DIENST_AKTIV" >>"$BERICHT" 2>>"$PROTOKOLL" || PRUEF_OK=0
    [ -n "$ERGEBNIS_DATEI" ] && log "   result file: $ERGEBNIS_DATEI"
    if [ "$TESTMODUS" = 0 ] && [ -n "$P_DB_NAME" ]; then
        runuser -u postgres -- psql -qc "DROP ROLE IF EXISTS \"$(id -un)\"" >>"$PROTOKOLL" 2>&1 || true
    fi
fi

hinweis "reverse proxy, TLS certificates and DNS are NOT set up by this script$([ "$NGINX" = 1 ] && echo ' beyond the simple nginx site above'): point the names of your websites to this machine and put your proxy in front of port $P_HTTP_PORT"
hinweis "the firewall was not touched: open only what must be reachable (usually 80/443 of the proxy), never the PostgreSQL port"
hinweis "secrets that were blanked in the backup of the configuration must be set again in $P_KONFIG_PFAD (see the notes of the files step in the log)"
if [ "$MODUS" = neutral ]; then
    hinweis "this copy is neutralised: outgoing mail servers, scheduled actions and payment providers are off. For the real emergency run the script on an empty machine with --produktiv"
else
    hinweis "PRODUCTIVE restore: scheduled actions and mail are active. Make sure the old server is really off before both send mail or fetch the same mailbox"
    hinweis "Biricon Backup on the restored instance: check the plans and targets; a repository must be written by one instance only"
fi
{
    echo
    echo "What is left for you"
    echo "--------------------"
    for h in "${HINWEISE[@]}"; do echo " * $h"; done
    echo
    echo "log file: $PROTOKOLL"
} >>"$BERICHT"
chmod 600 "$BERICHT"

log ""
while IFS= read -r zeile; do log "$zeile"; done <"$BERICHT"
log ""
log "report: $BERICHT"
phase fertig
if [ "$PRUEF_OK" = 1 ]; then
    log "restore_server.sh finished$([ "$TROCKEN" = 1 ] && echo ' (dry run)')."
    exit 0
fi
log "restore_server.sh finished, but the final check found problems (see the report)."
exit 5
