"""Per-model prompt filter (FR-894).

The corpus is the operator's Pony/SDXL generation history, so many
prompts carry control tokens (`score_9`, `BREAK`, ...) that only those
checkpoints understand. `data/prompt_filters.yaml` declares, per model
glob, which whole tokens a provider must not receive. Applied at the one
provider-call boundary (`generate_step`); the ledger keeps the exact
corpus prompt.

A filter that would leave nothing raises — it never falls back to the
unfiltered prompt (Commandment 6).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

import yaml

from tools.roster import ACTIVE_MODELS

REPO_DIR = Path(__file__).parent.parent
RULES_PATH = REPO_DIR / "data" / "prompt_filters.yaml"

_RULE_KEYS = {"models", "strip_tokens"}
_WEIGHT = r"(?::\s*\d+(?:\.\d+)?)?"


class PromptFilterError(RuntimeError):
    """Filtering would leave an empty prompt."""


class PromptFilterRulesError(RuntimeError):
    """The rules artifact no longer matches the filter's contract."""


@dataclass(frozen=True)
class Rule:
    models: tuple[str, ...]
    tokens: tuple[str, ...]


def load_rules(path: str | Path = RULES_PATH) -> list[Rule]:
    """Drift is rejected, never coerced (same posture as the FR-886 taxonomy)."""
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict) or set(data) != {"rules"}:
        raise PromptFilterRulesError(f"top level must be exactly {{rules}}: {data!r}")
    entries = data["rules"]
    if not isinstance(entries, list) or not entries:
        raise PromptFilterRulesError("rules must be a non-empty list")
    rules = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != _RULE_KEYS:
            raise PromptFilterRulesError(f"rule keys must be {_RULE_KEYS}: {entry!r}")
        models, tokens = entry["models"], entry["strip_tokens"]
        if not (isinstance(models, list) and models and all(models)):
            raise PromptFilterRulesError(f"models must be non-empty: {entry!r}")
        if not (isinstance(tokens, list) and tokens and all(tokens)):
            raise PromptFilterRulesError(f"strip_tokens must be non-empty: {entry!r}")
        for glob in models:
            if not any(fnmatchcase(name, glob) for name in ACTIVE_MODELS):
                raise PromptFilterRulesError(f"glob {glob!r} matches no roster model")
        for token in tokens:
            try:
                re.compile(token)
            except re.error as e:
                raise PromptFilterRulesError(f"bad pattern {token!r}: {e}") from e
        rules.append(Rule(tuple(models), tuple(tokens)))
    return rules


def _strip(prompt: str, token: str) -> str:
    alt = f"(?:{token})"
    # Whole groups first, so `(score_9:1.2)` never leaves an unbalanced paren.
    prompt = re.sub(rf"\(\s*{alt}\s*{_WEIGHT}\s*\)", "", prompt)
    return re.sub(rf"(?<![\w]){alt}{_WEIGHT}(?![\w])", "", prompt)


def _tidy(prompt: str) -> str:
    prompt = re.sub(r"\(\s*,\s*", "(", prompt)
    prompt = re.sub(r",\s*\)", ")", prompt)
    prompt = re.sub(r"\(\s*\)", "", prompt)
    prompt = re.sub(r",(?:\s*,)+", ",", prompt)
    prompt = re.sub(r"[ \t]{2,}", " ", prompt)
    prompt = re.sub(r"\s+,", ",", prompt)
    return re.sub(r"^[\s,]+|[\s,]+$", "", prompt)


def apply_filter(prompt: str, model_name: str, rules: list[Rule] | None = None) -> str:
    """Return the prompt the named model should receive.

    Untouched (byte-identical) when no rule matches or nothing is stripped.
    """
    rules = load_rules() if rules is None else rules
    tokens = [
        token
        for rule in rules
        if any(fnmatchcase(model_name, glob) for glob in rule.models)
        for token in rule.tokens
    ]
    filtered = prompt
    for token in tokens:
        filtered = _strip(filtered, token)
    if filtered == prompt:
        return prompt
    filtered = _tidy(filtered)
    if not filtered:
        raise PromptFilterError(f"filter for {model_name!r} left an empty prompt")
    return filtered
