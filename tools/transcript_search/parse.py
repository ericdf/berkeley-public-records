"""Parse an archived caption transcript (L1 text) into units of spoken words.

The archive holds three shapes of caption text:

  * Zoom captions printed to PDF and extracted with pdftotext: numbered cues, a timing line,
    "Label: text" lines, and the City's notice repeated at the top of every page after a form
    feed. A page break can fall anywhere, including between a cue number and its timing line.
  * Raw WebVTT, with or without cue numbers, with or without speaker labels, with CRLF endings.
  * Untimed realtime-reporter text (2025): ">>" marks each change of speaker, no names, no times.

Line numbers are physical: the n-th LF-terminated line of the file, counted from 1, the way
GitHub numbers a blob. A form feed is not a newline. A trailing CR is stripped for display only.

Each unit records which lines it covers and which characters of those lines are spoken words,
so a search hit can be cited by line number and highlighted in the original text. Speaker
labels, cue numbers, timings, headers and the City's notice are kept for reading and citing but
are never words to search.

Between consecutive units the parser records a continuity boundary:

  none   the same named speaker continues within a few seconds: a quoted phrase may run on.
  soft   a change of speaker, or continuity that cannot be told (a room microphone, a device,
         an unlabeled cue, a new ">>" turn): unquoted words may still be found near each other,
         but a quoted phrase may not cross it.
  hard   a break in the record (the clock jumps back or skips a minute or more, the transcript
         switches between timed and untimed text): nothing crosses it.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from .tokenizer import normalize

PARSER_VERSION = 1

# Same speaker, same label, consecutive cues no further apart than this: one continuous voice.
CONTINUOUS_GAP_S = 5.0
# A silence at least this long, or a clock that runs backward, is a break in the record.
BREAK_GAP_S = 60.0
# Untimed realtime-reporter turns are split into units of at most this many text lines, so
# context loads and citations stay a readable size. Units inside one turn are continuous.
UNTIMED_UNIT_LINES = 6

STANDARD_NOTICES = [
    "This information provided by Zoom. The City of Berkeley cannot certify the following text "
    "since we did not create it.",
    "This information provided by a Certified Realtime Reporter. The City of Berkeley cannot "
    "certify the following text since we did not create it.",
]

TIME_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[.,](\d{3})\b"
)
NUM_RE = re.compile(r"^\s*(\d{1,6})\s*$")
# A Zoom speaker label: whatever precedes the first colon on the cue's first line, if it is
# short and does not itself look like a sentence or a clock time.
LABEL_RE = re.compile(r"^([^:\n]{1,80}?):\s")
# A realtime reporter sometimes names the speaker after ">>": "MAYOR A. ISHII:", "CITY CLERK:".
CRR_LABEL_RE = re.compile(r"^([A-Za-z][A-Za-z.' -]{1,40}):\s")
MONTHS = ("january|february|march|april|may|june|july|august|september|october|november|"
          "december")
DATE_LINE_RE = re.compile(rf"^({MONTHS})\s+\d{{1,2}},\s+\d{{4}}$", re.I)
# The title block the Clerk's office puts at the top of a transcript: "CITY OF BERKELEY",
# "BERKELEY CITY COUNCIL SPECIAL and REGULAR MEETINGS", the meeting date. Only looked for in the
# first lines of the file and before the first cue or ">>" turn.
TITLE_WORD_RE = re.compile(r"\b(CITY OF BERKE\w*|COUNCIL|MEETINGS?|AUTHORITY|COMMITTEE|AGENCY)\b")
HEADER_SCAN_LINES = 20


def is_header(line):
    t = line.strip()
    if t == "WEBVTT" or DATE_LINE_RE.match(t):
        return True
    # A title line is upper case apart from short connecting words ("SPECIAL and REGULAR").
    letters = re.sub(r"\b(and|of|the)\b", "", t)
    return bool(TITLE_WORD_RE.search(t)) and letters == letters.upper()


# Labels that name a room microphone, a device or a dial-in line rather than a person. A run of
# cues under one of these may be several people; never treat it as one continuous speaker, and
# never present it as anyone's identity.
ROOM_RE = re.compile(r"\b(board ?room|redwood room|cypress room|chambers?|room)\b", re.I)
DEVICE_RE = re.compile(
    r"(iphone|ipad|android|galaxy|zoom user|telephone_user|call-in user|virtual meetings|"
    r"^\d{3,4}\*+\d{3}$|^\+?\d[\d\s()*-]{6,}$|^iphone)",
    re.I,
)


def label_kind(label: str | None) -> str:
    """person | room | device | none. "person" means only that the label is a name as Zoom
    printed it, which is not a verified identity."""
    if not label:
        return "none"
    if ROOM_RE.search(label):
        return "room"
    if DEVICE_RE.search(label):
        return "device"
    return "person"


def seconds(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


@dataclass
class Unit:
    kind: str                     # "cue" or "lines"
    first_line: int               # first physical line cited (cue number, or timing line)
    last_line: int
    cue: int | None = None        # Zoom cue number as printed
    start: str | None = None      # raw timing strings as printed
    end: str | None = None
    start_s: float | None = None
    end_s: float | None = None
    label: str | None = None      # speaker label as printed in the captions
    label_source: str | None = None  # "zoom" (caption label) or "reporter" (realtime reporter)
    # (line number, char offset in line, text) for each run of spoken text in this unit
    spans: list = field(default_factory=list)
    boundary: str = "hard"        # continuity with the previous unit: none | soft | hard
    turn_start: bool = False      # untimed: first unit of a ">>" turn


@dataclass
class Parsed:
    lines: list                   # display text of every physical line, index 0 = line 1
    units: list
    shape: str                    # "timed" | "untimed" | "empty"
    warnings: list
    excluded_lines: list          # (line number, reason) for non-blank lines that carry no words


def _notice_keys(extra):
    out = set()
    for n in list(STANDARD_NOTICES) + list(extra or []):
        k = _norm(n)
        if k:
            out.add(k)
    return out


def _norm(line):
    # NFKC here only, so the "ﬁ" ligature some PDF extractions carry still matches the notice.
    return " ".join(unicodedata.normalize("NFKC", normalize(line.replace("\f", " "))).split())


def split_lines(data: bytes) -> list:
    """Physical lines, numbered from 1 by LF. CR before LF is stripped; form feeds stay."""
    text = data.decode("utf-8")
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [p[:-1] if p.endswith("\r") else p for p in parts]


def parse(data: bytes, notices=()) -> Parsed:
    lines = split_lines(data)
    disp = [l.replace("\f", "") for l in lines]
    n = len(lines)
    warnings, excluded = [], []
    kind = [None] * n  # per line: notice | header | num | time | text | blank

    # 1. Notices, matched over one to three wrapped lines.
    keys = _notice_keys(notices)
    i = 0
    while i < n:
        hit = 0
        for width in (1, 2, 3):
            if i + width > n:
                break
            joined = " ".join(_norm(lines[k]) for k in range(i, i + width))
            if joined in keys:
                hit = width
                break
        if hit:
            for k in range(i, i + hit):
                kind[k] = "notice"
            i += hit
        else:
            i += 1

    for k in range(n):
        if kind[k] is None and not lines[k].replace("\f", "").strip():
            kind[k] = "blank"

    # 2. Cue timing lines, and the cue number that belongs to each: the nearest non-blank,
    #    non-notice line above it, if that line is a bare number.
    times = []
    for k in range(n):
        if kind[k] is None and TIME_RE.match(lines[k].replace("\f", "")):
            kind[k] = "time"
            times.append(k)
    cue_num = {}
    for t in times:
        j = t - 1
        while j >= 0 and kind[j] in ("blank", "notice"):
            j -= 1
        if j >= 0 and kind[j] is None and NUM_RE.match(lines[j].replace("\f", "")):
            kind[j] = "num"
            cue_num[t] = j

    # 3. Header lines before the first cue or ">>" turn.
    first_body = n
    for k in range(n):
        if kind[k] in ("time", "num") or (kind[k] is None and lines[k].lstrip("\f").lstrip().startswith(">>")):
            first_body = k
            break
    for k in range(min(first_body, HEADER_SCAN_LINES)):
        if kind[k] is None and is_header(disp[k]):
            kind[k] = "header"
    for k in range(n):
        if kind[k] is None and lines[k].replace("\f", "").strip() == "WEBVTT":
            kind[k] = "header"
    for k in range(n):
        if kind[k] is None:
            kind[k] = "text"
        elif kind[k] in ("notice", "header"):
            excluded.append((k + 1, kind[k]))

    units = []

    def text_span(k, offset=0):
        raw = disp[k]
        body = raw[offset:]
        # Leading form feed and whitespace are not words; keep offsets into the raw line.
        lead = len(body) - len(body.lstrip(" \t"))
        return (k + 1, offset + lead, body[lead:].rstrip())

    # 4a. Untimed text: before the first cue, or the whole file when there are no cues.
    def untimed(lo, hi):
        """Units for text lines in [lo, hi), split at ">>" turns."""
        group, turn_first = [], False
        turn_label = [None]

        def flush():
            nonlocal group, turn_first
            if group:
                u = Unit(kind="lines", first_line=group[0][0], last_line=group[-1][0],
                         spans=group, turn_start=turn_first, label=turn_label[0],
                         label_source="reporter" if turn_label[0] else None)
                units.append(u)
            group, turn_first = [], False

        for k in range(lo, hi):
            if kind[k] != "text":
                continue
            raw = disp[k]
            stripped = raw.lstrip(" \t")
            if stripped.startswith(">>"):
                flush()
                turn_first = True
                off = len(raw) - len(stripped) + 2
                rest = raw[off:]
                lead = len(rest) - len(rest.lstrip(" \t"))
                lm = CRR_LABEL_RE.match(rest[lead:])
                if lm:
                    turn_label[0] = " ".join(lm.group(1).split())
                    off += lead + lm.end()
                else:
                    turn_label[0] = None
                group.append(text_span(k, off))
            else:
                if len(group) >= UNTIMED_UNIT_LINES:
                    flush()
                group.append(text_span(k))
        flush()

    if not times:
        untimed(0, n)
        shape = "untimed" if units else "empty"
    else:
        shape = "timed"
        first_cue_line = cue_num.get(times[0], times[0])
        untimed(0, first_cue_line)
        pre = len(units)
        if pre:
            warnings.append(f"{pre} unit(s) of untimed text before the first cue (lines 1-{first_cue_line})")
        starts = [cue_num.get(t, t) for t in times]
        for idx, t in enumerate(times):
            stop = starts[idx + 1] if idx + 1 < len(times) else n
            m = TIME_RE.match(lines[t].replace("\f", ""))
            g = m.groups()
            u = Unit(kind="cue", first_line=starts[idx] + 1, last_line=t + 1,
                     start=lines[t].replace("\f", "").strip().split("-->")[0].strip(),
                     end=lines[t].replace("\f", "").strip().split("-->")[1].strip().split()[0],
                     start_s=seconds(*g[:4]), end_s=seconds(*g[4:]))
            if t in cue_num:
                u.cue = int(lines[cue_num[t]].replace("\f", "").strip())
            first_text = True
            for k in range(t + 1, stop):
                if kind[k] != "text":
                    continue
                if first_text:
                    raw = disp[k]
                    body = raw.lstrip(" \t")
                    lead = len(raw) - len(body)
                    lm = LABEL_RE.match(body)
                    if lm and not re.match(r"^\d{1,2}$", lm.group(1).strip()):
                        u.label = lm.group(1).strip()
                        u.label_source = "zoom"
                        u.spans.append(text_span(k, lead + lm.end()))
                    else:
                        u.spans.append(text_span(k))
                    first_text = False
                else:
                    u.spans.append(text_span(k))
                u.last_line = k + 1
            units.append(u)

    # 5. Continuity boundaries.
    prev = None
    last_cue = None
    for u in units:
        if prev is None:
            u.boundary = "hard"
        elif u.kind != prev.kind:
            u.boundary = "hard"
        elif u.kind == "lines":
            u.boundary = "soft" if u.turn_start else "none"
        else:
            gap = u.start_s - prev.end_s
            if u.start_s < prev.start_s - 1.0 or gap >= BREAK_GAP_S:
                u.boundary = "hard"
                if u.start_s < prev.start_s - 1.0:
                    warnings.append(f"clock runs backward at line {u.first_line} ({prev.start} -> {u.start})")
            elif (u.label and u.label == prev.label and label_kind(u.label) == "person"
                  and gap <= CONTINUOUS_GAP_S):
                u.boundary = "none"
            else:
                u.boundary = "soft"
        if u.kind == "cue" and u.cue is not None:
            if last_cue is not None and u.cue != last_cue + 1:
                warnings.append(f"cue {u.cue} at line {u.first_line} follows cue {last_cue}")
            last_cue = u.cue
        prev = u

    empty = [u for u in units if not any(s[2] for s in u.spans)]
    if empty:
        warnings.append(f"{len(empty)} cue(s) with no text")

    return Parsed(lines=disp, units=units, shape=shape, warnings=warnings, excluded_lines=excluded)
