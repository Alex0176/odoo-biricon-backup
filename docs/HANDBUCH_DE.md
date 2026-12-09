# Biricon Backup – Handbuch

Verschlüsselte, deduplizierte Sicherungen einer Odoo-19-Instanz: Datenbank,
Filestore, Addons und Konfiguration. Die Sicherung läuft als eigener Prozess,
nie in einem Odoo-Worker, und weicht der laufenden Instanz aus, statt sie zu
blockieren.

Dieses Handbuch gilt für das Modul `biricon_backup` in der Version 19.0.2.2.0
(Stand Dezember 2026). Es gibt es auch als PDF:
[Deutsch](Biricon-Backup-Handbuch-DE.pdf) · [English](Biricon-Backup-Manual-EN.pdf).

## 1. Auf einen Blick

* **Was:** ein Modul für Odoo 19, das Datenbank, Filestore, Addons und
  Konfiguration sichert und wiederherstellt. Quelloffen (AGPL-3).
* **Wohin:** auf einen lokalen Pfad (auch eine eingehängte NFS- oder
  SMB-Freigabe), per SFTP, FTP/FTPS oder SMB direkt, oder in die Biricon
  Cloud. Ein Plan kann mehrere Ziele nacheinander beschreiben.
* **Wie:** Die Daten werden in Blöcke zerlegt, dedupliziert, komprimiert und
  **auf Ihrem Server verschlüsselt**. Das Ziel sieht nur verschlüsselte
  Blöcke.
* **Ohne Stillstand:** Die Sicherung ist ein eigenes Programm mit niedrigster
  Priorität. Sie pausiert bei Last und weicht Modul-Updates aus.
* **Zurück:** Wiederherstellung immer in eine **neue** Datenbank, auf Wunsch
  als neutralisierte Testkopie, nach Datum, auf einen Zeitpunkt (PITR) oder
  im Notfall ganz ohne Odoo mit einem Kommandozeilenwerkzeug. Ein ganzer
  Server lässt sich aus einem Stand auf einer leeren Maschine neu aufbauen
  (Abschnitt 7.4).
* **Nachweis:** Prüfung nach jedem Lauf und wöchentlich: Die gespeicherten
  Blöcke werden zurückgelesen und mit ihren Prüfsummen verglichen. Ein
  automatischer Wiederherstellungstest mit Bericht ist eine Leistung der
  Biricon Cloud (Abschnitt 11.1).

> **Wichtig:** Der Wiederherstellungsschlüssel wird bei der Einrichtung
> **einmal** angezeigt. Gehen Schlüsseldatei auf dem Server,
> Wiederherstellungsschlüssel und Passphrase verloren, kann niemand die
> Sicherungen lesen – auch Biricon nicht.

**Im Einsatz.** Das Modul sichert fünf Odoo-19-Instanzen von 0,5 bis 7,5 GB:
Der erste Voll-Lauf dauert 2 bis 8 Minuten, Folgeläufe übertragen wenige MB,
und die Antwortzeiten der Instanzen bleiben während der Läufe im üblichen
Bereich. Der Wiederaufbau eines ganzen Servers auf einer leeren Maschine ist
auf Debian 12, Debian 13, Ubuntu 22.04 und Ubuntu 24.04 durchgeführt
(Abschnitt 7.4). Die Zahlen dazu stehen in Abschnitt 14 und in Abschnitt 17.

## 2. So funktioniert die Sicherung

### 2.1 Was gesichert wird

| Teil | Wie |
|---|---|
| Datenbank | `pg_dump --format=custom --compress=0` als Strom direkt in den Chunker. Kein Zwischendump auf der Platte. |
| Filestore | Die Dateien, auf die die Datenbank im Augenblick des Dumps verweist. Jede Datei wird gegen ihren SHA-1-Namen geprüft. |
| Addons | **Alle Addons-Pfade der Konfiguration außerhalb des Odoo-Kerns, als Dateien** – auch gekaufte Module ohne Git, über Symlinks eingebundene Module (der Inhalt wird gesichert, der Verweis vermerkt) und nicht eingecheckte Änderungen in Git-Arbeitskopien. Ohne Caches und `.git`; Commit, Remote und „dirty“ werden nur als Zusatzangabe vermerkt, nie als Quelle verwendet. Weitere Pfade lassen sich im Plan ergänzen. |
| Odoo-Kern | Pfad, Git-Remote und **Commit**. Weicht der Arbeitsbaum vom Commit ab, werden die Änderungen als Patch und nicht versionierte Dateien als Dateien mitgesichert. Der Kern selbst wird nicht gesichert (er lässt sich aus dem öffentlichen Repository auf genau diesen Commit holen), außer Sie tragen seinen Pfad im Plan ein. |
| Konfiguration | `odoo.conf` mit geschwärzten Kennwörtern (`********`), dazu ein Manifest: Odoo-Version, installierte Module mit Versionen, Python-Pakete, PostgreSQL-Version, Kodierung und Sortierung. |
| Umgebung | Das **Umgebungsmanifest** (ab 19.0.2.1.0): Betriebssystem, Zeitzone, Locale, Python-Version und virtuelle Umgebung, Systembenutzer, Datenbankrolle und ihre Rechte, PostgreSQL-Erweiterungen, Addons-Pfade, Pfad der Konfiguration und des Datenverzeichnisses, systemd-Unit samt Drop-ins, von Hand installierte Systempakete, Versionen von wkhtmltopdf, node und rtlcss. Es liegt nur im verschlüsselten Stand und geht nie an die Überwachung. Daraus baut `restore_server.sh` einen leeren Server wieder auf (Abschnitt 7.4). |

### 2.2 Der Ablauf

![Ablauf einer Sicherung: Quellen, Zerlegen, Deduplizieren, Verschlüsseln, Ziele](img/ablauf-sicherung-de.svg)

1. **Zerlegen.** Datenbankstrom und Dateien werden in Blöcke (Chunks)
   geschnitten. Der Datenbankstrom wird an Zeilenenden geschnitten, damit
   eine Änderung nur die Blöcke in ihrer Nähe verändert.
2. **Deduplizieren.** Jeder Block bekommt einen Namen, der aus seinem Inhalt
   und einem geheimen Schlüssel berechnet wird. Hat das Ziel einen Block mit
   diesem Namen schon, wird er nicht noch einmal übertragen.
3. **Komprimieren und verschlüsseln.** Neue Blöcke werden komprimiert (zlib)
   und mit AES-256-GCM verschlüsselt – auf Ihrem Server, bevor sie ihn
   verlassen.
4. **Ablegen.** Die Blöcke gehen an das Ziel. Zum Schluss wird der *Stand*
   (Snapshot) geschrieben: eine signierte Liste aller Blöcke, aus denen sich
   genau dieser Zustand wieder zusammensetzen lässt.

### 2.3 Voll und Differenz

Jeder Stand ist **für sich vollständig**; es gibt keine Kette, die reißen
kann. Der Unterschied liegt nur darin, wie viel gelesen und geprüft wird:

* Ein **Differenz-Lauf** liest unveränderte Filestore-Dateien und Addons
  nicht und fragt das Ziel nur nach neuen Blöcken.
* Ein **Voll-Lauf** liest alles und prüft jeden Block am Ziel; das repariert
  auch Lücken.

Die Datenbank wird in beiden vollständig gedumpt (anders ist kein
konsistenter Stand zu haben); unveränderte Teile deduplizieren sich.

### 2.4 Deduplizierung in Zahlen

Gemessen mit PostgreSQL 18 an einem Datenbank-Dump von 53 MB (Zeilen-Chunking
256 KiB / 1 MiB / 4 MiB): unveränderte Datenbank 98,3 % der Bytes
wiederverwendet, 320 Zeilen an zwei Tabellen angefügt 87,7 %, 50 Änderungen
am Tabellenende 94,6 %, 50 über eine ganze Tabelle verstreute Änderungen
50,9 %. Feste 4-MiB-Blöcke kämen nach einem Anfügen auf 7,8 %. Verstreute
Änderungen treffen jeden Block einer Tabelle; das folgt aus der Blockgröße von
1 MiB. Die Werte sind Richtwerte; die Quote Ihrer Datenbank hängt
davon ab, wie sich Ihre Daten ändern.

### 2.5 Verschlüsselung auf Ihrem Server und die Schlüssel

* Der **Repository-Schlüssel** entsteht bei der Einrichtung auf Ihrem Server.
  Er liegt als Datei in `<data_dir>/biricon_backup/<datenbank>/` (Modus
  0600), nie in der Datenbank; dieser Ordner wird nie gesichert.
* Das Ziel – auch die Biricon Cloud – bekommt nur verschlüsselte Blöcke.
  Weil die Blocknamen mit einem geheimen Schlüssel berechnet werden, kann am
  Ziel auch niemand prüfen, ob eine bestimmte bekannte Datei gesichert wurde.
* Der **Wiederherstellungsschlüssel** ist Ihr Ersatzschlüssel für den Fall,
  dass der Server mit der Schlüsseldatei verloren ist. Er wird einmal
  angezeigt (11 Gruppen zu 5 Zeichen). Drucken Sie ihn aus und bewahren Sie
  ihn getrennt vom Server auf. Bei der Einrichtung lässt sich zusätzlich
  eine Passphrase hinterlegen (mindestens 12 Zeichen).
* Jeder Block trägt außen eine Prüfsumme. Damit lässt sich eine Beschädigung
  am Ziel auch ohne Schlüssel erkennen.

### 2.6 Aufbau des Repositorys

Ein *Repository* ist der Ordner am Ziel, in dem die Sicherungen einer
Datenbank liegen. Das Format ist offen dokumentiert
([FORMAT.md](FORMAT.md)), einschließlich Testvektoren.

![Aufbau eines Repositorys: Ordner am Ziel und Stände, die sich Blöcke teilen](img/aufbau-repository-de.svg)

Objekte werden erst fertig geschrieben und dann umbenannt; halbe Objekte
gibt es am Ziel nicht. Blöcke, Schlüsselfächer und Stände werden nach dem
Schreiben nie mehr verändert.

### 2.7 Warum Odoo dabei weiterläuft

Die Sicherung ist das eigenständige Programm `bbackup`. Odoo schreibt nur
eine Auftragsdatei, startet den Prozess und liest später dessen Status. Der
Lauf hält keinen Odoo-Worker fest, hat niedrigste CPU- und E/A-Priorität,
pausiert bei Last und nimmt keine exklusiven Sperren. Die Einzelheiten und
Stellschrauben stehen in Abschnitt 6, die Messwerte in Abschnitt 17.

### 2.8 Odoo Enterprise und Kerne, die sich nicht aus dem Netz holen lassen

Das Modul erkennt die Edition: **Enterprise** liegt vor, wenn das Modul
`web_enterprise` installiert ist oder in irgendeinem Addons-Pfad (auch im
Addons-Verzeichnis des Kerns) liegt. Die Edition steht am Plan und im
Umgebungsmanifest.

Bei Enterprise wird der **gesamte lauffähige Code als Dateien gesichert**:
alle Addons-Pfade (wie immer) **und der Odoo-Kern selbst** – nicht nur sein
Commit. Der lizenzierte Code Ihrer Installation liegt damit verschlüsselt im
Backup; eine Wiederherstellung braucht dafür kein fremdes Repository und
keinen Zugang zum Hersteller. Der Speicherbedarf steigt einmalig um die Größe
des Codes (einige hundert MB, dedupliziert; spätere Läufe übernehmen
unveränderte Dateien).

Dasselbe gilt **unabhängig von der Edition** immer dann, wenn sich der Kern
nicht nachweislich aus dem öffentlichen Repository wiederherstellen ließe.
Das Protokoll des Laufs nennt den Grund:

| Grund | Bedeutung |
|---|---|
| `enterprise` | Enterprise-Edition |
| `kein_git` | der Kern ist kein Git-Arbeitsbaum |
| `paket` | Paketinstallation (deb/rpm/pip) |
| `remote_nicht_oeffentlich` | das Git-Remote ist nicht github.com/odoo/odoo |
| `commit_nicht_oeffentlich` | kein Zweig des Remotes enthält den laufenden Commit (z. B. lokale Commits) |
| `patch_fehlt`, `aenderungen_zu_gross` | lokale Abweichungen, die sich nicht als Patch bzw. Dateiliste sichern lassen |
| `immer` | am Plan ist *Odoo-Kern: Kern immer als Dateien sichern* gewählt |

Nur ein Kern, der nachweislich **Community an einem öffentlichen Commit** ist
(höchstens mit lokalen Änderungen, die als Patch mitgesichert werden), wird
weiter nur als Commit vermerkt und bei der Wiederherstellung per Git geholt.
Das Datenverzeichnis und eine virtuelle Umgebung, die im Kernverzeichnis
liegen, werden dabei ausgelassen, ebenso `.git` und Caches.

`restore_server.sh` stellt einen so gesicherten Kern aus dem Backup an seinen
ursprünglichen Pfad wieder her und greift für den Odoo-Code auf kein
Repository zu; `--dry-run` nennt je Bestandteil die Quelle (*files of the
backup* oder *public Git*).

**Neutralisierte Kopien von Enterprise-Datenbanken.** Eine Testkopie bekommt
wie bisher eine neue `database.uuid`. Zusätzlich entfernt die Neutralisierung
dieses Moduls den Abonnement-Code (`database.enterprise_code`), damit sich
die Kopie nicht mit dem Abonnement der Produktivdatenbank beim Hersteller
meldet; die geplante Aktion der Update-Benachrichtigung ist – wie alle
geplanten Aktionen – aus. Das Ablaufdatum (`database.expiration_date`) wird
**nicht** verändert. Im Modus `--produktiv` bleibt alles, wie es war.

## 3. Voraussetzungen und Installation

**Voraussetzungen**

* Odoo 19 (Community oder Enterprise) auf eigenem Linux-Server; die
  unterstützten Umgebungen stehen in Abschnitt 12.
* Python ab 3.10 mit `cryptography` (ohnehin eine Abhängigkeit von Odoo).
* Die PostgreSQL-Client-Programme `pg_dump`, `pg_restore`, `psql` und
  `createdb`, nicht älter als der Datenbankserver.
* Wahlweise: `paramiko` für SFTP, `smbprotocol` für SMB direkt; für die
  Point-in-Time-Sicherung `pg_basebackup`, `pg_receivewal` und das Recht
  `REPLICATION`.
* Für die Wiederherstellung aus Odoo braucht der Datenbankbenutzer das Recht
  `CREATEDB`.

**Installation**

1. Den Quelltext holen: das Repository
   [github.com/Alex0176/odoo-biricon-backup](https://github.com/Alex0176/odoo-biricon-backup)
   klonen (Zweig `19.0`) oder als
   [ZIP-Datei](https://github.com/Alex0176/odoo-biricon-backup/archive/refs/heads/19.0.zip)
   herunterladen und entpacken.

   ```
   git clone -b 19.0 https://github.com/Alex0176/odoo-biricon-backup.git
   ```

2. Den Ordner `biricon_backup/` in einen Addons-Pfad Ihrer Instanz legen
   (oder den Pfad des Klons in `addons_path` aufnehmen) und Odoo neu starten.
3. In Odoo *Apps → App-Liste aktualisieren*, dann **Biricon Backup**
   installieren.

**Installation im laufenden Betrieb.** Wird das Modul installiert, ohne Odoo
neu zu starten, laden die übrigen Worker und der Cron-Prozess die neuen
Modelle kurz danach. Eine einzelne Logmeldung wie „Missing model“ in diesem
Augenblick ist ohne Bedeutung. Die geplanten Aktionen des Moduls laufen
deshalb erst rund zehn Minuten nach der Installation zum ersten Mal.
Empfohlen ist, Odoo nach der Installation neu zu starten.

**Update auf 19.0.2.1.0.** Dateien austauschen, `-u biricon_backup`, Odoo neu
starten. Es gibt keine Datenmigration; bestehende Pläne bekommen die Option
*Alle Addons-Pfade der Konfiguration* eingeschaltet. Stände älterer Versionen
bleiben lesbar und wiederherstellbar.

**19.0.2.1.1** ändert nur die Wiederherstellung eines ganzen Servers
(`restore_server.sh` und die Programme `biricon-restore`): Der Port des
wiederhergestellten Dienstes kommt aus der gesicherten Dienst-Unit und der
`odoo.conf` statt aus dem Prozess, der die Sicherung gestartet hat; eine
Anmeldeseite, die mit einem Fehler antwortet, wird als eigene Prüfung
(`login_page`) gemeldet statt als Dienst, der nicht antwortet; fehlende
Systempakete werden zuverlässig erkannt. An der Datenbank ändert sich
nichts, ein `-u` ist nicht nötig.

**19.0.2.2.0** bringt das Dashboard, das Menü *Wiederherstellungstests* mit
den Berichten und das Status-Symbol in der Titelleiste (Abschnitt 10). Die
Ergebnisse eines Wiederherstellungstests kommen nicht mehr erst mit dem
stündlichen Abgleich an, sondern innerhalb weniger Minuten. Dateien
austauschen, `-u biricon_backup`, Odoo neu starten; es gibt keine
Datenmigration.

Danach gibt es das Menü **Backup** mit *Dashboard*, *Läufe*, *Stände*,
*Wiederherstellungstests*, *Wiederherstellen*, *Biricon Cloud* und *Konfiguration* (*Repository
einrichten*, *Ziele*, *Repositorys*).

## 4. Einrichtung Schritt für Schritt

**Für die Biricon Cloud gilt eine andere Reihenfolge:** zuerst *Backup →
Biricon Cloud* – registrieren, dann bestellen oder mit dem Kundenkonto
koppeln (Abschnitt 11) – und erst danach Ziel und Repository anlegen. Vorher
lehnt der Server das Repository ab; der Assistent nennt dann den fehlenden
Schritt.

1. **Ziel anlegen.** *Backup → Konfiguration → Ziele → Neu*. Art des Ziels
   wählen und die Angaben eintragen (Abschnitt 5). Mit *Ziel prüfen* testet
   das Modul, ob es dort schreiben kann.
2. **Repository einrichten.** *Backup → Konfiguration → Repository
   einrichten*. Der Repository-Schlüssel entsteht auf Ihrem Server.
3. **Wiederherstellungsschlüssel sichern.** Sie erhalten **einmal** den
   Wiederherstellungsschlüssel. Drucken Sie ihn aus und bestätigen Sie ihn
   durch Eingabe der letzten beiden Gruppen (*Ich habe den Schlüssel
   verwahrt*). Vorher läuft kein Plan.
4. **Plan anpassen.** Es wird ein täglicher Plan angelegt. Im Plan stellen
   Sie ein: was gesichert wird (Filestore, Addon-Pfade, Konfiguration), wann
   (Abstand, Zeitfenster, Zeitzone), die Grenzen (Höchstdauer, Upload-Limit,
   Lastschwellen), die Prüfung nach dem Lauf und wer benachrichtigt wird.
5. **Ersten Lauf starten.** *Jetzt sichern* am Plan. Der erste Lauf ist ein
   Voll-Lauf. Unter *Backup → Läufe* sehen Sie Fortschritt und Ergebnis,
   unter *Backup → Stände* die fertigen Stände. Ein von Hand gestarteter
   Lauf zählt als Lauf des laufenden Zeitraums: Der *Nächste Lauf* rückt um
   den Abstand des Plans weiter, die geplante Aktion startet nicht gleich
   noch einen. Starten Sie keinen Lauf von Hand, beginnt ein neuer Plan beim
   nächsten Takt der geplanten Aktion im Zeitfenster.
6. **Wiederherstellung üben.** Spielen Sie einmal eine Testkopie ein
   (Abschnitt 7). Eine Sicherung, die nie zurückgespielt wurde, ist nur eine
   Vermutung.
7. **Notfallpaket ablegen.** Im Formular des Repositorys *Notfallpaket*
   herunterladen und zusammen mit dem Wiederherstellungsschlüssel
   aufbewahren. Es enthält das Wiederherstellungswerkzeug `bbackup.pyz` und
   das Skript `restore_server.sh` für den Wiederaufbau eines ganzen Servers
   (Abschnitt 7.4), aber keine Schlüssel.

## 5. Sicherungsziele

| Ziel | Zusatzpaket | Merkmale |
|---|---|---|
| Lokaler Pfad (auch eingehängte NFS-/SMB-Freigabe) | keines | Markerdatei schützt vor dem Schreiben in einen leeren Einhängepunkt; Platzreserve |
| FTP / FTPS | keines | FTPS mit geprüftem Zertifikat als Vorgabe |
| SFTP | `paramiko` | festgeschriebener Host-Schlüssel |
| SMB direkt | `smbprotocol` | SMB 2/3 mit Signierung |
| Biricon Cloud | keines | Speicher in Österreich, an den nur angehängt wird; signierte Quittungen |

Nach dem Anlegen eines Ziels: *Ziel prüfen*, ein Voll-Lauf, *Jetzt prüfen*
und eine Wiederherstellung in eine Testkopie.

### 5.1 Lokaler Pfad, NFS und SMB eingehängt

Freigabe einhängen (NFS mit `hard`) und den Ordner eintragen. Im Repository
liegt eine Markerdatei; ist die Freigabe nicht eingehängt, weigert sich die
Sicherung, in den leeren Einhängepunkt zu schreiben. Ein Pfad im
Odoo-Datenverzeichnis oder in einem Addons-Pfad wird abgelehnt, ein Pfad auf
derselben Platte nur mit ausdrücklichem Haken angenommen. Ein lokales Ziel
mit zu wenig freiem Platz bricht den Lauf ab (Parameter `reserve_prozent`,
`reserve_mb`).

### 5.2 FTP / FTPS

Ohne Zusatzpaket (`ftplib`). Vorgabe ist FTPS (explizites TLS, das Zertifikat
wird geprüft); unverschlüsseltes FTP nur mit ausgeschaltetem Haken
*Verschlüsselte Verbindung* – die gesicherten Daten bleiben verschlüsselt,
Benutzername und Kennwort dann nicht. Der Server muss den passiven Modus und
Umbenennen (`RNFR`/`RNTO`) können.

### 5.3 SFTP

Braucht das Python-Paket `paramiko`. Fehlt es, wird die Art als nicht
verfügbar angezeigt. Der Host-Schlüssel wird einmal geholt (*Host-Schlüssel
holen*), angezeigt und festgeschrieben. Die Anmeldung erfolgt mit Kennwort
oder privatem Schlüssel.

### 5.4 SMB direkt

Braucht das Python-Paket `smbprotocol` (SMB 2/3 mit Signierung). Fehlt es,
wird die Art als nicht verfügbar angezeigt. Ebenso lässt sich die Freigabe
einhängen und als *Lokaler Pfad* verwenden (Abschnitt 5.1).

### 5.5 Biricon Cloud

Speicher im Rechenzentrum in Brunn am Gebirge (Österreich). Registrierung
und Bestellung laufen direkt aus dem Modul; Konditionen auf Anfrage.
Reihenfolge: **erst registrieren und bestellen oder koppeln, dann das
Repository anlegen.** Einzelheiten in Abschnitt 11.

### 5.6 Mehrere Ziele je Plan und die 3-2-1-Regel

Ein Plan hat ein Hauptziel und beliebig viele **weitere Ziele** (z. B. erst
die Platte im Haus, dann ein Ziel außer Haus). Jedes Ziel hat sein eigenes
Repository mit eigenem Schlüssel. Ein Durchgang schreibt die Ziele
nacheinander, jedes als eigener Prozess. Fällt ein Ziel aus, laufen die
anderen trotzdem; der Plan gilt erst als erfolgreich gesichert, wenn **alle**
Ziele geschrieben sind, und es gibt eine Erfolgsmeldung je Durchgang, nicht
je Ziel.

Der Plan zeigt die **3-2-1-Regel** an: 3 Kopien (das Original zählt mit),
2 verschiedene Speichermedien, 1 Kopie außer Haus. Ob ein Ziel außer Haus
steht, tragen Sie am Ziel ein (*Standort*; Cloud immer, SFTP und FTP als
Vorgabe). Zwei lokale Pfade auf derselben Platte zählen ehrlich als **ein**
Medium.

## 6. Der Lauf im Betrieb: Die Sicherung blockiert die Instanz nicht

* Der Lauf ist das Programm `cli/bbackup.py` in einem eigenen Prozess. Die
  geplante Aktion schreibt nur eine Auftragsdatei, startet den Prozess und
  kehrt zurück (deutlich unter zwei Sekunden). Odoos Zeit- und Speichergrenzen
  gelten für ihn nicht.
* `pg_dump` liest einen Schnappschuss und hält nur `ACCESS SHARE`-Sperren.
  Lesen und Schreiben in Odoo wird davon nicht blockiert.
* Es verträgt sich nicht mit Strukturänderungen (`ALTER TABLE`, Installation
  und Update von Modulen). Deshalb:
  * kein Start, solange ein Modul „zu installieren / zu aktualisieren / zu
    entfernen“ ist oder eine Sitzung eine exklusive Tabellensperre hält
    (`modul_update_laeuft`);
  * `pg_dump` läuft mit `--lock-wait-timeout=10s` (`ddl_laeuft`);
  * ein Wächter sucht alle 5 s nach Sitzungen, die auf die Sicherung warten.
    Wartet eine länger als 20 s (Parameter `biricon_backup.ddl_wartezeit_s`),
    wird der Dump beendet (`ddl_wartet`). Der Lauf wird 15 Minuten später
    wiederholt, höchstens viermal; Hochgeladenes geht nicht verloren.
  * Trotzdem: Starten Sie kein Modul-Update während einer Sicherung. Nutzen
    Sie vor einem geplanten Update *Für 2 Stunden aussetzen* am Plan. Während
    eines Laufs gibt es die Datei
    `<data_dir>/biricon_backup/<datenbank>/laeuft`; eigene Update-Skripte
    können sie prüfen.
* Priorität: `nice 19`, E/A-Klasse idle, Adressraumgrenze 1,5 GiB,
  `oom_score_adj` +500 – bei Speichernot stirbt die Sicherung, nicht Odoo.
  Funktioniert `systemd-run --user --scope` für den Odoo-Benutzer, läuft die
  Sicherung in einem eigenen Scope mit `MemoryMax=512M`.
* Pause bei Last: 1-Minuten-Last über der Schwelle (Vorgabe 0,8 × Kerne),
  freier Speicher unter der Schwelle (Vorgabe 800 MiB) oder schnell
  wachsender Swap → die Sicherung hört auf zu lesen; über den Rückstau bremst
  das `pg_dump` und den PostgreSQL-Prozess. Nach insgesamt 20 Minuten Pause
  bricht sie ab (`last_zu_hoch`). Eine leere Datei
  `<data_dir>/biricon_backup/<datenbank>/pause` pausiert von Hand.
* Höchstdauer je Plan (Vorgabe 6 h), Upload-Limit in KiB/s, tägliches
  Zeitfenster. Das Zeitfenster gilt in der **Zeitzone des Plans** (Feld
  *Zeitzone*, Vorgabe die des anlegenden Benutzers; bis Version 19.0.1 war es
  UTC – bestehende Pläne behalten beim Update UTC).
* **Bandbreitenprofil** je Plan: eine Zeile je Fenster,
  `HH:MM-HH:MM <KiB/s> [Wochentage]`, z. B.

  ```
  07:00-19:00 512 1-5
  19:00-07:00 0
  ```

  In einem Fenster ersetzt dessen Limit das feste Upload-Limit (`0` =
  unbegrenzt), außerhalb aller Fenster gilt das feste Limit. Wochentage:
  1 = Montag … 7 = Sonntag; ein Fenster über Mitternacht gehört zum Tag, an
  dem es beginnt. Der Lauf rechnet alle 10 s neu, ein Wechsel greift also
  mitten im Lauf. Die Biricon Cloud kann ein niedrigeres Limit vorgeben; es
  gilt das kleinere.
* **Speicherschwelle** (*Pause unter freiem Speicher*, Vorgabe 800 MiB): Das
  Formular zeigt daneben, wie viel Speicher der Server gerade frei hat, und
  warnt, wenn die Schwelle darüber liegt – dann würde nie ein Lauf starten.
  `0` schaltet die Prüfung ab.

**Was gemessen wurde.** In einer Lastmessung (Datenbank 818 MB, Filestore
427 MB) waren die Antwortzeiten von Odoo während eines Voll-Laufs im Median
höchstens 7 % länger als ohne Sicherung; die ganze Tabelle steht in
Abschnitt 17. Im Betrieb von fünf Odoo-19-Instanzen bis 7,5 GB bleiben die
Antwortzeiten während der Läufe im üblichen Bereich (Abschnitt 14).

**Neustart von Odoo.** Ob ein laufender Lauf den Neustart des Odoo-Dienstes
übersteht, hängt davon ab, wie er gestartet wurde. Das Feld *Gestartet mit*
am Lauf zeigt es:

| Gestartet mit | Wann | Beim Neustart des Dienstes |
|---|---|---|
| `systemd` | `systemd-run --user --scope` ist möglich. Das verlangt einen **User-Bus** für den Odoo-Benutzer, also `loginctl enable-linger <benutzer>` (und `XDG_RUNTIME_DIR` in der Dienst-Unit). | Der Lauf liegt in einer eigenen Kontrollgruppe und **läuft weiter**. |
| `popen` | kein User-Bus (der Normalfall bei einem Systemdienst) | Der Lauf gehört zur Kontrollgruppe des Dienstes. Mit der Vorgabe `KillMode=control-group` **beendet systemd ihn zusammen mit Odoo.** Er überlebt nur mit `KillMode=process` oder `mixed`. |

Wird der Lauf beendet, bemerkt das Modul es (`prozess_gestorben`) 30 s nach
dem letzten Lebenszeichen und **wiederholt den Lauf von selbst** nach
15 Minuten (höchstens viermal, erst danach gibt es einen Alarm). Die
Wiederholung übernimmt die verwaiste Sperre, liest die Quellen neu und fragt
das Ziel, welche Blöcke es schon hat: **Was der abgebrochene Lauf hochgeladen
hat, wird nicht noch einmal übertragen.** Ein halber Lauf hinterlässt keinen
Stand – ein Stand entsteht erst mit dem signierten Umschlag am Ende. Planen
Sie Neustarts trotzdem außerhalb des Sicherungsfensters, oder setzen Sie den
Plan vorher mit *Für 2 Stunden aussetzen* still.

**Wann Odoo das Ergebnis sieht.** Der Lauf ist ein eigener Prozess; Odoo
liest seinen Zustand mit der geplanten Aktion alle fünf Minuten – und sofort,
wenn Sie den Lauf im Formular ansehen, am Plan *Status jetzt lesen* drücken
oder eine neue Aktion am Plan starten. *Beendet* und *Dauer* am Lauf sind die
Zeiten des Prozesses, nicht der Zeitpunkt des Einlesens. Im Protokoll des
Laufs steht am Ende eine Zeile `phase times`, die zeigt, wie lange jede Phase
gedauert hat.

## 7. Wiederherstellung

![Wege der Wiederherstellung: aus Odoo in eine neue Datenbank oder Testkopie, im Notfall ohne Odoo, auf einen Zeitpunkt](img/wiederherstellung-de.svg)

| Weg | Wo | Wofür |
|---|---|---|
| Neue Datenbank (*Umzug*) | Odoo, *Backup → Wiederherstellen* | Umzug, Rückkehr zu einem früheren Stand |
| Neutralisierte *Testkopie* | Odoo, *Backup → Wiederherstellen* | Nachsehen, Testen, Üben – ohne dass die Kopie Mails versendet |
| Stand nach Datum | beide Wege oben und die Kommandozeile | „Wie war es am 30. November?“ |
| Notfall ohne Odoo | Kommandozeile, `bbackup.pyz` | neuer Server, Odoo startet nicht mehr |
| Ganzer Server auf eine leere Maschine | `restore_server.sh` als root (Abschnitt 7.4) | Server verloren: Pakete, PostgreSQL, Odoo, Addons, Dienst, Daten in einem Durchgang |
| Dasselbe ohne Python | Programm `biricon-restore` (Abschnitt 7.5) | eine einzige Datei statt Notfallpaket und Python; für Windows eine Fassung, die die Daten holt |
| Fertiger Befehl zu einem Stand | Odoo, am Stand: *Wiederherstellungsbefehl anzeigen* (Abschnitt 7.6) | der vollständige Befehl für die neue Maschine, auf Wunsch mit Schlüssel, als Notfallblatt druckbar |
| Zeitpunkt auf die Sekunde (PITR) | nur Kommandozeile | „unmittelbar vor dem Fehler“ (Abschnitt 8) |

### 7.1 Aus Odoo in eine neue Datenbank

*Backup → Wiederherstellen* (nur Administratoren): jüngsten Stand, ein
**Datum** (der jüngste Stand bis zum Ende dieses Tages) oder einen
bestimmten Stand wählen und einen Namen für die **neue** Datenbank
eintragen. Die laufende Datenbank wird nie überschrieben.

* **Testkopie:** Nach `pg_restore` und bevor irgendein Odoo-Prozess die Kopie
  laden kann, wird sie neutralisiert: Mailserver, geplante Aktionen,
  Zahlungsanbieter, Webhooks, die `neutralize.sql` jedes installierten
  Moduls, neue Datenbank-UUID, leere `web.base.url` sowie Sicherungspläne und
  Cloud-Identität dieses Moduls.
* **Umzug:** ohne Neutralisierung; verlangt den Datenbanknamen ein zweites
  Mal.

Addons und Konfiguration landen in
`<data_dir>/biricon_backup/<datenbank>/restore/<neue datenbank>/`, nie über
laufendem Code. Der Datenbankbenutzer braucht `CREATEDB`.

Die Genauigkeit von „Stand zu einem Datum“ ist der Abstand Ihrer Läufe. Für
eine sekundengenaue Wiederherstellung gibt es die Point-in-Time-Sicherung
(Abschnitt 8).

### 7.2 Notfall ohne Odoo (Kommandozeile)

Für den neuen Server oder wenn Odoo nicht mehr startet. Sie brauchen: das
Werkzeug `bbackup.pyz`, Zugriff auf das Ziel und den
Wiederherstellungsschlüssel (oder die Passphrase).

```
export BBACKUP_SCHLUESSEL='<Wiederherstellungsschlüssel oder Passphrase>'
python3 bbackup.pyz list    --ziel /mnt/backup/odoo
python3 bbackup.pyz restore --ziel /mnt/backup/odoo --datum 2026-11-30 \
        --db firma --zielordner /srv/restore --test
python3 bbackup.pyz verify  --ziel /mnt/backup/odoo --alle
```

`bbackup.pyz` liegt im Repository (`werkzeug/`) und im *Notfallpaket*, das
Sie im Formular des Repositorys herunterladen (es enthält keine Schlüssel).
Es braucht Python ≥ 3.10, `cryptography` und die PostgreSQL-Client-Programme.
Ziele: `/absoluter/pfad`, `sftp://benutzer@host/pfad --host-key SHA256:…`
(Kennwort oder Schlüssel in `BBACKUP_ZIEL_GEHEIMNIS`),
`cloud:https://server --code <Wiederherstellungscode>`. Mit `--test` endet
das Werkzeug nie ohne Neutralisierung; ziehen Sie danach
`odoo-bin neutralize -d <db>` nach, um das SQL jedes Moduls anzuwenden.

**Mit dem Repository-Schlüssel statt des Wiederherstellungsschlüssels.**
Jede Instanz hält den Schlüssel ihres Repositorys in einer Schlüsseldatei
außerhalb der Datenbank (64 Hexadezimalzeichen). Genau diesen Schlüssel nimmt
das Werkzeug auch direkt: `--repo-schluessel <hex>`, `--repo-schluessel-datei
<datei>` (eine Kopie der Schlüsseldatei) oder die Umgebungsvariable
`BBACKUP_REPO_SCHLUESSEL`. Es ist kein neues Format und kein zweiter
Schlüssel – wer ihn hat, liest alle Sicherungen des Repositorys. Ein Schlüssel,
der nicht zu diesem Repository gehört, endet wie ein falscher
Wiederherstellungsschlüssel mit Rückgabewert `3`. Woher Sie den Schlüssel
bekommen, steht in Abschnitt 7.6.

Eine vorhandene Datenbank ersetzen kann nur dieses Werkzeug, mit `--ersetzen`
und bei gestopptem Odoo: Es prüft, dass keine Verbindung offen ist, und
**benennt** die alte Datenbank **um**, statt sie zu löschen.

### 7.3 Vom Zweitstandort der Biricon Cloud

Hat das Repository einen zweiten Standort (Formular des Repositorys, *Liste
der Stände lesen*), bietet der Assistent *Vom Zweitstandort lesen* an; im
Werkzeug `--standort zweit`. Es werden dann nur Stände angeboten, die dort
vollständig liegen; ein Stand, der dort erst teilweise liegt, wird
abgelehnt, statt Standorte zu mischen.

### 7.4 Ganzen Server auf eine leere Maschine wiederherstellen

Für den Fall, dass der Server weg ist. Das Skript `restore_server.sh` baut
aus einem Stand die ganze Umgebung wieder auf – auf einem **leeren** Debian
12/13 oder Ubuntu 22.04/24.04 mit Internetzugang, als `root` gestartet. Es
liegt im Notfallpaket neben `bbackup.pyz` und lässt sich am Repository mit
*Server-Restore-Skript* auch einzeln herunterladen. Es enthält keine
Schlüssel und nichts über Ihren Server: Alles, was es tut, liest es aus dem
Umgebungsmanifest des Stands (Abschnitt 2.1).

**Bestätigte Zielsysteme und Dauer.** Der Wiederaufbau ist auf leeren
Maschinen mit **Debian 12, Debian 13, Ubuntu 22.04 und Ubuntu 24.04**
durchgeführt: jeweils fehlerfrei, Odoo startet, alle Abschlussprüfungen
bestanden. Eine Demo-Instanz mit 113 Modulen war einzeln in 5½ Minuten wieder
aufgebaut, bei sechs gleichzeitigen Läufen in 7½ bis 9½ Minuten. Richtwerte
je Phase, gemessen in zwei Läufen von je rund 8 Minuten auf Debian 13 (einmal
von einem lokalen Ziel, einmal aus der Biricon Cloud):

| Phase | Dauer |
|---|---|
| Vorbereitung | rund 20 s |
| `umgebung` – Pakete, PostgreSQL, Python, Odoo-Kern, virtuelle Umgebung | rund 5½ min |
| `daten_holen` | bis 2 s |
| `datenbank` | 1½ bis 2 min |
| `filestore` | 2 bis 15 s |
| `odoo_start` | rund 1 s |
| `pruefung` | 12 bis 18 s |

Der größte Teil entfällt auf die Installation der Umgebung. Ihre Dauer hängt
von Datenmenge, Netz und Hardware ab.

**Was Sie brauchen:** das Notfallpaket, den Zugang zum Ziel und den
Wiederherstellungsschlüssel oder die Passphrase; für die Biricon Cloud
zusätzlich einen Wiederherstellungscode aus dem Kundenportal.

```
unzip biricon-backup-notfallpaket.zip && chmod +x restore_server.sh

# 1. Nur den Plan ansehen - ändert nichts
 ./restore_server.sh --ziel /mnt/backup/odoo --schluessel 'XXXXX-XXXXX-…' --dry-run

# 2. Wiederherstellen (neutralisierte Kopie, mit Rückfragen)
 ./restore_server.sh --ziel /mnt/backup/odoo --schluessel 'XXXXX-XXXXX-…'

# Biricon Cloud, ohne Rückfragen, für den echten Notfall
 ./restore_server.sh --server https://<server> --code '<Wiederherstellungscode>' \
        --schluessel 'XXXXX-XXXXX-…' --produktiv --ja
```

**Was das Skript der Reihe nach tut**

1. Liest den Stand und zeigt den Plan: Quellsystem, PostgreSQL-Version,
   Python-Version, Odoo-Commit, Addons-Pfade, Dienst, Datenbank.
2. Prüft, ob die Maschine leer ist. Findet es einen Odoo-Kern, die
   Dienst-Unit, die Konfiguration, einen Addons-Pfad oder die Datenbank,
   **bricht es ab** – außer mit `--force` (Dateien werden dann überschrieben,
   eine vorhandene Datenbank wird umbenannt, nie gelöscht).
3. Installiert die Systempakete: Build-Abhängigkeiten (`libpq-dev`,
   `libxml2`/`libxslt`, `libldap`/`libsasl`, `libjpeg`, `zlib` …), Schriften,
   Python in der Version der Quelle, wenn die Distribution sie führt (sonst
   das Standard-Python mit Warnung).
4. Installiert den **PostgreSQL-Server in der Hauptversion des Dumps** – aus
   der Distribution, sonst aus dem Repository des PostgreSQL-Projekts
   (apt.postgresql.org) –, startet ihn, legt die Datenbankrolle mit den
   Rechten der Quelle an (`CREATEDB` ja/nein) und prüft, ob die im Dump
   verwendeten Erweiterungen vorhanden sind. Die Einstellungen des neuen
   Servers werden nur protokolliert, nicht verändert.
5. Installiert **wkhtmltopdf**: Lief auf der Quelle die Fassung mit
   gepatchtem Qt, das offizielle Paket 0.12.6.1-3 von den
   wkhtmltopdf-Releases (Adresse und SHA-256 stehen im Protokoll; mit
   `--wkhtmltopdf-sha256` erzwingen Sie eine bestimmte Prüfsumme), sonst das
   Paket der Distribution. Unter Debian 13 nimmt das Skript dafür von sich
   aus das offizielle Paket der wkhtmltopdf-Releases. `node`/`rtlcss` nur,
   wenn die Quelle sie hatte.
6. Stellt Locale und Zeitzone der Quelle ein, legt Systembenutzer, Gruppe,
   Daten- und Log-Verzeichnis an.
7. Holt den **Odoo-Kern** aus dem Git-Remote der Quelle auf genau den
   gesicherten Commit (ersatzweise von github.com/odoo/odoo) und wendet
   mitgesicherte lokale Änderungen als Patch an. Liegt der Kern im Backup,
   kommt er von dort.
8. Baut die **virtuelle Umgebung** mit den Paketständen der Quelle. Lässt
   sich ein Paket auf der neuen Maschine nicht in dieser Version bauen,
   werden die übrigen einzeln installiert und die fehlenden im Bericht
   genannt.
9. Schreibt **alle Addons aus den Dateien des Backups** an ihre
   ursprünglichen Pfade, stellt Verzeichnis-Symlinks wieder her, schreibt
   die Konfiguration, die Dienst-Unit und ihre Drop-ins.
10. Spielt **Datenbank und Filestore** ein. Im neutralisierten Modus wird
    die Kopie neutralisiert, bevor ein Odoo-Prozess sie laden kann, danach
    läuft `odoo-bin neutralize` für das SQL jedes Moduls.
11. Richtet logrotate für das Odoo-Log ein, aktiviert und startet den
    Dienst.
12. **Abschlussprüfung** und Textbericht: Dienst läuft, `/web/login`
    antwortet 200, Zahl der Tabellen und der installierten Module wie im
    Stand, Zeilenstichprobe, Prüfsummen einer Stichprobe von Anhängen, je
    Website die Startseite (mit Host-Header) – und **jedes installierte
    Modul, dessen Code auf der Maschine fehlt, wird beim Namen genannt.**

**Neutralisiert oder produktiv.** Vorgabe ist `--neutralisieren`: Mailserver,
geplante Aktionen und Zahlungsanbieter sind aus, die Kopie kann nichts nach
außen senden. Für den echten Notfall `--produktiv`: Nichts wird abgeschaltet.
Stellen Sie dann sicher, dass der alte Server wirklich aus ist, bevor zwei
Systeme dieselben Postfächer abrufen und Mails versenden.

**Schlüssel.** Sie geben die Schlüssel als Parameter an (`--schluessel` oder
`--passphrase`, für die Cloud `--code`, für SFTP/FTP/SMB `--ziel-passwort`);
ein Aufruf mit allen Parametern und `--ja` läuft ohne Rückfrage durch.
Das Skript nimmt Geheimnisse sofort aus der Prozessliste (es startet sich
ohne sie neu und reicht sie nur in der Umgebung weiter) und schreibt sie nie
ins Protokoll. **In der Historie Ihrer Shell stehen sie trotzdem:** Beginnen
Sie den Befehl mit einem Leerzeichen (bei `HISTCONTROL=ignorespace`) oder
löschen Sie die Zeile danach mit `history -d <nummer>`. Ohne Spur in der
Historie geht es mit `--schluessel-datei` / `--ziel-passwort-datei` (Datei
mit Modus 0600) oder ohne Parameter – dann fragt das Skript.

**Kennwörter der Konfiguration.** Die gesicherte `odoo.conf` enthält keine
Kennwörter (außer der Plan hat *Kennwörter der Konfiguration behalten*). Das
Skript stellt die Datenbankverbindung auf den lokalen PostgreSQL um
(Anmeldung des Systembenutzers über den Socket, kein Kennwort) und schreibt
ein neues zufälliges Master-Kennwort in die Datei. Andere geschwärzte Werte
nennt das Protokoll; tragen Sie sie wieder ein.

**Wiederholbar.** Bricht das Skript ab (Netz weg, Paket fehlt), starten Sie
es mit denselben Parametern noch einmal: Erledigte Schritte werden
übersprungen, eine halb eingespielte Datenbank wird umbenannt und neu
eingespielt. Das Protokoll liegt unter `/var/log/biricon-restore-<zeit>.log`,
der Bericht unter `/var/lib/biricon-restore/`.

**Weitere Schalter**

| Schalter | Wirkung |
|---|---|
| `--stand` (auch `--snapshot`), `--datum` | genau diesen Stand bzw. den jüngsten bis zu einem Datum statt des jüngsten |
| `--token <token> --server <url> --repo <id>` | Biricon Cloud: ein bereits ausgestelltes Lese-Token statt eines Wiederherstellungscodes |
| `--ergebnis-datei <pfad>` | schreibt die Werte der Abschlussprüfung als JSON (Module, Tabellen, Zeilenstichprobe, Websites, Adresse und Port der wiederhergestellten Instanz, Datenbankname, Pfade) |
| `--db <name>` | anderer Name für die Datenbank |
| `--setze name=wert` | eine Angabe des Stands überschreiben: `benutzer`, `gruppe`, `home`, `kern_pfad`, `kern_remote`, `kern_commit`, `venv`, `konfig_pfad`, `data_dir`, `dienst`, `http_port`, `logfile` |
| `--pakete-wie-vorher` | installiert zusätzlich die Systempakete, die auf der Quelle von Hand installiert waren (soweit die Distribution sie führt); ohne den Schalter nennt der Bericht sie nur |
| `--nginx --domain <name>` | einfacher nginx-Reverse-Proxy für Odoo (mit `/websocket` und den Proxy-Kopfzeilen für `proxy_mode`) |
| `--tls-email <adresse>` | mit `--nginx`: Zertifikat per certbot – nur wenn die Domain schon auf die Maschine zeigt, sonst ein Hinweis |
| `--ohne-start` | den Dienst am Ende nicht starten |
| `--repo-schluessel <hex>`, `--repo-schluessel-datei <datei>` | der Repository-Schlüssel selbst statt Wiederherstellungsschlüssel oder Passphrase (Abschnitte 7.2 und 7.6) |

**Für Programme, die das Skript aufrufen.** Auf der Standardausgabe steht zu
Beginn jeder Phase eine Zeile `BB-PHASE <name>`: `umgebung`, `daten_holen`,
`datenbank`, `filestore`, `odoo_start`, `pruefung`, am Ende `fertig`.
Rückgabewerte: `0` in Ordnung, `3` Schlüssel oder Passphrase falsch oder
nicht zu diesem Repository gehörig, `4` Stand nicht gefunden, `5`
Abschlussprüfung nicht bestanden, `64` unbekannter Schalter; alles andere ist
ein Fehler der Umgebung (siehe Protokoll). Im neutralisierten Modus läuft der
Dienst nach dem Ende des Skripts weiter.

**Was das Skript nicht tut.** Ohne `--nginx` richtet es keinen Reverse-Proxy,
kein TLS und kein DNS ein; die Firewall fasst es nie an. Beides steht am Ende
als Hinweisliste im Bericht. PostgreSQL läuft mit den Vorgaben des Pakets –
passen Sie `shared_buffers` und Verwandte der Maschine an. Eine Datenbank auf
einem **anderen** Host als Odoo wird nicht nachgebaut: Das Skript installiert
PostgreSQL immer lokal.

**Stände älterer Versionen.** Ein Stand von 19.0.2.0.0 oder älter hat kein
Umgebungsmanifest. Das Skript liest dann, was die gesicherte `odoo.conf`
hergibt (Addons-Pfade, Datenverzeichnis, Port), fragt die fehlenden Angaben
ab (oder nimmt sie aus `--setze`) und verwendet sonst diese Vorgaben:
Benutzer `odoo`, Heimatverzeichnis `/opt/odoo`, Kern `/opt/odoo/odoo`,
virtuelle Umgebung `/opt/odoo/venv`, Konfiguration `/etc/odoo/odoo.conf`,
Datenverzeichnis `/var/lib/odoo`, Dienst `odoo.service`. Der Commit des Kerns
ist dann unbekannt: Es wird der aktuelle Stand des Zweigs der Odoo-Version
geholt, und es wird eine einfache Dienst-Unit erzeugt.

**Welche Dienst-Unit im Stand steht.** Der Lauf nimmt die systemd-Unit auf,
zu der das Odoo gehört – aber nur, wenn sie plausibel ist: keine flüchtige
Unit (`run-….service`, `….scope`, wie sie bei einem von Hand gestarteten Lauf
aus `odoo shell`, einem Skript oder `systemd-run` entsteht), mit Unit-Datei,
und ihr `ExecStart` nennt die Konfigurationsdatei dieser Instanz (`-c` /
`--config`) bzw. deren `odoo-bin`. Passt die Unit des startenden Prozesses
nicht, sucht der Lauf unter den Diensten der Maschine denjenigen mit
derselben Konfigurationsdatei; den zuletzt erkannten Dienst merkt er sich.
Findet sich keiner, bleibt der Dienst im Stand leer, das Protokoll des Laufs
enthält eine Warnung, und die Wiederherstellung erzeugt die einfache
Dienst-Unit `odoo.service` aus Benutzer, virtueller Umgebung, `odoo-bin` und
Konfiguration (anderer Name: `--setze dienst=…`).

**Ausprobieren ohne root.** `--dry-run` zeigt jeden Schritt, ohne etwas zu
ändern. Mit `RESTORE_ROOT=/ein/praefix ./restore_server.sh …` schreibt das
Skript alle Dateien unter dieses Präfix und protokolliert Systembefehle
(`apt`, `systemctl`, `useradd` …) nur.

Üben Sie den Wiederaufbau einmal auf einer Wegwerf-Maschine; dann kennen Sie
Ihre eigene Zeit.

### 7.5 Das Programm `biricon-restore`: ohne Python, für Linux und Windows

Auf einer leeren Maschine fehlt alles – auch Python und das Paket
`cryptography`, die `bbackup.pyz` braucht. Deshalb gibt es das Werkzeug
zusätzlich als **fertiges Programm in einer einzigen Datei**:

| Datei | System | Kann |
|---|---|---|
| `biricon-restore-linux-x86_64` | Linux, Intel/AMD 64 Bit | alles: `server` (ganzer Server), `list`, `restore`, `verify`, `key` … |
| `biricon-restore-linux-aarch64` | Linux, ARM 64 Bit | wie oben |
| `biricon-restore-windows-x86_64.exe` | Windows x64 | nur die Daten: `list`, `restore` (in einen Ordner oder eine vorhandene PostgreSQL), `verify`, `key` |

Das Programm enthält `bbackup`, die Bibliotheken für SFTP, SMB und zstd und
– unter Linux – das Skript `restore_server.sh`. `biricon-restore server …`
packt das Skript in einen privaten temporären Ordner aus (nur für den
aufrufenden Benutzer lesbar), führt es aus und räumt danach auf; das Skript
liest das Repository dann mit dem Programm selbst und installiert dafür weder
Python noch Pakete. Alle Schalter sind dieselben wie in Abschnitt 7.4. Unter
Windows meldet `server`, dass es nur unter Linux läuft.

**Holen und prüfen.** Die Programme liegen auf der Release-Seite des Moduls,
zusammen mit der Datei `SHA256SUMS`:

```
B=https://github.com/Alex0176/odoo-biricon-backup/releases/latest/download
wget "$B/biricon-restore-linux-$(uname -m)" "$B/SHA256SUMS"
sha256sum -c --ignore-missing SHA256SUMS        # muss "OK" melden
chmod +x biricon-restore-linux-$(uname -m)
./biricon-restore-linux-$(uname -m) selftest    # prüft die Kryptografie des Programms gegen die Testvektoren
```

Unter Windows (PowerShell): `curl.exe -fLO $B/biricon-restore-windows-x86_64.exe`,
dann `Get-FileHash .\biricon-restore-windows-x86_64.exe -Algorithm SHA256` und
mit `SHA256SUMS` vergleichen. Die Prüfsumme aus derselben Quelle schützt vor
einem beschädigten Download; gegen eine ausgetauschte Datei hilft nur der
Vergleich mit einem Wert, den Sie vorher notiert haben. Die Adresse steht im
Systemparameter `biricon_backup.programm_url` (für einen eigenen Spiegel).

**Wiederherstellen.**

```
./biricon-restore-linux-x86_64 server --ziel /mnt/backup/odoo --schluessel 'XXXXX-XXXXX-…' --dry-run
./biricon-restore-linux-x86_64 server --ziel /mnt/backup/odoo --schluessel 'XXXXX-XXXXX-…'
./biricon-restore-linux-x86_64 list   --ziel /mnt/backup/odoo
```

Das **Notfallpaket** (`bbackup.pyz` + `restore_server.sh`) bleibt der Weg, der
ohne Netz zur Release-Seite auskommt: Es liegt bei Ihnen, nicht im Internet.
Legen Sie am besten beides zu Ihren Notfallunterlagen.

Die Programme baut der Workflow `.github/workflows/build-restore.yml` aus dem
Quelltext (PyInstaller, feste Versionen von Python und allen direkt
verwendeten Paketen). Er prüft jedes **fertige** Programm, bevor es
veröffentlicht wird: Version, Selbsttest, Wiederherstellung eines frisch
erzeugten Test-Repositorys mit dem Repository-Schlüssel, Abbruch bei falschem
Schlüssel, unter Linux zusätzlich `server --dry-run` – auch in Containern der
vier unterstützten Systeme ohne Python. Die Linux-Programme brauchen
mindestens die C-Bibliothek von Ubuntu 22.04 (glibc 2.35). Liegt `/tmp` auf
einem Dateisystem mit `noexec`, setzen Sie `TMPDIR` auf einen anderen Ordner.

Wer statt des fertigen Programms den Python-Einstieg
`packaging/biricon_restore.py` aus dem Quelltext startet, braucht das Paket
`python3-cryptography`; das fertige Programm bringt es mit.

### 7.6 Der Wiederherstellungsbefehl an jedem Stand

Im Notfall soll niemand Schalter zusammensuchen müssen. Deshalb steht **an
jedem Stand** der fertige Befehl für eine leere Linux-Maschine – zwei Zeilen:
das Programm holen, den Server wiederherstellen.

```
U="https://github.com/Alex0176/odoo-biricon-backup/releases/latest/download/biricon-restore-linux-$(uname -m)"; (wget -qO biricon-restore "$U" || curl -fsSLo biricon-restore "$U") && chmod +x biricon-restore
./biricon-restore server --ziel /mnt/backup/odoo --stand 20261205T010203Z-0a1b2c3d --repo-schluessel '<SCHLUESSEL>' --neutralisieren
```

* **Am Stand** (Formular und – als ausblendbare Spalte – Liste) und in der
  internen Erfolgsmeldung eines Laufs steht der Befehl immer mit dem
  Platzhalter `<SCHLUESSEL>`.
* **Wiederherstellungsbefehl anzeigen** – am Stand, am Repository und am Plan –
  öffnet einen Assistenten mit vier Fassungen: mit dem Programm (oben), mit
  dem Notfallpaket (`./restore_server.sh …`), nur die Daten mit
  `python3 bbackup.pyz restore …` und nur die Daten unter Windows. Jede hat
  einen Kopierknopf. Am Repository und am Plan gilt der Befehl ohne Auswahl
  für den jeweils jüngsten Stand.
* **Mit Schlüssel anzeigen** setzt den Repository-Schlüssel ein
  (`--repo-schluessel`, Abschnitt 7.2). **Notfallblatt drucken** öffnet eine
  Druckansicht auf einer Seite: Datum, Instanz, Repository, Ziel, Stand und
  die Befehle.
* Die Vorgabe ist die **neutralisierte** Kopie (`--neutralisieren`). Für den
  echten Notfall haken Sie *Produktive Wiederherstellung* an oder ersetzen
  den Schalter durch `--produktiv`.

**Was der Befehl nicht enthält.** Das Kennwort eines SFTP-, FTP- oder
SMB-Ziels wird nie angezeigt: Im Befehl steht `--ziel-passwort
'<ZIEL-KENNWORT>'` (bei Anmeldung mit privatem Schlüssel
`--sftp-schluessel-datei '<DATEI-MIT-PRIVATEM-SCHLUESSEL>'`); der gespeicherte
Fingerabdruck des SFTP-Servers steht als `--host-key` dabei. Für die Biricon
Cloud stehen Server und Repository im Befehl, für den Wiederherstellungscode
aber `--code '<WIEDERHERSTELLUNGSCODE>'`: Den Code stellt das Kundenportal
aus, wenn er gebraucht wird; er gilt nur begrenzte Zeit und lässt sich nicht
auf Vorrat ausdrucken. Ein lokaler Pfad muss auf der neuen Maschine am selben
Ort eingehängt sein.

**Sicherheit des Schlüssels.**

* Den Befehl **mit** Schlüssel sehen nur Administratoren (Gruppe
  *Einstellungen*), und nur nach dem bewussten Schritt *Mit Schlüssel
  anzeigen*.
* Der Schlüssel wird dafür aus der Schlüsseldatei gelesen und **nirgends
  gespeichert**: nicht in der Datenbank (das Feld ist berechnet, der Datensatz
  des Assistenten enthält ihn nicht), nicht in Nachrichten, Benachrichtigungen
  oder im Log; er geht nie an den Server der Biricon Cloud. Die Druckansicht
  wird nicht zwischengespeichert und lädt nichts von außen.
* **Jede Anzeige wird am Repository als Notiz festgehalten:** wer, wann,
  welcher Stand – ohne den Schlüssel.
* **Wer diesen Befehl hat, kann alle Sicherungen dieses Repositorys lesen.**
  Verwahren Sie ihn wie den Wiederherstellungsschlüssel: im Passwortmanager
  oder ausgedruckt im Tresor, getrennt vom Server. Versenden Sie ihn nicht
  per E-Mail oder Chat.
* Ein Geheimnis, das als Parameter übergeben wird, landet in der Historie der
  Shell, und es ist für die Dauer des Aufrufs in der Prozessliste der Maschine
  sichtbar: Das Skript startet sich zwar sofort ohne die Geheimnisse neu, das
  Programm `biricon-restore` selbst behält seine Aufrufzeile aber bis zum
  Ende. Auf einer frischen Maschine, an der nur Sie arbeiten, ist das
  unerheblich; sonst legen Sie den Schlüssel in eine Datei
  (`--repo-schluessel-datei`, Modus 0600) und löschen sie danach.

Der Wiederherstellungsschlüssel und die Passphrase bleiben daneben gültig:
Statt `--repo-schluessel` nimmt jeder der Befehle auch `--schluessel`.

## 8. Point-in-Time-Sicherung (PITR über WAL)

> **Voraussetzung:** Die Sicherung braucht das Recht `REPLICATION` für den
> Datenbankbenutzer; die Wiederherstellung auf einen Zeitpunkt läuft über die
> Kommandozeile.

Ein Plan der Art *Point-in-Time* sichert den **ganzen PostgreSQL-Cluster**
(alle Datenbanken des Servers, nicht nur die von Odoo):

* **Basis-Lauf:** `pg_basebackup` als tar-Strom über eine Pipe direkt in den
  Chunker (kein Zwischenstand auf der Platte). Der Strom wird entlang der
  Dateien des Clusters zerlegt; unveränderte Tabellendateien deduplizieren
  sich deshalb von Basis zu Basis.
* **WAL-Lauf** (z. B. alle 15 Minuten): `pg_receivewal` holt über einen
  Replikations-Slot alles bis zur aktuellen Position; fertige Segmente und
  das angefangene Segment werden als Blöcke gespeichert. Erst wenn der Stand
  am Ziel bestätigt ist, werden die lokalen Segmente entfernt.
* Jeder Stand verweist auf das Basis-Backup **und** auf alle Segmente seit
  dessen Beginn – er ist für sich vollständig. Alles liegt im selben
  Repository-Format (verschlüsselt, dedupliziert, jedes Ziel einschließlich
  Cloud). Nach *Neue Basis alle n Tage* (Vorgabe 7) beginnt die Segmentliste
  neu.
* Fehlt ein Segment in der Folge, endet der Lauf mit einem Fehler und
  verlangt eine neue Basis, statt eine lückenhafte Kette zu speichern.
* **Aufbewahrung:** Weil jeder Stand für sich vollständig ist, darf die
  Aufbewahrung (auch die der Biricon Cloud) ältere WAL-Stände entfernen: Der
  jüngste Stand einer Basis deckt alle Zeitpunkte seit deren Ende ab. Wie
  weit Sie **vor** die aktuelle Basis zurückkönnen, bestimmt allein, wie
  lange Stände der älteren Basen aufbewahrt werden (tägliche / wöchentliche
  Stufen entsprechend wählen).

**Voraussetzungen** (Knopf *Voraussetzungen prüfen* am Plan, oder
`bbackup pitr check`): Der Datenbankbenutzer braucht das Recht `REPLICATION`
(`ALTER ROLE odoo REPLICATION;`) und einen `replication`-Eintrag in
`pg_hba.conf`; `wal_level` mindestens `replica`, ein freier WAL-Sender und
ein freier Replikations-Slot; `pg_basebackup` und `pg_receivewal` auf dem
Odoo-Server. Fehlt etwas, sagt der Plan genau was, und ein Lauf endet sauber
mit `rechte`, ohne etwas zu schreiben. Der Plan braucht ein eigenes
Repository.

> **Achtung:** Der Replikations-Slot hält WAL auf dem Datenbankserver fest,
> bis die Sicherung es abgeholt hat. Laufen die WAL-Läufe nicht mehr, wächst
> `pg_wal`. Setzen Sie `max_slot_wal_keep_size` als Obergrenze, und entfernen
> Sie den Slot, wenn Sie den Plan aufgeben: Plan archivieren, dann
> *Replikations-Slot entfernen* (oder `bbackup pitr drop-slot --slot …`).

**Wiederherstellen auf einen Zeitpunkt** – mit dem Werkzeug, in einen
**neuen** Ordner, auf einem Rechner mit derselben PostgreSQL-Hauptversion:

```
export BBACKUP_SCHLUESSEL='<Wiederherstellungsschlüssel oder Passphrase>'
python3 bbackup.pyz pitr restore --ziel /mnt/backup/pitr \
        --zeit 2026-12-05T14:30:00Z --zielordner /srv/pg-wiederhergestellt
pg_ctl -D /srv/pg-wiederhergestellt -o "-p 5433 -c listen_addresses=127.0.0.1" -w start
```

Das Werkzeug entpackt das Basis-Backup, legt die Segmente daneben
(`<zielordner>.wal`), trägt `restore_command` und `recovery_target_time` ein
und schreibt die nächsten Schritte nach `NEXT-STEPS.txt`. PostgreSQL spielt
das WAL bis zum Zeitpunkt ein und öffnet sich dann zum Schreiben. Danach
holen Sie die gewünschte Datenbank mit `pg_dump` heraus oder stellen den
Dienst um. Ohne `--zeit` wird bis zum Ende des gesicherten WAL eingespielt.
Die Zeit ist UTC. Früheste mögliche Zeit ist das Ende des ältesten
Basis-Backups, späteste das Ende des jüngsten WAL-Laufs. Basis-Backups mit
zusätzlichen Tablespaces werden nicht unterstützt. Unter Debian/Ubuntu liegt
`postgresql.conf` außerhalb des Datenverzeichnisses und muss vor dem Start
dazukopiert werden.

## 9. Prüfung und Aufbewahrung

### 9.1 Prüfung

Nach jedem Lauf (Einstellung am Plan): *alle Chunks vorhanden* oder
*Inhaltsstichprobe* (Vorgabe 2 % sowie Manifest und alle Indizes: laden,
entschlüsseln, Namen nachrechnen). Wöchentlich prüft die geplante Aktion den
jüngsten Stand erneut. *Jetzt prüfen* prüft 100 %. Eine fehlgeschlagene
Prüfung erzeugt eine Aktivität und macht den nächsten Lauf zum Voll-Lauf.

`bbackup verify --schnell` prüft nur die äußeren Prüfsummen (ohne
Entschlüsseln).

### 9.2 Automatischer Wiederherstellungstest mit Bericht

Automatischer Wiederherstellungstest mit Bericht: Leistung der Biricon Cloud.
Er wird im Bestellassistenten gebucht, seine Berichte erscheinen im Modul,
siehe Abschnitt 11.1. Wenn Sie eine Wiederherstellung selbst prüfen wollen,
spielen Sie eine neutralisierte Testkopie ein (Abschnitt 7.1) oder bauen Sie
einen ganzen Server auf einer Ersatzmaschine wieder auf (Abschnitt 7.4).

### 9.3 Aufbewahrung

Die Aufbewahrung (letzte / täglich / wöchentlich / monatlich / jährlich) lässt
sich für selbst verwaltete Ziele einschalten. Erst werden Stände entfernt,
dann Blöcke, auf die kein verbleibender Stand verweist – nur Blöcke, die
älter als 24 h sind, damit ein laufender Lauf nie Schaden nimmt. In der
Biricon Cloud kann der Client nichts löschen; dort wendet der Server die
vereinbarte Aufbewahrung an.

## 10. Überwachung und Benachrichtigung

* **Dashboard.** *Backup → Dashboard* zeigt je Plan eine Karte: Zustand,
  Zeitpunkt, Dauer und Größe des letzten Laufs, die Deduplizierungsquote,
  die Erfolgsquote, den Stand der 3-2-1-Regel und den nächsten geplanten
  Lauf. Ist der Wiederherstellungstest der Biricon Cloud gebucht, stehen
  darunter die drei Aussagen des letzten Tests samt Wiederherstellungszeit;
  *Bericht* lädt den signierten PDF-Bericht, *Tests* öffnet die Testreihe,
  *Läufe* die Läufe des Plans.

![Dashboard: Karte eines Plans mit letztem Lauf, den drei Aussagen des Wiederherstellungstests und den Schaltflächen Bericht, Tests und Läufe](img/dashboard-de.png)

* **Symbol in der Titelleiste.** Neben dem Nachrichten- und dem
  Aktivitäten-Symbol steht ein Schild mit dem Zustand der Sicherungen:
  **Läuft**, **Wird übertragen** (mit Fortschritt), **Wird getestet**,
  **OK** – oder ein roter Punkt bei einem Fehler. Ein Klick öffnet die Liste
  der Pläne mit ihrem Zustand; ein Klick auf einen Plan führt zum
  zugehörigen Lauf oder Test, bei einem Fehler also direkt zu dem Lauf, der
  fehlgeschlagen ist. Das Symbol sehen nur Benutzer mit Zugriff auf die
  Sicherungen, und erst, wenn ein Plan gelaufen ist.

![Symbol in der Titelleiste in drei Zuständen: wird übertragen, wird getestet, OK und getestet](img/titelleiste-de.png)

* **Wiederherstellungstests und Berichte.** *Backup →
  Wiederherstellungstests* listet jeden Test der Biricon Cloud mit Ergebnis,
  den drei Aussagen, Ende des Tests, Wiederherstellungszeit und Zahl der
  Bildschirmfotos; *Bericht (PDF)* in der Zeile lädt den Bericht. Filter:
  bestanden, fehlgeschlagen oder ausgefallen, geplant oder laufend, mit
  Bericht; die Diagrammansicht zeigt die Wiederherstellungszeit im Verlauf.
  Die Berichte enthalten Bildschirmfotos mit Geschäftsdaten und lassen sich
  deshalb nur von Benutzern öffnen, die Backups verwalten dürfen.

![Liste der Wiederherstellungstests mit Ergebnis, den drei Aussagen, Wiederherstellungszeit und Bericht als PDF](img/wiederherstellungstests-de.png)

* **In das eigene Dashboard legen.** Das Dashboard, die Liste und das
  Diagramm der Wiederherstellungstests sowie das Diagramm der Läufe lassen
  sich in *Dashboards → Mein Dashboard* von Odoo aufnehmen: Ansicht öffnen,
  Filter wählen, dann im Menü neben dem Suchfeld *Favoriten → Zu meinem
  Dashboard hinzufügen*. Dafür muss in Odoo die App *Dashboards* (`board`)
  installiert sein; das Modul selbst braucht sie nicht.
* **Benachrichtigen.** Am Plan tragen Sie unter *Benachrichtigen* die
  Benutzer ein, die Meldungen bekommen. Meldungen sind interne Aktivitäten
  und Notizen am Plan; das Modul schreibt nie an Ihre Kunden.
* **Alarme.** Es gibt eine Meldung, wenn ein Lauf fehlschlägt (*Sicherung
  fehlgeschlagen*, mit Ziel und Fehlercode), wenn die Prüfung Fehler findet
  und wenn eine Sicherung **überfällig**
  ist, also länger als die am Plan eingestellte Zahl von Stunden kein
  erfolgreicher Lauf zustande kam. Ein Lauf, der absichtlich ausgewichen ist
  (Last, Modul-Update, Neustart), wird erst wiederholt und meldet sich erst
  nach den Wiederholungen.
* **Erfolgsmeldung.** Auf Wunsch gibt es nach jedem erfolgreichen Durchgang
  eine kurze Notiz mit Größe, neu gespeicherter Menge und Zielen; sie lässt
  sich abschalten.
* **Überwachung durch Biricon.** Läufe in die Biricon Cloud werden der
  Biricon-Überwachung gemeldet (Zahlen, Codes und Zeiten – nie Dateinamen,
  Pfade unterhalb des Filestores oder Inhalte). Für andere Ziele ist das ein
  eigener Dienst (auf Anfrage) und braucht den Haken *An Biricon melden*.

## 11. Biricon Cloud

Die Biricon Cloud ist ein Sicherungsziel, das Biricon betreibt: Speicher im
Rechenzentrum in **Brunn am Gebirge (Österreich)**. Die Sicherungen werden
in Österreich gespeichert und **verlassen Europa nicht**; sie werden schon
auf Ihrem Server verschlüsselt, der Speicher erhält nur verschlüsselte
Blöcke. Die Bestellung läuft direkt aus dem Modul – kein zweites Werkzeug,
kein zweites Konto; Konditionen auf Anfrage oder im Bestellassistenten. Auf
Wunsch und nur mit Ihrer ausdrücklichen Einwilligung testet Biricon die
Sicherungen zusätzlich durch eine Wiederherstellung in einer abgeschotteten
Testumgebung in Österreich (Abschnitt 11.1).

*Backup → Biricon Cloud → Registrieren / Bestellen*:

1. **Registrieren** – sendet den öffentlichen Schlüssel dieser Instanz, den
   Firmennamen, die Odoo-Version und Ihre E-Mail-Adresse. Nichts aus Ihrer
   Datenbank.
2. **Koppeln** – Kopplungslink öffnen, im Portal anmelden, bestätigen.
3. **Bestellen** – der Assistent zeigt das Angebot des Servers und führt
   durch die Bestellung. *Status aktualisieren* fragt den Server nach dem
   Stand der Freischaltung.

**Erst danach** ein Ziel der Art *Biricon Cloud* anlegen und ein Repository
einrichten (Abschnitt 4). Ein Repository braucht eine registrierte Instanz
mit Paket; fehlt etwas, sagt der Assistent, welcher Schritt noch offen ist. Der Server sieht immer nur verschlüsselte Blöcke, die Liste der
Blocknamen je Stand, Größen und Zeiten. Er bestätigt jeden Stand mit einer
signierten Quittung. Das Modul kann in der Cloud nichts löschen.

Notfall ohne den alten Server: ein Wiederherstellungscode aus dem
Kundenportal und Ihr Wiederherstellungsschlüssel (`--code`). Biricon allein
kann nichts lesen.

Die Serveradresse ist der Systemparameter `biricon_backup.cloud_url` (nur
`https://`).

Was das Modul nutzt, wenn der Server es anbietet (es fragt die Fähigkeiten
ab und arbeitet sonst wie bisher):

* **Stapel-Upload:** Blöcke unter 1 MiB gehen gebündelt in einer Anfrage
  statt einzeln; ein abgelehnter Stapel wird einzeln nachgeliefert.
* **Eigene Adresse der Datenebene:** Nennt der Server einen Upload-Dienst,
  gehen Daten dorthin, die Steuerung weiter an die Hauptadresse.
* **Bandbreitenprofil des Servers:** wird eingehalten (das kleinere Limit
  gilt).
* **Unveränderlichkeit:** Das Repository zeigt, wie viele Tage ein Stand auf
  dem Server nicht gelöscht werden kann, und bis wann der jüngste geschützt
  ist; jeder Stand zeigt seine Frist.
* **Zweiter Standort:** Das Repository zeigt, ob es einen gibt, wann er
  zuletzt abgeglichen wurde und wie viele Stände dort noch fehlen. Eine
  Wiederherstellung kann von dort lesen (Abschnitt 7.3).

Die Anzeige wird mit *Liste der Stände lesen* am Repository aufgefrischt.

### 11.1 Zusatzleistung der Biricon Cloud: Wiederherstellungstest nach dem Backup

Eine Zusatzleistung, die **nur beim Anbieter** läuft: Nach einem Backup holt
eine abgeschottete Testumgebung den Stand, stellt ihn vollständig wieder her,
startet Odoo neutralisiert, prüft das Ergebnis und liefert einen PDF-Bericht.
Das Modul selbst führt solche Tests nicht aus und bietet sie für andere Ziele
nicht an; es bucht die Leistung, hinterlegt den Schlüssel und zeigt die
Berichte. Umfang und Konditionen kommen vom Server und stehen im
Bestellassistenten.

Der Test läuft nach dem Backup in einer abgeschotteten Testumgebung in
Österreich. Das Zielsystem des Tests richtet sich nach dem Betriebssystem der
gesicherten Instanz. Der signierte Bericht mit Bildschirmfotos kommt zurück
ins Modul.

**Ohne diese Option kann der Anbieter Ihre Daten nicht lesen** – daran ändert
sich nichts. Mit ihr erlauben Sie ausdrücklich, dass Sicherungen in der
Testumgebung des Anbieters testweise wiederhergestellt werden; der Bericht
enthält Bildschirmfotos mit Geschäftsdaten. Die Einwilligung ist widerrufbar.

1. **Buchen.** Im Bestellassistenten (*Backup → Biricon Cloud*) unter
   *Zusatz: Wiederherstellungstest nach dem Backup* die Option anhaken, die
   Einwilligung des Anbieters lesen und bestätigen. Enthält das gewählte
   Paket den Test nicht, wählen Sie zusätzlich eine Testoption.
2. **Schlüssel hinterlegen.** Am Repository *Schlüssel für den
   Wiederherstellungstest hinterlegen*: Wiederherstellungsschlüssel eingeben
   und die Einwilligung bestätigen. Das Modul prüft, dass es der Schlüssel
   dieses Repositorys ist, und **versiegelt ihn auf Ihrem Server** für den
   öffentlichen Schlüssel der Testumgebung, bevor er gesendet wird. Der
   Cloud-Server und sein Speicher können das Siegel nicht öffnen; der
   Schlüssel wird nicht in der Datenbank gespeichert und steht in keinem
   Protokoll. Ohne hinterlegten Schlüssel findet kein Test statt.
3. **Widerrufen.** *Schlüssel für den Wiederherstellungstest widerrufen* am
   Repository löscht das Siegel auf dem Server sofort.
4. **Berichte.** Solange nach einer Sicherung ein Testergebnis aussteht,
   fragt das Modul alle fünf Minuten nach, sonst mit dem stündlichen
   Abgleich (oder *Status aktualisieren*). Alle Tests mit ihren Berichten
   stehen unter *Backup → Wiederherstellungstests*. Am Repository und im
   Dashboard
   stehen drei Aussagen mit Status und Beleg – **Backup hat funktioniert**,
   **Backup wurde getestet**, **Backup ist aktuell** –, dazu Beginn und Ende
   des Tests, die Wiederherstellungszeit und die Gesamtdauer; darunter der
   PDF-Bericht und die Liste aller Tests. Die Wiederherstellungszeit ist in
   der Testumgebung gemessen, auf anderer Hardware weicht sie ab. Das Modul
   prüft die Signatur des Servers über jeden Bericht und zeigt das Ergebnis
   (*Nachweis*). Ein fehlgeschlagener Test erzeugt denselben internen Alarm
   wie ein fehlgeschlagener Lauf. Die Berichte sehen nur Benutzer, die
   Backups verwalten dürfen.

### 11.2 Modul-Updates aus der Backup-Zentrale

Instanzen erreichen das Git-Repository oft nicht. Die Backup-Zentrale kann
deshalb signierte Modul-Archive verteilen, **nur für Module, die ihr die
Zentrale ausdrücklich zugewiesen hat** (Standard: keine). Das Modul holt sie
ab, prüft sie und legt sie bereit. **Eingespielt wird nie von selbst:** kein
Autoupdate, kein `-u`, kein Neustart durch das Modul.

* **Einschalten:** *Backup > Modul-Updates > Ein-/Ausschalten* (Parameter
  `biricon_backup.modul_updates`, Vorgabe `aus`). Nur wenn er `an` ist und die
  Instanz gekoppelt ist, fragt ein täglicher Job die Liste ab (*Jetzt prüfen*
  geht jederzeit).
* **Datensparsamkeit:** Gesendet werden nur die Namen und Versionen der
  installierten Biricon-Module aus einer festen Liste (Teil des Planberichts) –
  keine anderen Module, keine Daten. Ein neues, noch nicht installiertes
  zugewiesenes Modul erscheint als *Neuinstallation*.
* **Herunterladen und prüfen** (nur Administratoren, nie per Job): SHA-256,
  Ed25519-Signatur gegen den im Modul eingebauten Release-Schlüssel und
  Archivregeln (genau ein Ordner `<modul>/`, keine `..`, keine absoluten Pfade,
  keine Links oder Gerätedateien, Größengrenzen, Manifest-Version). Bei
  jeder Abweichung wird nichts entpackt. Bis der Release-Schlüssel eingebaut
  ist, lehnt das Modul alle Archive ab.
* Bei Erfolg liegt der Ordner unter
  `<data_dir>/bb_module_neu/<modul>-<version>/<modul>/`, nie in einem
  Addons-Pfad. Ein Assistent zeigt die Schritte als kopierbaren Text:
  Sicherung, Ordner austauschen, `odoo-bin … --workers=0 -u <modul>` (bei
  Neuinstallation `-i`, mit den Abhängigkeiten aus dem Manifest; fehlende sind
  deutlich markiert) zuerst an einer Kopie, dann produktiv, Neustart durch Sie.
* **Optional** setzt `biricon_backup.modul_zielordner` (muss ein Addons-Pfad
  sein) die Aktion *Ordner setzen* frei: nach einer zweiten Bestätigung mit
  Diff-Zusammenfassung wird der alte Ordner als `<modul>.vorher-<version>`
  beiseite gelegt (seine Manifestdatei wird zu `__manifest__.py.vorher`, damit
  Odoo ihn nicht als zweites Modul sieht) und der neue Ordner gesetzt. Kein `-u`,
  kein Neustart. Der Status wird erst *Installiert*, wenn die Version in der
  Datenbank nach Ihrem `-u` passt.
* Ein Hinweis „N Modul-Updates verfügbar“ erscheint im Menü des Symbols in der
  Titelleiste (nur Administratoren, ohne zusätzliche Abfrage); kein Popup, keine
  Mail.

## 12. Unterstützte Umgebungen

| Bereich | Unterstützt |
|---|---|
| Odoo | 19, Community und Enterprise, auf eigenem Linux-Server |
| Betriebssystem | Debian 12 und 13, Ubuntu 22.04 und 24.04 |
| PostgreSQL | 17 und 18 |
| Python | ab 3.10 |
| Sicherungsziele | lokaler Pfad, eingehängte NFS-/SMB-Freigabe, FTP/FTPS, SFTP, SMB direkt, Biricon Cloud |
| Server-Wiederaufbau (`restore_server.sh`, `biricon-restore server`) | leere Maschine mit Debian 12, Debian 13, Ubuntu 22.04 oder Ubuntu 24.04 |
| Programm `biricon-restore` | Linux x86_64 und aarch64 (ganzer Server und Daten), Windows x64 (Daten) |

Bei Odoo Enterprise wird der gesamte Code mitgesichert (Abschnitt 2.8). Um
Sicherungen auf einem Windows-Rechner zu lesen, gibt es das Programm
`biricon-restore-windows-x86_64.exe` (Abschnitt 7.5).

## 13. Häufige Fragen

**Bleibt Odoo während der Sicherung benutzbar?**
Ja. Die Sicherung läuft als eigener Prozess mit niedrigster Priorität, hält
nur lesende Sperren und pausiert bei Last. In unserer Lastmessung waren die
Antwortzeiten im Median höchstens 7 % länger (Abschnitt 17); im Betrieb von
fünf Instanzen bis 7,5 GB bleiben sie während der Läufe im üblichen Bereich.

**Was passiert, wenn während der Sicherung ein Modul-Update startet?**
Die Sicherung startet gar nicht erst, solange ein Update vorgemerkt ist.
Wartet während des Dumps eine Strukturänderung länger als 20 Sekunden,
beendet die Sicherung ihren Dump und versucht es 15 Minuten später erneut.
Besser: vor einem geplanten Update *Für 2 Stunden aussetzen*.

**Kann Biricon oder der Betreiber des Ziels meine Daten lesen?**
Nein. Verschlüsselt wird auf Ihrem Server; die Schlüssel verlassen ihn nie
unverschlüsselt. Das Ziel sieht verschlüsselte Blöcke, deren Größe und
Zeiten.

**Was ist, wenn ich den Wiederherstellungsschlüssel verliere?**
Solange die Schlüsseldatei auf dem Server liegt, laufen Sicherung und
Wiederherstellung weiter. Ist auch der Server verloren und gibt es weder
Wiederherstellungsschlüssel noch Passphrase, sind die Sicherungen nicht mehr
lesbar – für niemanden.

**Brauche ich die Biricon Cloud?**
Nein. Das Modul arbeitet vollständig mit eigenen Zielen. Die Cloud ist ein
weiteres Ziel, zum Beispiel für die Kopie außer Haus.

**Wie viel Platz braucht die Sicherung am Ziel?**
Das hängt davon ab, wie stark sich Ihre Daten ändern. In einer Messung wurden 947 MB
zu 217 MB am Ziel; ein Differenz-Lauf nach 500 eingefügten Zeilen speicherte
4 von 436 Blöcken neu. Auf dem Odoo-Server selbst braucht ein Lauf keinen
Platz für einen Zwischendump.

**Kann ich eine einzelne Tabelle oder einen einzelnen Datensatz zurückholen?**
Nicht direkt aus der Oberfläche. Spielen Sie eine Testkopie ein und holen
Sie die Daten von dort; auf der Kommandozeile holt `pg_restore -t` einzelne
Tabellen aus dem Strom.

**Wie stelle ich wieder her, wenn der Server ganz weg ist?**
Mit dem Zugang zum Ziel und dem Wiederherstellungsschlüssel. Das Skript
`restore_server.sh` aus dem Notfallpaket oder das Programm `biricon-restore`
baut auf einer leeren Maschine mit Debian oder Ubuntu Umgebung, Odoo, Addons,
Datenbank und Filestore wieder auf und prüft das Ergebnis (Abschnitt 7.4 und
Abschnitt 7.5). Den fertigen Befehl zeigt Odoo an jedem Stand
(Abschnitt 7.6). Nur die Daten holt `bbackup.pyz` (Abschnitt 7.2).

**Überschreibt eine Wiederherstellung meine laufende Datenbank?**
Nein. Aus Odoo heraus entsteht immer eine neue Datenbank. Nur das
Kommandozeilenwerkzeug kann mit `--ersetzen` bei gestopptem Odoo eine
Datenbank ersetzen, und es benennt die alte um, statt sie zu löschen.

**Auf welchen Systemen läuft das Modul?**
Auf Odoo 19 auf einem eigenen Linux-Server, mit Community und Enterprise
(Abschnitt 12). Voraussetzung ist eine Installation, in der Sie eigene Module
einspielen können.

**Ersetzt das Modul die Sicherung des ganzen Servers?**
Nein. Es sichert die Odoo-Instanz (Datenbank, Filestore, Addons,
Konfiguration), nicht Betriebssystem, andere Dienste oder andere
Datenbanken. Eine Ausnahme ist die Point-in-Time-Sicherung: Sie umfasst den
ganzen PostgreSQL-Cluster.

## 14. Werte aus dem Betrieb

* **Sicherung.** Das Modul sichert fünf Odoo-19-Instanzen von 0,5 bis
  7,5 GB. Der erste Voll-Lauf dauert 2 bis 8 Minuten. Folgeläufe speichern
  nur neue Blöcke und übertragen wenige MB. Die Antwortzeiten der Instanzen
  bleiben während der Läufe im üblichen Bereich.
* **Wiederherstellung.** In eine neue Datenbank, als neutralisierte Testkopie
  und auf den Stand eines Datums; mit dem Wiederherstellungsschlüssel ebenso
  wie mit dem Repository-Schlüssel der Instanz.
* **Server-Wiederaufbau.** Mit `restore_server.sh` auf leeren Maschinen mit
  Debian 12, Debian 13, Ubuntu 22.04 und Ubuntu 24.04: jeweils fehlerfrei,
  Odoo startet, alle Abschlussprüfungen bestanden. Eine Demo-Instanz mit
  113 Modulen: 5½ Minuten einzeln, 7½ bis 9½ Minuten bei sechs gleichzeitigen
  Läufen (Phasen in Abschnitt 7.4).
* **Wiederherstellungstest der Biricon Cloud.** In Betrieb: Test nach dem
  Backup in einer abgeschotteten Testumgebung in Österreich, signierter
  Bericht mit Bildschirmfotos zurück ins Modul, mit den drei Aussagen und den
  Zeiten des Tests (Abschnitt 11.1).
* **Speicherbedarf des Laufs.** Er wächst mit der Zahl der Blöcke und Anhänge
  (rund 100 Bytes je Block, 250 Bytes je Anhang); gemessene Speicherspitzen
  stehen in Abschnitt 17.

## 15. Kommandozeile

Das Werkzeug arbeitet ohne Odoo. Im Quelltext heißt es
`biricon_backup/cli/bbackup.py`, im Notfallpaket `bbackup.pyz`.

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
        --zeit 2026-12-05T14:30:00Z --zielordner /srv/pg-wiederhergestellt
```

Ziele: `/absoluter/pfad`, `sftp://benutzer@host/pfad`,
`ftps://benutzer@host/pfad`, `ftp://…` (ohne TLS),
`smb://benutzer@host/freigabe/pfad`, `cloud:https://server`; das Kennwort des
Ziels kommt aus `BBACKUP_ZIEL_GEHEIMNIS`. `prune` löscht nur mit
`--ausfuehren`. Die Datenbankverbindung kommt aus `PGHOST`, `PGPORT`,
`PGUSER`, `PGPASSWORD`.

Dasselbe Werkzeug gibt es als fertiges Programm ohne Python
(`biricon-restore`, Abschnitt 7.5): `biricon-restore list …`,
`biricon-restore restore …` usw. mit denselben Schaltern, dazu
`biricon-restore server …` (ganzer Server, nur Linux) und
`biricon-restore selftest`. Den Schlüssel nehmen alle lesenden Befehle als
Wiederherstellungsschlüssel oder Passphrase (`BBACKUP_SCHLUESSEL`) oder als
Repository-Schlüssel (`--repo-schluessel`, `--repo-schluessel-datei`,
`BBACKUP_REPO_SCHLUESSEL`). `--version` nennt die Fassung.

## 16. Systemparameter und Tests

Systemparameter (`biricon_backup.*`):

| Parameter | Vorgabe | Bedeutung |
|---|---|---|
| `cloud_url` | `https://www.biricon.eu` | vorgegebene Serveradresse |
| `upload_threads` | `2` | parallele Uploads |
| `ddl_wartezeit_s` | `20` | wie lange eine Strukturänderung warten darf, bevor der Dump weicht |
| `max_pause_min` | `20` | Pause bei Last insgesamt, bevor der Lauf abbricht |
| `pruef_stichprobe_prozent` | `2` | vorgegebene Stichprobe der Prüfung |
| `systemd_run` | `auto` | `0` = `systemd-run` nie verwenden |
| `modul_updates` | `aus` | `an` = täglich die Modulliste der Zentrale lesen (Abschnitt 11.2); `modul_zielordner`: Addons-Pfad für *Ordner setzen* |
| `arbeitsverzeichnis` | – | Arbeitsordner für Indexdateien (Vorgabe unter dem Zustandsordner) |
| `reserve_prozent`, `reserve_mb` | `10`, `2048` | ein lokales Ziel mit weniger freiem Platz bricht den Lauf ab |
| `neutralisiert` | `0` | `1` auf neutralisierten Kopien: keine Sicherung, keine Cloud-Aufrufe |
| `stapel_mb` | `24` | so viel Klartext wartet höchstens auf die Vorhanden-Abfrage |
| `programm_url` | `https://github.com/Alex0176/odoo-biricon-backup/releases/latest/download` | von dort holt der Wiederherstellungsbefehl die Programme `biricon-restore` (Abschnitte 7.5 und 7.6); ohne Schrägstrich am Ende |

Tests:

```
python -m unittest discover -s biricon_backup/tests -p 'test_lib_*.py'   # ohne Odoo
odoo-bin -d <frische db> -i biricon_backup --test-enable --test-tags /biricon_backup
```

Die Tests brauchen keinen Zugang zu einem fremden Server. `test_lib_pitr.py`
legt mit `initdb` einen eigenen PostgreSQL-Cluster in einem temporären Ordner
an (eigener Port, nur 127.0.0.1) und wird übersprungen, wenn die
Serverprogramme fehlen.

## 17. Messwerte

Gemessen mit PostgreSQL 18 auf einem Server, auf dem zugleich weitere Dienste
liefen. Die Werte sind Richtwerte; Ihre Zeiten hängen von Datenmenge,
Hardware und Ziel ab. Werte aus dem laufenden Betrieb stehen in Abschnitt 14,
die Dauer des Server-Wiederaufbaus in Abschnitt 7.4.

### 17.1 Antwortzeiten der Instanz während einer Sicherung

Gemessen mit `tools/abnahme_last.py` (jede Sekunde Anmeldeseite, eine
Listenansicht per RPC, Startseite) an einer Odoo-19-Instanz (Thread-Server,
28 Module) mit einer Datenbank von **818 MB** (Dump-Strom 520 MB) und einem
Filestore von **427 MB** in 4 015 Dateien; währenddessen schrieb `pgbench`
mit 2 Clients und 15 Transaktionen je Sekunde in dieselbe Datenbank.

| | ohne Sicherung | Voll-Lauf (87 s) |
|---|---|---|
| Anmeldeseite: Median / 95 % | 8 ms / 9 ms | −1 % / ×1,13 |
| Listenansicht (RPC): Median / 95 % | 8 ms / 11 ms | +5 % / ×0,97 |
| Startseite: Median / 95 % | 26 ms / 32 ms | +7 % / ×1,03 |
| langsamste einzelne Anfrage | 0,31 s | 0,14 s |
| Worker-Timeouts / OOM im Odoo-Log | 0 | 0 |
| Odoo-Transaktionen älter als 5 s (Stichprobe alle 5 s) | 0 von 17 | 0 von 17 |
| Speicherspitze des Laufs samt Kindprozessen | – | 183 MiB |
| Priorität (Lauf und Kinder `pg_dump`/`pg_restore`/Odoo) | – | nice 19, E/A idle |

Dazu: 947 MB logisch wurden zu 217 MB am Ziel (4 438 Blöcke); der
Datenbank-Schnappschuss war 17 bis 28 s offen; die geplante Aktion, die den
Lauf anstößt und seinen Status einliest, brauchte im Mittel 0,01 s,
höchstens 0,74 s.

### 17.2 Weitere Messwerte

| Was | Ergebnis |
|---|---|
| Datenbank 164 MB (Strom 137 MB) + Filestore 60 MB, Voll-Lauf | 14 s, 13 MB/s bei `nice 19`, Speicherspitze von Lauf und `pg_dump` zusammen 94 MiB |
| Datenbank 320 MB (Strom 275 MB), Voll-Lauf | 24 s, Speicherspitze 92 MiB – kein Wachstum mit der Größe |
| Dieselbe Datenbank nach 500 eingefügten Zeilen, Differenz-Lauf | 4 von 436 Blöcken neu, 99,1 % dedupliziert, 4,6 s |
| Temporärer Plattenplatz während des Laufs | 0 Bytes (kein Zwischendump) |
| Upload-Limit 2 MiB/s | 1,875 MiB/s im Mittel über 48 s (−6 %) |
| `ALTER TABLE … ADD COLUMN` während des Dumps, Vorgabe 20 s | fertig nach 22,4 s; der Lauf endete mit `ddl_wartet`, keine Datenbanksitzung blieb zurück |
| Odoo-Datenbank mit base + mail (59 MB): Voll / Differenz | 9,9 MB gespeichert / 4 von 127 Blöcken neu |
| Start eines Laufs aus Odoo (Knopf oder geplante Aktion) | 0,03 s |

## 18. Lizenz und Kontakt

Biricon Backup ist freie Software unter der AGPL-3.0-or-later.
© Biricon IT Services GmbH. Quelltext, Fehlermeldungen und Vorschläge:
[github.com/Alex0176/odoo-biricon-backup](https://github.com/Alex0176/odoo-biricon-backup).
Produktseite und Online-Handbuch:
[www.biricon.eu/odoo-backup](https://www.biricon.eu/odoo-backup).

Odoo ist eine Marke der Odoo S.A. Biricon Backup ist ein Produkt der Biricon
IT Services GmbH, kein Produkt der Odoo S.A., und wird von der Odoo S.A.
weder unterstützt noch geprüft.
