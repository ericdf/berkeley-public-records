"""Build the static transcript search site from a clean checkout of this archive.

Reads only committed files at one commit: manifest/, L1/council-captions/, L3/council-captions/,
catalog/ and tools/meeting_map.py. Writes a directory of static files (the site) and a coverage
report. Writes nothing into the repository.

Output layout (OUT is the site root):

  index.html, coverage.html, search.css, search.js, search-core.js, search-worker.js
  manifest.json                  build id, source commit, versions, counts, coverage, asset list
  b/<build>/catalog.json         one record per indexed transcript
  b/<build>/terms/<n>.json       postings for the terms that hash to shard n
  b/<build>/big/<h>.json         postings for one very common term
  b/<build>/ctx/<t>/<c>.json     context chunk c of transcript t: units with text and line numbers
  coverage-report.json           what was indexed, excluded and warned about (also in the
                                 workflow's review artifact)

Positions: each transcript's words are numbered from 0 in reading order. A change of speaker,
or continuity that cannot be told, leaves SOFT_GAP unused positions; a break in the record
leaves HARD_GAP. A quoted phrase must occupy consecutive positions, so it cannot cross either,
and no window (at most WINDOW positions) can cross a break.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections import defaultdict

from . import parse as P
from . import query as Q
from .tokenizer import TOKENIZER_VERSION, tokenize

SCHEMA_VERSION = 1
GENERATOR_VERSION = 1
CAPTIONS_TEXT = "council_captions_text"
CAPTIONS_DIR = "L1/council-captions/"
N_SHARDS = 512
BIG_TERM = 20000        # a term with at least this many positions gets a file of its own
CHUNK_UNITS = 40        # units per context chunk
ARCHIVE_WEB = "https://github.com/ericdf/berkeley-public-records"
SITE_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "site")

L3_NOTICE_STRUCTURE = (
    "Item boundaries in this layer are inferred, not authoritative. They were read from the "
    "transcript by software and volunteers, not by the City. The annotated agenda is the official "
    "record of what the Council took up and decided; verify a boundary against the meeting video "
    "before relying on it."
)


class BuildError(RuntimeError):
    pass


def fnv1a(term: str) -> int:
    """32-bit FNV-1a of the term's UTF-8 bytes. search-core.js has the same function."""
    h = 0x811C9DC5
    for b in term.encode("utf-8"):
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h


def shard_of(term: str) -> int:
    return fnv1a(term) % N_SHARDS


def git(root, *args):
    r = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise BuildError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def load_manifest(root):
    out = {}
    d = os.path.join(root, "manifest")
    for n in sorted(os.listdir(d)):
        if n.endswith(".json"):
            with open(os.path.join(d, n), encoding="utf-8") as f:
                e = json.load(f)
            if e.get("id") in out:
                raise BuildError(f"duplicate manifest id {e.get('id')}")
            if e.get("id") + ".json" != n:
                raise BuildError(f"manifest/{n} holds id {e.get('id')}")
            out[e["id"]] = e
    return out


def meeting_map(root):
    tool = os.path.join(root, "tools", "meeting_map.py")
    r = subprocess.run([sys.executable, "-I", tool, "--json", "-"], capture_output=True,
                       text=True, cwd=root)
    if r.returncode != 0:
        raise BuildError(f"tools/meeting_map.py failed: {r.stderr.strip()[:500]}")
    return json.loads(r.stdout)


def granicus(root):
    p = os.path.join(root, "catalog", "granicus", "city-council.json")
    if not os.path.exists(p):
        return {}
    with open(p, encoding="utf-8") as f:
        return {e["clip_id"]: e for e in json.load(f).get("entries", [])}


def blob_url(commit, path, lines=None):
    u = f"{ARCHIVE_WEB}/blob/{commit}/{path}"
    if lines:
        a, b = lines
        u += f"#L{a}" if a == b else f"#L{a}-L{b}"
    return u


def document_url(commit, entry):
    """Where a reader opens an archived document: the file in git at the commit, else its
    Internet Archive copy."""
    if not entry:
        return None
    if entry.get("file"):
        return blob_url(commit, entry["file"])
    for c in (entry.get("blob") or {}).get("copies") or []:
        if c.get("store") == "internet_archive" and c.get("item"):
            return f"https://archive.org/details/{c['item']}"
    return None


def label_display(label):
    label = (label or "").strip()
    return label[:1].upper() + label[1:] if label else ""


def eligible(manifest):
    """Caption text entries to index, and entries left out with the reason."""
    take, excluded, review = [], [], []
    for mid, e in sorted(manifest.items()):
        f = e.get("file") or ""
        if e.get("doc_type") == CAPTIONS_TEXT:
            if e.get("layer") != "L1":
                excluded.append({"id": mid, "reason": f"layer {e.get('layer')}, not L1"})
            elif e.get("withdrawn"):
                excluded.append({"id": mid, "reason": "withdrawn"})
            elif not f.startswith(CAPTIONS_DIR) or ".." in f or not f.endswith(".txt"):
                raise BuildError(f"{mid}: caption text outside {CAPTIONS_DIR}: {f!r}")
            else:
                take.append(e)
        elif f.startswith(CAPTIONS_DIR):
            review.append({"id": mid, "doc_type": e.get("doc_type"),
                           "reason": "file under L1/council-captions/ with another doc_type"})
        elif "caption" in (e.get("doc_type") or "") and e.get("layer") == "L1":
            review.append({"id": mid, "doc_type": e.get("doc_type"), "reason": "unknown caption type"})
    return take, excluded, review


def structure_for(manifest, root, text_entry, warnings):
    """The L3 structure file for this transcript, if its pin matches the text."""
    sid = text_entry["id"] + "-structure"
    e = manifest.get(sid)
    if not e or not e.get("file"):
        return None
    with open(os.path.join(root, e["file"]), encoding="utf-8") as f:
        s = json.load(f)
    if s.get("transcript_id") != text_entry["id"] or s.get("l1_sha256") != text_entry["sha256"]:
        warnings.append({"id": text_entry["id"], "warning": f"{sid} is pinned to other text; not used"})
        return None
    return s


def hms(t):
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def build(root, out, live_manifest=None):
    """Build the site into out. Returns the coverage report. Raises BuildError on any failure
    that must stop a deploy."""
    root = os.path.abspath(root)
    commit = git(root, "rev-parse", "HEAD")
    dirty = git(root, "status", "--porcelain", "--untracked-files=no", "--", "manifest", "L1", "L3",
                "catalog", "tools")
    if dirty:
        raise BuildError("the archive checkout has uncommitted changes; build from a clean commit")

    manifest = load_manifest(root)
    entries, excluded, review = eligible(manifest)
    if not entries:
        raise BuildError("no caption transcripts found")
    mm = meeting_map(root)
    clips = granicus(root)

    # Meetings the City lists that each caption L0 belongs to.
    by_l0 = defaultdict(list)
    for m in mm["meetings"]:
        for cid in m["archived"].get("captions") or []:
            by_l0[cid].append(m)

    warnings, transcripts = [], []
    postings = defaultdict(lambda: defaultdict(list))   # term -> transcript index -> positions
    ctx_files = {}
    total_words = 0

    # Newest first, so transcript index 0 is the latest meeting.
    entries.sort(key=lambda e: (e.get("meeting_date") or "", e["id"]), reverse=True)

    for ti, e in enumerate(entries):
        path = os.path.join(root, e["file"])
        if not os.path.exists(path):
            raise BuildError(f"{e['id']}: {e['file']} is missing")
        data = open(path, "rb").read()
        if hashlib.sha256(data).hexdigest() != e["sha256"] or len(data) != e.get("bytes", len(data)):
            raise BuildError(f"{e['id']}: fingerprint does not match the manifest")
        parsed = P.parse(data, e.get("notices") or [])
        for w in parsed.warnings:
            warnings.append({"id": e["id"], "warning": w})
        if not parsed.units:
            raise BuildError(f"{e['id']}: no text found")

        structure = structure_for(manifest, root, e, warnings)
        segs = []
        if structure and parsed.shape == "timed":
            for s in structure["segments"]:
                if "start" in s:
                    segs.append((hms(s["start"]), hms(s["end"]), s))

        pos = 0
        units_out = []
        for u in parsed.units:
            if units_out:
                pos += {"none": 0, "soft": Q.SOFT_GAP, "hard": Q.HARD_GAP}[u.boundary]
            start_pos = pos
            for (_line, _off, text) in u.spans:
                for w in tokenize(text):
                    postings[w][ti].append(pos)
                    pos += 1
            rec = {"p": start_pos, "n": pos - start_pos, "l": [u.first_line, u.last_line],
                   "s": [[a, b, c] for (a, b, c) in u.spans]}
            if u.cue is not None:
                rec["c"] = u.cue
            if u.start:
                rec["t"] = [u.start, u.end]
            if u.label:
                rec["k"] = [u.label, u.label_source, P.label_kind(u.label)]
            if u.boundary != "none":
                rec["b"] = u.boundary
            if segs and u.start_s is not None:
                for si, (a, b, s) in enumerate(segs):
                    if a <= u.start_s < b or (si == len(segs) - 1 and u.start_s >= a):
                        rec["g"] = si
                        break
            units_out.append(rec)
        total_words += sum(r["n"] for r in units_out)

        chunks = []
        for ci in range(0, len(units_out), CHUNK_UNITS):
            part = units_out[ci:ci + CHUNK_UNITS]
            chunks.append({"p": part[0]["p"], "l": part[0]["l"][0], "u": ci})
            ctx_files[(ti, len(chunks) - 1)] = {"t": e["id"], "chunk": len(chunks) - 1,
                                                "first_unit": ci, "units": part}

        l0 = manifest.get((e.get("derived_from") or {}).get("id") or "")
        meetings = by_l0.get(l0["id"], []) if l0 else []
        annotated, recordings = [], []
        for m in sorted(meetings, key=lambda m: m["meeting"]):
            for aid in m["archived"].get("annotated_agenda") or []:
                ae = manifest.get(aid)
                annotated.append({"id": aid, "meeting": label_display(m["label"]),
                                  "url": document_url(commit, ae)})
            for cid in m.get("recording_clips") or []:
                c = clips.get(cid)
                if c and c.get("player_url"):
                    recordings.append({"clip": cid, "name": c.get("name"), "url": c["player_url"]})
            if not m.get("recording_clips") and (m.get("city") or {}).get("video"):
                recordings.append({"clip": None, "name": label_display(m["label"]) + " meeting",
                                   "url": m["city"]["video"]})

        rec = {
            "id": e["id"],
            "date": e.get("meeting_date"),
            "label": label_display(e.get("meeting_label")),
            "body": e.get("body") or "",
            "title": e.get("title"),
            "file": e["file"],
            "sha256": e["sha256"],
            "lines": len(parsed.lines),
            "shape": parsed.shape,
            "words": sum(r["n"] for r in units_out),
            "end": pos,
            "units": len(units_out),
            "chunks": chunks,
            "notices": e.get("notices") or [],
            "text_url": blob_url(commit, e["file"]),
            "manifest_url": blob_url(commit, f"manifest/{e['id']}.json"),
            "original": ({"id": l0["id"], "url": document_url(commit, l0),
                          "source_url": l0.get("source_url"), "source_note": l0.get("source_note")}
                         if l0 else None),
            "annotated_agendas": annotated,
            "recordings": recordings,
        }
        if not l0:
            warnings.append({"id": e["id"], "warning": "no original document (derived_from) recorded"})
        if not annotated:
            warnings.append({"id": e["id"], "warning": "no annotated agenda joined"})
        if structure and segs:
            rec["structure"] = {
                "id": e["id"] + "-structure",
                "notice": structure.get("notice") or L3_NOTICE_STRUCTURE,
                "segments": [{"meeting": s.get("meeting"), "kind": s.get("kind"),
                              "item": s.get("item"), "level": s.get("level")}
                             for (_a, _b, s) in segs],
            }
        transcripts.append(rec)

    # Postings: positions per transcript, delta-encoded.
    shards = defaultdict(dict)
    big = {}
    for term in sorted(postings):
        per = postings[term]
        enc = []
        n = 0
        for ti in sorted(per):
            ps = per[ti]
            n += len(ps)
            deltas, last = [], 0
            for p in ps:
                deltas.append(p - last)
                last = p
            enc.append([ti, deltas])
        if n >= BIG_TERM:
            big[term] = enc
        else:
            shards[shard_of(term)][term] = enc

    # Assemble the build in memory first so its id is a hash of its content.
    files = {}

    def put(rel, obj):
        files[rel] = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()

    put("catalog.json", {"schema": SCHEMA_VERSION, "transcripts": transcripts})
    for n in range(N_SHARDS):
        put(f"terms/{n}.json", shards.get(n, {}))
    big_files = {}
    for term, enc in big.items():
        name = f"{fnv1a(term):08x}"
        big_files[term] = name
        put(f"big/{name}.json", {term: enc})
    for (ti, ci), obj in ctx_files.items():
        put(f"ctx/{ti}/{ci}.json", obj)

    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(rel.encode() + b"\0" + hashlib.sha256(files[rel]).digest())
    for rel in sorted(os.listdir(SITE_SRC)):
        h.update(rel.encode() + b"\0" + open(os.path.join(SITE_SRC, rel), "rb").read())
    build_id = h.hexdigest()[:16]

    if os.path.exists(out):
        shutil.rmtree(out)
    bdir = os.path.join(out, "b", build_id)
    for rel, data in files.items():
        p = os.path.join(bdir, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    for rel in sorted(os.listdir(SITE_SRC)):
        shutil.copyfile(os.path.join(SITE_SRC, rel), os.path.join(out, rel))

    dates = sorted(t["date"] for t in transcripts if t["date"])
    bodies = sorted({t["body"] for t in transcripts})
    size_total = sum(len(v) for v in files.values())
    coverage = {
        "transcripts": len(transcripts),
        "words": total_words,
        "first_date": dates[0],
        "last_date": dates[-1],
        "bodies": bodies,
        "by_body_year": _by_body_year(transcripts),
        "excluded": excluded,
        "review": review,
        "ids": sorted(t["id"] for t in transcripts),
    }
    site_manifest = {
        "schema": SCHEMA_VERSION,
        "generator": GENERATOR_VERSION,
        "tokenizer": TOKENIZER_VERSION,
        "parser": P.PARSER_VERSION,
        "query": Q.QUERY_VERSION,
        "build": build_id,
        "base": f"b/{build_id}/",
        "source": {"repository": ARCHIVE_WEB, "commit": commit},
        "shards": N_SHARDS,
        "big": big_files,
        "window": Q.WINDOW,
        "max_words": Q.MAX_WORDS,
        "coverage": coverage,
        "bytes": size_total,
        "checksums": {"catalog.json": hashlib.sha256(files["catalog.json"]).hexdigest()},
    }
    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(site_manifest, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    write_coverage_page(out, transcripts, coverage, commit)

    report = {
        "build": build_id,
        "commit": commit,
        "coverage": coverage,
        "warnings": warnings,
        "bytes": {"total": size_total,
                  "catalog": len(files["catalog.json"]),
                  "largest_shard": max(len(files[f"terms/{n}.json"]) for n in range(N_SHARDS)),
                  "largest_big": max((len(files[f"big/{v}.json"]) for v in big_files.values()), default=0),
                  "big_terms": len(big_files)},
        "changes": _changes(live_manifest, transcripts),
    }
    return report


def _by_body_year(transcripts):
    out = defaultdict(lambda: defaultdict(int))
    for t in transcripts:
        out[t["body"]][(t["date"] or "????")[:4]] += 1
    return {b: dict(sorted(y.items())) for b, y in sorted(out.items())}


def _changes(live, transcripts):
    """Compare with the live site's manifest, if given: transcripts added and removed."""
    if not live:
        return None
    before = set(live.get("coverage", {}).get("ids") or [])
    after = {t["id"] for t in transcripts}
    return {"added": sorted(after - before), "removed": sorted(before - after)}


def write_coverage_page(out, transcripts, coverage, commit):
    """coverage.html: every indexed transcript, with links to its plain text. This is also the
    page a reader without JavaScript uses: it works with the browser's Find."""
    import html as H
    rows = []
    for t in transcripts:
        rows.append(
            "<tr><td>{date}</td><td>{body}</td><td>{label}</td><td>{words:,}</td>"
            "<td><a href=\"{text}\">Archived text</a>{orig}</td></tr>".format(
                date=H.escape(t["date"] or ""), body=H.escape(t["body"]), label=H.escape(t["label"]),
                words=t["words"], text=H.escape(t["text_url"]),
                orig=(f' · <a href="{H.escape(t["original"]["url"])}">Original</a>'
                      if t.get("original") and t["original"].get("url") else "")))
    excl = "".join(f"<li><code>{H.escape(x['id'])}</code>: {H.escape(x['reason'])}</li>"
                   for x in coverage["excluded"]) or "<li>None.</li>"
    tpl = open(os.path.join(SITE_SRC, "coverage.html"), encoding="utf-8").read()
    page = (tpl.replace("{{COUNT}}", str(len(transcripts)))
               .replace("{{FIRST}}", H.escape(coverage["first_date"]))
               .replace("{{LAST}}", H.escape(coverage["last_date"]))
               .replace("{{COMMIT}}", H.escape(commit))
               .replace("{{COMMIT_SHORT}}", H.escape(commit[:7]))
               .replace("{{ROWS}}", "\n".join(rows))
               .replace("{{EXCLUDED}}", excl))
    with open(os.path.join(out, "coverage.html"), "w", encoding="utf-8") as f:
        f.write(page)
