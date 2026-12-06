#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Acceptance measurement A1/A2: response times of an Odoo instance while a
backup runs, compared with a baseline without backup.

    abnahme_last.py --url http://127.0.0.1:8069 --db firma --login admin \\
        --sekunden 300 --ausgabe ohne.json           # baseline
    abnahme_last.py ... --ausgabe mit.json           # while the backup runs
    abnahme_last.py --vergleich ohne.json mit.json   # verdict against the limits

Every second three reference requests are made: the login page, a list view
through RPC (res.partner, 40 records) and the website root.  The password is
read from the environment variable ABNAHME_PASSWORT.  Standard library only.
Use it against a TEST instance.

Optional while measuring:
  --ende-datei F   stop as soon as file F exists (measure exactly as long as a run takes)
  --pg-db NAME     A4: every 5 s count the sessions of the Odoo service on that database
                   whose transaction is older than 5 s (needs psql and PG* in the environment)
  --log FILE       A2: count worker timeouts and OOM kills written to the Odoo log meanwhile
"""
import argparse
import http.cookiejar
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.request

A2_MUSTER = re.compile(r"Worker(HTTP|Cron)? ?\(?\d*\)? ?.*timeout|WorkerHTTP .* timeout|WorkerCron .* timeout|"
                       r"Out of memory|oom-kill|virtual memory limit|MemoryError", re.I)


def pg_stichprobe(db, stopp, aus):
    """A4: transactions of the Odoo service (application name odoo-<pid>) older than 5 s."""
    sql = ("SELECT count(*) FROM pg_stat_activity WHERE datname = '%s' AND application_name LIKE 'odoo%%' "
           "AND xact_start IS NOT NULL AND state <> 'idle' AND clock_timestamp() - xact_start > interval '5 seconds'"
           % db.replace("'", ""))
    while not stopp.wait(5.0):
        try:
            r = subprocess.run(["psql", "-X", "-q", "-A", "-t", "-d", "postgres", "-c", sql],
                               capture_output=True, text=True, timeout=20)
            n = int(r.stdout.strip() or 0) if r.returncode == 0 else -1
        except (OSError, ValueError, subprocess.SubprocessError):
            n = -1
        aus["stichproben"] += 1
        aus["fehler"] += n < 0
        aus["max"] = max(aus["max"], n)
        aus["summe"] += max(n, 0)


def messen(a):
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def rpc(pfad, params):
        req = urllib.request.Request(a.url + pfad, json.dumps(
            {"jsonrpc": "2.0", "method": "call", "params": params}).encode(),
            {"Content-Type": "application/json"})
        with opener.open(req, timeout=30) as r:
            antwort = json.loads(r.read())
        if antwort.get("error"):        # an RPC error is a failed request, not a fast one
            raise RuntimeError(str(antwort["error"].get("data", {}).get("name") or antwort["error"])[:200])
        return antwort
    sitzung = rpc("/web/session/authenticate", {"db": a.db, "login": a.login,
                                                "password": os.environ.get("ABNAHME_PASSWORT", "")})
    if not (sitzung.get("result") or {}).get("uid"):
        raise SystemExit("login failed: check --db, --login and ABNAHME_PASSWORT")
    anfragen = {
        "login": lambda: opener.open(a.url + "/web/login", timeout=30).read(),
        "liste": lambda: rpc("/web/dataset/call_kw/res.partner/web_search_read", {
            "model": "res.partner", "method": "web_search_read", "args": [],
            "kwargs": {"domain": [], "specification": {"display_name": {}}, "limit": 40}}),
        "seite": lambda: opener.open(a.url + "/", timeout=30).read(),
    }
    zeiten = {k: [] for k in anfragen}
    fehler = 0
    a4 = {"stichproben": 0, "max": 0, "summe": 0, "fehler": 0}
    stopp = threading.Event()
    if a.pg_db:
        threading.Thread(target=pg_stichprobe, args=(a.pg_db, stopp, a4), daemon=True).start()
    log_ab = os.path.getsize(a.log) if a.log and os.path.exists(a.log) else 0
    beginn = time.monotonic()
    ende = beginn + a.sekunden
    while time.monotonic() < ende:
        if a.ende_datei and os.path.exists(a.ende_datei):
            break
        takt = time.monotonic()
        for name, fn in anfragen.items():
            t = time.monotonic()
            try:
                fn()
                zeiten[name].append(time.monotonic() - t)
            except Exception:
                fehler += 1
                zeiten[name].append(30.0)
        time.sleep(max(0.0, 1.0 - (time.monotonic() - takt)))
    stopp.set()
    aus = {"fehler": fehler, "sekunden": round(time.monotonic() - beginn, 1)}
    if a.pg_db:
        aus["a4_transaktionen_ueber_5s"] = a4
    if a.log and os.path.exists(a.log):
        with open(a.log, errors="replace") as f:
            f.seek(log_ab)
            aus["a2_logzeilen"] = sum(1 for z in f if A2_MUSTER.search(z))
    for name, z in zeiten.items():
        z.sort()
        aus[name] = {"n": len(z), "median": statistics.median(z), "p95": z[int(len(z) * 0.95) - 1],
                     "max": z[-1]}
    return aus


def vergleich(ohne, mit):
    """A1: median at most +20 %, 95 % value at most x1.5, no request above 5 s."""
    ok = True
    for name in ("login", "liste", "seite"):
        o, m = ohne[name], mit[name]
        urteil = (m["median"] <= o["median"] * 1.2 and m["p95"] <= o["p95"] * 1.5 and m["max"] <= 5.0)
        ok = ok and urteil
        print("%-6s median %.3f -> %.3f s (%+.0f %%), p95 %.3f -> %.3f s (x%.2f), max %.2f s: %s" % (
            name, o["median"], m["median"], 100 * (m["median"] / o["median"] - 1), o["p95"], m["p95"],
            m["p95"] / o["p95"], m["max"], "ok" if urteil else "NOT MET"))
    print("errors: %d without, %d with backup" % (ohne["fehler"], mit["fehler"]))
    if "a2_logzeilen" in mit:
        print("A2 worker timeouts / OOM lines in the log: %d: %s" % (
            mit["a2_logzeilen"], "ok" if not mit["a2_logzeilen"] else "NOT MET"))
        ok = ok and not mit["a2_logzeilen"]
    if "a4_transaktionen_ueber_5s" in mit:
        a4 = mit["a4_transaktionen_ueber_5s"]
        print("A4 Odoo transactions older than 5 s: max %d in %d samples: %s" % (
            a4["max"], a4["stichproben"], "ok" if a4["max"] == 0 else "NOT MET"))
        ok = ok and a4["max"] == 0
    return ok and not mit["fehler"]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url")
    p.add_argument("--db")
    p.add_argument("--login", default="admin")
    p.add_argument("--sekunden", type=int, default=300)
    p.add_argument("--ausgabe")
    p.add_argument("--vergleich", nargs=2, metavar=("OHNE", "MIT"))
    p.add_argument("--ende-datei", dest="ende_datei")
    p.add_argument("--pg-db", dest="pg_db")
    p.add_argument("--log")
    a = p.parse_args()
    if a.vergleich:
        with open(a.vergleich[0]) as f1, open(a.vergleich[1]) as f2:
            return 0 if vergleich(json.load(f1), json.load(f2)) else 1
    if not a.url or not a.db:
        p.error("--url and --db are required")
    aus = messen(a)
    text = json.dumps(aus, indent=2, sort_keys=True)
    if a.ausgabe:
        with open(a.ausgabe, "w") as f:
            f.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
