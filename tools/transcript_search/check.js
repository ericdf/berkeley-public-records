// Run queries with search-core.js against a built site on disk, as the browser would.
//   node tools/transcript_search/check.js SITE_DIR QUERIES.json
// QUERIES.json: [{"q": "...", "from": "", "to": "", "bodies": []}, ...]
// Prints JSON: one result per query, {q, total, hits: [[transcript id, start, end, exact], ...]}
"use strict";
const fs = require("fs");
const path = require("path");
const C = require("./site/search-core.js");

const site = process.argv[2];
if (process.argv[3] === "--tokens") {
  // Every unit's words, tokenized here, must number exactly what the build counted: otherwise the
  // page would mark the wrong words.
  const m = JSON.parse(fs.readFileSync(path.join(site, "manifest.json"), "utf8"));
  const dir = path.join(site, m.base, "ctx");
  let units = 0, bad = [];
  for (const t of fs.readdirSync(dir)) for (const f of fs.readdirSync(path.join(dir, t))) {
    const ch = JSON.parse(fs.readFileSync(path.join(dir, t, f), "utf8"));
    for (const u of ch.units) {
      units++;
      const n = u.s.reduce((a, s) => a + C.tokenize(s[2]).length, 0);
      if (n !== u.n && bad.length < 5) bad.push(ch.t + " lines " + u.l.join("-") + ": " + n + " vs " + u.n);
    }
  }
  process.stdout.write(JSON.stringify({ units, bad }));
  process.exit(0);
}
const queries = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const manifest = JSON.parse(fs.readFileSync(path.join(site, "manifest.json"), "utf8"));
const base = path.join(site, manifest.base);
const catalog = JSON.parse(fs.readFileSync(path.join(base, "catalog.json"), "utf8"));
const T = catalog.transcripts;
const cache = new Map();
function load(rel) {
  if (!cache.has(rel)) cache.set(rel, JSON.parse(fs.readFileSync(path.join(base, rel), "utf8")));
  return cache.get(rel);
}
function fileFor(w) {
  if (Object.prototype.hasOwnProperty.call(manifest.big, w)) return "big/" + manifest.big[w] + ".json";
  return "terms/" + (C.fnv1a(w) % manifest.shards) + ".json";
}
const out = [];
for (const q of queries) {
  let cons;
  try { cons = C.parseQuery(q.q); } catch (e) { out.push({ q: q.q, error: e.message }); continue; }
  const words = [...new Set(cons.flat())];
  const post = new Map(words.map((w) => [w, C.decodePostings(load(fileFor(w))[w])]));
  const bodies = q.bodies && q.bodies.length ? new Set(q.bodies) : null;
  const allowed = (t) => {
    const r = T[t];
    if (q.from && (!r.date || r.date < q.from)) return false;
    if (q.to && (!r.date || r.date > q.to)) return false;
    if (bodies && !bodies.has(r.body)) return false;
    return true;
  };
  const hits = C.search(cons, post, T, allowed).sort(C.compareHits);
  out.push({ q: q.q, total: hits.length, hits: hits.map((h) => [h.id, h.start, h.end, h.exact]) });
}
process.stdout.write(JSON.stringify(out));
