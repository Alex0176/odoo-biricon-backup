#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Builds the PDF manuals from the Markdown sources in this folder.

    python3 docs/img/make_diagrams.py      # only after changing a diagram
    python3 docs/build_manual.py           # needs wkhtmltopdf (patched Qt)

    HANDBUCH_DE.md -> Biricon-Backup-Handbuch-DE.pdf
    MANUAL_EN.md   -> Biricon-Backup-Manual-EN.pdf

Python standard library only. The small Markdown reader below understands
exactly what the two manuals use: headings, paragraphs, nested lists, tables,
fenced code, block quotes (shown as notes) and images on a line of their own.
`render()` is also used to produce the online manual.
"""
import html
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_URL = "https://github.com/Alex0176/odoo-biricon-backup"
BLOB = REPO_URL + "/blob/19.0/docs/"
VERSION = "19.0.2.1.1"

LANGS = {
    "de": {"src": "HANDBUCH_DE.md", "pdf": "Biricon-Backup-Handbuch-DE.pdf", "title": "Biricon Backup",
           "sub": "Handbuch", "lead": "Verschlüsselte, deduplizierte Sicherungen für Odoo 19, die die laufende Instanz nicht blockieren",
           "stand": "Modulversion %s · Stand Dezember 2026" % VERSION, "toc": "Inhalt", "sec": "Abschnitt",
           "page": "Seite", "foot": "Biricon Backup – Handbuch"},
    "en": {"src": "MANUAL_EN.md", "pdf": "Biricon-Backup-Manual-EN.pdf", "title": "Biricon Backup",
           "sub": "Manual", "lead": "Encrypted, deduplicated backups for Odoo 19 that do not block the running instance",
           "stand": "Module version %s · as of December 2026" % VERSION, "toc": "Contents", "sec": "section",
           "page": "Page", "foot": "Biricon Backup – Manual"},
}

WARN = ("Wichtig", "Achtung", "Important", "Caution")


def slug(number):
    return "k" + number.strip(".").replace(".", "-")


class Renderer:
    """Markdown (the subset described above) to XHTML."""

    def __init__(self, lang, shift=0, link=None, image=None, keep=False):
        self.lang, self.shift, self.keep = lang, shift, keep
        self.link = link or (lambda u: u)
        self.image = image or (lambda u: u)
        self.toc = []                      # (level, id, text)

    # -- inline ---------------------------------------------------------
    def inline(self, text):
        codes = []

        def keep(m):
            codes.append("<code>%s</code>" % html.escape(m.group(1), quote=False))
            return "\x00%d\x00" % (len(codes) - 1)

        s = re.sub(r"`([^`]+)`", keep, text)
        s = html.escape(s, quote=False)
        s = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)",
                   lambda m: '<a href="%s">%s</a>' % (html.escape(self.link(m.group(2))), m.group(1)), s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s, flags=re.S)
        s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", s, flags=re.S)
        sec = LANGS[self.lang]["sec"]
        s = re.sub(r"\b(%s|%s) (\d+(?:\.\d+)?)\b" % (sec, sec.capitalize()),
                   lambda m: '<a href="#%s">%s %s</a>' % (slug(m.group(2)), m.group(1), m.group(2)), s)
        return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], s)

    # -- blocks ---------------------------------------------------------
    def blocks(self, lines, top=False):
        out = self._blocks(lines)
        if top and self.keep:
            # print: keep a heading on the same page as the block that follows it
            res, i = [], 0
            while i < len(out):
                j = i
                while j < len(out) and re.match(r"<h\d", out[j]):
                    j += 1
                if j > i and j < len(out) and re.match(r"<(p|pre|div)\b", out[j]):
                    res.append('<div class="bb-keep">%s</div>' % "\n".join(out[i:j + 1]))
                    i = j + 1
                else:
                    res.append(out[i])
                    i += 1
            out = res
        return "\n".join(x for x in out if x)

    def _blocks(self, lines):
        out, i, n = [], 0, len(lines)
        while i < n:
            z = lines[i]
            if not z.strip():
                i += 1
                continue
            if z.startswith("```"):
                j = i + 1
                while j < n and not lines[j].startswith("```"):
                    j += 1
                out.append("<pre><code>%s</code></pre>" % html.escape("\n".join(lines[i + 1:j]), quote=False))
                i = j + 1
                continue
            m = re.match(r"(#{1,4}) +(.*)", z)
            if m:
                out.append(self.heading(len(m.group(1)), m.group(2).strip()))
                i += 1
                continue
            if z.startswith("|"):
                j = i
                while j < n and lines[j].startswith("|"):
                    j += 1
                out.append(self.table(lines[i:j]))
                i = j
                continue
            if z.startswith(">"):
                j = i
                while j < n and lines[j].startswith(">"):
                    j += 1
                inner = [re.sub(r"^> ?", "", x) for x in lines[i:j]]
                warn = any(inner[0].startswith("**%s" % w) for w in WARN)
                out.append('<div class="bb-call%s">%s</div>' % (" bb-warn" if warn else "", self.blocks(inner)))
                i = j
                continue
            m = re.match(r"!\[([^\]]*)\]\(([^)]+)\)\s*$", z)
            if m:
                alt = html.escape(m.group(1))
                out.append('<div class="bb-fig"><img src="%s" alt="%s"/><p class="bb-cap">%s</p></div>' % (
                    html.escape(self.image(m.group(2))), alt, alt))
                i += 1
                continue
            m = re.match(r"(\*|\d+\.) +", z)
            if m:
                ordered = m.group(1) != "*"
                pat = r"\d+\. +" if ordered else r"\* +"
                items = []
                while i < n and re.match(pat, lines[i]):
                    w = len(re.match(pat, lines[i]).group(0))
                    item = [lines[i][w:]]
                    i += 1
                    while i < n:
                        if not lines[i].strip():
                            k = i
                            while k < n and not lines[k].strip():
                                k += 1
                            if k < n and lines[k].startswith(" "):
                                item.append("")
                                i = k
                                continue
                            break
                        if lines[i].startswith(" "):
                            item.append(lines[i])
                            i += 1
                            continue
                        break
                    ind = min([len(x) - len(x.lstrip()) for x in item[1:] if x.strip()] or [0])
                    body = self.blocks([item[0]] + [x[ind:] for x in item[1:]])
                    if body.count("<p>") == 1 and body.startswith("<p>") and body.endswith("</p>"):
                        body = body[3:-4]
                    items.append("<li>%s</li>" % body)
                    while i < n and not lines[i].strip():
                        i += 1
                out.append("<%s>\n%s\n</%s>" % ("ol" if ordered else "ul", "\n".join(items), "ol" if ordered else "ul"))
                continue
            j = i
            while j < n and lines[j].strip() and not re.match(r"(```|#{1,4} |\||>|(\*|\d+\.) +|!\[)", lines[j]):
                j += 1
            j = max(j, i + 1)
            para = lines[i:j]
            if len(para) > 1 and re.fullmatch(r"\*\*[^*]+\*\*", para[0].strip()):
                out.append('<p class="bb-q">%s<br/>%s</p>' % (self.inline(para[0].strip()),
                                                             self.inline("\n".join(x.strip() for x in para[1:]))))
            else:
                out.append("<p>%s</p>" % self.inline("\n".join(x.strip() for x in para)))
            i = j
        return out

    def heading(self, level, text):
        if level == 1:
            return ""                      # the title is on the cover / in the page header
        m = re.match(r"(\d+(?:\.\d+)?)\.? +", text)
        hid = slug(m.group(1)) if m else "k-" + re.sub(r"\W+", "-", text.lower()).strip("-")
        self.toc.append((level, hid, text))
        tag = "h%d" % (level + self.shift)
        return '<%s id="%s">%s</%s>' % (tag, hid, self.inline(text), tag)

    def table(self, rows):
        cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
        head, body = cells[0], cells[2:]
        h = "".join("<th>%s</th>" % self.inline(c) for c in head)
        b = "\n".join("<tr>%s</tr>" % "".join("<td>%s</td>" % self.inline(c) for c in r) for r in body)
        return '<table class="bb-table"><thead><tr>%s</tr></thead>\n<tbody>\n%s\n</tbody></table>' % (h, b)


def render(lang, shift=0, link=None, image=None, keep=False):
    """Returns (html of the body, table of contents)."""
    with open(os.path.join(HERE, LANGS[lang]["src"]), encoding="utf-8") as f:
        lines = f.read().split("\n")
    r = Renderer(lang, shift, link, image, keep)
    return r.blocks(lines, top=True), r.toc


CSS = """
html{font-family:'DejaVu Sans','Liberation Sans',Arial,sans-serif;font-size:10pt;color:#1c2536;line-height:1.5}
body{margin:0}
h1{font-size:17pt;color:#14203a;border-bottom:2px solid #256edc;padding-bottom:4px;margin:26px 0 10px;page-break-after:avoid}
h2{font-size:12.5pt;color:#14203a;margin:18px 0 6px;page-break-after:avoid}
p{margin:0 0 8px}
a{color:#1d5cc0;text-decoration:none}
ul,ol{margin:0 0 8px;padding-left:22px}
li{margin-bottom:4px}
code{font-family:'DejaVu Sans Mono','Liberation Mono',monospace;font-size:8.6pt;background:#f1f3f8;color:#8a2148;padding:0 3px;border-radius:3px}
pre{background:#f4f6fa;border:1px solid #dfe4ee;border-radius:5px;padding:8px 10px;margin:6px 0 10px;white-space:pre-wrap;word-wrap:break-word;page-break-inside:avoid}
pre code{background:none;color:#14203a;padding:0;font-size:8pt}
table.bb-table{border-collapse:collapse;width:100%;margin:6px 0 12px;font-size:8.6pt}
.bb-table th{background:#14203a;color:#fff;text-align:left;padding:5px 7px;border:1px solid #14203a}
.bb-table td{padding:5px 7px;border:1px solid #cfd6e4;vertical-align:top}
.bb-table tr{page-break-inside:avoid}
.bb-table tbody tr:nth-child(even) td{background:#f7f9fc}
.bb-call{border-left:4px solid #256edc;background:#eef4ff;padding:8px 12px;margin:10px 0;page-break-inside:avoid}
.bb-call p{margin:0}
.bb-warn{border-left-color:#d68c14;background:#fff6e5}
.bb-fig{margin:12px 0 14px;text-align:center;page-break-inside:avoid}
.bb-fig img{width:100%;border:1px solid #dfe4ee;border-radius:6px}
.bb-cap{font-size:8.4pt;color:#5a6578;margin:4px 0 0}
.bb-q{margin-top:10px;page-break-inside:avoid}
.bb-keep{page-break-inside:avoid}
"""

COVER = """<!DOCTYPE html><html lang="%(lang)s"><head><meta charset="utf-8"/><style>
html,body{margin:0;padding:0;font-family:'DejaVu Sans','Liberation Sans',Arial,sans-serif}
.c{height:950px;background:#14203a;color:#fff;padding:100px 60px 0;box-sizing:border-box;border-radius:14px}
.e{letter-spacing:3px;text-transform:uppercase;font-size:13pt;color:#9fc0ff}
h1{font-size:40pt;margin:60px 0 0}
.s{font-size:24pt;color:#9fc0ff;margin:6px 0 46px}
.l{font-size:14pt;line-height:1.5;max-width:520px}
.v{margin-top:70px;font-size:11pt;color:#cfdcf5;line-height:1.7}
.b{margin-top:170px;border-top:1px solid #3a4a6e;padding-top:18px;font-size:10pt;color:#cfdcf5;line-height:1.7}
</style></head><body><div class="c"><div class="e">Biricon IT Services GmbH</div><h1>%(title)s</h1>
<div class="s">%(sub)s</div><div class="l">%(lead)s</div><div class="v">%(stand)s<br/>Odoo 19 · AGPL-3</div>
<div class="b">%(repo)s<br/>www.biricon.eu/odoo-backup</div></div></body></html>"""

TOC_XSL = """<?xml version="1.0" encoding="UTF-8"?>
<xsl:stylesheet version="2.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform"
  xmlns:outline="http://wkhtmltopdf.org/outline" xmlns="http://www.w3.org/1999/xhtml">
<xsl:output doctype-public="-//W3C//DTD XHTML 1.0 Strict//EN"
  doctype-system="http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd" indent="yes"/>
<xsl:template match="outline:outline"><html><head><title>%(toc)s</title>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8"/><style>
body{font-family:'DejaVu Sans','Liberation Sans',Arial,sans-serif;font-size:10pt;color:#1c2536}
h1{font-size:17pt;color:#14203a;border-bottom:2px solid #256edc;padding-bottom:4px}
div{border-bottom:1px dotted #b8c1d3}
span{float:right}
li{list-style:none;margin:5px 0}
ul{padding-left:0}
ul ul{padding-left:1.4em;font-size:92%%}
ul.top > li > div{font-weight:bold;margin-top:9px}
a{text-decoration:none;color:#1c2536}
</style></head><body><h1>%(toc)s</h1><ul class="top"><xsl:apply-templates select="outline:item/outline:item"/></ul></body></html>
</xsl:template>
<xsl:template match="outline:item"><li><xsl:if test="@title!='' and @title!='%(toc)s'"><div>
<a><xsl:if test="@link"><xsl:attribute name="href"><xsl:value-of select="@link"/></xsl:attribute></xsl:if>
<xsl:if test="@backLink"><xsl:attribute name="name"><xsl:value-of select="@backLink"/></xsl:attribute></xsl:if>
<xsl:value-of select="@title"/></a><span><xsl:value-of select="@page"/></span></div></xsl:if>
<ul><xsl:comment>added to prevent self-closing tags in QtXmlPatterns</xsl:comment>
<xsl:apply-templates select="outline:item"/></ul></li></xsl:template>
</xsl:stylesheet>"""


def build(lang, wk):
    L = LANGS[lang]

    def link(u):
        return u if re.match(r"(https?:|#|mailto:)", u) else BLOB + u

    body, _toc = render(lang, shift=-1, link=link, image=lambda u: "file://" + os.path.join(HERE, u), keep=True)
    with tempfile.TemporaryDirectory() as tmp:
        page, cover, xsl = (os.path.join(tmp, x) for x in ("page.html", "cover.html", "toc.xsl"))
        with open(page, "w", encoding="utf-8") as f:
            f.write('<!DOCTYPE html><html lang="%s"><head><meta charset="utf-8"/><title>%s – %s</title><style>%s</style>'
                    '</head><body>%s</body></html>' % (lang, L["title"], L["sub"], CSS, body))
        with open(cover, "w", encoding="utf-8") as f:
            f.write(COVER % dict(L, lang=lang, repo=REPO_URL.replace("https://", "")))
        with open(xsl, "w", encoding="utf-8") as f:
            f.write(TOC_XSL % L)
        out = os.path.join(HERE, L["pdf"])
        cmd = [wk, "--quiet", "--enable-local-file-access", "--disable-smart-shrinking", "--dpi", "96", "--page-size", "A4", "--encoding", "utf-8",
               "--margin-top", "18mm", "--margin-bottom", "18mm", "--margin-left", "17mm", "--margin-right", "17mm",
               "--title", "%s – %s" % (L["title"], L["sub"]),
               "cover", cover,
               "toc", "--xsl-style-sheet", xsl,
               page, "--footer-font-name", "DejaVu Sans", "--footer-font-size", "7", "--footer-spacing", "6",
               "--footer-left", "%s · %s" % (L["foot"], VERSION), "--footer-right", "%s [page] / [topage]" % L["page"],
               out]
        subprocess.run(cmd, check=True)
    return out


if __name__ == "__main__":
    wk = os.environ.get("WKHTMLTOPDF", "wkhtmltopdf")
    for lang in (sys.argv[1:] or sorted(LANGS)):
        print(build(lang, wk))
