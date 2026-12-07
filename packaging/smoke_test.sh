#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Smoke test of a FINISHED program biricon-restore (or of the same code run by
# Python).  Usage:
#
#   packaging/smoke_test.sh <expected version> <command> [words of the command ...]
#   packaging/smoke_test.sh 19.0.2.2.0 dist/biricon-restore
#   packaging/smoke_test.sh 19.0.2.2.0 python3 packaging/biricon_restore.py
#
# Environment:
#   SMOKE_TMP         folder for the test data (default: a new temporary folder, removed at the end)
#   SMOKE_REPO_TAR    read this test repository (written by SMOKE_REPO_OUT elsewhere) instead of
#                     creating one - the program then only reads, as on Windows
#   SMOKE_REPO_OUT    after creating the test repository, pack it into this tar file
#   SMOKE_VOLLSTAENDIG=1   the self test also demands zstd, SFTP and SMB support
#
# Nothing here needs a database, root or the network.
set -Eeuo pipefail

VERSION="${1:?expected version}"; shift
[ $# -gt 0 ] || { echo "smoke_test.sh: no command given" >&2; exit 64; }
BIN=("$@")

pfad() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }
ist_windows() { case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) return 0 ;; *) return 1 ;; esac; }
schritt() { echo; echo "== $*"; }
fehler() { echo "SMOKE TEST FAILED: $*" >&2; exit 1; }
erwarte_rc() {      # erwarte_rc CODE command...: the command must end with this exit code
    local soll="$1" ist=0; shift
    "$@" >"$T/aus.txt" 2>&1 || ist=$?
    [ "$ist" = "$soll" ] || { cat "$T/aus.txt"; fehler "exit code $ist instead of $soll: $*"; }
}

EIGEN_TMP=0
if [ -n "${SMOKE_TMP:-}" ]; then T="$SMOKE_TMP"; mkdir -p "$T"; else T="$(mktemp -d)"; EIGEN_TMP=1; fi
T="$(pfad "$T")"
aufraeumen() { [ "$EIGEN_TMP" = 1 ] && rm -rf "$T"; return 0; }
trap aufraeumen EXIT
# no secret of the caller may decide the outcome
unset BBACKUP_SCHLUESSEL BBACKUP_REPO_SCHLUESSEL BBACKUP_CODE BBACKUP_TOKEN BBACKUP_ZIEL_GEHEIMNIS BBACKUP_BEFEHL

schritt "version"
AUS="$("${BIN[@]}" --version)"
echo "$AUS"
[ "$AUS" = "biricon-restore $VERSION" ] || fehler "version is '$AUS', expected 'biricon-restore $VERSION'"

schritt "self test (test vectors of docs/FORMAT.md)"
if [ "${SMOKE_VOLLSTAENDIG:-0}" = 1 ]; then "${BIN[@]}" selftest --vollstaendig; else "${BIN[@]}" selftest; fi

REPO="$T/repo" Z="$T/zustand" QUELLE="$T/quelle"
if [ -n "${SMOKE_REPO_TAR:-}" ]; then
    schritt "test repository from $SMOKE_REPO_TAR"
    tar -xf "$SMOKE_REPO_TAR" -C "$T"
else
    schritt "create a test repository and one snapshot"
    mkdir -p "$QUELLE/filestore/ab" "$QUELLE/addons/mein_modul/models"
    printf 'attachment one\n' >"$QUELLE/filestore/ab/abc1"
    head -c 300000 /dev/urandom >"$QUELLE/filestore/ab/abc2"
    printf "{'name': 'Mein Modul', 'version': '19.0.1.0.0'}\n" >"$QUELLE/addons/mein_modul/__manifest__.py"
    printf 'X = 1\n' >"$QUELLE/addons/mein_modul/models/x.py"
    "${BIN[@]}" init --ziel "$REPO" --zustand "$Z" | tee "$T/init.txt"
    grep -A2 '^RECOVERY KEY' "$T/init.txt" | tail -n 1 | tr -d ' \r' >"$T/wiederherstellungsschluessel.txt"
    "${BIN[@]}" backup --ziel "$REPO" --zustand "$Z" --voll --filestore "$QUELLE/filestore" \
        --addons "$QUELLE/addons" --pruefung inhalt --stichprobe 100
    cat "$Z"/repo-*.key >"$T/repo-schluessel.txt"
    if [ -n "${SMOKE_REPO_OUT:-}" ]; then
        tar -cf "$SMOKE_REPO_OUT" -C "$T" repo quelle repo-schluessel.txt wiederherstellungsschluessel.txt
    fi
fi
SCHLUESSEL="$(tr -d ' \r\n' <"$T/repo-schluessel.txt")"
[ "${#SCHLUESSEL}" = 64 ] || fehler "the repository key has ${#SCHLUESSEL} characters, not 64"
LEER="$T/leer"      # a state folder WITHOUT key file: like a new machine

schritt "list with the repository key"
"${BIN[@]}" list --ziel "$REPO" --zustand "$LEER" --repo-schluessel "$SCHLUESSEL" | tee "$T/liste.txt"
STAND="$(tail -n 1 "$T/liste.txt" | tr -d '\r' | cut -d' ' -f1)"
[ -n "$STAND" ] || fehler "no snapshot listed"

schritt "restore snapshot $STAND into a folder and compare"
rm -rf "$T/zurueck"
BBACKUP_REPO_SCHLUESSEL="$SCHLUESSEL" "${BIN[@]}" restore --ziel "$REPO" --zustand "$LEER" \
    --snapshot "$STAND" --zielordner "$T/zurueck" --teile filestore,addons
diff -r "$QUELLE/filestore" "$T/zurueck/filestore/restored" || fehler "the restored filestore differs"
GEFUNDEN="$(find "$T/zurueck" -name __manifest__.py | head -n 1)"
[ -n "$GEFUNDEN" ] || fehler "the addons were not restored"
diff -r "$QUELLE/addons/mein_modul" "$(dirname "$GEFUNDEN")" || fehler "the restored addons differ"

schritt "verify by content"
"${BIN[@]}" verify --ziel "$REPO" --zustand "$LEER" --repo-schluessel "$SCHLUESSEL" --snapshot "$STAND"

schritt "the recovery key opens the repository too"
BBACKUP_SCHLUESSEL="$(cat "$T/wiederherstellungsschluessel.txt")" "${BIN[@]}" key --ziel "$REPO" --zustand "$LEER"

schritt "a wrong repository key ends with exit code 3"
FALSCH="$(printf '%064d' 7)"
erwarte_rc 3 "${BIN[@]}" list --ziel "$REPO" --zustand "$LEER" --repo-schluessel "$FALSCH"
erwarte_rc 3 "${BIN[@]}" restore --ziel "$REPO" --zustand "$LEER" --repo-schluessel "$FALSCH" \
    --snapshot "$STAND" --zielordner "$T/falsch"
erwarte_rc 3 "${BIN[@]}" list --ziel "$REPO" --zustand "$LEER" --repo-schluessel "no-hex"
[ ! -e "$T/falsch/filestore" ] || fehler "a restore with a wrong key wrote files"

if ist_windows; then
    schritt "'server' says that it runs only under Linux"
    erwarte_rc 2 "${BIN[@]}" server --ziel "$REPO" --dry-run
    grep -q "only under Linux" "$T/aus.txt" || { cat "$T/aus.txt"; fehler "message missing"; }
else
    schritt "server --dry-run: the script inside the program, bbackup calls come back to the program"
    "${BIN[@]}" server --ziel "$REPO" --repo-schluessel "$SCHLUESSEL" --stand "$STAND" --dry-run \
        --arbeit "$T/arbeit" --protokoll "$T/server.log" | tee "$T/server.txt"
    grep -q "DRY RUN" "$T/server.txt" || fehler "the dry run did not say DRY RUN"
    grep -q "$STAND" "$T/server.txt" || fehler "the dry run did not name the snapshot"
    grep -q "the program brings what is needed" "$T/server.txt" || fehler "the script did not use the program"
    grep -q "^BB-PHASE fertig" "$T/server.txt" || fehler "the dry run did not reach its end"
    if grep -q "$SCHLUESSEL" "$T/server.txt" "$T/server.log"; then fehler "the key is in the output or the log"; fi
    erwarte_rc 3 "${BIN[@]}" server --ziel "$REPO" --repo-schluessel "$FALSCH" --dry-run \
        --arbeit "$T/arbeit" --protokoll "$T/server.log"
    erwarte_rc 64 "${BIN[@]}" server --unsinn
    # nothing of the unpacked script is left behind
    REST="$(find "${TMPDIR:-/tmp}" -maxdepth 1 -name 'biricon-restore-*' -user "$(id -un)" -newer "$T/liste.txt" 2>/dev/null | grep -v -- "-$(id -u)\$" || true)"
    [ -z "$REST" ] || fehler "temporary folder left behind: $REST"
fi

echo
echo "SMOKE TEST PASSED: ${BIN[*]} ($VERSION)"
