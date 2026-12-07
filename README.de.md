# Biricon Backup für Odoo 19

🇬🇧 [English version](README.md)

Verschlüsselte, deduplizierte Sicherungen einer Odoo-Instanz – Datenbank,
Filestore, Addons und Konfiguration –, die das laufende System nicht
blockieren.

* **Eigener Prozess.** Die Sicherung ist das eigenständige Programm
  `bbackup`; Odoo startet es nur und liest seinen Status. Kein Worker wird
  belegt, kein Odoo-Zeitlimit greift, und dasselbe Programm stellt Ihre Daten
  auch ohne Odoo wieder her.
* **Datenbank als Strom.** `pg_dump` wird direkt in die Zerlegung geleitet.
  Kein temporärer Dump auf der Platte.
* **Gibt nach.** Niedrigste CPU- und E/A-Priorität, Speichergrenze, Pause
  unter Last, Höchstdauer. Der Lauf nimmt nie exklusive Sperren, startet
  nicht während eines Modul-Updates und beendet seinen Dump, wenn eine
  Strukturänderung auf ihn wartet.
* **Deduplizierung und Verschlüsselung auf Ihrem Server.** Inhaltsabhängige
  Blöcke, AES-256-GCM; Schlüssel verlassen den Server nie unverschlüsselt.
  Ein Wiederherstellungsschlüssel wird einmal angezeigt und muss bestätigt
  werden.
* **Voll- und Differenz-Läufe**; jeder Stand ist für sich vollständig.
* **Ziele:** lokaler Pfad (auch eingehängtes NFS / SMB), SFTP (optional
  `paramiko`), FTP / FTPS, SMB direkt (optional `smbprotocol`), Biricon
  Cloud (Speicher, an den nur angehängt wird, mit signierten Quittungen,
  Stapel-Upload, Unveränderlichkeitsfrist, Zweitstandort).
* **Mehrere Ziele je Plan** mit 3-2-1-Übersicht (Kopien, Medien, außer
  Haus).
* **Wiederherstellung** in eine *neue* Datenbank, wahlweise als
  neutralisierte Testkopie, nach Datum; nie über die laufende Datenbank.
* **Ein ganzer Server zurück auf eine leere Maschine:** Jeder Stand trägt
  ein Umgebungsmanifest (Betriebssystem, PostgreSQL-Rolle und -Erweiterungen,
  Python-Pakete, Commit des Odoo-Kerns mit lokalen Änderungen als Patch, alle
  Addons als Dateien, Dienst-Unit). `restore_server.sh` – Teil des
  Notfallpakets – installiert PostgreSQL, Python, wkhtmltopdf, den Kern, die
  Addons, die virtuelle Umgebung, den Dienst, Datenbank und Filestore auf
  einem leeren Debian 12/13 oder Ubuntu 22.04/24.04, in der Vorgabe
  neutralisiert, und prüft das Ergebnis. Durchgeführt auf leeren Maschinen
  mit jedem dieser vier Systeme: jeweils fehlerfrei, Odoo startet, alle
  Abschlussprüfungen bestanden; eine Demo-Instanz mit 113 Modulen war in
  5½ Minuten wieder aufgebaut – siehe Handbuch, Abschnitt 7.4.
* **Fertige Programme ohne Python:** `biricon-restore` für Linux (x86_64,
  arm64) und Windows (x64) als einzelne Datei von der
  [Release-Seite](https://github.com/Alex0176/odoo-biricon-backup/releases/latest),
  mit `SHA256SUMS`. Unter Linux bringt `biricon-restore server …` einen
  ganzen Server zurück (das Skript steckt im Programm), unter Windows holt das
  Programm die Daten (`list`, `restore`, `verify`, `key`). Das Notfallpaket
  bleibt der Weg ohne Netz – Handbuch, Abschnitt 7.5.
* **Der Wiederherstellungsbefehl steht an jedem Stand:** zwei Zeilen für
  eine leere Linux-Maschine, mit Platzhalter für den Schlüssel.
  Administratoren lassen sich den Befehl auf Wunsch **mit** dem
  Repository-Schlüssel anzeigen und als Notfallblatt drucken; der Schlüssel
  wird dabei nirgends gespeichert, jede Anzeige am Repository vermerkt.
  Kennwörter der Ziele werden nie angezeigt – Handbuch, Abschnitt 7.6.
* **Odoo Enterprise:** wird an `web_enterprise` erkannt; dann – und immer,
  wenn der Kern nicht nachweislich ein Community-Checkout an einem
  öffentlichen Commit ist – wird der Kern selbst als Dateien gesichert, so
  dass eine Wiederherstellung kein fremdes Repository braucht.
* **Prüfung** nach jedem Lauf und wöchentlich (vergleicht die gespeicherten
  Blöcke mit ihren Prüfsummen). Der **automatische Wiederherstellungstest
  mit Bericht** ist eine Leistung der Biricon Cloud, siehe unten.
* **Wiederherstellung auf einen Zeitpunkt:** Basis-Sicherung und laufende
  WAL-Sicherung des PostgreSQL-Clusters im selben Repository-Format,
  Wiederherstellung auf jede Sekunde (über die Kommandozeile; braucht das
  Recht REPLICATION).
* **Zeitfenster und Bandbreitenprofil** in der Zeitzone des Plans; ein
  abgebrochener Lauf wird von selbst wiederholt und lädt nichts doppelt hoch.
* **Im Einsatz:** Das Modul sichert fünf Odoo-19-Instanzen von 0,5 bis
  7,5 GB – erster Voll-Lauf 2 bis 8 Minuten, Folgeläufe übertragen wenige MB,
  die Antwortzeiten bleiben während der Läufe im üblichen Bereich.
* **Dashboard und Status-Symbol.** Je Plan eine Karte, ein Symbol in der
  Titelleiste von Odoo (läuft, wird übertragen, wird getestet, OK oder
  Fehler – mit Link zum Lauf) und alle Wiederherstellungstests mit ihren
  Berichten in einer Liste. Die Ansichten lassen sich in *Mein Dashboard*
  von Odoo legen.
* **Offenes Format** mit Testvektoren: [docs/FORMAT.md](docs/FORMAT.md).

## Unterstützte Umgebungen

| Bereich | Unterstützt |
|---|---|
| Odoo | 19, Community und Enterprise, auf eigenem Linux-Server |
| Betriebssystem | Debian 12 und 13, Ubuntu 22.04 und 24.04 |
| PostgreSQL | 17 und 18 |
| Server-Wiederaufbau (`restore_server.sh`, `biricon-restore server`) | leere Maschine mit Debian 12, Debian 13, Ubuntu 22.04 oder Ubuntu 24.04 |
| Programm `biricon-restore` | Linux x86_64 und arm64 (ganzer Server und Daten), Windows x64 (Daten) |

## Biricon Cloud: Speicher in Österreich, Backups für Sie getestet

Das Modul arbeitet mit jedem Ziel, das Ihnen gehört. Wenn Sie den
Backup-Speicher nicht selbst betreiben möchten oder eine zusätzliche
Sicherung außer Haus und eine getestete Lösung wünschen, können Sie beides
direkt im Modul bei uns buchen:

* **Backup-Speicher als Leistung.** Die Biricon IT Services GmbH verkauft
  Backup-Speicher in ihrem Rechenzentrum in **Brunn am Gebirge,
  Österreich**. Registrierung und Bestellung erfolgen im Modul
  (*Backup → Biricon Cloud*); kein zweites Werkzeug, kein zweites Konto.
* **Ihre Daten bleiben in Europa.** Die Sicherungen liegen in Österreich und
  verlassen Europa nicht.
* **Verschlüsselt, bevor es Ihren Server verlässt.** Der Speicher erhält nur
  verschlüsselte Blöcke. Ohne Ihren Wiederherstellungsschlüssel können wir
  Ihre Daten nicht lesen.
* **Nur anhängen, mit signierten Quittungen.** Ein kompromittierter
  Odoo-Server kann die von ihm geschriebenen Sicherungen weder löschen noch
  überschreiben; jeder Stand wird mit einer signierten Quittung bestätigt.
* **Von uns überwacht.** Wir sehen, ob jede Sicherung vollständig und
  rechtzeitig angekommen ist; wenn nicht, bekommt ein Techniker ein Ticket.
* **Wiederherstellungstest durch uns (optionale Leistung).** Auf Wunsch
  speichern wir Ihr Backup nicht nur, wir *testen* es: Nach einer Sicherung
  wird der Stand in einer abgeschotteten Testumgebung in Österreich
  wiederhergestellt, Odoo als neutralisierte Kopie gestartet (keine E-Mails,
  keine geplanten Aufgaben), geprüft und mit Bildschirmfotos dokumentiert.
  Sie erhalten einen signierten Bericht zurück ins Modul, der drei Dinge auf
  einen Blick zeigt: Das Backup **hat funktioniert**, es **wurde getestet**
  und es **ist aktuell** – mit Start- und Endzeit des Tests und der
  benötigten Wiederherstellungszeit. Danach wird die Testkopie gelöscht.
  Diese Leistung braucht Ihre ausdrückliche Zustimmung, weil Ihr
  Wiederherstellungsschlüssel dafür hinterlegt wird – versiegelt, nur für
  die Testumgebung lesbar; ohne diese Option kann niemand außer Ihnen die
  Sicherungen lesen. Das Zielsystem des Tests richtet sich nach dem
  Betriebssystem der gesicherten Instanz. Konditionen auf Anfrage.

Konditionen: auf Anfrage oder im Bestellassistenten des Moduls.
Mehr: [www.biricon.eu/odoo-backup](https://www.biricon.eu/odoo-backup).

## Handbuch

| | Online lesen | PDF |
|---|---|---|
| Deutsch | [docs/HANDBUCH_DE.md](docs/HANDBUCH_DE.md) | [Biricon-Backup-Handbuch-DE.pdf](docs/Biricon-Backup-Handbuch-DE.pdf) |
| English | [docs/MANUAL_EN.md](docs/MANUAL_EN.md) | [Biricon-Backup-Manual-EN.pdf](docs/Biricon-Backup-Manual-EN.pdf) |

Das Handbuch erklärt das Konzept (Voll- und Differenz-Läufe,
Deduplizierung, Verschlüsselung auf Ihrem Server, Wiederherstellungsschlüssel,
warum der Lauf Odoo nicht blockiert), die Einrichtung, die Ziele, alle Wege
der Wiederherstellung einschließlich des Wiederaufbaus eines ganzen Servers,
die Überwachung, häufige Fragen, die unterstützten Umgebungen und gemessene
Werte. Produktseite und Handbuch als
Webseiten: [www.biricon.eu/odoo-backup](https://www.biricon.eu/odoo-backup).

Die PDFs werden mit `docs/build_manual.py` aus den Markdown-Quellen gebaut
(braucht `wkhtmltopdf`); die Schaubilder erzeugt `docs/img/make_diagrams.py`.

## Installation

`biricon_backup/` in einen Addons-Pfad kopieren und das Modul „Biricon
Backup“ installieren. Voraussetzungen: Odoo 19, Python ≥ 3.10 mit
`cryptography` (ohnehin eine Odoo-Abhängigkeit), PostgreSQL-Clientprogramme
(`pg_dump`, `pg_restore`, `psql`, `createdb`), die nicht älter sind als der
Server. Optional: `paramiko` für SFTP, `smbprotocol` für SMB direkt; für die
Wiederherstellung auf einen Zeitpunkt `pg_basebackup` und `pg_receivewal`
sowie das Recht REPLICATION.

## Kommandozeile (funktioniert ohne Odoo)

```
python3 biricon_backup/cli/bbackup.py init    --ziel /mnt/backup/odoo --db firma
python3 biricon_backup/cli/bbackup.py backup  --ziel /mnt/backup/odoo --db firma \
        --filestore /var/lib/odoo/filestore/firma --addons /opt/addons --konfig /etc/odoo/odoo.conf
python3 biricon_backup/cli/bbackup.py list    --ziel /mnt/backup/odoo --db firma
python3 biricon_backup/cli/bbackup.py restore --ziel /mnt/backup/odoo --db firma_test \
        --datum 2026-11-30 --zielordner /srv/restore --test
python3 biricon_backup/cli/bbackup.py verify  --ziel /mnt/backup/odoo --db firma --alle
python3 biricon_backup/cli/bbackup.py prune   --ziel /mnt/backup/odoo --db firma            # Trockenlauf
python3 biricon_backup/cli/bbackup.py key     --ziel /mnt/backup/odoo --db firma            # Schlüssel prüfen
python3 biricon_backup/cli/bbackup.py pitr check
python3 biricon_backup/cli/bbackup.py pitr base    --ziel /mnt/backup/pitr --db firma
python3 biricon_backup/cli/bbackup.py pitr wal     --ziel /mnt/backup/pitr --db firma
python3 biricon_backup/cli/bbackup.py pitr restore --ziel /mnt/backup/pitr --db firma \
        --zeit 2026-12-05T14:30:00Z --zielordner /srv/pg-restored
```

Ganzer Server auf eine leere Maschine (als root; zuerst mit `--dry-run`):

```
biricon_backup/tools/restore_server.sh --ziel /mnt/backup/odoo --schluessel '<Wiederherstellungsschlüssel>' --dry-run
biricon_backup/tools/restore_server.sh --ziel /mnt/backup/odoo --schluessel '<Wiederherstellungsschlüssel>'
python3 biricon_backup/cli/bbackup.py server plan --ziel /mnt/backup/odoo     # was der Stand weiß
```

Dasselbe ohne Python, mit dem fertigen Programm (Linux x86_64 und arm64;
für Windows `biricon-restore-windows-x86_64.exe`, nur die Daten):

```
B=https://github.com/Alex0176/odoo-biricon-backup/releases/latest/download
wget "$B/biricon-restore-linux-$(uname -m)" "$B/SHA256SUMS"
sha256sum -c --ignore-missing SHA256SUMS && chmod +x biricon-restore-linux-$(uname -m)
./biricon-restore-linux-$(uname -m) selftest
./biricon-restore-linux-$(uname -m) server --ziel /mnt/backup/odoo --schluessel '<Wiederherstellungsschlüssel>' --dry-run
```

Statt `--schluessel` nimmt jedes lesende Kommando auch den Repository-Schlüssel
der Instanz: `--repo-schluessel <hex>` oder `--repo-schluessel-datei <datei>`.
Den vollständigen Befehl samt Schlüssel zeigt Odoo Administratoren am Stand
(*Wiederherstellungsbefehl anzeigen*). Die Programme baut und prüft
`.github/workflows/build-restore.yml`; Quellen dazu in `packaging/`.

Ziele: `/absoluter/pfad`, `sftp://benutzer@host/pfad`,
`ftps://benutzer@host/pfad`, `ftp://…` (ohne TLS),
`smb://benutzer@host/freigabe/pfad`, `cloud:https://server`; das Kennwort des
Ziels kommt aus `BBACKUP_ZIEL_GEHEIMNIS`. `prune` löscht nur mit
`--ausfuehren`.

Die Datenbankverbindung kommt aus `PGHOST`, `PGPORT`, `PGUSER`,
`PGPASSWORD`.

## Tests

```
python -m unittest discover -s biricon_backup/tests -p 'test_lib_*.py'
odoo-bin -d <frische db> -i biricon_backup --test-enable --test-tags /biricon_backup
```

## Beispielbericht

Einen Beispielbericht des Wiederherstellungstests der Biricon Cloud – mit den
drei Aussagen, den Zeiten und Bildschirmfotos – zeigt
[www.biricon.eu/odoo-backup](https://www.biricon.eu/odoo-backup).

## Lizenz

AGPL-3.0-or-later. © Biricon IT Services GmbH.
