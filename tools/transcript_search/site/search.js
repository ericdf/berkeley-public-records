/* The search page: form, filters, results, context reader and passage links. All text from the
 * index is inserted with textContent, never as markup. */
(function () {
  "use strict";
  var C = window.SearchCore;
  var PAGE_MEETINGS = 10, PAGE_HITS = 3, CONTEXT_UNITS = 3;
  var MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
                "September", "October", "November", "December"];

  var S = {
    manifest: null, catalog: null, base: null, worker: null, reqId: 0, pending: null,
    chunks: new Map(), byId: new Map(), retried: false, last: null
  };

  var $ = function (id) { return document.getElementById(id); };

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    if (attrs) Object.keys(attrs).forEach(function (k) {
      var v = attrs[k];
      if (v === null || v === undefined || v === false) return;
      if (k === "text") n.textContent = v;
      else if (k === "class") n.className = v;
      else if (k.slice(0, 2) === "on") n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? "" : v);
    });
    (kids || []).forEach(function (c) {
      if (c === null || c === undefined) return;
      n.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return n;
  }

  function safeUrl(u) {
    // Only links the build wrote: https to known hosts.
    try {
      var x = new URL(u);
      if (x.protocol !== "https:") return null;
      if (!/(^|\.)(github\.com|archive\.org|granicus\.com|berkeleyca\.gov|cityofberkeley\.info)$/.test(x.hostname)) return null;
      return x.href;
    } catch (e) { return null; }
  }

  function link(text, href, extra) {
    var u = safeUrl(href);
    if (!u) return null;
    return el("a", Object.assign({ href: u, text: text }, extra || {}));
  }

  function longDate(iso) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso || "");
    if (!m) return iso || "Date not recorded";
    return MONTHS[+m[2] - 1] + " " + (+m[3]) + ", " + m[1];
  }

  /* ── URL state ───────────────────────────────────────────────────────────── */

  var DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

  function readHash() {
    var h = location.hash.replace(/^#/, "");
    var p = new URLSearchParams(h);
    var st = {
      q: (p.get("q") || "").slice(0, 2000),
      from: DATE_RE.test(p.get("from") || "") ? p.get("from") : "",
      to: DATE_RE.test(p.get("to") || "") ? p.get("to") : "",
      bodies: p.getAll("body").slice(0, 50),
      sort: ["rel", "new", "old"].indexOf(p.get("sort")) >= 0 ? p.get("sort") : "rel",
      meetings: Math.min(Math.max(parseInt(p.get("m") || PAGE_MEETINGS, 10) || PAGE_MEETINGS, PAGE_MEETINGS), 1000),
      passage: null
    };
    var pp = p.get("p");
    if (pp) {
      var m = /^([a-z0-9][a-z0-9-]{0,150}):(\d{1,7})-(\d{1,7}):([0-9a-f]{12,64}):([0-9a-f]{7,40})$/.exec(pp);
      st.passage = m ? { id: m[1], a: +m[2], b: +m[3], digest: m[4], commit: m[5] } : { invalid: true };
    }
    return st;
  }

  function writeHash(st) {
    var p = new URLSearchParams();
    if (st.q) p.set("q", st.q);
    if (st.from) p.set("from", st.from);
    if (st.to) p.set("to", st.to);
    (st.bodies || []).forEach(function (b) { p.append("body", b); });
    if (st.sort && st.sort !== "rel") p.set("sort", st.sort);
    if (st.meetings && st.meetings > PAGE_MEETINGS) p.set("m", String(st.meetings));
    return "#" + p.toString().replace(/\+/g, "%20");
  }

  function passageHash(t, a, b) {
    return "#p=" + encodeURIComponent(t.id + ":" + a + "-" + b + ":" + t.sha256.slice(0, 16) + ":" +
      S.manifest.source.commit).replace(/%3A/g, ":");
  }

  /* ── Loading ─────────────────────────────────────────────────────────────── */

  function getJSON(url, fresh) {
    return fetch(url, { cache: fresh ? "no-cache" : "force-cache" }).then(function (r) {
      if (!r.ok) { var e = new Error("HTTP " + r.status); e.status = r.status; throw e; }
      return r.json();
    });
  }

  function loadIndex() {
    return getJSON("manifest.json", true).then(function (m) {
      S.manifest = m;
      S.base = m.base;
      return getJSON(m.base + "catalog.json");
    }).then(function (cat) {
      S.catalog = cat;
      S.byId = new Map(cat.transcripts.map(function (t, i) { return [t.id, i]; }));
      S.chunks = new Map();
      if (S.worker) S.worker.terminate();
      S.worker = new Worker("search-worker.js");
      S.worker.onmessage = onWorker;
      S.worker.onerror = function () { failSearch("network", "The search could not run in this browser."); };
      S.worker.postMessage({ type: "init", base: S.base, manifest: S.manifest, catalog: S.catalog });
    });
  }

  function chunk(t, ci) {
    var key = t + "/" + ci;
    if (!S.chunks.has(key)) {
      var p = getJSON(S.base + "ctx/" + t + "/" + ci + ".json");
      p.catch(function () { S.chunks.delete(key); });
      S.chunks.set(key, p);
    }
    return S.chunks.get(key);
  }

  // Index of the chunk holding a position (or a line), by binary search on its first value.
  function chunkFor(list, value, field) {
    var lo = 0, hi = list.length - 1;
    while (lo < hi) {
      var mid = (lo + hi + 1) >> 1;
      if (list[mid][field] <= value) lo = mid; else hi = mid - 1;
    }
    return lo;
  }

  // Units [from, to] of transcript t (unit numbers), loading the chunks they fall in.
  function units(t, from, to) {
    var tr = S.catalog.transcripts[t];
    from = Math.max(0, from); to = Math.min(tr.units - 1, to);
    var size = tr.chunks.length > 1 ? tr.chunks[1].u : tr.units;
    var need = [];
    for (var c = Math.floor(from / size); c <= Math.floor(to / size); c++) need.push(c);
    return Promise.all(need.map(function (c) { return chunk(t, c); })).then(function (objs) {
      var out = [];
      objs.forEach(function (o) {
        o.units.forEach(function (u, i) {
          var n = o.first_unit + i;
          if (n >= from && n <= to) { u.idx = n; out.push(u); }
        });
      });
      return out;
    });
  }

  // Unit numbers covering positions [start, end].
  function unitsForPositions(t, start, end) {
    var tr = S.catalog.transcripts[t];
    var ci = chunkFor(tr.chunks, start, "p");
    return chunk(t, ci).then(function (o) {
      var a = null;
      o.units.forEach(function (u, i) { if (u.p <= start) a = o.first_unit + i; });
      if (a === null) a = o.first_unit;
      var ce = chunkFor(tr.chunks, end, "p");
      return chunk(t, ce).then(function (o2) {
        var b = null;
        o2.units.forEach(function (u, i) { if (u.p <= end) b = o2.first_unit + i; });
        if (b === null) b = a;
        return [a, Math.max(a, b)];
      });
    });
  }

  // Unit numbers covering lines [a, b].
  function unitsForLines(t, a, b) {
    var tr = S.catalog.transcripts[t];
    var ci = chunkFor(tr.chunks, a, "l");
    var ce = chunkFor(tr.chunks, b, "l");
    var need = [];
    for (var c = ci; c <= ce; c++) need.push(chunk(t, c));
    return Promise.all(need).then(function (objs) {
      var first = null, last = null;
      objs.forEach(function (o) {
        o.units.forEach(function (u, i) {
          if (u.l[1] >= a && u.l[0] <= b) {
            var n = o.first_unit + i;
            if (first === null) first = n;
            last = n;
          }
        });
      });
      return first === null ? null : [first, last];
    });
  }

  /* ── Rendering a passage ─────────────────────────────────────────────────── */

  function speakerNode(u) {
    if (!u.k) return null;
    var label = u.k[0], source = u.k[1], kind = u.k[2];
    var note = source === "reporter" ? "reporter's label, unverified"
      : kind === "room" ? "room microphone; speaker not identified"
      : kind === "device" ? "device label; speaker not identified"
      : "caption label, unverified";
    return el("span", { class: "speaker" }, [el("span", { class: "who", text: label }),
      el("span", { class: "label-note", text: " (" + note + ")" }), document.createTextNode(": ")]);
  }

  // Text of one unit, one line per source line, with matched words marked.
  function unitBody(u, marks) {
    var body = el("div", { class: "unit-text" });
    var pos = u.p;
    u.s.forEach(function (span) {
      var text = span[2];
      var lineEl = el("span", { class: "line" });
      var toks = C.tokenizeSpans(text);
      var src = Array.from(text);
      var aligned = Array.from(C.normalize(text)).length === src.length;
      var at = 0;
      toks.forEach(function (tk) {
        var mark = marks && marks(pos, tk[0]);
        pos++;
        if (!mark || !aligned) return;
        if (tk[1] > at) lineEl.appendChild(document.createTextNode(src.slice(at, tk[1]).join("")));
        lineEl.appendChild(el("mark", { text: src.slice(tk[1], tk[2]).join("") }));
        at = tk[2];
      });
      if (at < src.length) lineEl.appendChild(document.createTextNode(src.slice(at).join("")));
      body.appendChild(lineEl);
      body.appendChild(document.createTextNode(" "));
    });
    return body;
  }

  function unitNode(u, marks, tr) {
    var meta = [];
    if (u.t) meta.push("Caption time " + u.t[0]);
    if (u.c !== undefined) meta.push("Cue " + u.c);
    meta.push(u.l[0] === u.l[1] ? "Line " + u.l[0] : "Lines " + u.l[0] + "–" + u.l[1]);
    if (u.g !== undefined && tr.structure) {
      var sg = tr.structure.segments[u.g];
      if (sg) meta.push(segmentLabel(sg));
    }
    var node = el("div", { class: "unit" + (u.b === "hard" ? " break" : "") }, [
      el("p", { class: "unit-meta", text: meta.join(" · ") }),
      el("p", { class: "unit-line" }, [speakerNode(u), unitBody(u, marks)])
    ]);
    return node;
  }

  function segmentLabel(sg) {
    var where = sg.kind === "item" && sg.item ? "Item " + sg.item
      : { consent: "Consent calendar", public_comment_nonagenda: "Public comment, non-agenda",
          council_comments: "Council comments", opening: "Opening", closing: "Closing",
          recess: "Recess", ceremonial: "Ceremonial", other_procedural: "Procedural" }[sg.kind] || sg.kind;
    return where + " (" + (sg.meeting || "") + ", inferred boundary)";
  }

  function locator(tr, first, last) {
    var parts = [];
    if (first.t) parts.push("Caption time " + first.t[0]);
    if (first.c !== undefined) parts.push(last.c !== undefined && last.c !== first.c ? "Cues " + first.c + "–" + last.c : "Cue " + first.c);
    var a = first.l[0], b = last.l[1];
    parts.push(a === b ? "Line " + a : "Lines " + a + "–" + b);
    return parts.join(" · ");
  }

  function copyLink(url, holder) {
    var done = function (ok) {
      holder.textContent = "";
      if (ok) { holder.appendChild(el("span", { class: "copied", role: "status", text: "Link copied." })); return; }
      var inp = el("input", { type: "text", readonly: true, value: url, "aria-label": "Passage link", class: "copy-field" });
      holder.appendChild(inp);
      inp.focus(); inp.select();
    };
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(url).then(function () { done(true); }, function () { done(false); });
    else done(false);
  }

  // A passage with its actions. a, b are unit numbers; marks marks matched positions.
  function passageNode(t, a, b, marks, opts) {
    var tr = S.catalog.transcripts[t];
    var wrap = el("article", { class: "passage" });
    var before = el("div", { class: "ctx-before" });
    var core = el("div", { class: "ctx-core" }, [el("p", { class: "loading", text: "Loading passage…" })]);
    var after = el("div", { class: "ctx-after" });
    var loc = el("p", { class: "locator" });
    var actions = el("div", { class: "actions" });
    var feedback = el("div", { class: "feedback" });
    wrap.appendChild(loc);
    wrap.appendChild(before);
    wrap.appendChild(core);
    wrap.appendChild(after);
    wrap.appendChild(actions);
    wrap.appendChild(feedback);

    var lo = a, hi = b;

    function addUnits(from, to, where, atStart) {
      return units(t, from, to).then(function (us) {
        var frag = document.createDocumentFragment();
        us.forEach(function (u) { frag.appendChild(unitNode(u, marks, tr)); });
        if (atStart) where.insertBefore(frag, where.firstChild); else where.appendChild(frag);
        return us;
      });
    }

    units(t, a, b).then(function (us) {
      core.textContent = "";
      us.forEach(function (u) { core.appendChild(unitNode(u, marks, tr)); });
      var first = us[0], last = us[us.length - 1];
      loc.textContent = locator(tr, first, last);
      var lines = [first.l[0], last.l[1]];
      var self = location.href.split("#")[0] + passageHash(tr, lines[0], lines[1]);
      var ctxBtn = el("button", { type: "button", class: "secondary", "aria-expanded": "false", text: "Read in context" });
      var earlier = el("button", { type: "button", class: "secondary", hidden: true, text: "Earlier" });
      var later = el("button", { type: "button", class: "secondary", hidden: true, text: "Later" });
      earlier.addEventListener("click", function () {
        if (lo <= 0) return;
        var from = Math.max(0, lo - CONTEXT_UNITS * 3);
        addUnits(from, lo - 1, before, true).then(function () { lo = from; earlier.hidden = lo <= 0; });
      });
      later.addEventListener("click", function () {
        if (hi >= tr.units - 1) return;
        var to = Math.min(tr.units - 1, hi + CONTEXT_UNITS * 3);
        addUnits(hi + 1, to, after, false).then(function () { hi = to; later.hidden = hi >= tr.units - 1; });
      });
      ctxBtn.addEventListener("click", function () {
        if (ctxBtn.getAttribute("aria-expanded") === "true") {
          before.textContent = ""; after.textContent = ""; lo = a; hi = b;
          earlier.hidden = later.hidden = true;
          ctxBtn.setAttribute("aria-expanded", "false"); ctxBtn.textContent = "Read in context";
          wrap.classList.remove("expanded");
          return;
        }
        var from = Math.max(0, a - CONTEXT_UNITS), to = Math.min(tr.units - 1, b + CONTEXT_UNITS);
        Promise.all([
          from < a ? addUnits(from, a - 1, before, false) : null,
          to > b ? addUnits(b + 1, to, after, false) : null
        ]).then(function () {
          lo = from; hi = to;
          earlier.hidden = lo <= 0; later.hidden = hi >= tr.units - 1;
          ctxBtn.setAttribute("aria-expanded", "true"); ctxBtn.textContent = "Hide context";
          wrap.classList.add("expanded");
        }, function () { feedback.textContent = "The surrounding text could not be loaded. Use Open archived text."; });
      });
      actions.appendChild(ctxBtn);
      actions.appendChild(earlier);
      actions.appendChild(later);
      actions.appendChild(el("button", { type: "button", class: "secondary", text: "Copy passage link",
        onclick: function () { copyLink(self, feedback); } }));
      var aLink = link("Open archived text", tr.text_url.replace(/#.*$/, "") + (lines[0] === lines[1] ? "#L" + lines[0] : "#L" + lines[0] + "-L" + lines[1]));
      if (aLink) actions.appendChild(aLink);
      if (tr.original && tr.original.url) { var o = link("Original document", tr.original.url); if (o) actions.appendChild(o); }
      (tr.annotated_agendas || []).forEach(function (ag) {
        var l = link("Annotated agenda" + ((tr.annotated_agendas.length > 1 && ag.meeting) ? " (" + ag.meeting + ")" : ""), ag.url);
        if (l) actions.appendChild(l);
      });
      (tr.recordings || []).forEach(function (r) {
        var l = link("Open meeting video" + (tr.recordings.length > 1 && r.name ? " (" + r.name + ")" : ""), r.url);
        if (l) actions.appendChild(l);
      });
      if ((tr.recordings || []).length && first.t) {
        actions.appendChild(el("p", { class: "help", text: "The video's clock is not aligned to the caption time; look near " + first.t[0].replace(/\.\d+$/, "") + " and adjust." }));
      }
      if (opts && opts.expand) ctxBtn.click();
    }, function () {
      core.textContent = "";
      core.appendChild(el("p", { class: "error" }, ["This passage could not be loaded. ",
        link("Open the archived text", tr.text_url) || ""]));
    });
    return wrap;
  }

  function meetingHeading(tr, level) {
    return el(level || "h2", { class: "meeting", text: [tr.body, longDate(tr.date), tr.label].filter(Boolean).join(" · ") });
  }

  /* ── Search ──────────────────────────────────────────────────────────────── */

  function onWorker(ev) {
    var msg = ev.data;
    if (!S.pending || msg.id !== S.pending.id) return; // superseded
    var pend = S.pending;
    S.pending = null;
    if (msg.type === "error") {
      if (msg.kind === "missing" && !S.retried) {
        // The site was rebuilt while this page was open: reload the index once and retry.
        S.retried = true;
        loadIndex().then(function () { showCoverage(); runSearch(pend.st); }, function () { failSearch("missing"); });
        return;
      }
      if (msg.kind === "query") return showFormError(msg.message);
      return failSearch(msg.kind);
    }
    S.retried = false;
    S.last = { st: pend.st, result: msg.result };
    renderResults(pend.st, msg.result);
  }

  function restoreScroll() {
    if (S.restoreY === null || S.restoreY === undefined) return;
    var y = S.restoreY;
    S.restoreY = null;
    requestAnimationFrame(function () { window.scrollTo(0, y); });
  }

  function setStatus(text) { $("status").textContent = text; }

  function clearResults() { $("list").textContent = ""; $("more").textContent = ""; $("notice").hidden = true; }

  function showFormError(text) {
    var e = $("form-error");
    e.textContent = text;
    e.hidden = !text;
    if (text) { clearResults(); setStatus(""); }
  }

  function failSearch(kind) {
    clearResults();
    setStatus("");
    var text = kind === "missing" ? "The search index could not be found. The site may have just been updated."
      : "The search index could not be loaded. Check your connection.";
    $("list").appendChild(el("div", { class: "error", role: "alert" }, [
      el("p", { text: text + " This is an error, not a search with no matches." }),
      el("p", {}, [el("button", { type: "button", text: "Try again", onclick: function () { S.retried = false; route(); } }), " ",
        link("Browse the archive", "https://github.com/ericdf/berkeley-public-records/tree/main/L1/council-captions") || ""])
    ]));
  }

  function filtersActive(st) { return st.from || st.to || (st.bodies && st.bodies.length); }

  function eligibleCount(st) {
    var bodies = st.bodies && st.bodies.length ? new Set(st.bodies) : null;
    return S.catalog.transcripts.filter(function (r) {
      if (st.from && (!r.date || r.date < st.from)) return false;
      if (st.to && (!r.date || r.date > st.to)) return false;
      if (bodies && !bodies.has(r.body)) return false;
      return true;
    }).length;
  }

  function runSearch(st) {
    showFormError("");
    if (st.from && st.to && st.from > st.to) return showFormError("The From date is after the Through date.");
    try { C.parseQuery(st.q); } catch (e) { return showFormError(e.message); }
    if (!eligibleCount(st)) {
      clearResults();
      setStatus("No transcripts in the archive fall within the chosen dates and public bodies. Widen the filters to search.");
      return;
    }
    setStatus("Searching…");
    clearResults();
    S.pending = { id: ++S.reqId, st: st };
    S.worker.postMessage({ type: "search", id: S.pending.id, query: st.q,
      filters: { from: st.from, to: st.to, bodies: st.bodies } });
  }

  function renderResults(st, res) {
    clearResults();
    var T = S.catalog.transcripts;
    var groups = res.groups.slice();
    if (st.sort === "rel") groups.sort(function (a, b) { return C.compareHits(a.best, b.best); });
    else groups.sort(function (a, b) {
      var da = T[a.t].date || "", db = T[b.t].date || "";
      if (da !== db) return (da < db ? -1 : 1) * (st.sort === "old" ? 1 : -1);
      return T[a.t].id < T[b.t].id ? -1 : 1;
    });
    if (!res.total) {
      var hasQuote = st.q.indexOf('"') >= 0 || /[\u201c\u201d]/.test(st.q);
      setStatus("No passages match " + JSON.stringify(st.q) + (filtersActive(st) ? " with these filters" : "") + ".");
      $("list").appendChild(el("p", { class: "help", text:
        (hasQuote ? "Try removing the quotation marks, or " : "Try ") +
        "another spelling: captions often mishear names and numbers." +
        (filtersActive(st) ? " You can also reset the dates and public bodies." : "") }));
      return;
    }
    var words = new Set();
    res.constraints.forEach(function (c) { c.forEach(function (w) { words.add(w); }); });
    setStatus(res.total.toLocaleString("en-US") + (res.total === 1 ? " passage" : " passages") + " in " +
      groups.length.toLocaleString("en-US") + (groups.length === 1 ? " meeting" : " meetings") + ".");
    $("notice").hidden = false;
    var shown = Math.min(groups.length, st.meetings);
    for (var i = 0; i < shown; i++) $("list").appendChild(groupNode(groups[i], words));
    restoreScroll();
    if (groups.length > shown) {
      $("more").appendChild(el("button", { type: "button", class: "secondary",
        text: "Show more meetings (" + (groups.length - shown) + " more)",
        onclick: function () {
          var next = Object.assign({}, st, { meetings: st.meetings + PAGE_MEETINGS });
          history.replaceState(null, "", writeHash(next));
          var from = shown;
          var upto = Math.min(groups.length, next.meetings);
          for (var j = from; j < upto; j++) $("list").appendChild(groupNode(groups[j], words));
          $("more").textContent = "";
          st = next; shown = upto;
          if (groups.length > shown) $("more").appendChild(this);
          var first = $("list").children[from];
          if (first) { var h = first.querySelector("h2"); if (h) { h.setAttribute("tabindex", "-1"); h.focus(); } }
        } }));
    }
  }

  function groupNode(g, words) {
    var T = S.catalog.transcripts;
    var tr = T[g.t];
    var sec = el("section", { class: "group" });
    sec.appendChild(meetingHeading(tr));
    sec.appendChild(el("p", { class: "group-meta", text: g.hits.length === 1 ? "1 passage" : g.hits.length + " passages" }));
    var list = el("div");
    sec.appendChild(list);
    var shown = 0;
    function addHits(n) {
      g.hits.slice(shown, shown + n).forEach(function (h) {
        var holder = el("div");
        list.appendChild(holder);
        unitsForPositions(g.t, h[0], h[1]).then(function (ab) {
          var marks = function (p, w) { return p >= h[0] && p <= h[1] && words.has(w); };
          holder.appendChild(passageNode(g.t, ab[0], ab[1], marks));
        }, function () {
          holder.appendChild(el("p", { class: "error" }, ["A passage could not be loaded. ", link("Open the archived text", tr.text_url) || ""]));
        });
      });
      shown += n;
    }
    addHits(PAGE_HITS);
    if (g.hits.length > PAGE_HITS) {
      var more = el("button", { type: "button", class: "secondary", text: "More passages from this meeting" });
      more.addEventListener("click", function () {
        addHits(10);
        if (shown >= g.hits.length) more.remove();
        else more.textContent = "More passages from this meeting (" + (g.hits.length - shown) + " more)";
      });
      more.textContent = "More passages from this meeting (" + (g.hits.length - PAGE_HITS) + " more)";
      sec.appendChild(more);
    }
    return sec;
  }

  /* ── Passage links ───────────────────────────────────────────────────────── */

  function showPassage(ps) {
    clearResults();
    showFormError("");
    var list = $("list");
    var back = el("p", {}, [el("a", { href: "#", text: "New search" })]);
    if (ps.invalid) {
      setStatus("This passage link is not valid.");
      list.appendChild(back);
      return;
    }
    var t = S.byId.get(ps.id);
    var tr = t === undefined ? null : S.catalog.transcripts[t];
    var pinned = "https://github.com/ericdf/berkeley-public-records/blob/" + ps.commit + "/";
    if (!tr || tr.sha256.indexOf(ps.digest) !== 0) {
      setStatus("The text this link cites has changed since the link was made.");
      list.appendChild(el("div", { class: "notice" }, [
        el("p", { text: "The archive's current copy of this transcript is not the one the link was made from, so this page will not show it in place of the cited words. The archived text the link cites is still available at the revision it was made from." }),
        el("p", {}, [link("Open the cited lines at that revision", tr ? pinned + tr.file + "#L" + ps.a + "-L" + ps.b : "https://github.com/ericdf/berkeley-public-records/tree/" + ps.commit + "/L1/council-captions") || ""])
      ]));
      list.appendChild(back);
      return;
    }
    setStatus("Passage from the " + [tr.body, longDate(tr.date), tr.label].join(" · ") + " transcript.");
    $("notice").hidden = false;
    unitsForLines(t, ps.a, ps.b).then(function (ab) {
      if (!ab) { setStatus("These lines hold no spoken text."); list.appendChild(back); return; }
      var sec = el("section", { class: "group" });
      sec.appendChild(meetingHeading(tr));
      var node = passageNode(t, ab[0], ab[1], null, { expand: true });
      node.classList.add("cited");
      sec.appendChild(node);
      list.appendChild(sec);
      list.appendChild(back);
    }, function () { failSearch("network"); });
  }

  /* ── Form ────────────────────────────────────────────────────────────────── */

  function fillForm(st) {
    $("q").value = st.q;
    $("from").value = st.from;
    $("to").value = st.to;
    $("sort").value = st.sort;
    Array.prototype.forEach.call(document.querySelectorAll("#bodies input"), function (cb) {
      cb.checked = st.bodies.indexOf(cb.value) >= 0;
    });
    var bits = [];
    if (st.from || st.to) bits.push((st.from ? longDate(st.from) : "the start") + " through " + (st.to ? longDate(st.to) : "the latest"));
    if (st.bodies.length) bits.push(st.bodies.join(", "));
    if (st.sort !== "rel") bits.push(st.sort === "new" ? "newest first" : "oldest first");
    $("filter-summary").textContent = bits.length ? "(" + bits.join("; ") + ")" : "";
    if (bits.length) $("filters").open = true;
  }

  function formState() {
    var bodies = [];
    Array.prototype.forEach.call(document.querySelectorAll("#bodies input:checked"), function (cb) { bodies.push(cb.value); });
    return { q: $("q").value.trim(), from: $("from").value, to: $("to").value, bodies: bodies,
      sort: $("sort").value, meetings: PAGE_MEETINGS };
  }

  function showCoverage() {
    var c = S.manifest.coverage, src = S.manifest.source;
    var p = $("coverage");
    p.textContent = "";
    p.appendChild(document.createTextNode("Searching " + c.transcripts + " transcripts, " + longDate(c.first_date) +
      " to " + longDate(c.last_date) + ", from archive revision "));
    p.appendChild(link(src.commit.slice(0, 7), src.repository + "/tree/" + src.commit) || document.createTextNode(src.commit.slice(0, 7)));
    p.appendChild(document.createTextNode(". Not every meeting was transcribed: "));
    p.appendChild(el("a", { href: "coverage.html", text: "see coverage" }));
    p.appendChild(document.createTextNode("."));
    var fs = $("bodies");
    Array.prototype.slice.call(fs.querySelectorAll("div")).forEach(function (d) { d.remove(); });
    c.bodies.forEach(function (b, i) {
      var id = "body-" + i;
      fs.appendChild(el("div", { class: "check" }, [el("input", { type: "checkbox", id: id, value: b }), el("label", { for: id, text: b })]));
    });
  }

  function route() {
    var st = readHash();
    fillForm(st);
    if (st.passage) return showPassage(st.passage);
    if (!st.q) {
      clearResults();
      setStatus("");
      if (location.hash.length > 1) showFormError("Type a word or phrase to search for.");
      return;
    }
    if (S.last && JSON.stringify(S.last.st) === JSON.stringify(st)) return renderResults(st, S.last.result);
    runSearch(st);
  }

  function init() {
    if ("scrollRestoration" in history) history.scrollRestoration = "manual";
    $("search").addEventListener("submit", function (ev) {
      ev.preventDefault();
      var st = formState();
      if (!st.q) { showFormError("Type a word or phrase to search for."); $("q").focus(); return; }
      var h = writeHash(st);
      if (h === location.hash) route(); else location.hash = h;
    });
    $("reset").addEventListener("click", function () {
      $("q").value = ""; $("from").value = ""; $("to").value = ""; $("sort").value = "rel";
      Array.prototype.forEach.call(document.querySelectorAll("#bodies input"), function (cb) { cb.checked = false; });
      location.hash = "";
      $("q").focus();
    });
    ["from", "to", "sort"].forEach(function (id) {
      $(id).addEventListener("change", function () { if ($("q").value.trim()) $("search").requestSubmit(); });
    });
    $("bodies").addEventListener("change", function () { if ($("q").value.trim()) $("search").requestSubmit(); });
    window.addEventListener("hashchange", function () {
      try { sessionStorage.setItem("scroll:" + (window._lastHash || ""), String(window._lastY || 0)); } catch (e) { /* private mode */ }
      window._lastHash = location.hash;
      try { S.restoreY = +sessionStorage.getItem("scroll:" + location.hash) || 0; } catch (e) { S.restoreY = 0; }
      route();
    });
    window.addEventListener("scroll", function () { window._lastY = window.scrollY; }, { passive: true });
    window._lastHash = location.hash;
    loadIndex().then(function () { showCoverage(); route(); }, function () {
      $("coverage").textContent = "The search index could not be loaded.";
      failSearch("network");
    });
  }

  init();
})();
