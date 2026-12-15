"""Tests: the publish-file script and workflow (brief 636). No network: every call goes to a fake."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tools import publish_file as pf

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
WF = Path(__file__).parent.parent / ".github" / "workflows"
SECRETS = {
    "DA_CLIENT_ID": "cid-AAA", "DA_CLIENT_SECRET": "csec-BBB", "DA_REFRESH_TOKEN": "rt-old-CCC",
    "GH_PAT": "pat-DDD", "MEDIA_REPO_TOKEN": "media-EEE",
}


class Reply:
    def __init__(self, status=200, content=b"", payload=None):
        self.status_code, self.content, self._payload = status, content, payload or {}

    def json(self):
        return self._payload


class FakeSession:
    """Records every call; answers like DeviantArt and GitHub."""

    def __init__(self, picture=PNG, fetch_status=200):
        self.calls, self.picture, self.fetch_status = [], picture, fetch_status

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return Reply(self.fetch_status, self.picture)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if url.endswith("/oauth2/token"):
            return Reply(payload={"access_token": "acc", "refresh_token": "new"})
        if url.endswith("/placebo"):
            return Reply(payload={"status": "success"})
        if url.endswith("/stash/submit"):
            return Reply(payload={"itemid": 42})
        if url.endswith("/stash/publish"):
            return Reply(payload={"status": "success", "url": "https://da/x"})
        raise AssertionError(url)


def args(**over):
    base = {"source": "repo:me/private:pics/a.png@main", "title": "T", "description": "D", "tags": "a,b",
            "mature": "true", "mature_level": "moderate", "mature_classification": "nudity,gore", "dry_run": "true"}
    base.update(over)
    return SimpleNamespace(**base)


def run(session, **over):
    ran = []
    result = pf.publish_file(args(**over), SECRETS, session=session,
                             runner=lambda *a, **k: ran.append(k.get("input")) or SimpleNamespace(returncode=0))
    return result, ran


def urls(session, verb):
    return [u for v, u, _ in session.calls if v == verb]


def test_dry_run_uploads_but_does_not_publish():
    session = FakeSession()
    result, _ = run(session)
    assert result == {"dry_run": True, "itemid": 42, "published": False}
    assert any(u.endswith("/stash/submit") for u in urls(session, "POST"))
    assert not any(u.endswith("/stash/publish") for u in urls(session, "POST"))


def test_real_run_publishes_with_mature_flags_from_inputs():
    session = FakeSession()
    result, _ = run(session, dry_run="false")
    assert result["published"] and result["url"] == "https://da/x"
    publish = next(k for v, u, k in session.calls if u.endswith("/stash/publish"))
    data = publish["data"]
    assert ("allow_comments", "false") in data
    assert ("is_mature", "true") in data and ("mature_level", "moderate") in data
    assert ("mature_classification[]", "nudity") in data and ("mature_classification[]", "gore") in data
    assert ("is_ai_generated", "true") in data and ("noai", "true") in data


def test_rotated_token_is_persisted_before_the_placebo_and_the_upload():
    events = []

    class Ordered(FakeSession):
        def post(self, url, **kwargs):
            events.append(url.rsplit("/", 1)[-1])
            return super().post(url, **kwargs)

    pf.publish_file(args(), SECRETS, session=Ordered(),
                    runner=lambda *a, **k: events.append("persist") or SimpleNamespace(returncode=0))
    assert events == ["token", "persist", "placebo", "submit"]


def test_a_failed_persist_stops_the_run_before_any_upload():
    session = FakeSession()
    with pytest.raises(pf.da_api.TokenPersistError):
        pf.publish_file(args(), SECRETS, session=session, runner=lambda *a, **k: SimpleNamespace(returncode=1))
    assert not any(u.endswith(("/placebo", "/stash/submit", "/stash/publish")) for u in urls(session, "POST"))


def test_repo_source_is_read_with_the_media_token_and_never_committed():
    session = FakeSession()
    run(session)
    _, url, kwargs = session.calls[0]
    assert url == "https://api.github.com/repos/me/private/contents/pics/a.png"
    assert kwargs["headers"]["Authorization"] == "Bearer media-EEE" and kwargs["params"] == {"ref": "main"}


@pytest.mark.parametrize("source", ["file:///etc/passwd", "http://insecure/x.png", "ftp://x", "pics/a.png"])
def test_other_sources_are_refused_before_any_call(source):
    session = FakeSession()
    with pytest.raises(pf.PublishFileError):
        run(session, source=source)
    assert not session.calls


def test_public_url_source_is_allowed_for_a_harmless_dry_run():
    session = FakeSession()
    result, _ = run(session, source="https://example.org/test.png")
    assert result["published"] is False and session.calls[0][1] == "https://example.org/test.png"


@pytest.mark.parametrize("over", [
    {"mature_level": ""}, {"mature_level": "extreme"}, {"mature_classification": ""},
    {"mature_classification": "nudity,bogus"}, {"mature": "maybe"}, {"dry_run": "yes"},
])
def test_bad_inputs_stop_before_any_network_call(over):
    session = FakeSession()
    with pytest.raises(pf.PublishFileError):
        run(session, **over)
    assert not session.calls


def test_not_mature_needs_no_level():
    result, _ = run(FakeSession(), mature="false", mature_level="", mature_classification="")
    assert result["itemid"] == 42


def test_non_image_bytes_are_refused():
    with pytest.raises(ValueError):
        run(FakeSession(picture=b"<html>not a picture</html>" * 3))


def test_failed_fetch_and_missing_token_are_refused():
    with pytest.raises(pf.PublishFileError):
        run(FakeSession(fetch_status=404))
    with pytest.raises(pf.PublishFileError):
        pf.fetch_picture("repo:me/private:a.png", "", session=FakeSession())


def test_missing_secret_is_named_not_leaked():
    env = {k: v for k, v in SECRETS.items() if k != "GH_PAT"}
    with pytest.raises(pf.PublishFileError) as error:
        pf.publish_file(args(), env, session=FakeSession())
    assert "GH_PAT" in str(error.value)
    assert all(value not in str(error.value) for value in ("cid-AAA", "csec-BBB", "rt-old-CCC", "pat-DDD", "media-EEE"))


def test_picture_file_is_removed_after_the_run(tmp_path):
    pf.publish_file(args(), SECRETS, session=FakeSession(), workdir=tmp_path,
                    runner=lambda *a, **k: SimpleNamespace(returncode=0))
    assert list(tmp_path.iterdir()) == []


def load(name):
    return yaml.safe_load((WF / name).read_text())


def test_workflow_joins_the_daily_publish_concurrency_group():
    wf = load("publish-file.yml")
    assert wf["concurrency"] == {"group": "daily-publish", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "read", "actions": "read"}, "no commit: the picture never lands in history"


def test_workflow_inputs_default_to_a_dry_run_and_carry_the_mature_flags():
    wf = load("publish-file.yml")
    inputs = (wf.get("on") or wf.get(True))["workflow_dispatch"]["inputs"]
    assert inputs["dry_run"]["default"] == "true"
    assert {"source", "title", "description", "tags", "mature", "mature_level", "mature_classification",
            "dry_run", "describe", "intent", "description_from_run"} == set(inputs)
    assert inputs["mature_level"]["options"] == ["moderate", "strict"]


def test_workflow_uploads_only_the_text_artifact_never_the_picture():
    text = (WF / "publish-file.yml").read_text()
    assert text.count("upload-artifact") == 1
    assert "path: ${{ runner.temp }}/describe-out/describe.json" in text


@pytest.mark.parametrize("source", [
    "repo:me/private:../../other/contents/x.png", "repo:me/private:pics/../a.png", "repo:me/private:a.png?ref=x",
    "repo:me/private:a.png#frag", "repo:me/private:a b.png", "repo:me/private:a.png@../main",
    "repo:me/private:/abs.png", "repo:me/..:a.png",
])
def test_repo_sources_with_dot_segments_or_odd_characters_are_refused(source):
    session = FakeSession()
    with pytest.raises(pf.PublishFileError):
        run(session, source=source)
    assert not session.calls


def test_url_source_is_refused_on_a_real_run_and_never_follows_redirects():
    session = FakeSession()
    with pytest.raises(pf.PublishFileError):
        run(session, source="https://example.org/test.png", dry_run="false")
    assert not session.calls
    run(session, source="https://example.org/test.png")
    assert session.calls[0][2]["allow_redirects"] is False


def test_not_mature_with_a_classification_is_refused_but_the_default_level_is_ignored():
    with pytest.raises(pf.PublishFileError):
        run(FakeSession(), mature="false", mature_level="", mature_classification="gore")
    session = FakeSession()
    result, _ = run(session, mature="false", mature_level="moderate", mature_classification="", dry_run="false")
    publish = next(k for v, x, k in session.calls if x.endswith("/stash/publish"))
    assert result["published"] and ("is_mature", "false") in publish["data"]
    assert not any(key == "mature_level" for key, _ in publish["data"])


def test_values_starting_with_a_dash_are_read_as_values_not_options(capsys):
    session = FakeSession()
    code = pf.main(["--source=repo:me/private:a.png", "--title=-x", "--description=- notes", "--tags=a",
                    "--mature=true", "--mature-level=moderate", "--mature-classification=gore", "--dry-run=true", "--describe=false"],
                   env=SECRETS, session=session, runner=lambda *a, **k: SimpleNamespace(returncode=0))
    assert code == 0 and "itemid" in capsys.readouterr().out


def test_a_network_error_is_a_clean_failure_not_a_traceback(capsys):
    import requests

    class Down(FakeSession):
        def get(self, url, **kwargs):
            raise requests.ConnectionError("no route")

    code = pf.main(["--source=repo:me/private:a.png", "--title=T", "--mature-level=moderate",
                    "--mature-classification=gore"], env=SECRETS, session=Down())
    assert code == 1 and "ConnectionError" in capsys.readouterr().err


def test_workflow_installs_what_da_api_imports_like_the_daily_pipeline():
    """da_api imports tools.vision (langchain via yamlgraph): the first dry run failed without it."""
    def install(name):
        steps = next(iter(load(name)["jobs"].values()))["steps"]
        return next(s["run"] for s in steps if "pip install" in s.get("run", ""))

    assert install("publish-file.yml") == install("_pipeline.yml")


def test_media_token_falls_back_to_the_built_in_token_for_pictures_in_this_repo():
    """images/ in this repo is readable with the run's own read-only token; a secret overrides it."""
    steps = next(iter(load("publish-file.yml")["jobs"].values()))["steps"]
    env = next(s["env"] for s in steps if "publish_file" in s.get("run", ""))
    assert env["MEDIA_REPO_TOKEN"] == "${{ secrets.MEDIA_REPO_TOKEN || github.token }}"
