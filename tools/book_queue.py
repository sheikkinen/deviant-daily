"""Post the next picture of a book's queue to DeviantArt, at most one a day (brief 983, game-engine).

    python -m tools.book_queue --book cryptozoology --dry-run true
    python -m tools.book_queue --book cryptozoology --add new.png --title "..." --mature true

`data/<book>/queue.yaml` is the ordered list of pictures, `data/<book>/promo.txt` the text every post carries,
`state/<book>-posted.jsonl` the record. A "posting" line is committed before the DeviantArt calls, so a run that
dies half-way skips that picture instead of posting it twice. `--add` queues a picture added to the book later
(commit the result by pull request).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import requests
import yaml

from tools import da_api, describe_file, publish_file

ROOT = Path(__file__).resolve().parent.parent
TAKEN = {"posted", "posting"}
MAX_FAILURES = 3
BASE_TAGS = ["cryptozoology", "anatomy", "bestiary", "mythology", "mythicalcreatures"]
ERRORS = (
    publish_file.PublishFileError,
    describe_file.DescribeFileError,
    ValueError,
    requests.RequestException,
    da_api.DAApiError,
    da_api.TokenPersistError,
)


def queue_path(root: Path, book: str) -> Path:
    """Where a book's ordered picture list lives."""
    return root / "data" / book / "queue.yaml"


def record_path(root: Path, book: str) -> Path:
    """Where a book's posted-record lives."""
    return root / "state" / f"{book}-posted.jsonl"


def load_record(path: Path) -> list[dict]:
    """The record's lines, oldest first; an absent file is an empty record."""
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def latest_by_picture(record: list[dict]) -> dict[str, dict]:
    """The newest record line of each picture, keyed by its sha256."""
    return {line["sha256"]: line for line in record}


def next_entry(queue: list[dict], record: list[dict]) -> dict | None:
    """The first queued picture not yet posted and not failed too often; None when nothing is left."""
    latest = latest_by_picture(record)
    for entry in queue:
        failures = sum(
            1
            for line in record
            if line["sha256"] == entry["sha256"] and line["status"] == "failed"
        )
        if (
            latest.get(entry["sha256"], {}).get("status") not in TAKEN
            and failures < MAX_FAILURES
        ):
            return entry
    return None


def posted_on(record: list[dict], day: str) -> bool:
    """True when this job already posted (or began to post) a picture on that UTC day."""
    return any(
        line["status"] in TAKEN and line.get("date") == day
        for line in latest_by_picture(record).values()
    )


def build_args(
    entry: dict, promo: str, repository: str, dry_run: bool
) -> SimpleNamespace:
    """publish_file's inputs for one queued picture: typed text only, no vision call."""
    mature = bool(entry["mature"])
    return SimpleNamespace(
        source=f"repo:{repository}:{entry['file']}@main",
        title=entry["title"],
        description=promo,
        tags=",".join(entry["tags"]),
        mature="true" if mature else "false",
        mature_level="moderate",
        mature_classification="nudity" if mature else "",
        dry_run="true" if dry_run else "false",
        describe="false",
        intent="",
        description_from_run="",
    )


def commit_record(path: Path, message: str, runner=subprocess.run) -> None:
    """Commit and push the record file; any git failure stops the run."""
    for command in (
        ["git", "add", str(path)],
        ["git", "commit", "-m", message],
        ["git", "pull", "--rebase"],
        ["git", "push"],
    ):
        runner(command, check=True)


def note(path: Path, entry: dict, status: str, day: str, **extra) -> None:
    """Append one line about one picture to the record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "sha256": entry["sha256"],
        "file": entry["file"],
        "status": status,
        "date": day,
        **extra,
    }
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(line, ensure_ascii=False) + "\n")


def run_queue(
    book: str,
    dry_run: bool,
    env: dict,
    day: str,
    root: Path = ROOT,
    publisher=publish_file.publish_file,
    committer=commit_record,
) -> str:
    """Post (or dry-run) the next picture; returns one line saying what happened."""
    queue = yaml.safe_load(queue_path(root, book).read_text(encoding="utf-8"))
    path = record_path(root, book)
    record = load_record(path)
    entry = next_entry(queue, record)
    if entry is None:
        return "nothing left to post"
    if not dry_run and posted_on(record, day):
        return f"already posted on {day}"
    promo = (root / "data" / book / "promo.txt").read_text(encoding="utf-8")
    args = build_args(entry, promo, env["GITHUB_REPOSITORY"], dry_run)
    print(
        f"book_queue: {entry['file']} | {args.title} | {args.tags} | mature={args.mature}\n{promo}"
    )
    if dry_run:
        result = publisher(args, env)
        return f"dry run ok: {entry['file']} itemid {result['itemid']}"
    note(path, entry, "posting", day)
    committer(path, f"{book}: posting {entry['file']}")
    try:
        result = publisher(args, env)
    except requests.RequestException:
        raise  # the post may have gone out: the "posting" line keeps it from being sent again
    except ERRORS as error:
        note(path, entry, "failed", day, error=type(error).__name__)
        committer(path, f"{book}: failed {entry['file']}")
        raise
    note(path, entry, "posted", day, url=result.get("url"))
    committer(path, f"{book}: posted {entry['file']}")
    left = sum(
        1
        for item in queue
        if item["sha256"] not in latest_by_picture(load_record(path))
    )
    return f"posted {entry['file']}: {result.get('url')} ({left} not yet posted)"


def add_picture(
    book: str, source: Path, title: str, mature: bool, root: Path = ROOT
) -> dict:
    """Copy a new picture into the repository and put it at the end of the book's queue."""
    if not 0 < len(title) <= 50:
        raise ValueError("title must be 1 to 50 characters (DeviantArt's limit)")
    queue = yaml.safe_load(queue_path(root, book).read_text(encoding="utf-8"))
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    target = root / "images" / book / source.name
    if target.exists() or any(item["sha256"] == digest for item in queue):
        raise ValueError(f"{source.name} is already queued or its name is taken")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    entry = {
        "file": f"images/{book}/{source.name}",
        "sha256": digest,
        "title": title,
        "tags": BASE_TAGS,
        "mature": mature,
    }
    queue.append(entry)
    queue_path(root, book).write_text(
        yaml.safe_dump(queue, sort_keys=False, width=200), encoding="utf-8"
    )
    return entry


def main(argv=None, env=None) -> int:
    """Command line: post the next picture, or add one to the queue."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--book", required=True)
    parser.add_argument("--dry-run", default="true")
    parser.add_argument("--add", type=Path)
    parser.add_argument("--title", default="")
    parser.add_argument("--mature", default="true")
    args = parser.parse_args(argv)
    env = dict(os.environ if env is None else env)
    try:
        if args.add:
            print(
                add_picture(
                    args.book,
                    args.add,
                    args.title,
                    publish_file.parse_bool(args.mature),
                )
            )
        else:
            day = datetime.datetime.now(datetime.UTC).date().isoformat()
            print(
                f"book_queue: {run_queue(args.book, publish_file.parse_bool(args.dry_run), env, day)}"
            )
    except (*ERRORS, subprocess.CalledProcessError) as error:
        print(f"book_queue: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
