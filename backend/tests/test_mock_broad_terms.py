"""Offline checks for the broad condition word setting; no model is called."""
import importlib

from app.core.config import settings
from app.llm import prompts


def _reload(monkeypatch, mode):
    monkeypatch.setattr(settings, "nl2sql_broad_terms", mode)
    return importlib.reload(prompts)


def test_default_keeps_strict_group_rules(monkeypatch):
    module = _reload(monkeypatch, "")
    try:
        assert all(sentence in module.SQL_SYSTEM_PROMPT for sentence in module._STRICT_GROUP_SENTENCES)
        assert module.BROAD_TERM_RULE not in module.SQL_SYSTEM_PROMPT
    finally:
        _reload(monkeypatch, "")


def test_contains_mode_replaces_strict_rules(monkeypatch):
    module = _reload(monkeypatch, "contains")
    try:
        assert not any(sentence in module.SQL_SYSTEM_PROMPT for sentence in module._STRICT_GROUP_SENTENCES)
        assert module.BROAD_TERM_RULE in module.SQL_SYSTEM_PROMPT
        assert "specific named type" in module.BROAD_TERM_RULE
    finally:
        monkeypatch.setattr(settings, "nl2sql_broad_terms", "")
        importlib.reload(prompts)
