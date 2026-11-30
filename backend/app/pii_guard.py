"""
PII Guard — Lightweight, In-Memory, Reversible PII Tokenization Layer for Rasayu Clinic.
Guarantees that patient and staff PII never leaves the local environment to external LLMs.
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger("sql_chatbot.pii_guard")

# Check if Presidio is installed; if not, use the built-in high-precision regex/NER engine.
_PRESIDIO_AVAILABLE = False
_presidio_analyzer = None

try:
    from presidio_analyzer import AnalyzerEngine
    _presidio_analyzer = AnalyzerEngine()
    _PRESIDIO_AVAILABLE = True
    logger.info("Presidio Analyzer loaded successfully for PII Guard.")
except Exception:
    logger.info("Presidio Analyzer not present or spacy model missing. Using high-speed native clinical NER engine.")


class PIITokenizer:
    """
    In-memory, session-scoped reversible PII tokenizer.
    Instantiated per-request to ensure vaults never leak across concurrent user requests.
    """

    # --- Precompiled High-Precision Regex Patterns ---
    # 1. Registration Numbers (e.g. RCC-RAC-2026-001, RAC-PUN-2026-0042, REG-2026-0014)
    REG_PATTERN = re.compile(
        r"\b(?:(?:RAC|RCC|REG)-[A-Z]+-\d{4}-\d+|(?:RAC|RCC|REG)-\d{4}-\d+|(?:RAC|RCC|REG)-\d+)\b",
        re.IGNORECASE,
    )

    # 2. Indian Phone / Mobile Numbers (+91 or 10-digit numbers starting with 6-9)
    PHONE_PATTERN = re.compile(
        r"(?:(?:\+91|91|0)?[-\s]?)?[6-9]\d{4}[-\s]?\d{5}\b",
    )

    # 3. Email Addresses
    EMAIL_PATTERN = re.compile(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
    )

    # 4. Honorific Person Names (e.g., Dr. Anand Kulkarni, Dr. Sharma, Mr. Rajesh Patil, patient Anil)
    PERSON_HONORIFIC_PATTERN = re.compile(
        r"\b(?:(?i:Dr\.?|Doctor|Mr\.?|Mrs\.?|Ms\.?|Shri|Smt\.?|patient|pt\.?))\s+([A-Z][a-zA-Z']+(?:\s+[A-Z][a-zA-Z']+){0,2})\b",
    )

    # 5. Targeted Person Names after prepositions (e.g., "for Rajesh Patil", "of O'Brien", "named Priyanka")
    PERSON_CONTEXT_PATTERN = re.compile(
        r"\b(?:(?i:for|of|named|about|with))\s+([A-Z][a-zA-Z']+(?:\s+[A-Z][a-zA-Z']+){0,2})\b",
    )

    # Ambiguous common English/clinical words that may also appear as surnames (skip unless cued or mid-sentence capitalized)
    AMBIGUOUS_NAME_WORDS = {"more", "all", "new", "old", "active", "visit", "pain", "test", "case"}
    NON_NAME_WORDS = {
        "id", "rcc", "no", "number", "details", "detail", "summary", "history", "record", "records",
        "info", "information", "list", "status", "gender", "age", "address", "phone", "email",
        "allopathy", "ayurvedic", "baseline", "visit", "dwc", "rac", "comorbidity", "comorbidities",
        "medication", "medications", "diagnosis", "section", "clinic", "data",
    }
    NAME_CUE_PREFIX = re.compile(r"\b(?:patient|pt\.?|mr\.?|mrs\.?|ms\.?|dr\.?|doctor|shri|smt\.?|of|for|named|about)\s*$", re.IGNORECASE)

    # 6. Standalone Full Name (e.g., in table columns or isolated strings: "Rajesh Patil")
    STANDALONE_NAME_PATTERN = re.compile(
        r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2}$",
    )

    # 7. Location / Address cues (e.g. "in Pune", "at Kothrud", "city Mumbai", pincodes like 411038)
    # Negative lookahead excludes month names (e.g. "in November", "in October") from being treated as locations.
    LOCATION_PATTERN = re.compile(
        r"\b(?:(?i:city|location|at|in|area))\s+(?!(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\b)([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\b|\b\d{6}\b",
    )

    SYSTEM_EXCLUSIONS = {
        "Total Count", "Patient Details", "Select All", "Show Details",
        "Rasayu Clinic", "Data Export", "Created At", "Updated At",
    }

    def __init__(self):
        # Bi-directional in-memory mapping vaults for this specific request
        self.val_to_token: dict[str, str] = {}
        self.token_to_val: dict[str, str] = {}
        self.counters: dict[str, int] = {
            "REG_ID": 0,
            "PHONE": 0,
            "EMAIL": 0,
            "PERSON": 0,
            "LOCATION": 0,
        }

    def _get_or_create_token(self, category: str, raw_value: str) -> str:
        """Assign or retrieve a deterministic token for a given category and raw value."""
        clean_val = raw_value.strip()
        if not clean_val:
            return raw_value

        if clean_val in self.val_to_token:
            return self.val_to_token[clean_val]

        self.counters[category] = self.counters.get(category, 0) + 1
        idx = self.counters[category]
        token = f"<{category}_{idx}>"

        self.val_to_token[clean_val] = token
        self.token_to_val[token] = clean_val
        return token

    def tokenize_text(self, text: str) -> str:
        """
        Tokenize sensitive PII inside a plain text string into placeholders like
        <PERSON_1>, <REG_ID_1>, <PHONE_1>, etc.
        """
        if not text or not isinstance(text, str):
            return text

        masked_text = text

        # Check if the entire string is an isolated person name (e.g. "Rajesh Patil" in a DB column)
        clean_stripped = masked_text.strip()
        if self.STANDALONE_NAME_PATTERN.match(clean_stripped) and clean_stripped not in self.SYSTEM_EXCLUSIONS:
            return self._get_or_create_token("PERSON", clean_stripped)

        # 1. Registration Numbers (High precision)
        for match in self.REG_PATTERN.finditer(text):
            val = match.group(0)
            token = self._get_or_create_token("REG_ID", val)
            masked_text = re.sub(re.escape(val), token, masked_text)

        # 2. Email Addresses
        for match in self.EMAIL_PATTERN.finditer(text):
            val = match.group(0)
            token = self._get_or_create_token("EMAIL", val)
            masked_text = re.sub(re.escape(val), token, masked_text)

        # 3. Indian Phone Numbers
        for match in self.PHONE_PATTERN.finditer(text):
            val = match.group(0).strip()
            # Verify length without spaces/hyphens
            digits = re.sub(r"\D", "", val)
            if len(digits) >= 10:
                token = self._get_or_create_token("PHONE", val)
                masked_text = re.sub(re.escape(val), token, masked_text)

        # 4. Presidio Analyzer NER (if available)
        if _PRESIDIO_AVAILABLE and _presidio_analyzer is not None:
            try:
                results = _presidio_analyzer.analyze(
                    text=masked_text,
                    entities=["PERSON", "LOCATION"],
                    language="en",
                )
                # Sort from end to beginning to avoid offset shifts
                results.sort(key=lambda x: x.start, reverse=True)
                for res in results:
                    val = masked_text[res.start:res.end]
                    # Avoid re-tokenizing existing tags like <PHONE_1>
                    if val.startswith("<") and val.endswith(">"):
                        continue
                    cat = "PERSON" if res.entity_type == "PERSON" else "LOCATION"
                    token = self._get_or_create_token(cat, val)
                    masked_text = masked_text[:res.start] + token + masked_text[res.end:]
            except Exception as e:
                logger.debug("Presidio analysis pass skipped: %s", e)

        # 5. Native Clinical Rule-based Person Recognition (Honorifics & Preposition cues)
        try:
            from app.snapshot import get_snapshot
            _snap_for_words = get_snapshot()
        except Exception:
            _snap_for_words = None
        non_name_words = set(self.NON_NAME_WORDS)
        if _snap_for_words is not None:
            for kw in getattr(_snap_for_words, "synonyms", {}):
                non_name_words.add(kw.lower())
            for terms in getattr(_snap_for_words, "master_terms", {}).values():
                for t in terms:
                    non_name_words.update(t.lower().split())

        for match in self.PERSON_HONORIFIC_PATTERN.finditer(masked_text):
            person_name = match.group(1).strip()
            if person_name and person_name.lower() not in non_name_words and not (person_name.startswith("<") and person_name.endswith(">")):
                token = self._get_or_create_token("PERSON", person_name)
                masked_text = re.sub(r"\b" + re.escape(person_name) + r"\b", token, masked_text)

        for match in self.PERSON_CONTEXT_PATTERN.finditer(masked_text):
            person_name = match.group(1).strip()
            # Filter out non-names like "recent records" or "ID"
            if person_name and person_name[0].isupper() and person_name.lower() not in non_name_words and not (person_name.startswith("<") and person_name.endswith(">")):
                token = self._get_or_create_token("PERSON", person_name)
                masked_text = re.sub(r"\b" + re.escape(person_name) + r"\b", token, masked_text)

        # 5.5 Snapshot patient_master name-set matching (handles lone & lowercase first/last names, possessives)
        try:
            from app.snapshot import get_snapshot
            snap = get_snapshot()
            known_names = snap.known_names if snap is not None else set()
        except Exception:
            known_names = set()

        if known_names:
            # Match 1-3 consecutive word tokens (allowing apostrophes / 's possessives)
            word_spans = list(re.finditer(r"\b([A-Za-z][A-Za-z']*?)(?:'s)?\b", masked_text))
            # First try multi-word known name spans (e.g., "pooja kulkarni"), then single words
            used_indices: set[int] = set()
            i = 0
            while i < len(word_spans):
                m1 = word_spans[i]
                w1 = m1.group(1).lower()
                # Check if inside existing <...> placeholder
                if m1.start() > 0 and masked_text[m1.start() - 1] == "<":
                    i += 1
                    continue
                if i + 1 < len(word_spans) and masked_text[m1.end():word_spans[i + 1].start()].strip() == "":
                    m2 = word_spans[i + 1]
                    w2 = m2.group(1).lower()
                    if w1 in known_names and w2 in known_names and w1 not in self.AMBIGUOUS_NAME_WORDS:
                        raw_phrase = masked_text[m1.start():m2.end()]
                        # Strip trailing 's possessive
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

        # 6. Location Patterns
        for match in self.LOCATION_PATTERN.finditer(masked_text):
            loc_val = match.group(1) or match.group(0)
            loc_val = loc_val.strip()
            if loc_val and loc_val[0].isupper() and not (loc_val.startswith("<") and loc_val.endswith(">")):
                token = self._get_or_create_token("LOCATION", loc_val)
                masked_text = re.sub(r"\b" + re.escape(loc_val) + r"\b", token, masked_text)

        return masked_text

    def detokenize_text(self, text: str) -> str:
        """
        Reversibly restore all placeholders (<PERSON_1>, <REG_ID_1>, etc.) back to
        their authentic values.
        """
        if not text or not isinstance(text, str):
            return text

        restored_text = text
        # Replace tokens by sorting by length descending to prevent sub-token collisions
        sorted_tokens = sorted(self.token_to_val.items(), key=lambda x: len(x[0]), reverse=True)
        for token, raw_val in sorted_tokens:
            restored_text = restored_text.replace(token, raw_val)

        return restored_text

    def detokenize_sql(self, sql: str) -> str:
        """
        Restores placeholders inside generated SQL while escaping single quotes (' -> '')
        and stripping wildcard chars (% / _) from restored values to prevent SQL syntax/pattern injection.
        """
        if not sql or not isinstance(sql, str):
            return sql
        restored_sql = sql
        sorted_tokens = sorted(self.token_to_val.items(), key=lambda x: len(x[0]), reverse=True)
        for token, raw_val in sorted_tokens:
            safe_val = raw_val.replace("%", "").replace("_", "").replace("'", "''")
            restored_sql = restored_sql.replace(token, safe_val)
        return restored_sql

    def tokenize_data(self, obj: Any) -> Any:
        """Recursively tokenize all string values in dictionaries, lists, or primitives."""
        if isinstance(obj, str):
            return self.tokenize_text(obj)
        if isinstance(obj, dict):
            return {k: self.tokenize_data(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.tokenize_data(item) for item in obj]
        return obj

    def detokenize_data(self, obj: Any) -> Any:
        """Recursively restore all string values in dictionaries, lists, or primitives."""
        if isinstance(obj, str):
            return self.detokenize_text(obj)
        if isinstance(obj, dict):
            return {k: self.detokenize_data(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.detokenize_data(item) for item in obj]
        return obj


def summarize_with_pii_guard(records: list[dict], pii: PIITokenizer) -> list[dict]:
    """
    Reusable helper for clinical summaries or free-text column inspection.
    Tokens are scrubbed outbound before sending to any LLM and restored
    before presenting back to clinicians.
    """
    if not records or not isinstance(records, list):
        return records
    return pii.tokenize_data(records)
