"""
PII Guard — In-Memory, Reversible PII Tokenization Layer.
Supports state export/import so a conversation's persisted vault keeps
<PERSON_1>, <REG_ID_1>, etc. identical across turns.
"""
from __future__ import annotations

import calendar
import difflib
import logging
import re
from typing import Any, Callable

_MONTH_WORDS = [m.lower() for m in list(calendar.month_name)[1:] + list(calendar.month_abbr)[1:] if m]

logger = logging.getLogger("sql_chatbot.pii_guard")

_PRESIDIO_AVAILABLE = False
_presidio_analyzer = None
try:
    from presidio_analyzer import AnalyzerEngine
    _presidio_analyzer = AnalyzerEngine()
    _PRESIDIO_AVAILABLE = True
except Exception:
    pass


class PIITokenizer:
    REG_PATTERN = re.compile(
        r"\b(?:(?:RAC|RCC|REG)-[A-Z]+-\d{4}-\d+|(?:RAC|RCC|REG)-\d{4}-\d+|(?:RAC|RCC|REG)-\d+)\b",
        re.IGNORECASE,
    )
    PHONE_PATTERN = re.compile(r"(?:(?:\+91|91|0)?[-\s]?)?[6-9]\d{4}[-\s]?\d{5}\b")
    EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
    PERSON_HONORIFIC_PATTERN = re.compile(
        r"\b(?:(?i:Dr\.?|Doctor|Mr\.?|Mrs\.?|Ms\.?|Shri|Smt\.?|patient|pt\.?))\s+([A-Z][a-zA-Z']+(?:\s+[A-Z][a-zA-Z']+){0,2})\b",
    )
    PERSON_CONTEXT_PATTERN = re.compile(
        r"\b(?:(?i:for|of|named|about|with))\s+([A-Z][a-zA-Z']+(?:\s+[A-Z][a-zA-Z']+){0,2})\b",
    )
    AMBIGUOUS_NAME_WORDS = {"more", "all", "new", "old", "active", "visit", "pain", "test", "case"}
    NON_NAME_WORDS = {
        "id", "rcc", "no", "number", "details", "detail", "summary", "history", "record", "records",
        "info", "information", "list", "status", "gender", "age", "address", "phone", "email",
        "allopathy", "ayurvedic", "baseline", "visit", "dwc", "rac", "comorbidity", "comorbidities",
        "medication", "medications", "diagnosis", "section", "clinic", "data",
    }
    NAME_CUE_PREFIX = re.compile(r"\b(?:patient|pt\.?|mr\.?|mrs\.?|ms\.?|dr\.?|doctor|shri|smt\.?|of|for|named|about)\s*$", re.IGNORECASE)
    STANDALONE_NAME_PATTERN = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2}$")
    LOCATION_PATTERN = re.compile(
        r"\b(?:(?i:city|location|at|in|area))\s+(?!(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\b)([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\b|\b\d{6}\b",
    )
    SYSTEM_EXCLUSIONS = {
        "Total Count", "Patient Details", "Select All", "Show Details",
        "Rasayu Clinic", "Data Export", "Created At", "Updated At",
    }

    def __init__(
        self,
        known_names: set[str] | None = None,
        extra_non_name_words: set[str] | None = None,
        known_names_provider: Callable[[], set[str]] | None = None,
    ):
        self.val_to_token: dict[str, str] = {}
        self.token_to_val: dict[str, str] = {}
        self.counters: dict[str, int] = {
            "REG_ID": 0,
            "PHONE": 0,
            "EMAIL": 0,
            "PERSON": 0,
            "LOCATION": 0,
        }
        self._known_names = known_names
        self._extra_non_name_words = extra_non_name_words or set()
        self._known_names_provider = known_names_provider

    def export_state(self) -> dict[str, Any]:
        return {
            "val_to_token": dict(self.val_to_token),
            "token_to_val": dict(self.token_to_val),
            "counters": dict(self.counters),
        }

    def load_state(self, state: dict[str, Any]) -> None:
        if not state:
            return
        self.val_to_token = dict(state.get("val_to_token", {}))
        self.token_to_val = dict(state.get("token_to_val", {}))
        counters = state.get("counters")
        if isinstance(counters, dict):
            self.counters.update({k: int(v) for k, v in counters.items()})

    def _get_or_create_token(self, category: str, raw_value: str) -> str:
        clean_val = raw_value.strip()
        if not clean_val:
            return raw_value
        if clean_val in self.val_to_token:
            return self.val_to_token[clean_val]
        self.counters[category] = self.counters.get(category, 0) + 1
        token = f"<{category}_{self.counters[category]}>"
        self.val_to_token[clean_val] = token
        self.token_to_val[token] = clean_val
        return token

    def _get_known_names(self) -> set[str]:
        if self._known_names is not None:
            return self._known_names
        if self._known_names_provider is not None:
            try:
                return self._known_names_provider()
            except Exception:
                return set()
        return set()

    def tokenize_text(self, text: str) -> str:
        if not text or not isinstance(text, str):
            return text

        masked_text = text
        clean_stripped = masked_text.strip()
        if self.STANDALONE_NAME_PATTERN.match(clean_stripped) and clean_stripped not in self.SYSTEM_EXCLUSIONS:
            return self._get_or_create_token("PERSON", clean_stripped)

        for match in self.REG_PATTERN.finditer(text):
            val = match.group(0)
            token = self._get_or_create_token("REG_ID", val)
            masked_text = re.sub(re.escape(val), token, masked_text)

        for match in self.EMAIL_PATTERN.finditer(text):
            val = match.group(0)
            token = self._get_or_create_token("EMAIL", val)
            masked_text = re.sub(re.escape(val), token, masked_text)

        for match in self.PHONE_PATTERN.finditer(text):
            val = match.group(0).strip()
            if len(re.sub(r"\D", "", val)) >= 10:
                token = self._get_or_create_token("PHONE", val)
                masked_text = re.sub(re.escape(val), token, masked_text)

        if _PRESIDIO_AVAILABLE and _presidio_analyzer is not None:
            try:
                results = _presidio_analyzer.analyze(text=masked_text, entities=["PERSON", "LOCATION"], language="en")
                results.sort(key=lambda x: x.start, reverse=True)
                for res in results:
                    val = masked_text[res.start:res.end]
                    if val.startswith("<") and val.endswith(">"):
                        continue
                    cat = "PERSON" if res.entity_type == "PERSON" else "LOCATION"
                    token = self._get_or_create_token(cat, val)
                    masked_text = masked_text[:res.start] + token + masked_text[res.end:]
            except Exception:
                pass

        non_name_words = self.NON_NAME_WORDS | self._extra_non_name_words

        for match in self.PERSON_HONORIFIC_PATTERN.finditer(masked_text):
            person_name = match.group(1).strip()
            if person_name and person_name.lower() not in non_name_words and not (person_name.startswith("<") and person_name.endswith(">")):
                token = self._get_or_create_token("PERSON", person_name)
                masked_text = re.sub(r"\b" + re.escape(person_name) + r"\b", token, masked_text)

        for match in self.PERSON_CONTEXT_PATTERN.finditer(masked_text):
            person_name = match.group(1).strip()
            if person_name and person_name[0].isupper() and person_name.lower() not in non_name_words and not (person_name.startswith("<") and person_name.endswith(">")):
                token = self._get_or_create_token("PERSON", person_name)
                masked_text = re.sub(r"\b" + re.escape(person_name) + r"\b", token, masked_text)

        known_names = self._get_known_names()
        if known_names:
            word_spans = list(re.finditer(r"\b([A-Za-z][A-Za-z']*?)(?:'s)?\b", masked_text))
            i = 0
            while i < len(word_spans):
                m1 = word_spans[i]
                w1 = m1.group(1).lower()
                if m1.start() > 0 and masked_text[m1.start() - 1] == "<":
                    i += 1
                    continue
                if i + 1 < len(word_spans) and masked_text[m1.end():word_spans[i + 1].start()].strip() == "":
                    m2 = word_spans[i + 1]
                    w2 = m2.group(1).lower()
                    if w1 in known_names and w2 in known_names and w1 not in self.AMBIGUOUS_NAME_WORDS:
                        raw_phrase = masked_text[m1.start():m2.end()]
                        clean_phrase = re.sub(r"'s$", "", raw_phrase, flags=re.IGNORECASE)
                        token = self._get_or_create_token("PERSON", clean_phrase)
                        masked_text = re.sub(r"\b" + re.escape(clean_phrase) + r"(?:'s)?\b", token, masked_text)
                        word_spans = list(re.finditer(r"\b([A-Za-z][A-Za-z']*?)(?:'s)?\b", masked_text))
                        continue
                if w1 in known_names:
                    prefix_text = masked_text[:m1.start()]
                    has_cue = bool(self.NAME_CUE_PREFIX.search(prefix_text))
                    is_cap_mid = m1.start() > 0 and m1.group(1)[0].isupper()
                    if w1 in self.AMBIGUOUS_NAME_WORDS and not (has_cue or is_cap_mid):
                        i += 1
                        continue
                    clean_word = m1.group(1)
                    token = self._get_or_create_token("PERSON", clean_word)
                    masked_text = re.sub(r"\b" + re.escape(clean_word) + r"(?:'s)?\b", token, masked_text)
                    word_spans = list(re.finditer(r"\b([A-Za-z][A-Za-z']*?)(?:'s)?\b", masked_text))
                    continue
                i += 1

        for match in self.LOCATION_PATTERN.finditer(masked_text):
            loc_val = (match.group(1) or match.group(0)).strip()
            if loc_val and loc_val[0].isupper() and not (loc_val.startswith("<") and loc_val.endswith(">")):
                # Skip words that are close matches to standard calendar month names (e.g. "Novembe")
                if difflib.get_close_matches(loc_val.lower(), _MONTH_WORDS, n=1, cutoff=0.75):
                    continue
                token = self._get_or_create_token("LOCATION", loc_val)
                masked_text = re.sub(r"\b" + re.escape(loc_val) + r"\b", token, masked_text)

        return masked_text

    def detokenize_text(self, text: str) -> str:
        if not text or not isinstance(text, str):
            return text
        restored = text
        for token, raw_val in sorted(self.token_to_val.items(), key=lambda x: len(x[0]), reverse=True):
            restored = restored.replace(token, raw_val)
        return restored

    def detokenize_sql(self, sql: str) -> str:
        if not sql or not isinstance(sql, str):
            return sql
        restored = sql
        for token, raw_val in sorted(self.token_to_val.items(), key=lambda x: len(x[0]), reverse=True):
            safe_val = raw_val.replace("%", "").replace("_", "").replace("'", "''")
            restored = restored.replace(token, safe_val)
        return restored

    def tokenize_data(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.tokenize_text(obj)
        if isinstance(obj, dict):
            return {k: self.tokenize_data(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.tokenize_data(item) for item in obj]
        return obj

    def detokenize_data(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.detokenize_text(obj)
        if isinstance(obj, dict):
            return {k: self.detokenize_data(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.detokenize_data(item) for item in obj]
        return obj
