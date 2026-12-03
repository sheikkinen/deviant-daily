"""Describe a picture for publish-file (brief 649, game-engine).

Runs the daily run's describe step and gate on one picture and renders the post text the same way
`tools.post` does. A dry run saves the text (never the picture) as describe.json and in the run
summary; a real run posts only typed text or the text of a named dry run, never a fresh generation.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from pathlib import Path

import requests

from tools import da_api
from tools.gate import evaluate_gate
from tools.post import render_artist_comments

DESCRIBE_FILE = "describe.json"
DESCRIBE_ARTIFACT = "publish-file-describe"
NO_INTENT = "Describe only what is visible; no generation prompt was supplied for this picture."
RUN_ID = re.compile(r"^\d{1,20}$")


class DescribeFileError(RuntimeError):
    """The description cannot be made or used; nothing was sent to DeviantArt."""


def picture_digest(data: bytes) -> str:
    """SHA-256 of the picture, so a saved description is only posted with the picture it was written for."""
    return hashlib.sha256(data).hexdigest()


def stricter_flags(mature_input: str, level_input: str, classes_input: list[str], seen: dict | None) -> dict:
    """Mature flags: the stricter of the typed inputs and the vision judgement.

    `mature_input` is "true", "false" or "auto" (no opinion); `seen` holds the vision (or saved) judgement
    as mature / mature_level / mature_classification. Mature if either side is; strict beats moderate;
    classifications are the union; `why` says which side decided, for the run log.
    """
    typed = mature_input == "true"
    judged = bool(seen and seen["mature"])
    if not (typed or judged):
        return {"mature": False, "mature_level": None, "mature_classification": [],
                "why": "neither input nor vision says mature"}
    levels = ([level_input] if typed and level_input else []) + ([seen["mature_level"]] if judged else [])
    level = "strict" if "strict" in levels else "moderate"
    classes = sorted(set(classes_input if typed else []) | set(seen["mature_classification"] if judged else []))
    if typed and judged:
        why = "stricter of input and vision"
    else:
        why = "input only" if typed else "vision only"
    return {"mature": True, "mature_level": level, "mature_classification": classes, "why": why}


def default_describer(image_path: str, prompt: str) -> dict:
    """The daily run's describe step; imported late because it needs the model libraries."""
    from tools.steps import describe_step
    return describe_step(image_path, prompt)


def describe_and_gate(path: Path, intent: str, describer=default_describer):
    """Describe the picture as the daily run does and apply the gate; a refusal raises and stops the run."""
    result = evaluate_gate(describer(str(path), intent.strip() or NO_INTENT))
    if not result.publish:
        raise DescribeFileError(f"gate: {result.reason}")
    return result.post


def build_report(post, intent: str, source: str, data: bytes, flags: dict) -> dict:
    """What a dry run saves: the rendered post text and flags, no picture."""
    return {
        "dry_run": True, "source": source, "intent": intent, "image_sha256": picture_digest(data),
        "title": post.title, "tags": post.tags, "confidence": post.confidence,
        "description": render_artist_comments(post, intent.strip(), ""),
        "mature": flags["mature"], "mature_level": flags["mature_level"],
        "mature_classification": flags["mature_classification"], "mature_why": flags["why"],
    }


def write_report(report: dict, env: dict) -> None:
    """describe.json into DESCRIBE_OUT_DIR (uploaded as an artifact) and a readable run summary."""
    out_dir = env.get("DESCRIBE_OUT_DIR")
    if out_dir:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        (Path(out_dir) / DESCRIBE_FILE).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        lines = ["## Generated post (dry run)", "", f"**Title:** {report['title']}", "",
                 f"**Tags:** {', '.join(report['tags'])}", "",
                 f"**Mature:** {report['mature']} / {report['mature_level']} / "
                 f"{', '.join(report['mature_classification'])} ({report['mature_why']})", "",
                 f"**Confidence:** {report['confidence']}", "", "**Description:**", "",
                 "```", report["description"], "```", ""]
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines))


def load_saved_report(run_id: str, repository: str, token: str, session=requests) -> dict:
    """describe.json saved by a named dry run of this repository; any other run or repository is refused."""
    if not RUN_ID.match(run_id):
        raise DescribeFileError("description_from_run must be a numeric run id")
    if not token or not repository:
        raise DescribeFileError("GITHUB_TOKEN and GITHUB_REPOSITORY are needed to read a dry run")
    api = f"https://api.github.com/repos/{repository}/actions"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", **da_api.UA}
    listing = session.get(f"{api}/runs/{run_id}/artifacts", headers=headers, timeout=60)
    if listing.status_code != 200:
        raise DescribeFileError(f"run {run_id}: artifact list failed: HTTP {listing.status_code}")
    found = [a for a in listing.json().get("artifacts", [])
             if a.get("name") == DESCRIBE_ARTIFACT and not a.get("expired")]
    if not found:
        raise DescribeFileError(f"run {run_id} saved no description (not a described dry run, or it expired)")
    first = session.get(f"{api}/artifacts/{found[0]['id']}/zip", headers=headers, timeout=60, allow_redirects=False)
    location = first.headers.get("Location") if first.status_code in (301, 302, 303, 307) else None
    if not location or not location.startswith("https://"):
        raise DescribeFileError(f"run {run_id}: artifact download did not redirect")
    blob = session.get(location, timeout=120, headers=da_api.UA)   # the token never goes to the storage host
    if blob.status_code != 200:
        raise DescribeFileError(f"run {run_id}: artifact download failed: HTTP {blob.status_code}")
    with zipfile.ZipFile(io.BytesIO(blob.content)) as archive:
        saved = json.loads(archive.read(DESCRIBE_FILE).decode("utf-8"))
    if saved.get("dry_run") is not True:
        raise DescribeFileError(f"run {run_id} was not a dry run")
    return saved
