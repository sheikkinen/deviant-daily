"""Tests: FR-894 per-model prompt filter.

The seam is the provider-call boundary in generate_step: corpus prompts
carry Pony/SDXL control tokens that prose models should never receive,
while the ledger keeps the exact corpus bytes. Every test is offline.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.test_steps import POST, Recorder
from tools import steps
from tools.failures import prompt_sha
from tools.prompt_filter import (
    PromptFilterError,
    PromptFilterRulesError,
    apply_filter,
    load_rules,
)

REPO = Path(__file__).parent.parent
PONY = "score_9, score_8_up, score_7_up, score_6_up, BREAK, 1girl, forest"


# --- AC-1..AC-5: the pure function -------------------------------------


@pytest.mark.req("REQ-DD-124")
def test_strips_operator_listed_tokens_for_recraft():
    assert apply_filter(PONY, "recraft") == "1girl, forest"
    assert apply_filter(PONY, "recraft-v4.1") == "1girl, forest"


@pytest.mark.req("REQ-DD-124")
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("(score_9_up), (score_8_up), 1girl", "1girl"),
        ("(score_9:1.2), 1girl", "1girl"),
        ("(score_9, 1girl:1.1), forest", "(1girl:1.1), forest"),
        ("1girl, score_5_up, score_4_up, forest", "1girl, forest"),
        ("1girl BREAK forest", "1girl forest"),
        ("1girl, (BREAK), forest", "1girl, forest"),
    ],
)
def test_grouped_weighted_and_variant_forms(raw, expected):
    assert apply_filter(raw, "recraft") == expected


@pytest.mark.req("REQ-DD-124")
@pytest.mark.parametrize(
    "prompt",
    [
        "a cramped break room with vending machine",
        "Breakfast at dawn",
        "outbreak of petals",
        "high scores, scores_9 table",
        "score_9_upper, 1girl",
    ],
)
def test_lookalikes_survive(prompt):
    assert apply_filter(prompt, "recraft") == prompt


@pytest.mark.req("REQ-DD-124")
def test_unmatched_model_and_clean_prompt_are_byte_identical():
    assert apply_filter(PONY, "grok") == PONY
    clean = "A fox-eared woman,  at dusk — soft light."
    assert apply_filter(clean, "recraft") == clean


@pytest.mark.req("REQ-DD-124")
def test_empty_result_raises_never_substitutes():
    with pytest.raises(PromptFilterError):
        apply_filter("score_9, score_8_up, BREAK", "recraft")


# --- AC-6 / AC-12: the rules artifact ----------------------------------


def _write(tmp_path, data):
    p = tmp_path / "rules.yaml"
    p.write_text(yaml.safe_dump(data))
    return p


@pytest.mark.req("REQ-DD-125")
@pytest.mark.parametrize(
    "bad",
    [
        {"rules": []},
        {"rules": [{"models": ["recraft*"], "strip_tokens": []}]},
        {"rules": [{"models": ["recraft*"], "strip_tokens": ["("]}]},
        {"rules": [{"models": ["recraft*"], "strip_tokens": [""]}]},
        {"rules": [{"models": ["no-such-model*"], "strip_tokens": ["BREAK"]}]},
        {"rules": [{"models": ["recraft*"], "strip_tokens": ["BREAK"], "x": 1}]},
        {"rules": [{"models": ["recraft*"], "strip_tokens": ["BREAK"]}], "y": 1},
    ],
)
def test_rules_drift_is_rejected(tmp_path, bad):
    with pytest.raises(PromptFilterRulesError):
        load_rules(_write(tmp_path, bad))


@pytest.mark.req("REQ-DD-125")
def test_shipped_rules_load_and_cover_recraft():
    rules = load_rules(REPO / "data" / "prompt_filters.yaml")
    assert any("recraft" in r.models[0] for r in rules)


# A prompt made only of stripped tokens cannot be sent to a filtering model
# (FR-894 R-2): the corpus has one such row, and 00125 carries a glued
# `score_6_up1.` the whole-token rule deliberately leaves alone.
ALL_TOKENS_ROW = "00001-475700307"
GLUED_TOKEN_ROW = "00125-1139815510"


@pytest.mark.req("REQ-DD-125")
def test_shipped_corpus_filters_clean_for_recraft_except_named_rows():
    import re

    from tools.prompt_filter import PromptFilterError

    leaked = re.compile(r"score_\d|(?<![\w])BREAK(?![\w])")
    rows = [
        json.loads(line)
        for line in (REPO / "prompts" / "corpus.jsonl").read_text().splitlines()
    ]
    empty, leaks = set(), set()
    for row in rows:
        try:
            out = apply_filter(row["prompt"], "recraft")
        except PromptFilterError:
            empty.add(row["source_file"])
            continue
        if leaked.search(out):
            leaks.add(row["source_file"])
    assert empty == {ALL_TOKENS_ROW}
    assert leaks == {GLUED_TOKEN_ROW}


# --- AC-7..AC-10: generate_step ----------------------------------------


class Provider:
    def __init__(self, refusing=()):
        self.sent = []
        self.refusing = set(refusing)

    def __call__(self, prompt, config, output_path):
        self.sent.append((config["slug"], prompt))
        if config["slug"] in self.refusing:
            raise RuntimeError("The input or output was flagged as sensitive. (E005)")
        return str(output_path)


class Runner:
    def __call__(self, cmd, **kwargs):
        return SimpleNamespace(returncode=0, stderr="", stdout="")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(steps, "REPO_DIR", tmp_path)
    monkeypatch.setattr(steps, "LEDGER", tmp_path / "state" / "published.jsonl")
    monkeypatch.setattr(steps, "FAILURES", tmp_path / "state" / "failures.jsonl")
    monkeypatch.setattr(steps, "CORPUS", tmp_path / "corpus.jsonl")
    (tmp_path / "state").mkdir()
    row = {
        "prompt": PONY,
        "source_file": "001",
        "content": {"sexual": "safe", "gore": "safe"},
    }
    (tmp_path / "corpus.jsonl").write_text(json.dumps(row) + "\n")
    return tmp_path


def _gen(tmp_path, model, provider, monkeypatch, **kw):
    monkeypatch.setattr(steps, "generate_image", provider)
    return steps.generate_step(
        PONY,
        "2026-11-29",
        model=model,
        source_file="001",
        slot=0,
        runner=Runner(),
        out_path=str(tmp_path / "img.png"),
        **kw,
    )


@pytest.mark.req("REQ-DD-126")
def test_recraft_receives_filtered_prompt_and_returns_prompt_sent(env, monkeypatch):
    provider = Provider()
    out = _gen(env, "recraft-v4.1", provider, monkeypatch)
    assert provider.sent == [("recraft-ai/recraft-v4.1", "1girl, forest")]
    assert out["prompt_sent"] == "1girl, forest"


@pytest.mark.req("REQ-DD-126")
def test_unfiltered_model_receives_original(env, monkeypatch):
    provider = Provider()
    out = _gen(env, "grok", provider, monkeypatch)
    assert provider.sent == [("xai/grok-imagine-image-2", PONY)]
    assert out["prompt_sent"] == PONY


@pytest.mark.req("REQ-DD-126")
def test_reroute_refilters_for_the_new_model(env, monkeypatch):
    """FR-891 picks the first eligible model in preference order; refusing everything
    that sorts before recraft makes it the retry target."""
    provider = Provider(
        refusing={
            "xai/grok-imagine-image-2",
            "black-forest-labs/flux-2-flex",
            "google/nano-banana-2",
            "google/nano-banana-2.1",
            "google/nano-banana-3",
        }
    )
    out = _gen(env, "grok", provider, monkeypatch)
    assert out["model_name"] == "recraft"
    assert provider.sent[0] == ("xai/grok-imagine-image-2", PONY)
    assert provider.sent[-1] == ("recraft-ai/recraft-v4", "1girl, forest")
    assert out["prompt_sent"] == "1girl, forest"


@pytest.mark.req("REQ-DD-126")
def test_reroute_away_from_recraft_restores_original(env, monkeypatch):
    provider = Provider(refusing={"recraft-ai/recraft-v4.1"})
    out = _gen(env, "recraft-v4.1", provider, monkeypatch)
    assert provider.sent[0] == ("recraft-ai/recraft-v4.1", "1girl, forest")
    assert provider.sent[-1] == ("google/nano-banana-3", PONY)  # brief 927 default
    assert out["prompt_sent"] == PONY


@pytest.mark.req("REQ-DD-126")
@pytest.mark.parametrize("run_source", ["user", "probe"])
def test_user_and_probe_paths_stay_verbatim(env, monkeypatch, run_source):
    provider = Provider()
    monkeypatch.setattr(steps, "generate_image", provider)
    out = steps.generate_step(
        PONY,
        "2026-11-29",
        model="recraft-v4.1",
        slot=None,
        run_source=run_source,
        runner=Runner(),
        out_path=str(env / "img.png"),
    )
    assert provider.sent == [("recraft-ai/recraft-v4.1", PONY)]
    assert out["prompt_sent"] == PONY


@pytest.mark.req("REQ-DD-127")
def test_failure_row_keeps_original_corpus_sha(env, monkeypatch):
    provider = Provider(refusing={"recraft-ai/recraft-v4.1"})
    _gen(env, "recraft-v4.1", provider, monkeypatch)
    rows = [
        json.loads(line)
        for line in (env / "state" / "failures.jsonl").read_text().splitlines()
    ]
    assert rows and all(r["prompt_sha"] == prompt_sha(PONY) for r in rows)


@pytest.mark.req("REQ-DD-127")
def test_draw_skips_candidate_the_bound_model_cannot_receive(env):
    """An all-token prompt bound to recraft would poison the slot (the
    resume path re-raises forever); draw-time routing skips it with zero
    ledger writes, like an unroutable prompt."""
    bad = {"prompt": "score_9, BREAK", "source_file": "A"}
    good = {"prompt": "1girl, forest", "source_file": "B"}
    roster = {"recraft": steps.validate_roster()["recraft"]}
    row, bound = steps._route_candidate([bad, good], roster)
    assert (row, bound) == (good, "recraft")


@pytest.mark.req("REQ-DD-127")
def test_reroute_never_binds_a_model_that_cannot_receive_the_prompt(env, monkeypatch):
    allbad = "score_9, BREAK"
    (env / "corpus.jsonl").write_text(
        json.dumps(
            {
                "prompt": allbad,
                "source_file": "001",
                "content": {"sexual": "safe", "gore": "safe"},
            }
        )
        + "\n"
    )
    provider = Provider(
        refusing={
            "xai/grok-imagine-image-2",
            "black-forest-labs/flux-2-flex",
            "google/nano-banana-2",
            "google/nano-banana-2.1",
            "google/nano-banana-3",
        }
    )
    monkeypatch.setattr(steps, "generate_image", provider)
    out = steps.generate_step(
        allbad,
        "2026-11-29",
        model="grok",
        source_file="001",
        slot=0,
        runner=Runner(),
        out_path=str(env / "img.png"),
    )
    assert not any(slug.startswith("recraft") for slug, _ in provider.sent)
    assert out["model_name"] == "z-image"
    assert out["prompt_sent"] == allbad


@pytest.mark.req("REQ-DD-127")
def test_empty_filter_result_raises_before_any_provider_call(env, monkeypatch):
    provider = Provider()
    monkeypatch.setattr(steps, "generate_image", provider)
    with pytest.raises(PromptFilterError):
        steps.generate_step(
            "score_9, BREAK",
            "2026-11-29",
            model="recraft",
            source_file="001",
            slot=0,
            runner=Runner(),
            out_path=str(env / "img.png"),
        )
    assert provider.sent == []


# --- AC-11: which prompt each consumer carries -------------------------


class SubmitRecorder(Recorder):
    def post(self, url, **kwargs):
        if url.endswith("/submit"):
            self.submit_data = dict(kwargs["data"])
        return super().post(url, **kwargs)


@pytest.fixture
def pub_env(monkeypatch, tmp_path):
    for k in ("DA_CLIENT_ID", "DA_CLIENT_SECRET", "DA_REFRESH_TOKEN", "GH_PAT"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setattr(steps, "REPO_DIR", tmp_path)
    monkeypatch.setattr(steps, "LEDGER", tmp_path / "state" / "published.jsonl")
    (tmp_path / "state").mkdir()
    img = tmp_path / "img.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
    return tmp_path, str(img)


@pytest.mark.req("REQ-DD-128")
def test_description_shows_prompt_sent_ledger_and_md_keep_original(pub_env):
    tmp_path, img = pub_env
    rec = SubmitRecorder()
    steps.publish_step(
        POST,
        img,
        "2026-11-29",
        PONY,
        "001",
        "recraft-v4.1",
        runner=rec.run,
        session=rec,
        prompt_sent="1girl, forest",
    )
    comments = rec.submit_data["artist_comments"]
    assert comments.endswith("1girl, forest\n\u00a0\nModel: recraft-v4.1")
    assert "score_9" not in comments
    ledger = [
        json.loads(line)
        for line in (tmp_path / "state" / "published.jsonl").read_text().splitlines()
    ]
    assert ledger and all(r["prompt"] == PONY for r in ledger)
    assert f"- prompt: {PONY}" in (tmp_path / "posts" / "2026-11-29.md").read_text()


@pytest.mark.req("REQ-DD-128")
def test_graph_wires_prompt_sent_to_describe_and_publish():
    graph = yaml.safe_load((REPO / "graph.yaml").read_text())
    nodes = graph["nodes"]
    assert nodes["describe"]["args"]["prompt"] == (
        "{state.generated.result.prompt_sent}"
    )
    assert nodes["publish"]["args"]["prompt_sent"] == (
        "{state.generated.result.prompt_sent}"
    )
    assert nodes["publish"]["args"]["prompt"] == "{state.drawn.result.prompt}"
