"""An exhaustive reference search, written without the index or windows() so the two can be
checked against each other. Slow by design: it reads every transcript's word stream.

A match is a pair (start, end) of positions such that the window [start, end] holds at most
WINDOW positions, contains a complete occurrence of every constraint, and contains no smaller
such window. An occurrence of a phrase is a run of consecutive positions holding its words.
"""
from __future__ import annotations

import bisect

from . import parse as P
from . import query as Q
from .tokenizer import tokenize


def word_stream(data: bytes, notices=()):
    """{position: word} for one transcript, numbered exactly as the build numbers it."""
    parsed = P.parse(data, notices)
    stream, pos, first = {}, 0, True
    for u in parsed.units:
        if not first:
            pos += {"none": 0, "soft": Q.SOFT_GAP, "hard": Q.HARD_GAP}[u.boundary]
        first = False
        for (_l, _o, text) in u.spans:
            for w in tokenize(text):
                stream[pos] = w
                pos += 1
    return stream


def matches(constraints, stream):
    occ = []
    for c in constraints:
        starts = [p for p, w in stream.items() if w == c[0]
                  and all(stream.get(p + i) == c[i] for i in range(1, len(c)))]
        occ.append([(p, p + len(c) - 1) for p in sorted(starts)])
    if any(not o for o in occ):
        return []
    starts = sorted({s for o in occ for s, _ in o})
    ends = sorted({e for o in occ for _, e in o})
    first_at = [[a for a, _ in o] for o in occ]
    covering = []
    for s in starts:
        lo = bisect.bisect_left(ends, s)
        for e in ends[lo:bisect.bisect_right(ends, s + Q.WINDOW - 1)]:
            # A constraint fits in [s, e] if its first occurrence starting at or after s ends by e
            # (all occurrences of one constraint have the same length).
            ok = True
            for o, fa in zip(occ, first_at):
                i = bisect.bisect_left(fa, s)
                if i == len(o) or o[i][1] > e:
                    ok = False
                    break
            if ok:
                covering.append((s, e))
    # Minimal: no other covering window inside it. For a fixed start the smallest end is the only
    # candidate; among those, a window is minimal if no later start has an end at or before its end.
    best = {}
    for s, e in covering:
        if s not in best or e < best[s]:
            best[s] = e
    minimal = [(s, e) for s, e in best.items()
               if not any(s2 > s and e2 <= e for s2, e2 in best.items() if s2 <= e)]
    return sorted(set(minimal))
