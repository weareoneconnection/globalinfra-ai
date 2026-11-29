"""Bilingual reading of drawing text: original language kept, Chinese term gloss beside it.

Overseas drawings arrive in English, Malay, Indonesian or Arabic and are dense
with drafting abbreviations (FFL, THK, U.N.O., C/W ...).  This module never
machine-translates.  It reads a line term by term against two governed
sources and reports exactly what it could and could not read:

* the country glossaries in ``knowledge_data/*_glossary.tsv``;
* ``knowledge_data/drawing_lexicon.tsv`` -- drafting abbreviations and plan
  vocabulary compiled by the team (every row ``NATIVE_REVIEW_REQUIRED``).

A word found in neither source is listed in ``unknown_terms`` and the whole
reading is marked ``NATIVE_REVIEW_REQUIRED`` instead of being guessed.  The
original text always stays the authoritative evidence.
"""
from __future__ import annotations

import csv
import re
from functools import lru_cache

from .country_knowledge import GLOSSARY_FILES, KNOWLEDGE_DATA_DIR

LEXICON_FILE = "drawing_lexicon.tsv"
READING_METHOD = "GLOSSARY_TERM_GLOSS"
READING_BOUNDARY = (
    "Term-by-term reading from the governed glossaries and drawing lexicon; "
    "not a translation. The original-language text is the evidence."
)
MAX_PHRASE_WORDS = 6

# Function words carry no engineering meaning of their own; they are neither
# glossed nor flagged.  Malay/Indonesian equivalents are included because
# drawings in those countries mix both languages in one note.
_FUNCTION_WORDS = frozenset({
    "a", "an", "the", "of", "to", "and", "or", "with", "in", "on", "at", "for",
    "from", "by", "as", "per", "be", "is", "are", "all", "any", "each", "this",
    "that", "these", "those", "here", "form", "into", "its", "it", "shall",
    "should", "not", "less", "than", "more", "only", "see", "&", "+",
    "dan", "atau", "di", "ke", "dari", "untuk", "dengan", "yang", "pada",
    "و", "في", "من", "إلى", "على",
})
_TOKEN = re.compile(
    r"[A-Za-zÀ-ɏ؀-ۿ][A-Za-z0-9À-ɏ؀-ۿ'’`.\-/&]*"
    r"|[+\-−]?\d+(?:[.,]\d+)*[A-Za-z²³/]*"
    r"|Ø|≥|≤|[^\s\w]",
)
_ARABIC = re.compile(r"[؀-ۿ]")
_HAN = re.compile(r"[一-鿿]")
_IDENTIFIER = re.compile(r"(?=[^ ]*[/_])(?=[^ ]*\d)[A-Za-z0-9][A-Za-z0-9_/.\-]{5,}")
# Schedule tags, grid letters and finish codes: FD1, TW2, W01a, C04, A, B.
_CODE = re.compile(r"^(?:[A-Z]{1,4}\d{1,3}[A-Za-z]?|[A-Z]|\d+[A-Z]{1,2})$")


def _norm_word(word: str) -> str:
    return word.casefold().strip(".,:;`'’").replace("’", "'")


def _norm_abbr(word: str) -> str:
    return re.sub(r"[.`'’/]", "", word).upper()


@lru_cache(maxsize=1)
def _sources() -> tuple[dict, dict]:
    """Return (phrase index, abbreviation index).

    The phrase index maps a tuple of normalised words to the entry that reads
    it.  Drawing-lexicon rows win over glossary rows for the same phrase so the
    drafting sense ("level" -> 标高) beats a legal sense.
    """
    phrases: dict[tuple[str, ...], dict] = {}
    abbreviations: dict[str, dict] = {}

    def add_phrase(text: str, entry: dict, override: bool) -> None:
        words = tuple(_norm_word(word) for word in text.split() if _norm_word(word))
        if not words or len(words) > MAX_PHRASE_WORDS:
            return
        if override or words not in phrases:
            phrases[words] = entry

    for code in sorted(GLOSSARY_FILES):
        with (KNOWLEDGE_DATA_DIR / GLOSSARY_FILES[code]).open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle, delimiter="\t"):
                entry = {
                    "ref": row["id"], "source": "COUNTRY_GLOSSARY", "en": row["en"],
                    "zh": row["zh"], "review_status": row.get("review_status") or "NATIVE_REVIEW_REQUIRED",
                }
                add_phrase(row["en"], {**entry, "lang": "en"}, override=False)
                if row.get("local"):
                    add_phrase(row["local"], {**entry, "lang": row.get("local_lang") or code.lower()}, override=False)
    with (KNOWLEDGE_DATA_DIR / LEXICON_FILE).open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            entry = {
                "ref": row["id"], "source": "DRAWING_LEXICON", "en": row["en"],
                "zh": row["zh"], "review_status": row["review_status"],
            }
            if row["kind"] == "ABBREVIATION":
                abbreviations[_norm_abbr(row["abbr"])] = {**entry, "lang": "en", "abbr": row["abbr"]}
                if " " in row["abbr"]:
                    add_phrase(row["abbr"], {**entry, "lang": "en", "abbr": row["abbr"]}, override=True)
                continue
            add_phrase(row["en"], {**entry, "lang": "en"}, override=True)
            if row.get("local"):
                add_phrase(row["local"], {**entry, "lang": row["local_lang"]}, override=True)
    return phrases, abbreviations


def lexicon_stats() -> dict:
    phrases, abbreviations = _sources()
    return {"phrases": len(phrases), "abbreviations": len(abbreviations)}


def _split_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    _, abbreviations = _sources()
    for raw in _TOKEN.findall(text):
        # ``CEMT/SAND`` is two words; ``C/W`` and ``U.N.O.`` are one abbreviation.
        if "/" in raw and _norm_abbr(raw) not in abbreviations and re.search(r"[A-Za-z]", raw):
            parts = [part for part in raw.split("/") if part]
            for index, part in enumerate(parts):
                if index:
                    tokens.append("/")
                tokens.append(part)
            continue
        tokens.append(raw)
    return tokens


@lru_cache(maxsize=20_000)
def read_text(text: str) -> dict:
    """Return the bilingual reading of one evidence string (pure and cached)."""
    source = re.sub(r"\s+", " ", text or "").strip()
    if not source:
        return {"source_text": "", "source_language": None, "zh": "", "status": "NO_TEXT",
                "method": READING_METHOD, "terms": [], "unknown_terms": [], "boundary": READING_BOUNDARY}
    if _HAN.search(source) and not re.search(r"[A-Za-z؀-ۿ]", source):
        return {"source_text": source, "source_language": "zh", "zh": source, "status": "SOURCE_IS_CHINESE",
                "method": READING_METHOD, "terms": [], "unknown_terms": [], "boundary": READING_BOUNDARY}
    if _IDENTIFIER.fullmatch(source):
        # Drawing numbers and CAD file names are identifiers, not words.
        return {"source_text": source, "source_language": None, "zh": source, "status": "IDENTIFIER",
                "method": READING_METHOD, "terms": [], "unknown_terms": [], "boundary": READING_BOUNDARY}
    phrases, abbreviations = _sources()
    tokens = _split_tokens(source)
    words = [_norm_word(token) for token in tokens]
    output: list[str] = []
    terms: list[dict] = []
    unknown: list[str] = []
    language_votes: dict[str, int] = {}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        word = words[index]
        if not re.search(r"[A-Za-zÀ-ɏ؀-ۿØ]", token):
            output.append(token)
            index += 1
            continue
        match = None
        for size in range(min(MAX_PHRASE_WORDS, len(tokens) - index), 0, -1):
            key = tuple(words[index:index + size])
            if "" in key:
                continue
            entry = phrases.get(key)
            # A lone token that is also a drafting abbreviation reads as the
            # abbreviation (``SEC`` is a section marker, not a word).
            if entry and not (size == 1 and _norm_abbr(token) in abbreviations):
                match = (size, entry)
                break
        if match is None and _norm_abbr(token) in abbreviations:
            match = (1, abbreviations[_norm_abbr(token)])
        if match is None and re.match(r"[+\-−]?\d", token):
            # Values (800mm, +3.300, 50dp, 11KV) are evidence, never glossed.
            output.append(token)
            index += 1
            continue
        if match:
            size, entry = match
            original = " ".join(tokens[index:index + size])
            terms.append({
                "source": original, "zh": entry["zh"], "en": entry["en"],
                "kind": "ABBREVIATION" if entry.get("abbr") else "TERM",
                "ref": entry["ref"], "lexicon": entry["source"],
                "review_status": entry["review_status"],
            })
            language_votes[entry["lang"]] = language_votes.get(entry["lang"], 0) + size
            output.append(entry["zh"])
            index += size
            continue
        if word in {"x", "*"} and index and re.match(r"[+\-−]?\d|\)", tokens[index - 1]):
            output.append("×")
            index += 1
            continue
        if word in _FUNCTION_WORDS:
            index += 1
            continue
        if _ARABIC.search(token) and token.startswith("ال") and (word[2:],) in phrases:
            # Arabic definite article: المحول reads as محول.
            entry = phrases[(word[2:],)]
            terms.append({
                "source": token, "zh": entry["zh"], "en": entry["en"], "kind": "TERM",
                "ref": entry["ref"], "lexicon": entry["source"],
                "review_status": entry["review_status"],
            })
            language_votes["ar"] = language_votes.get("ar", 0) + 1
            output.append(entry["zh"])
            index += 1
            continue
        if _CODE.fullmatch(token.strip(".,:;")):
            output.append(token)
            index += 1
            continue
        unknown.append(token.strip(".,:;"))
        output.append(f"〔{token}〕")
        index += 1
    if _ARABIC.search(source):
        language = "ar"
    elif language_votes:
        language = max(sorted(language_votes), key=lambda code: language_votes[code])
    else:
        language = "en" if re.search(r"[A-Za-z]", source) else None
    zh = " ".join(part for part in output if part)
    zh = re.sub(r"\(\s+", "(", re.sub(r"\s+([,.:;)])", r"\1", zh)).strip()
    deduped_unknown = list(dict.fromkeys(unknown))
    return {
        "source_text": source,
        "source_language": language,
        "zh": zh,
        "status": "NATIVE_REVIEW_REQUIRED" if deduped_unknown else ("GLOSSARY_MATCHED" if terms else "NO_TERMS"),
        "method": READING_METHOD,
        "terms": terms[:40],
        "unknown_terms": deduped_unknown[:40],
        "boundary": READING_BOUNDARY,
    }


def reading_for_element(element_type: str, extraction_method: str, source_text: str) -> dict | None:
    """Bilingual reading for a text element; vector geometry carries no source words."""
    if extraction_method == "PDF_VECTOR_GEOMETRY" or extraction_method == "HUMAN_CONFIRMATION":
        return None
    if element_type in {"DIMENSION"} and not re.search(r"[A-Za-z]{3,}", source_text or ""):
        return None
    return read_text((source_text or "")[:1000])
