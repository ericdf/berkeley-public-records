"""Checks a built search site must pass before it is deployed.

  1. Fixture: the November 17, 2026 ferry passage is found once, at cue 1692, lines 9525-9529,
     and those lines of the archived text are the cue the page shows; context continues with
     cue 1693.
  2. Coverage: every eligible caption transcript in the manifest is in the catalog, including
     the required kinds (the 532,797-byte November 17 transcript, the two text-only Budget
     Committee records, a raw WebVTT transcript, an untimed realtime-reporter transcript, a
     combined Special and Regular transcript).
  3. No coverage loss: every transcript on the live site is still indexed unless its manifest
     entry is withdrawn.
  4. Tokenizer: the browser's tokenizer counts the same words as the build in every unit.
  5. Agreement: search-core.js run on the built index (node) returns exactly the matches the
     exhaustive reference search finds in the archived text, for a fixed set of queries.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile

from . import build as B
from . import parse as P
from . import reference as R
from .query import parse_query

HERE = os.path.dirname(os.path.abspath(__file__))
FERRY_ID = "bcc-2026-11-17-special-and-regular-captions-text"

QUERIES = [
    {"q": '"including dredging"'},
    {"q": '"including dredging"', "from": "2026-11-17", "to": "2026-11-17", "bodies": ["Berkeley City Council"]},
    {"q": '"including dredging"', "from": "2026-12-01", "to": "2026-12-31"},
    {"q": "pier dredging"},
    {"q": '"construction cost" dredging'},
    {"q": '"landside and waterside"'},
    {"q": "139 million"},
    {"q": "“Construction funding” “has not been identified”"},
    {"q": "25,000"},
    {"q": "o'keefe ferry"},
    {"q": "Hopkins"},
    {"q": '"bike lane" Hopkins'},
    {"q": "Measure U"},
    {"q": '"public comment"', "from": "2026-12-01", "to": "2026-12-01"},
    {"q": "the city", "from": "2026-04-16", "to": "2026-04-16"},
    {"q": "encampment"},
    {"q": "café"},
    {"q": "zoning overlay"},
    {"q": '"mayor ishii"', "from": "2025-03-01", "to": "2025-03-31"},
    {"q": "budget committee", "bodies": ["Berkeley City Council Budget & Finance Policy Committee"]},
    {"q": '"call to order"'},
    {"q": "waterfront marina hotel"},
    {"q": "2.5"},
    {"q": '"the the"'},
]


class GateError(RuntimeError):
    pass


def _site(site):
    with open(os.path.join(site, "manifest.json"), encoding="utf-8") as f:
        m = json.load(f)
    with open(os.path.join(site, m["base"], "catalog.json"), encoding="utf-8") as f:
        cat = json.load(f)
    return m, cat


def _ctx(site, m, ti, ci):
    with open(os.path.join(site, m["base"], "ctx", str(ti), f"{ci}.json"), encoding="utf-8") as f:
        return json.load(f)


def run_js(site, queries):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(queries, f)
        qpath = f.name
    try:
        r = subprocess.run(["node", os.path.join(HERE, "check.js"), site, qpath],
                           capture_output=True, text=True)
    finally:
        os.unlink(qpath)
    if r.returncode != 0:
        raise GateError(f"check.js failed: {r.stderr.strip()[:500]}")
    return json.loads(r.stdout)


def check_fixture(root, site, m, cat, results):
    T = cat["transcripts"]
    idx = {t["id"]: i for i, t in enumerate(T)}
    if FERRY_ID not in idx:
        raise GateError(f"{FERRY_ID} is not indexed")
    res = results[1]
    if res.get("total") != 1 or res["hits"][0][0] != FERRY_ID:
        raise GateError(f'"including dredging" on 2026-11-17: expected 1 hit, got {res.get("total")}')
    if results[2].get("total") != 0:
        raise GateError("a December-only search returned the November ferry passage")
    _id, start, end, _exact = res["hits"][0]
    ti = idx[FERRY_ID]
    tr = T[ti]
    # The unit holding the hit, found the way the page finds it.
    ci = max(i for i, c in enumerate(tr["chunks"]) if c["p"] <= start)
    ch = _ctx(site, m, ti, ci)
    units = ch["units"]
    ui = max(i for i, u in enumerate(units) if u["p"] <= start)
    u = units[ui]
    if u.get("c") != 1692 or u["l"] != [9525, 9529] or u.get("t", [None])[0] != "04:28:33.710":
        raise GateError(f"ferry passage cited as cue {u.get('c')} lines {u['l']}, expected cue 1692 lines 9525-9529")
    if end >= u["p"] + u["n"]:
        raise GateError("ferry match runs past cue 1692")
    nxt = units[ui + 1] if ui + 1 < len(units) else _ctx(site, m, ti, ci + 1)["units"][0]
    if nxt.get("c") != 1693 or not nxt["s"][0][2].startswith("Construction funding has not been identified"):
        raise GateError("context after the ferry passage is not cue 1693 on construction funding")
    # The GitHub link selects lines 9525-9529 of the archived text: check those exact lines.
    with open(os.path.join(root, tr["file"]), "rb") as f:
        lines = P.split_lines(f.read())
    sel = lines[9524:9529]
    if sel[0].strip() != "1692" or not sel[1].startswith("04:28:33.710") or not sel[-1].rstrip().endswith("including dredging"):
        raise GateError(f"lines 9525-9529 of {tr['file']} are not cue 1692: {sel!r}")


def check_coverage(root, cat, live):
    manifest = B.load_manifest(root)
    want, _excluded, _review = B.eligible(manifest)
    have = {t["id"] for t in cat["transcripts"]}
    missing = sorted({e["id"] for e in want} - have)
    if missing:
        raise GateError(f"eligible transcripts not indexed: {missing}")
    by = {t["id"]: t for t in cat["transcripts"]}
    req = by.get(FERRY_ID)
    if not req or manifest[FERRY_ID]["bytes"] != 532797:
        raise GateError("the 532,797-byte November 17, 2026 transcript is not indexed")
    for tid in ("bcc-2026-04-16-budget-committee-captions-text", "bcc-2026-04-23-budget-committee-captions-text"):
        if tid not in by:
            raise GateError(f"text-only record {tid} is not indexed")
    kinds = {
        "raw WebVTT": any((manifest[t["id"]].get("extraction") or {}).get("tool") == "cp" for t in by.values()),
        "untimed": any(t["shape"] == "untimed" for t in by.values()),
        "combined meeting": any(" and " in t["label"].lower() for t in by.values()),
    }
    for k, ok in kinds.items():
        if not ok:
            raise GateError(f"no {k} transcript indexed")
    if live:
        before = set((live.get("coverage") or {}).get("ids") or [])
        lost = [i for i in sorted(before - have) if not (manifest.get(i) or {}).get("withdrawn")]
        if lost:
            raise GateError(f"transcripts on the live site would disappear: {lost}")


def check_agreement(root, cat, results):
    manifest = B.load_manifest(root)
    streams = {}
    for t in cat["transcripts"]:
        e = manifest[t["id"]]
        with open(os.path.join(root, e["file"]), "rb") as f:
            streams[t["id"]] = R.word_stream(f.read(), e.get("notices") or [])
    problems = []
    for q, res in zip(QUERIES, results):
        cons = parse_query(q["q"])
        bodies = set(q.get("bodies") or [])
        exp = set()
        for t in cat["transcripts"]:
            if q.get("from") and (t["date"] or "") < q["from"]:
                continue
            if q.get("to") and (t["date"] or "") > q["to"]:
                continue
            if bodies and t["body"] not in bodies:
                continue
            for s, e in R.matches(cons, streams[t["id"]]):
                exp.add((t["id"], s, e))
        got = {(h[0], h[1], h[2]) for h in res.get("hits", [])}
        if len(got) != res.get("total"):
            problems.append(f"{q['q']!r}: duplicate hits")
        if got != exp:
            problems.append(f"{q['q']!r}: index {len(got)} vs reference {len(exp)}; "
                            f"only index {sorted(got - exp)[:3]}, only reference {sorted(exp - got)[:3]}")
    if problems:
        raise GateError("search disagrees with the reference:\n  " + "\n  ".join(problems))
    return {q["q"] + (" " + json.dumps({k: v for k, v in q.items() if k != "q"}) if len(q) > 1 else ""): r["total"]
            for q, r in zip(QUERIES, results)}


def check_tokenizer(site):
    r = subprocess.run(["node", os.path.join(HERE, "check.js"), site, "--tokens"], capture_output=True, text=True)
    if r.returncode != 0:
        raise GateError(f"check.js --tokens failed: {r.stderr.strip()[:500]}")
    res = json.loads(r.stdout)
    if res["bad"] or not res["units"]:
        raise GateError(f"the browser tokenizer disagrees with the build: {res['bad']}")


def check(root, site, live=None):
    m, cat = _site(site)
    check_tokenizer(site)
    results = run_js(site, QUERIES)
    check_fixture(root, site, m, cat, results)
    check_coverage(root, cat, live)
    counts = check_agreement(root, cat, results)
    return counts
