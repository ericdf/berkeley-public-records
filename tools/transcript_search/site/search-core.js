/* Transcript search: the rules shared by the build and the browser.
 *
 * tools/transcript_search/tokenizer.py and query.py implement the same rules in Python; the
 * tests run both on the whole archive and require identical results. Change both together and
 * bump the version numbers.
 */
(function (root) {
  "use strict";

  var TOKENIZER_VERSION = 1;
  var QUERY_VERSION = 1;
  var WINDOW = 80;
  var MAX_WORDS = 32;

  var QUOTE_MAP = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'", "\u02bc": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"'
  };
  var WORD_CHAR = /[\p{L}\p{N}\p{M}]/u;

  function normalize(text) {
    var out = "";
    for (var ch of String(text)) out += QUOTE_MAP[ch] || ch;
    return out.normalize("NFC").toLowerCase();
  }

  function isWord(c) { return c !== undefined && WORD_CHAR.test(c); }
  function isDigit(c) { return c !== undefined && c >= "0" && c <= "9"; }

  /* Words of text, normalized, with offsets into normalize(text) measured in code points. */
  function tokenizeSpans(text) {
    var s = Array.from(normalize(text));
    var out = [];
    var i = 0, n = s.length;
    while (i < n) {
      if (!isWord(s[i])) { i++; continue; }
      var j = i + 1;
      while (j < n) {
        var c = s[j];
        if (isWord(c)) j++;
        else if (c === "'" && isWord(s[j + 1])) j++;
        else if (c === "." && isDigit(s[j - 1]) && isDigit(s[j + 1])) j++;
        else break;
      }
      out.push([s.slice(i, j).join(""), i, j]);
      i = j;
    }
    return out;
  }

  function tokenize(text) { return tokenizeSpans(text).map(function (t) { return t[0]; }); }

  function QueryError(message) { this.message = message; this.name = "QueryError"; }
  QueryError.prototype = Object.create(Error.prototype);

  /* A list of constraints, each an array of words: a single word or a quoted phrase. */
  function parseQuery(text) {
    var s = normalize(text || "");
    var quotes = (s.match(/"/g) || []).length;
    if (quotes % 2) throw new QueryError("A quotation mark is not closed. Add the closing \" or remove the opening one.");
    var parts = s.split('"');
    var cons = [];
    parts.forEach(function (part, i) {
      if (i % 2) {
        var w = tokenize(part);
        if (w.length) cons.push(w);
      } else {
        part.split(/\s+/).forEach(function (chunk) {
          var w = tokenize(chunk);
          if (w.length) cons.push(w);
        });
      }
    });
    var seen = {}, out = [];
    cons.forEach(function (c) { var k = c.join(" "); if (!seen[k]) { seen[k] = 1; out.push(c); } });
    var total = out.reduce(function (a, c) { return a + c.length; }, 0);
    if (!out.length) throw new QueryError("Type a word or phrase to search for.");
    if (total > MAX_WORDS) throw new QueryError("The search has " + total + " words. Use at most " + MAX_WORDS + ".");
    return out;
  }

  /* Start positions where the words of c occur consecutively. posOf(word) gives sorted positions. */
  function occurrences(c, posOf) {
    var first = posOf(c[0]);
    if (c.length === 1) return first.slice();
    var rest = c.slice(1).map(function (w) { return new Set(posOf(w)); });
    return first.filter(function (p) {
      for (var k = 0; k < rest.length; k++) if (!rest[k].has(p + k + 1)) return false;
      return true;
    });
  }

  /* Shortest windows covering every constraint; see query.py windows(). Returns [start, end, exact]. */
  function windows(cons, occ) {
    var k = cons.length;
    for (var i = 0; i < k; i++) if (!occ[i].length) return [];
    var lens = cons.map(function (c) { return c.length; });
    var events = [];
    occ.forEach(function (o, i) { o.forEach(function (p) { events.push([p, i]); }); });
    events.sort(function (a, b) { return a[0] - b[0] || a[1] - b[1]; });
    var ptr = new Array(k).fill(0);
    var cands = [];
    for (var e = 0; e < events.length; e++) {
      var p = events[e][0], ci = events[e][1];
      var end = p + lens[ci] - 1, ok = true, chosen = new Array(k);
      chosen[ci] = p;
      for (var j = 0; j < k; j++) {
        if (j === ci) continue;
        var o = occ[j];
        while (ptr[j] < o.length && o[ptr[j]] < p) ptr[j]++;
        if (ptr[j] === o.length) { ok = false; break; }
        var q = o[ptr[j]];
        chosen[j] = q;
        end = Math.max(end, q + lens[j] - 1);
      }
      if (!ok) break;
      if (cands.length && cands[cands.length - 1][0] === p) continue;
      cands.push([p, end, chosen]);
    }
    var out = [];
    for (var idx = 0; idx < cands.length; idx++) {
      var s = cands[idx][0], en = cands[idx][1], ch = cands[idx][2];
      if (idx + 1 < cands.length && cands[idx + 1][1] <= en) continue;
      if (en - s + 1 > WINDOW) continue;
      var exact = true;
      for (var m = 1; m < k; m++) if (ch[m] !== ch[m - 1] + lens[m - 1]) { exact = false; break; }
      out.push([s, en, exact]);
    }
    return out;
  }

  /* 32-bit FNV-1a of the UTF-8 bytes; build.py fnv1a(). */
  function fnv1a(term) {
    var bytes = new TextEncoder().encode(term);
    var h = 0x811c9dc5;
    for (var i = 0; i < bytes.length; i++) {
      h ^= bytes[i];
      h = Math.imul(h, 0x01000193) >>> 0;
    }
    return h >>> 0;
  }

  function hex8(n) { return ("0000000" + n.toString(16)).slice(-8); }

  /* Decode one term's postings: [[transcriptIndex, deltas], ...] -> Map index -> positions. */
  function decodePostings(enc) {
    var m = new Map();
    if (!enc) return m;
    enc.forEach(function (pair) {
      var last = 0, out = new Array(pair[1].length);
      for (var i = 0; i < pair[1].length; i++) { last += pair[1][i]; out[i] = last; }
      m.set(pair[0], out);
    });
    return m;
  }

  /* Relevance order: exact before inexact, shorter, newer, then transcript id and position. */
  function compareHits(a, b) {
    if (a.exact !== b.exact) return a.exact ? -1 : 1;
    var la = a.end - a.start, lb = b.end - b.start;
    if (la !== lb) return la - lb;
    if (a.date !== b.date) return a.date < b.date ? 1 : -1;
    if (a.id !== b.id) return a.id < b.id ? -1 : 1;
    return a.start - b.start;
  }

  /* Run a parsed query over decoded postings.
   *   cons: parseQuery() output
   *   post: Map word -> Map transcriptIndex -> positions
   *   transcripts: catalog records (date, id) by index
   *   allowed: function(index) -> bool, the date and body filters
   * Returns hits {t, start, end, exact, date, id} for every match. */
  function search(cons, post, transcripts, allowed) {
    var words = [];
    cons.forEach(function (c) { c.forEach(function (w) { if (words.indexOf(w) < 0) words.push(w); }); });
    // Transcripts holding every word, starting from the rarest word.
    words.sort(function (a, b) { return (post.get(a) || new Map()).size - (post.get(b) || new Map()).size; });
    var cand = null;
    for (var i = 0; i < words.length; i++) {
      var m = post.get(words[i]) || new Map();
      var next = [];
      (cand || Array.from(m.keys())).forEach(function (t) { if (m.has(t) && allowed(t)) next.push(t); });
      cand = next;
      if (!cand.length) return [];
    }
    var hits = [];
    cand.forEach(function (t) {
      var posOf = function (w) { return post.get(w).get(t) || []; };
      var occ = cons.map(function (c) { return occurrences(c, posOf); });
      windows(cons, occ).forEach(function (w) {
        hits.push({ t: t, start: w[0], end: w[1], exact: w[2], date: transcripts[t].date || "", id: transcripts[t].id });
      });
    });
    return hits;
  }

  var api = {
    TOKENIZER_VERSION: TOKENIZER_VERSION, QUERY_VERSION: QUERY_VERSION, WINDOW: WINDOW,
    MAX_WORDS: MAX_WORDS, normalize: normalize, tokenize: tokenize, tokenizeSpans: tokenizeSpans,
    parseQuery: parseQuery, QueryError: QueryError, occurrences: occurrences, windows: windows,
    fnv1a: fnv1a, hex8: hex8, decodePostings: decodePostings, compareHits: compareHits, search: search
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.SearchCore = api;
})(typeof self !== "undefined" ? self : this);
