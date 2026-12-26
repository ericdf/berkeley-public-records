/* Runs searches off the page's main thread: fetches the postings a query needs, applies the
 * filters, finds every match and groups them by transcript. */
"use strict";
importScripts("search-core.js");
var C = self.SearchCore;

var state = { base: null, manifest: null, catalog: null, cache: new Map() };

function fetchJSON(url) {
  return fetch(url, { cache: "force-cache" }).then(function (r) {
    if (!r.ok) { var e = new Error("HTTP " + r.status + " for " + url); e.status = r.status; throw e; }
    return r.json();
  });
}

function fileFor(word) {
  var m = state.manifest;
  if (Object.prototype.hasOwnProperty.call(m.big, word)) return "big/" + m.big[word] + ".json";
  return "terms/" + (C.fnv1a(word) % m.shards) + ".json";
}

function loadFile(rel) {
  if (!state.cache.has(rel)) {
    var p = fetchJSON(state.base + rel);
    p.catch(function () { state.cache.delete(rel); });
    state.cache.set(rel, p);
  }
  return state.cache.get(rel);
}

function postingsFor(words) {
  var files = {};
  words.forEach(function (w) { files[w] = fileFor(w); });
  var uniq = Array.from(new Set(Object.values(files)));
  return Promise.all(uniq.map(loadFile)).then(function (objs) {
    var byFile = {};
    uniq.forEach(function (f, i) { byFile[f] = objs[i]; });
    var post = new Map();
    words.forEach(function (w) { post.set(w, C.decodePostings(byFile[files[w]][w])); });
    return post;
  });
}

function run(msg) {
  var cons = C.parseQuery(msg.query);
  var words = [];
  cons.forEach(function (c) { c.forEach(function (w) { if (words.indexOf(w) < 0) words.push(w); }); });
  var f = msg.filters || {};
  var bodies = f.bodies && f.bodies.length ? new Set(f.bodies) : null;
  var T = state.catalog.transcripts;
  var allowed = function (t) {
    var r = T[t];
    if (f.from && (!r.date || r.date < f.from)) return false;
    if (f.to && (!r.date || r.date > f.to)) return false;
    if (bodies && !bodies.has(r.body)) return false;
    return true;
  };
  return postingsFor(words).then(function (post) {
    var hits = C.search(cons, post, T, allowed);
    var groups = new Map();
    hits.forEach(function (h) {
      if (!groups.has(h.t)) groups.set(h.t, []);
      groups.get(h.t).push(h);
    });
    var out = [];
    groups.forEach(function (hs, t) {
      hs.sort(C.compareHits);
      out.push({ t: t, best: hs[0], hits: hs.map(function (h) { return [h.start, h.end, h.exact ? 1 : 0]; }) });
    });
    return { constraints: cons, total: hits.length, groups: out };
  });
}

self.onmessage = function (ev) {
  var msg = ev.data;
  if (msg.type === "init") {
    state.base = msg.base;
    state.manifest = msg.manifest;
    state.catalog = msg.catalog;
    state.cache = new Map();
    return;
  }
  if (msg.type === "search") {
    Promise.resolve().then(function () { return run(msg); }).then(function (res) {
      self.postMessage({ type: "result", id: msg.id, result: res });
    }, function (err) {
      self.postMessage({
        type: "error", id: msg.id,
        kind: err && err.name === "QueryError" ? "query" : (err && err.status === 404 ? "missing" : "network"),
        message: String(err && err.message || err)
      });
    });
  }
};
