"""Tests: publish-file describes the picture (brief 649). No network: the vision call and every HTTP call are fakes."""

import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_publish_file import PNG, SECRETS, FakeSession, Reply, urls
from tools import describe_file as df
from tools import publish_file as pf
from tools.post import render_artist_comments

RAW = {"title": "Wings Over the Maze", "paragraphs": ["One.", "Two. Be Art. Be Unique."], "quote": "Hold the line.",
       "tags": ["angel", "minotaur", "myth", "dark_fantasy", "wings", "labyrinth", "fight", "epic"],
       "confidence": "high", "mature": True, "mature_level": "moderate", "mature_classification": ["gore"]}
SEEN = {"mature": True, "mature_level": "moderate", "mature_classification": ["gore"]}


def raw(**over):
    return {**RAW, **over}


def describer_for(payload, seen=None):
    def describer(path, prompt):
        if seen is not None:
            seen.append((path, prompt))
        return payload
    return describer


def args(**over):
    base = {"source": "repo:me/private:pics/a.png@main", "title": "", "description": "", "tags": "",
            "mature": "auto", "mature_level": "moderate", "mature_classification": "", "dry_run": "true",
            "describe": "true", "intent": "the angel and minotaur", "description_from_run": ""}
    base.update(over)
    return SimpleNamespace(**base)


def go(session=None, env=None, describer=None, **over):
    session = session or FakeSession()
    out = pf.publish_file(args(**over), {**SECRETS, **(env or {})}, session=session,
                          runner=lambda *a, **k: SimpleNamespace(returncode=0), describer=describer or describer_for(RAW))
    return out, session


def submitted(session):
    return dict(next(k for v, u, k in session.calls if u.endswith("/stash/submit"))["data"])


def published(session):
    return next(k for v, u, k in session.calls if u.endswith("/stash/publish"))["data"]


def test_dry_run_describes_the_picture_and_uploads_the_generated_text(tmp_path):
    seen = []
    out, session = go(describer=describer_for(RAW, seen), env={"DESCRIBE_OUT_DIR": str(tmp_path)})
    assert out["published"] is False
    sent = submitted(session)
    assert sent["title"] == "Wings Over the Maze"
    assert "Be Art. Be Unique." in sent["artist_comments"] and "Hold the line." in sent["artist_comments"]
    assert seen[0][1] == "the angel and minotaur", "intent stands in for the generation prompt"
    assert not any(u.endswith("/stash/publish") for u in urls(session, "POST"))


def test_dry_run_writes_the_text_to_the_summary_and_a_json_without_the_picture(tmp_path):
    summary = tmp_path / "summary.md"
    go(env={"DESCRIBE_OUT_DIR": str(tmp_path), "GITHUB_STEP_SUMMARY": str(summary)})
    text = (tmp_path / "describe.json").read_text(encoding="utf-8")
    saved = json.loads(text)
    assert saved["title"] == "Wings Over the Maze" and saved["image_sha256"] == df.picture_digest(PNG)
    assert saved["mature"] is True and saved["dry_run"] is True
    assert "Wings Over the Maze" in summary.read_text(encoding="utf-8")
    assert PNG.hex() not in text


def test_description_is_rendered_as_the_daily_run_renders_it():
    _, session = go()
    post = df.evaluate_gate(RAW).post
    assert submitted(session)["artist_comments"] == render_artist_comments(post, "the angel and minotaur", "")


def test_without_intent_the_describer_gets_a_neutral_prompt_and_the_post_has_no_prompt_block():
    seen = []
    _, session = go(describer=describer_for(RAW, seen), intent="")
    comments = submitted(session)["artist_comments"]
    assert seen[0][1] == df.NO_INTENT
    assert "Model:" not in comments and "─" not in comments


def test_typed_text_with_auto_mature_is_refused_because_nothing_judged_the_picture():
    called = []
    for dry in ("true", "false"):
        with pytest.raises(pf.PublishFileError, match="state mature"):
            go(dry_run=dry, title="T", tags="a", description="D", describer=describer_for(RAW, called))
    assert not called, "typed text makes no vision call"


def test_typed_title_tags_and_description_win():
    _, session = go(title="My Title", tags="x,y", description="my words", mature="false")
    sent = submitted(session)
    assert sent["title"] == "My Title" and sent["artist_comments"] == "my words"


@pytest.mark.parametrize("typed, level, vision, expect", [
    ("true", "strict", raw(mature_level="moderate"), ("strict", ["gore"])),
    ("true", "moderate", raw(mature_level="strict"), ("strict", ["gore"])),
    ("auto", "moderate", raw(), ("moderate", ["gore"])),
    ("false", "moderate", raw(mature_level="strict"), ("strict", ["gore"])),
    ("true", "moderate", raw(mature=False, mature_level=None, mature_classification=[]), ("moderate", [])),
])
def test_mature_flags_are_the_stricter_of_input_and_vision(typed, level, vision, expect):
    seen = {k: vision[k] for k in SEEN}
    flags = df.stricter_flags(typed, level, [], seen)
    assert flags["mature"] and (flags["mature_level"], flags["mature_classification"]) == expect


def test_neither_side_mature_means_not_mature():
    flags = df.stricter_flags("auto", "moderate", [], {"mature": False, "mature_level": None, "mature_classification": []})
    assert (flags["mature"], flags["mature_level"], flags["mature_classification"]) == (False, None, [])


def test_input_classifications_join_the_vision_ones():
    flags = df.stricter_flags("true", "moderate", ["nudity"], SEEN)
    assert flags["mature_classification"] == ["gore", "nudity"]


def test_a_gate_refusal_stops_the_run_before_the_token_is_rotated():
    session = FakeSession()
    with pytest.raises(df.DescribeFileError, match="confidence: low"):
        go(session=session, describer=describer_for(raw(confidence="low")))
    assert not any(u.endswith("/oauth2/token") for u in urls(session, "POST"))


def test_an_unusable_description_stops_the_run():
    with pytest.raises(df.DescribeFileError, match="gate"):
        go(describer=describer_for({"valid": False, "reason": "schema: bad", "field": "tags"}))


def test_a_real_run_never_generates_a_description():
    called = []
    with pytest.raises(pf.PublishFileError, match="never a fresh generation"):
        go(dry_run="false", describer=describer_for(RAW, called))
    assert not called


def test_a_real_run_posts_typed_text_with_the_typed_flags():
    called = []
    out, session = go(dry_run="false", title="T", description="D", tags="a,b", mature="true",
                      mature_classification="nudity", describer=describer_for(RAW, called))
    assert out["published"] and not called
    assert ("mature_classification[]", "nudity") in published(session)
    assert ("mature_level", "moderate") in published(session)


def saved_report(**over):
    return {"dry_run": True, "title": "Saved Title", "description": "saved words", "tags": ["s1", "s2"],
            "mature": True, "mature_level": "moderate", "mature_classification": ["gore"],
            "image_sha256": df.picture_digest(PNG), **over}


class RunSession(FakeSession):
    """Also answers the artifact list, the redirecting zip endpoint and the storage download."""

    def __init__(self, report, artifacts=None):
        super().__init__()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("describe.json", json.dumps(report))
        self.zip = buffer.getvalue()
        self.artifacts = [{"id": 7, "name": "publish-file-describe", "expired": False}] if artifacts is None else artifacts

    def get(self, url, **kwargs):
        if "/actions/runs/" in url:
            self.calls.append(("GET", url, kwargs))
            return Reply(200, payload={"artifacts": self.artifacts})
        if url.endswith("/actions/artifacts/7/zip"):
            self.calls.append(("GET", url, kwargs))
            return SimpleNamespace(status_code=302, headers={"Location": "https://blob.example/zip"}, content=b"")
        if url == "https://blob.example/zip":
            self.calls.append(("GET", url, kwargs))
            return Reply(200, self.zip)
        return super().get(url, **kwargs)


REAL = {"GITHUB_TOKEN": "ghs-FFF", "GITHUB_REPOSITORY": "sheikkinen/deviant-daily"}


def test_a_real_run_posts_the_named_dry_runs_text():
    session = RunSession(saved_report())
    out, _ = go(session=session, env=REAL, dry_run="false", description_from_run="123456")
    assert out["published"]
    sent = submitted(session)
    assert (sent["title"], sent["artist_comments"]) == ("Saved Title", "saved words")
    assert ("mature_classification[]", "gore") in published(session)


def test_the_token_goes_to_the_api_and_never_to_the_storage_host():
    session = RunSession(saved_report())
    go(session=session, env=REAL, dry_run="false", description_from_run="123456")
    storage = [k for _, u, k in session.calls if u.startswith("https://blob.example")]
    assert storage and all("Authorization" not in k["headers"] for k in storage)


def test_typed_title_beats_the_saved_one_and_flags_stay_the_stricter():
    session = RunSession(saved_report())
    go(session=session, env=REAL, dry_run="false", description_from_run="123456", title="Mine",
       mature="true", mature_level="strict")
    assert submitted(session)["title"] == "Mine" and ("mature_level", "strict") in published(session)


def test_a_saved_text_for_another_picture_is_refused_before_the_token_is_rotated():
    session = RunSession(saved_report(image_sha256="0" * 64))
    with pytest.raises(pf.PublishFileError, match="different picture"):
        go(session=session, env=REAL, dry_run="false", description_from_run="123456")
    assert not any(u.endswith("/oauth2/token") for u in urls(session, "POST"))


@pytest.mark.parametrize("run_id", ["abc", "12/../34", "1 2", "x"])
def test_run_ids_must_be_numeric(run_id):
    with pytest.raises(df.DescribeFileError):
        df.load_saved_report(run_id, "me/r", "tok", FakeSession())


def test_a_run_without_the_text_artifact_or_with_an_expired_one_is_refused():
    for artifacts in ([], [{"id": 7, "name": "publish-file-describe", "expired": True}],
                      [{"id": 7, "name": "something-else", "expired": False}]):
        with pytest.raises(df.DescribeFileError, match="saved no description"):
            df.load_saved_report("1", "me/r", "tok", RunSession(saved_report(), artifacts=artifacts))


def test_a_saved_report_that_is_not_a_dry_run_is_refused():
    with pytest.raises(df.DescribeFileError, match="not a dry run"):
        df.load_saved_report("1", "me/r", "tok", RunSession(saved_report(dry_run=False)))


def test_text_and_description_from_run_together_are_refused():
    with pytest.raises(pf.PublishFileError, match="not both"):
        go(env=REAL, session=RunSession(saved_report()), description="x", description_from_run="1")


def test_describe_false_keeps_the_old_behaviour():
    called = []
    out, session = go(describe="false", title="T", description="D", tags="a", mature="true",
                      mature_classification="nudity", describer=describer_for(RAW, called))
    assert out["itemid"] == 42 and not called
    assert submitted(session)["title"] == "T"
    with pytest.raises(pf.PublishFileError, match="title is required"):
        go(describe="false", mature="false")


def test_workflow_passes_the_new_inputs_and_the_key_and_saves_text_only_on_a_described_dry_run():
    text = (Path(__file__).parent.parent / ".github" / "workflows" / "publish-file.yml").read_text()
    for needle in ("--describe=", "--intent=", "--description-from-run=", "ANTHROPIC_API_KEY", "GITHUB_TOKEN",
                   "inputs.dry_run == 'true' && inputs.describe == 'true'"):
        assert needle in text


def test_the_daily_post_rendering_is_unchanged():
    post = df.evaluate_gate(RAW).post
    text = render_artist_comments(post, "a prompt", "flux")
    assert text.endswith("a prompt\n \nModel: flux")
