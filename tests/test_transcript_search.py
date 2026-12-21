"""Tests for the transcript search (tools/transcript_search/). Standard library only; the tests
that run search-core.js are skipped without node.

  python3 -m unittest discover -s tests -p 'test_transcript_search.py' -v

The full-archive checks (the ferry fixture, coverage, agreement with the reference search) run
in .github/workflows/search-pages.yml through tools/check_transcript_search.py.
"""
import itertools, json, os, random, shutil, subprocess, sys, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

from transcript_search import build as B  # noqa: E402
from transcript_search import parse as P  # noqa: E402
from transcript_search import query as Q  # noqa: E402
from transcript_search import reference as R  # noqa: E402
from transcript_search.tokenizer import tokenize  # noqa: E402

CORE = os.path.join(REPO, "tools", "transcript_search", "site", "search-core.js")
NODE = shutil.which("node")

ZOOM = "This information provided by Zoom. The City of Berkeley cannot certify the following text since we did not create it."
# As pdftotext wraps it at the top of each page.
Z1, Z2 = ZOOM[:74], ZOOM[75:]

TOKEN_CASES = [
    ("Scott Ferris: approximately 139 million.", ["scott", "ferris", "approximately", "139", "million"]),
    ("That\u2019s 2.5% \u2014 landside/waterside", ["that's", "2.5", "landside", "waterside"]),
    ("\u201cincluding dredging\u201d", ["including", "dredging"]),
    ("O'Keefe's caf\u00e9 25,000 1.", ["o'keefe's", "caf\u00e9", "25", "000", "1"]),
    ("cafe\u0301", ["caf\u00e9"]),
    ("Berkeley-based 'quoted' end.", ["berkeley", "based", "quoted", "end"]),
    ("MAYOR A. ISHII", ["mayor", "a", "ishii"]),
    ("v.2 3.x .5 5.", ["v", "2", "3", "x", "5", "5"]),
    ("\u0130stanbul \u03a3\u039f\u03a3", ["i\u0307stanbul", "\u03c3\u03bf\u03c2"]),
]


def lines(*ls):
    return ("\n".join(ls) + "\n").encode()


class TestTokenizer(unittest.TestCase):
    def test_cases(self):
        for text, want in TOKEN_CASES:
            self.assertEqual(tokenize(text), want, text)

    @unittest.skipUnless(NODE, "node not installed")
    def test_browser_tokenizer_agrees(self):
        script = ("const C=require(process.argv[1]);const c=JSON.parse(process.argv[2]);"
                  "process.stdout.write(JSON.stringify(c.map(x=>C.tokenize(x))))")
        texts = [t for t, _ in TOKEN_CASES]
        out = subprocess.run([NODE, "-e", script, CORE, json.dumps(texts)], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout), [tokenize(t) for t in texts])


class TestParse(unittest.TestCase):
    def test_zoom_cue_lines_and_page_breaks(self):
        data = lines(
            Z1, Z2, "", "CITY OF BERKELEY", "", "BERKELEY CITY COUNCIL SPECIAL MEETING", "",
            "November 17, 2026", "", "", "WEBVTT", "",
            "1", "00:00:05.270 --> 00:00:06.280", "Boardroom: Now we're ready.", "",
            "2",
            "\f" + Z1, Z2,           # a page break between cue number and timing
            "00:00:08.380 --> 00:00:09.180", "Scott Ferris: The construction cost estimate", "for the project",
            "\f" + Z1, Z2,           # and one inside the cue text
            "is approximately 139 million.", "",
            "3", "00:00:09.500 --> 00:00:12.000", "Scott Ferris: including dredging", "",
        )
        p = P.parse(data, [ZOOM])
        self.assertEqual(p.shape, "timed")
        self.assertEqual([u.cue for u in p.units], [1, 2, 3])
        u = p.units[1]
        self.assertEqual((u.first_line, u.last_line), (17, 25))
        self.assertEqual(u.label, "Scott Ferris")
        self.assertEqual([s[0] for s in u.spans], [21, 22, 25])
        self.assertEqual(u.spans[0][1], len("Scott Ferris: "))
        self.assertEqual(p.lines[17], Z1)  # the form feed is not a line, and is not shown
        self.assertEqual([x.boundary for x in p.units], ["hard", "soft", "none"])
        words = [w for x in p.units for s in x.spans for w in tokenize(s[2])]
        self.assertNotIn("berkeley", words)  # the header is not spoken text
        self.assertNotIn("certify", words)   # nor is the notice

    def test_crlf_vtt_without_numbers(self):
        data = b"WEBVTT\r\n\r\n00:00:02.000 --> 00:00:15.000\r\nOkay, call to order.\r\n\r\n00:00:15.000 --> 00:00:24.000\r\n2026. It is 10:05.\r\n"
        p = P.parse(data)
        self.assertEqual(len(p.units), 2)
        self.assertIsNone(p.units[0].label)
        self.assertEqual(p.units[1].spans[0], (7, 0, "2026. It is 10:05."))
        self.assertEqual(p.units[1].boundary, "soft")  # no label: continuity unknown

    def test_clock_reset_and_gap_are_breaks(self):
        data = lines("1", "01:00:00.000 --> 01:00:02.000", "A B: one", "",
                     "2", "00:00:01.000 --> 00:00:02.000", "A B: two", "",
                     "3", "00:00:03.000 --> 00:00:04.000", "A B: three", "",
                     "4", "00:05:00.000 --> 00:05:01.000", "A B: four")
        p = P.parse(data)
        self.assertEqual([u.boundary for u in p.units], ["hard", "hard", "none", "hard"])

    def test_room_label_never_continuous(self):
        data = lines("1", "00:00:01.000 --> 00:00:02.000", "Boardroom: one", "",
                     "2", "00:00:02.100 --> 00:00:03.000", "Boardroom: two")
        self.assertEqual(P.parse(data).units[1].boundary, "soft")
        self.assertEqual(P.label_kind("Boardroom"), "room")
        self.assertEqual(P.label_kind("1510****211"), "device")
        self.assertEqual(P.label_kind("Kelly\u2019s iPad"), "device")
        self.assertEqual(P.label_kind("Scott Ferris"), "person")

    def test_untimed_reporter_turns(self):
        data = lines("This information provided by a Certified Realtime Reporter. The City of Berkeley",
                     "cannot certify the following text since we did not create it.", "",
                     "CITY OF BERKELEY", "", "JANUARY 21, 2025", "",
                     ">> MAYOR A. ISHII: CALL TO ORDER.", "", "PLEASE.", "", ">> PRESENT.")
        p = P.parse(data)
        self.assertEqual(p.shape, "untimed")
        self.assertEqual(len(p.units), 2)
        self.assertEqual(p.units[0].label, "MAYOR A. ISHII")
        self.assertEqual(p.units[0].spans[0], (8, len(">> MAYOR A. ISHII: "), "CALL TO ORDER."))
        self.assertEqual(p.units[1].boundary, "soft")


class TestQuery(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(Q.parse_query('"including dredging"'), [("including", "dredging")])
        self.assertEqual(Q.parse_query("\u201cconstruction cost\u201d dredging 25,000 dredging"),
                         [("construction", "cost"), ("dredging",), ("25", "000")])
        for bad in ["", " ... ", '"abc', " ".join(f"w{i}" for i in range(33))]:
            with self.assertRaises(Q.QueryError):
                Q.parse_query(bad)

    def test_windows_match_brute_force(self):
        rnd = random.Random(7)

        def brute(cons, occ):
            lens = [len(c) for c in cons]
            allw = set()
            for combo in itertools.product(*occ):
                allw.add((min(combo), max(p + lens[i] - 1 for i, p in enumerate(combo))))
            mins = {w for w in allw if not any(o != w and o[0] >= w[0] and o[1] <= w[1] for o in allw)}
            return sorted(w for w in mins if w[1] - w[0] + 1 <= Q.WINDOW)

        for _ in range(1500):
            k = rnd.randint(1, 3)
            cons = [tuple("x" * rnd.randint(1, 2)) for _ in range(k)]
            occ = [sorted(rnd.sample(range(300), rnd.randint(0, 6))) for _ in range(k)]
            got = sorted((s, e) for s, e, _ in Q.windows(cons, occ))
            self.assertEqual(got, brute(cons, occ), (cons, occ))

    def test_phrase_does_not_cross_speaker_or_break(self):
        data = lines("1", "00:00:01.000 --> 00:00:02.000", "Ann Lee: the cost includes", "",
                     "2", "00:00:02.500 --> 00:00:03.000", "Ann Lee: dredging today", "",
                     "3", "00:00:03.100 --> 00:00:04.000", "Bo Park: dredging", "",
                     "4", "00:00:04.100 --> 00:00:05.000", "Bo Park: more", "",
                     "5", "00:09:00.000 --> 00:09:01.000", "Bo Park: finally")
        s = R.word_stream(data)
        self.assertEqual(len(R.matches([("includes", "dredging")], s)), 1)   # same speaker continues
        self.assertEqual(R.matches([("today", "dredging")], s), [])          # speaker changes
        self.assertEqual(len(R.matches([("today",), ("dredging",)], s)), 2)  # unquoted words still near
        self.assertEqual(R.matches([("more",), ("finally",)], s), [])       # a minute's silence

    def test_reference_agrees_with_windows(self):
        rnd = random.Random(3)
        vocab = ["a", "b", "c", "d"]
        for _ in range(300):
            stream = {p: rnd.choice(vocab) for p in range(rnd.randint(1, 200)) if rnd.random() > .05}
            cons = [tuple(rnd.choice(vocab) for _ in range(rnd.randint(1, 2))) for _ in range(rnd.randint(1, 3))]
            cons = list(dict.fromkeys(cons))
            positions = {}
            for p, w in sorted(stream.items()):
                positions.setdefault(w, []).append(p)
            occ = [Q.occurrences(c, lambda w: positions.get(w, [])) for c in cons]
            got = sorted((s, e) for s, e, _ in Q.windows(cons, occ))
            self.assertEqual(got, R.matches(cons, stream), (cons,))

    @unittest.skipUnless(NODE, "node not installed")
    def test_browser_query_agrees(self):
        rnd = random.Random(11)
        cases = []
        for _ in range(200):
            k = rnd.randint(1, 3)
            cons = [["x"] * rnd.randint(1, 2) for _ in range(k)]
            occ = [sorted(rnd.sample(range(300), rnd.randint(0, 8))) for _ in range(k)]
            cases.append([cons, occ])
        script = ("const C=require(process.argv[1]);const c=JSON.parse(require('fs').readFileSync(0,'utf8'));"
                  "process.stdout.write(JSON.stringify(c.map(x=>C.windows(x[0],x[1]))))")
        out = subprocess.run([NODE, "-e", script, CORE], input=json.dumps(cases), capture_output=True, text=True, check=True)
        for (cons, occ), js in zip(cases, json.loads(out.stdout)):
            py = Q.windows([tuple(c) for c in cons], occ)
            self.assertEqual([list(w[:2]) + [bool(w[2])] for w in py], [w[:2] + [bool(w[2])] for w in js])
        qs = ['"including dredging"', "\u201cconstruction cost\u201d dredging 25,000", "caf\u00e9 O\u2019Keefe", "a b a"]
        script = ("const C=require(process.argv[1]);process.stdout.write(JSON.stringify("
                  "JSON.parse(process.argv[2]).map(q=>C.parseQuery(q))))")
        out = subprocess.run([NODE, "-e", script, CORE, json.dumps(qs)], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout), [[list(c) for c in Q.parse_query(q)] for q in qs])

    @unittest.skipUnless(NODE, "node not installed")
    def test_shard_hash_agrees(self):
        terms = ["dredging", "caf\u00e9", "o'keefe", "139", "\u03c3\u03bf\u03c2"]
        script = ("const C=require(process.argv[1]);process.stdout.write(JSON.stringify("
                  "JSON.parse(process.argv[2]).map(t=>C.fnv1a(t))))")
        out = subprocess.run([NODE, "-e", script, CORE, json.dumps(terms)], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout), [B.fnv1a(t) for t in terms])


class TestEligible(unittest.TestCase):
    def test_withdrawn_and_paths(self):
        m = {
            "a": {"id": "a", "layer": "L1", "doc_type": "council_captions_text", "file": "L1/council-captions/a.txt"},
            "b": {"id": "b", "layer": "L1", "doc_type": "council_captions_text", "file": None, "withdrawn": {"date": "2026-01-01"}},
            "c": {"id": "c", "layer": "L1", "doc_type": "council_captions_odd", "file": "L1/other/c.txt"},
        }
        take, excluded, review = B.eligible(m)
        self.assertEqual([e["id"] for e in take], ["a"])
        self.assertEqual(excluded, [{"id": "b", "reason": "withdrawn"}])
        self.assertEqual([r["id"] for r in review], ["c"])
        m["d"] = {"id": "d", "layer": "L1", "doc_type": "council_captions_text", "file": "L1/council-captions/../x.txt"}
        with self.assertRaises(B.BuildError):
            B.eligible(m)


if __name__ == "__main__":
    unittest.main()
