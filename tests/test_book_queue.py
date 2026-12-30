"""Tests: the book queue's daily post (brief 983). No network: publisher and committer are fakes."""

import hashlib
from pathlib import Path

import pytest
import requests
import yaml

from tools import book_queue as bq
from tools import da_api

REPO = Path(__file__).parent.parent
ENV = {"GITHUB_REPOSITORY": "me/repo"}


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "data" / "b"
    folder.mkdir(parents=True)
    queue = [
        {
            "file": f"images/b/{n}.png",
            "sha256": n,
            "title": n,
            "tags": ["t"],
            "mature": n == "one",
        }
        for n in ("one", "two")
    ]
    (folder / "queue.yaml").write_text(yaml.safe_dump(queue), encoding="utf-8")
    (folder / "promo.txt").write_text("promo", encoding="utf-8")
    return tmp_path


def run(root, day, dry_run=False, publisher=None):
    calls, commits = [], []
    publisher = publisher or (
        lambda args, env: calls.append(args) or {"itemid": 1, "url": "u"}
    )
    said = bq.run_queue(
        "b",
        dry_run,
        ENV,
        day,
        root=root,
        publisher=publisher,
        committer=lambda path, message: commits.append(message),
    )
    return said, calls, commits


def statuses(root):
    return [line["status"] for line in bq.load_record(bq.record_path(root, "b"))]


@pytest.mark.req("REQ-DD-129")
def test_posts_in_order_then_stops(root):
    assert run(root, "d1")[1][0].source == "repo:me/repo:images/b/one.png@main"
    assert run(root, "d2")[1][0].title == "two"
    said, calls, _ = run(root, "d3")
    assert said == "nothing left to post" and not calls


@pytest.mark.req("REQ-DD-130")
def test_one_a_day(root):
    run(root, "d1")
    said, calls, _ = run(root, "d1")
    assert said == "already posted on d1" and not calls


@pytest.mark.req("REQ-DD-131")
def test_posting_line_is_committed_first(root):
    seen = []
    run(
        root,
        "d1",
        publisher=lambda args, env: (
            seen.append(statuses(root)) or {"itemid": 1, "url": "u"}
        ),
    )
    assert seen == [["posting"]] and statuses(root) == ["posting", "posted"]


@pytest.mark.req("REQ-DD-131")
def test_network_failure_is_never_sent_again(root):
    def timeout(args, env):
        raise requests.Timeout()

    with pytest.raises(requests.Timeout):
        run(root, "d1", publisher=timeout)
    assert run(root, "d2")[1][0].title == "two"


@pytest.mark.req("REQ-DD-131")
def test_refusal_is_retried_three_times(root):
    def refuse(args, env):
        raise da_api.DAApiError("no")

    for day in ("d1", "d2", "d3"):
        with pytest.raises(da_api.DAApiError):
            run(root, day, publisher=refuse)
    assert run(root, "d4")[1][0].title == "two"


@pytest.mark.req("REQ-DD-132")
def test_dry_run_writes_nothing(root):
    said, calls, commits = run(root, "d1", dry_run=True)
    assert (
        said.startswith("dry run ok")
        and calls[0].dry_run == "true"
        and not commits
        and not statuses(root)
    )


@pytest.mark.req("REQ-DD-133")
def test_shipped_queue_matches_its_pictures():
    queue = yaml.safe_load(
        bq.queue_path(REPO, "cryptozoology").read_text(encoding="utf-8")
    )
    for entry in queue:
        assert (
            hashlib.sha256((REPO / entry["file"]).read_bytes()).hexdigest()
            == entry["sha256"]
        )
        assert len(entry["title"]) <= 50
    flow = yaml.safe_load(
        (REPO / ".github" / "workflows" / "book-daily.yml").read_text(encoding="utf-8")
    )
    assert flow["concurrency"] == {
        "group": "daily-publish",
        "cancel-in-progress": False,
    }


@pytest.mark.req("REQ-DD-134")
def test_add_appends_and_refuses(root, tmp_path):
    picture = tmp_path / "three.png"
    picture.write_bytes(b"new")
    bq.add_picture("b", picture, "Three", True, root=root)
    assert yaml.safe_load(bq.queue_path(root, "b").read_text())[-1]["title"] == "Three"
    with pytest.raises(ValueError):
        bq.add_picture("b", picture, "Again", True, root=root)
    with pytest.raises(ValueError):
        bq.add_picture("b", picture, "x" * 51, True, root=root)
