"""What a query means, and which passages match it.

search-core.js implements the same rules for the browser; tests compare the two on the full
archive. The rules, as the search help states them:

  * Words outside quotation marks must all appear, in any order, within one passage.
  * Words inside quotation marks must appear next to each other in that order. Several quoted
    phrases may be combined with each other and with single words.
  * A word that the tokenizer splits ("25,000", "Berkeley-based") is treated as a quoted phrase.
  * A passage is at most WINDOW consecutive word positions. A change of speaker, or a point
    where continuity cannot be told, occupies one position; a break in the record occupies
    more than WINDOW, so nothing matches across it. A quoted phrase never spans a change of
    speaker or a break.
  * Each match is a shortest window: one that contains every requested word or phrase and has
    no smaller window inside it that does. Separate occurrences are separate matches.

Ranking: a match whose words appear exactly as typed, consecutively and in query order, comes
first; then shorter matches; then newer meetings; then the transcript id and the position in it.
"""
from __future__ import annotations

from .tokenizer import normalize, tokenize

QUERY_VERSION = 1
WINDOW = 80
MAX_WORDS = 32
SOFT_GAP = 1           # positions left empty at a change of speaker or unknown continuity
HARD_GAP = WINDOW + 20  # positions left empty at a break in the record


class QueryError(ValueError):
    """A query that cannot be run as typed. The message says how to fix it."""


def parse_query(text: str):
    """Return the constraints of a query: a list of word tuples, one per word or phrase.

    Raises QueryError for an empty query, an unclosed quotation mark or too many words."""
    s = normalize(text or "")
    if s.count('"') % 2:
        raise QueryError("A quotation mark is not closed. Add the closing \" or remove the opening one.")
    constraints = []
    parts = s.split('"')
    for i, part in enumerate(parts):
        if i % 2:  # inside quotes
            words = tokenize(part)
            if words:
                constraints.append(tuple(words))
        else:
            for chunk in part.split():
                words = tokenize(chunk)
                if words:
                    constraints.append(tuple(words))
    seen, out = set(), []
    for c in constraints:
        if c not in seen:
            seen.add(c)
            out.append(c)
    total = sum(len(c) for c in out)
    if not out:
        raise QueryError("Type a word or phrase to search for.")
    if total > MAX_WORDS:
        raise QueryError(f"The search has {total} words. Use at most {MAX_WORDS}.")
    return out


def occurrences(constraint, positions_of):
    """Start positions where every word of constraint occurs at consecutive positions.

    positions_of(word) returns a sorted list of positions in one meeting."""
    first = positions_of(constraint[0])
    if len(constraint) == 1:
        return list(first)
    rest = [set(positions_of(w)) for w in constraint[1:]]
    return [p for p in first if all((p + k + 1) in r for k, r in enumerate(rest))]


def windows(constraints, occ):
    """Shortest windows covering one occurrence of every constraint, within WINDOW positions.

    occ[i] is the sorted list of start positions of constraints[i]. Returns a list of
    (start, end, exact) with end inclusive. exact means the constraints appear consecutively
    in query order, i.e. the window reads exactly as the query's words."""
    k = len(constraints)
    if any(not o for o in occ):
        return []
    lens = [len(c) for c in constraints]
    events = sorted((p, i) for i, o in enumerate(occ) for p in o)
    # For each event taken as the leftmost element, the earliest end that covers every
    # constraint using occurrences starting at or after it.
    ptr = [0] * k
    cands = []
    for p, i in events:
        end = p + lens[i] - 1
        ok = True
        chosen = [None] * k
        chosen[i] = p
        for j in range(k):
            if j == i:
                continue
            o = occ[j]
            while ptr[j] < len(o) and o[ptr[j]] < p:
                ptr[j] += 1
            if ptr[j] == len(o):
                ok = False
                break
            q = o[ptr[j]]
            chosen[j] = q
            end = max(end, q + lens[j] - 1)
        if not ok:
            break  # no later event can cover a constraint that has run out
        if cands and cands[-1][0] == p:
            continue  # two constraints start here (they share a first word): same window
        cands.append((p, end, chosen))
    # Keep a candidate only if no other candidate lies inside it. Candidates are in start
    # order with non-decreasing ends, so a candidate is minimal iff the next one ends later.
    out = []
    for idx, (s, e, chosen) in enumerate(cands):
        if idx + 1 < len(cands) and cands[idx + 1][1] <= e:
            continue
        if e - s + 1 > WINDOW:
            continue
        exact = True
        for j in range(1, k):
            if chosen[j] != chosen[j - 1] + lens[j - 1]:
                exact = False
                break
        out.append((s, e, exact))
    return out


def rank_key(hit, meeting):
    """Sort key for relevance. hit = (start, end, exact); meeting has date and id."""
    s, e, exact = hit
    return (0 if exact else 1, e - s, _neg_date(meeting["date"]), meeting["id"], s)


def _neg_date(d):
    # Newer first: invert each digit so a plain ascending sort puts later dates first.
    return "".join(chr(ord("9") - ord(c) + ord("0")) if c.isdigit() else c for c in d)
