#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Draws the diagrams of the manual as plain SVG (German and English).

    python3 docs/img/make_diagrams.py

Only basic SVG is used (rect, line, polygon, text), so the files render the
same on GitHub, in a browser and in wkhtmltopdf.
"""
import os
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
NAVY, BLUE, LINE, SOFT = "#14203a", "#256edc", "#c9d2e3", "#f4f6fa"
GREEN, AMBER, PALE, TEXT, MUTED = "#248c5a", "#d68c14", "#eaf1fd", "#1c2536", "#5a6578"
FONT = "DejaVu Sans, Liberation Sans, Arial, Helvetica, sans-serif"


class Svg:
    def __init__(self, w, h, title):
        self.w, self.h, self.out = w, h, []
        self.title = title

    def rect(self, x, y, w, h, fill="#fff", stroke=LINE, rx=8, dash=None, sw=1.5):
        self.out.append('<rect x="%g" y="%g" width="%g" height="%g" rx="%g" fill="%s" stroke="%s" stroke-width="%g"%s/>' % (
            x, y, w, h, rx, fill, stroke, sw, ' stroke-dasharray="%s"' % dash if dash else ""))

    def text(self, x, y, s, size=13, fill=TEXT, bold=False, anchor="start"):
        self.out.append('<text x="%g" y="%g" font-size="%g" fill="%s"%s text-anchor="%s">%s</text>' % (
            x, y, size, fill, ' font-weight="bold"' if bold else "", anchor, escape(s)))

    def box(self, x, y, w, h, title, lines=(), fill="#fff", stroke=LINE, tfill=NAVY, lfill=MUTED, size=13):
        self.rect(x, y, w, h, fill, stroke)
        n = len(lines)
        top = y + h / 2 - (n * 16) / 2 + 5
        self.text(x + w / 2, top, title, size, tfill, True, "middle")
        for i, s in enumerate(lines):
            self.text(x + w / 2, top + 17 * (i + 1), s, size - 1.5, lfill, False, "middle")

    def arrow(self, x1, y1, x2, y2, color=BLUE, sw=2):
        import math
        a = math.atan2(y2 - y1, x2 - x1)
        bx, by = x2 - 9 * math.cos(a), y2 - 9 * math.sin(a)
        self.out.append('<line x1="%g" y1="%g" x2="%g" y2="%g" stroke="%s" stroke-width="%g"/>' % (x1, y1, bx, by, color, sw))
        p = [(x2, y2), (bx - 5 * math.sin(a), by + 5 * math.cos(a)), (bx + 5 * math.sin(a), by - 5 * math.cos(a))]
        self.out.append('<polygon points="%s" fill="%s"/>' % (" ".join("%.1f,%.1f" % q for q in p), color))

    def line(self, x1, y1, x2, y2, color=LINE, sw=1.5):
        self.out.append('<line x1="%g" y1="%g" x2="%g" y2="%g" stroke="%s" stroke-width="%g"/>' % (x1, y1, x2, y2, color, sw))

    def save(self, name):
        s = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d" '
             'font-family="%s" role="img" aria-label="%s">\n<title>%s</title>\n'
             '<rect x="0" y="0" width="%d" height="%d" fill="#ffffff"/>\n%s\n</svg>\n') % (
                 self.w, self.h, self.w, self.h, FONT, escape(self.title), escape(self.title),
                 self.w, self.h, "\n".join(self.out))
        with open(os.path.join(HERE, name), "w", encoding="utf-8") as f:
            f.write(s)


T = {
    "de": {
        "f_title": "Ablauf einer Sicherung",
        "server": "Ihr Odoo-Server", "dest": "Sicherungsziele",
        "src": [("Datenbank", "pg_dump als Strom"), ("Filestore", "Anhänge und Dateien"),
                ("Addons", "gewählte Pfade"), ("Konfiguration", "ohne Kennwörter")],
        "s1": ("1  Zerlegen", ["in Blöcke", "(Chunks)"]),
        "s2": ("2  Deduplizieren", ["bekannte Blöcke", "überspringen"]),
        "s3": ("3  Verschlüsseln", ["komprimieren,", "AES-256-GCM"]),
        "tg": ["Lokaler Pfad, NFS-/SMB-Mount", "SFTP", "FTP / FTPS", "SMB direkt", "Biricon Cloud"],
        "key": "Die Schlüssel bleiben auf Ihrem Server.",
        "proc": "Eigener Prozess „bbackup“ mit niedrigster Priorität: pausiert bei Last, weicht Modul-Updates aus.",
        "proc2": "Odoo stößt den Lauf nur an und liest seinen Status. Kein Zwischendump auf der Platte.",
        "only": "erhalten nur verschlüsselte Blöcke",
        "r_title": "Aufbau eines Repositorys",
        "tree": [("BIRICON-BACKUP", "Markerdatei mit Formatversion"), ("config", "Kennung und Parameter"),
                 ("keys/", "Schlüsselfächer (verpackter Hauptschlüssel)"),
                 ("chunks/", "verschlüsselte Blöcke: die eigentlichen Daten"),
                 ("snapshots/", "signierte Stände"), ("refs/", "Blockliste je Stand"),
                 ("werkzeug/", "Wiederherstellungswerkzeug bbackup.pyz")],
        "folder": "Ordner am Ziel",
        "snaps": ["Stand Montag", "Stand Dienstag", "Stand Mittwoch"],
        "blocks": "Blöcke am Ziel (jeder nur einmal gespeichert)",
        "leg_old": "schon vorhanden", "leg_new": "an diesem Tag neu",
        "note1": "Jeder Stand ist für sich vollständig.",
        "note2": "Gleiche Blöcke liegen nur einmal am Ziel und werden nicht erneut übertragen.",
        "w_title": "Wege der Wiederherstellung",
        "repo": ("Repository", ["am Sicherungsziel"]),
        "keyb": ("Schlüssel", ["Schlüsseldatei oder", "Wiederherstellungs-", "schlüssel"]),
        "pick": "jüngster Stand  ·  Stand zu einem Datum  ·  bestimmter Stand",
        "ways": [("Neue Datenbank (Umzug)", "aus Odoo, ohne Neutralisierung", "#fff"),
                 ("Neutralisierte Testkopie", "aus Odoo: keine Mails, keine geplanten Aktionen", "#fff"),
                 ("Notfall ohne Odoo", "bbackup.pyz auf der Kommandozeile, z. B. neuer Server", "#fff"),
                 ("Zeitpunkt auf die Sekunde (PITR)", "nur Kommandozeile, braucht Replikationsrecht", "#fff8ea")],
        "never": "Die laufende Datenbank wird nie überschrieben: Ziel ist immer eine neue Datenbank.",
    },
    "en": {
        "f_title": "How a backup runs",
        "server": "Your Odoo server", "dest": "Backup targets",
        "src": [("Database", "pg_dump as a stream"), ("Filestore", "attachments and files"),
                ("Addons", "chosen paths"), ("Configuration", "without passwords")],
        "s1": ("1  Cut", ["into chunks", ""]),
        "s2": ("2  Deduplicate", ["skip chunks the", "target already has"]),
        "s3": ("3  Encrypt", ["compress,", "AES-256-GCM"]),
        "tg": ["Local path, NFS/SMB mount", "SFTP", "FTP / FTPS", "SMB direct", "Biricon Cloud"],
        "key": "The keys stay on your server.",
        "proc": "Stand-alone process \"bbackup\" at lowest priority: pauses under load, gives way to module updates.",
        "proc2": "Odoo only starts the run and reads its status. No temporary dump on disk.",
        "only": "receive encrypted chunks only",
        "r_title": "Layout of a repository",
        "tree": [("BIRICON-BACKUP", "marker file with format version"), ("config", "identity and parameters"),
                 ("keys/", "key slots (wrapped master key)"),
                 ("chunks/", "encrypted chunks: the actual data"),
                 ("snapshots/", "signed snapshots"), ("refs/", "chunk list of each snapshot"),
                 ("werkzeug/", "restore tool bbackup.pyz")],
        "folder": "Folder at the target",
        "snaps": ["Snapshot Monday", "Snapshot Tuesday", "Snapshot Wednesday"],
        "blocks": "Chunks at the target (each stored only once)",
        "leg_old": "already there", "leg_new": "new on that day",
        "note1": "Every snapshot is complete by itself.",
        "note2": "Equal chunks are stored once and are not transferred again.",
        "w_title": "Ways to restore",
        "repo": ("Repository", ["at the backup target"]),
        "keyb": ("Key", ["key file or", "recovery key", ""]),
        "pick": "latest snapshot  ·  snapshot by date  ·  a specific snapshot",
        "ways": [("New database (move)", "from Odoo, without neutralisation", "#fff"),
                 ("Neutralised test copy", "from Odoo: no mails, no scheduled actions", "#fff"),
                 ("Emergency without Odoo", "bbackup.pyz on the command line, e.g. a new server", "#fff"),
                 ("Point in time, to the second (PITR)", "command line only, needs the replication privilege", "#fff8ea")],
        "never": "The running database is never overwritten: the destination is always a new database.",
    },
}


def flow(t, lang):
    s = Svg(980, 440, t["f_title"])
    s.rect(14, 14, 668, 330, "#fbfcfe", BLUE, 12, "7 5")
    s.text(30, 40, t["server"], 14, BLUE, True)
    s.rect(716, 14, 250, 330, "#fbfcfe", LINE, 12)
    s.text(732, 40, t["dest"], 14, NAVY, True)
    ys = [58, 126, 194, 262]
    for (a, b), y in zip(t["src"], ys):
        s.box(30, y, 172, 58, a, [b], SOFT)
        s.arrow(202, y + 29, 232, 189 if y in (126, 194) else (170 if y < 126 else 208))
    for i, k in enumerate(("s1", "s2", "s3")):
        x = 234 + i * 150
        fill = PALE if k != "s3" else "#e8f5ee"
        stroke = BLUE if k != "s3" else GREEN
        s.box(x, 140, 132, 98, t[k][0], t[k][1], fill, stroke)
        if i:
            s.arrow(x - 18, 189, x, 189)
    s.text(668, 272, t["key"], 12, GREEN, True, "end")
    s.line(600, 238, 600, 254, GREEN)
    ty = [56, 106, 156, 206, 256]
    for name, y in zip(t["tg"], ty):
        cloud = name == "Biricon Cloud"
        s.box(732, y, 218, 40, name, [], "#fff" if not cloud else PALE, LINE if not cloud else BLUE, size=12)
        s.arrow(666, 189, 730, y + 20)
    s.text(841, 324, t["only"], 11.5, MUTED, False, "middle")
    s.rect(14, 362, 952, 64, NAVY, NAVY, 10)
    s.text(490, 388, t["proc"], 13, "#ffffff", True, "middle")
    s.text(490, 410, t["proc2"], 12.5, "#cfdcf5", False, "middle")
    s.save("ablauf-sicherung-%s.svg" % lang)


def repo(t, lang):
    s = Svg(980, 430, t["r_title"])
    s.rect(14, 14, 440, 402, "#fbfcfe", LINE, 12)
    s.text(30, 40, t["folder"], 14, NAVY, True)
    y = 58
    for name, what in t["tree"]:
        data = name == "chunks/"
        s.rect(30, y, 408, 42, PALE if data else "#fff", BLUE if data else LINE)
        s.text(44, y + 19, name, 13, NAVY, True)
        s.text(44, y + 35, what, 11.5, MUTED)
        y += 50
    # snapshots sharing chunks
    sx = [500, 656, 812]
    use = [[0, 1, 2, 3, 4, 5], [0, 1, 2, 3, 4, 6], [0, 1, 2, 3, 6, 7]]
    new = [[0, 1, 2, 3, 4, 5], [6], [7]]
    cx = [504 + i * 57 for i in range(8)]
    for i, name in enumerate(t["snaps"]):
        s.box(sx[i], 40, 142, 46, name, [], SOFT, NAVY, size=12.5)
        for c in use[i]:
            s.line(sx[i] + 71, 86, cx[c] + 22, 208, BLUE if c in new[i] else LINE, 1.6 if c in new[i] else 1.2)
    for c in range(8):
        first = c < 6
        s.rect(cx[c], 208, 44, 44, "#dfe6f2" if first else "#cfe0fb", NAVY if first else BLUE, 6)
        s.text(cx[c] + 22, 235, str(c + 1), 13, NAVY, True, "middle")
    s.text(730, 278, t["blocks"], 12.5, NAVY, True, "middle")
    s.line(520, 304, 556, 304, LINE, 2)
    s.text(564, 308, t["leg_old"], 11.5, MUTED)
    s.line(730, 304, 766, 304, BLUE, 2)
    s.text(774, 308, t["leg_new"], 11.5, MUTED)
    s.rect(486, 336, 480, 80, "#e8f5ee", GREEN, 10)
    s.text(726, 368, t["note1"], 13, TEXT, True, "middle")
    s.text(726, 392, t["note2"], 11.5, TEXT, False, "middle")
    s.save("aufbau-repository-%s.svg" % lang)


def restore(t, lang):
    s = Svg(980, 430, t["w_title"])
    s.box(14, 70, 190, 92, t["repo"][0], t["repo"][1], PALE, BLUE, size=14)
    s.box(14, 214, 190, 104, t["keyb"][0], t["keyb"][1], "#e8f5ee", GREEN, size=14)
    s.text(109, 196, "+", 22, NAVY, True, "middle")
    s.rect(250, 150, 150, 88, SOFT, NAVY, 10)
    s.text(325, 190, "bbackup", 15, NAVY, True, "middle")
    s.text(325, 210, "restore", 12.5, MUTED, False, "middle")
    s.arrow(204, 116, 250, 176)
    s.arrow(204, 266, 250, 214)
    s.text(490, 36, t["pick"], 12.5, NAVY, True, "middle")
    ys = [56, 134, 212, 290]
    for (a, b, fill), y in zip(t["ways"], ys):
        warn = fill != "#fff"
        s.rect(452, y, 514, 64, fill, AMBER if warn else LINE)
        s.text(468, y + 27, a, 13.5, NAVY, True)
        s.text(468, y + 47, b, 12, MUTED)
        s.arrow(400, 194, 450, y + 32)
    s.rect(14, 372, 952, 44, NAVY, NAVY, 10)
    s.text(490, 399, t["never"], 13, "#ffffff", True, "middle")
    s.save("wiederherstellung-%s.svg" % lang)


if __name__ == "__main__":
    for lang, t in T.items():
        flow(t, lang)
        repo(t, lang)
        restore(t, lang)
    print("ok")
