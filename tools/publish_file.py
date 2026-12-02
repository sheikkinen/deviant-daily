"""Publish ONE ready-made picture to DeviantArt (brief 636, game-engine).

The picture never lives in this public repo: it is fetched at run time from a private source and
posted straight to sta.sh, then published. Mature flags come from the inputs, not from the gate; the
AI flags stay as `da_api` sets them on every call. `dry_run` (the default) stops before the final
publish call: the token rotation, the placebo and the sta.sh upload all run, so the fetch, the inputs
and the call shape are proven without a public post.

    python -m tools.publish_file --source "repo:OWNER/REPO:path/pic.png@main" --title T \
        --description D --tags a,b --mature true --mature-level moderate \
        --mature-classification nudity,gore --dry-run true

Sources: `repo:OWNER/REPO:PATH[@REF]` (private repository, read with MEDIA_REPO_TOKEN; plain names only, no
dot segments) or `https://...` (a public picture, dry runs only, for a harmless test image). Secrets are read from the environment and
never printed.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import requests

from tools import da_api
from tools.vision import detect_media_type

MAX_BYTES = 30 * 1024 * 1024
REPO_SOURCE = re.compile(r"^repo:([\w.-]+/[\w.-]+):([\w.-]+(?:/[\w.-]+)*)(?:@([\w][\w./-]*))?$")
MATURE_LEVELS = {"moderate", "strict"}
MATURE_CLASSES = {"nudity", "sexual", "gore", "violence", "ideology"}
SECRETS = ("DA_CLIENT_ID", "DA_CLIENT_SECRET", "DA_REFRESH_TOKEN", "GH_PAT")
SUFFIXES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}


class PublishFileError(RuntimeError):
    """The inputs or the fetched picture are not acceptable; nothing was sent to DeviantArt."""


def parse_bool(text: str) -> bool:
    """`true`/`false` (any case) to a bool; anything else is an error, never a silent default."""
    value = text.strip().lower()
    if value not in {"true", "false"}:
        raise PublishFileError(f"expected true or false, got {text!r}")
    return value == "true"


def parse_list(text: str) -> list[str]:
    """A comma list without blanks."""
    return [item.strip() for item in text.split(",") if item.strip()]


def parse_source(source: str) -> tuple[str, dict]:
    """('repo', {...}) or ('url', {...}) for a --source value; anything else is an error."""
    match = REPO_SOURCE.match(source)
    if match:
        repo, path, ref = match.groups()
        segments = path.split("/") + repo.split("/") + (ref or "main").split("/")
        if any(part in {".", ".."} or ".." in part for part in segments):
            raise PublishFileError("source path, repository and ref must not contain dot segments")
        return "repo", {"repo": repo, "path": path, "ref": ref or "main"}
    if source.startswith("https://"):
        return "url", {"url": source}
    raise PublishFileError("source must be repo:OWNER/REPO:PATH[@REF] or an https:// URL")


def check_mature(mature: bool, level: str | None, classes: list[str]) -> None:
    """A mature post needs a level and known classifications; a non-mature one gives no classification.

    The workflow's level input always has a value, so a level is ignored (never sent) when mature is false.
    """
    if not mature:
        if classes:
            raise PublishFileError("mature is false but a mature classification was given")
        return
    if level not in MATURE_LEVELS:
        raise PublishFileError(f"mature_level must be one of {sorted(MATURE_LEVELS)}")
    unknown = [c for c in classes if c not in MATURE_CLASSES]
    if unknown or not classes:
        raise PublishFileError(f"mature_classification must be a non-empty subset of {sorted(MATURE_CLASSES)}")


def fetch_picture(source: str, token: str, session=requests, allow_url: bool = False) -> bytes:
    """The picture's bytes from the private repository or (dry runs only) a public URL; never logs the token."""
    kind, parts = parse_source(source)
    if kind == "url" and not allow_url:
        raise PublishFileError("an https URL source is only allowed with dry_run true")
    if kind == "repo":
        if not token:
            raise PublishFileError("MEDIA_REPO_TOKEN is not set")
        url = f"https://api.github.com/repos/{parts['repo']}/contents/{parts['path']}"
        reply = session.get(url, params={"ref": parts["ref"]}, timeout=120, allow_redirects=False, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github.raw+json",
            "User-Agent": da_api.UA["User-Agent"]})
    else:
        reply = session.get(parts["url"], timeout=120, allow_redirects=False, headers=da_api.UA)
    if reply.status_code != 200:
        raise PublishFileError(f"fetch failed: HTTP {reply.status_code}")
    data = reply.content
    if not data or len(data) > MAX_BYTES:
        raise PublishFileError("picture is empty or over the size limit")
    detect_media_type(data[:16])   # raises ValueError on anything but png, jpeg, webp
    return data


def publish_file(args, env: dict, session=requests, runner=subprocess.run, workdir: Path | None = None) -> dict:
    """Fetch, rotate the token, upload to sta.sh and (unless dry_run) publish; returns a small result dict."""
    mature = parse_bool(args.mature)
    classes = parse_list(args.mature_classification)
    check_mature(mature, args.mature_level or None, classes)
    dry_run = parse_bool(args.dry_run)
    missing = [k for k in SECRETS if not env.get(k)]
    if missing:
        raise PublishFileError(f"missing secrets: {missing}")
    data = fetch_picture(args.source, env.get("MEDIA_REPO_TOKEN", ""), session=session, allow_url=dry_run)
    folder = Path(workdir or tempfile.mkdtemp(prefix="publish-file-"))
    path = folder / f"picture{SUFFIXES[detect_media_type(data[:16])]}"
    path.write_bytes(data)
    try:
        tok = da_api.refresh_token(env["DA_CLIENT_ID"], env["DA_CLIENT_SECRET"], env["DA_REFRESH_TOKEN"], session=session)
        da_api.persist_refresh_secret(tok["refresh_token"], env.get("GITHUB_REPOSITORY", "sheikkinen/deviant-daily"),
                                      env["GH_PAT"], runner=runner)
        access = tok["access_token"]
        da_api.placebo(access, session=session)
        itemid = da_api.stash_submit(access, path, args.title, args.description, parse_list(args.tags), session=session)
        if dry_run:
            return {"dry_run": True, "itemid": itemid, "published": False}
        result = da_api.stash_publish(access, itemid, mature, (args.mature_level or None) if mature else None,
                                      classes, session=session)
        return {"dry_run": False, "itemid": itemid, "published": True, "url": result.get("url")}
    finally:
        path.unlink(missing_ok=True)   # the picture is not kept on the runner


def build_parser() -> argparse.ArgumentParser:
    """The command line (every input arrives as a string from workflow_dispatch)."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--description", default="")
    parser.add_argument("--tags", default="")
    parser.add_argument("--mature", default="true")
    parser.add_argument("--mature-level", dest="mature_level", default="")
    parser.add_argument("--mature-classification", dest="mature_classification", default="")
    parser.add_argument("--dry-run", dest="dry_run", default="true")
    return parser


def main(argv=None, env=None, **kwargs) -> int:
    """Run once; prints only the result (itemid, url), never a secret."""
    args = build_parser().parse_args(argv)
    try:
        result = publish_file(args, dict(os.environ if env is None else env), **kwargs)
    except (PublishFileError, ValueError, requests.RequestException, da_api.DAApiError,
            da_api.TokenPersistError) as error:
        print(f"publish_file: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(f"publish_file: {result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
