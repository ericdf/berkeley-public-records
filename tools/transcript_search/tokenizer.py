"""The search tokenizer. assets/transcript-search/search-core.js implements the same rules and
the same TOKENIZER_VERSION; tests/test_transcript_search.py checks both against one fixture
(tests/fixtures/transcript_search/tokenizer_cases.json).

Rules (version 1):
  * Normalize to NFC and lowercase. Accents are kept: "café" and "cafe" are different words.
  * Curly quotes and apostrophes become straight ones before anything else.
  * A word is a run of letters, digits and combining marks (Unicode categories L, N, M).
  * An apostrophe between two word characters stays inside the word ("don't", "o'keefe").
  * A period between two digits stays inside the word ("2.5"). Every other character,
    including hyphens, commas and slashes, separates words.
  * No stemming, no synonyms, no stop words: every word is kept.
"""
import unicodedata

TOKENIZER_VERSION = 1

QUOTE_MAP = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'", "\u02bc": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"',
}


def normalize(text):
    text = "".join(QUOTE_MAP.get(c, c) for c in text)
    return unicodedata.normalize("NFC", text).lower()


def _is_word(c):
    return unicodedata.category(c)[0] in "LNM"


def tokenize(text):
    """Return the words of text, normalized. Matches tokenize() in search-core.js."""
    return [t for t, _s, _e in tokenize_spans(text)]


def tokenize_spans(text):
    """Return (word, start, end) with offsets into normalize(text).

    NFC can change string length, so offsets refer to the normalized string; callers that
    need offsets into the source normalize the source the same way first."""
    s = normalize(text)
    out = []
    i, n = 0, len(s)
    while i < n:
        if not _is_word(s[i]):
            i += 1
            continue
        j = i + 1
        while j < n:
            c = s[j]
            if _is_word(c):
                j += 1
            elif c == "'" and j + 1 < n and _is_word(s[j + 1]):
                j += 1
            elif c == "." and j + 1 < n and "0" <= s[j - 1] <= "9" and "0" <= s[j + 1] <= "9":
                j += 1
            else:
                break
        out.append((s[i:j], i, j))
        i = j
    return out
