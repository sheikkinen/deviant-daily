"""Graph node step functions (FR-826 R-1: yamlgraph orchestrates, these
are the side-effect tools it calls).

If the pipeline runs, it publishes. There is no dry-run and no force:
running it IS the intent. The one diversion is an in-flight slot, which
is resumed rather than duplicated — its committed row may already guard
a DA call in flight.

Ordering contracts enforced here:
- dispatch inputs normalized at entry
- ledger transition committed BEFORE the next side effect (R-3)
- rotated refresh token persisted BEFORE any DA submit/publish (AC-08)
- post-publish commit failure -> RecoveryRequired, visibly red (R-3)
"""

from __future__ import annotations

import logging
import os
import random
import subprocess
from pathlib import Path

from pydantic import ValidationError

from tools import da_api
from tools.corpus import load_corpus, row_id, unused_candidates
from tools.failures import append_failure_record, build_failure_record, prompt_sha
from tools.gate import PostDescription, evaluate_gate
from tools.generate import generate_image
from tools.inputs import parse_date, parse_model, parse_slot
from tools.ledger import (
    TERMINAL,
    LedgerCommitError,
    RecoveryRequired,
    entry_for_slot,
    latest_slot,
    read_ledger,
    record_transition,
)
from tools.post import post_path, render_artist_comments, render_post_md
from tools.prompt_filter import PromptFilterError, apply_filter
from tools.roster import choose_model, validate_roster
from tools.route import (
    UnroutablePrompt,
    content_tuple,
    eligible_models,
    load_failure_rows,
    load_taxonomy,
    refusal_evidence,
    route,
)
from tools.vision import DescribeResult, InvalidDescription, describe_image

logger = logging.getLogger(__name__)

REPO_DIR = Path(__file__).parent.parent
LEDGER = REPO_DIR / "state" / "published.jsonl"
FAILURES = REPO_DIR / "state" / "failures.jsonl"
CORPUS = REPO_DIR / "prompts" / "corpus.jsonl"
DA_REPO = "sheikkinen/deviant-daily"

EXHAUSTED = "unroutable: every roster model refused"


class UnsafeRebind(RuntimeError):
    """An operator pin arrived past the pre-generation boundary (FR-891)."""


def _resumed(existing: dict, date: str, slot: int) -> dict:
    return {
        "prompt": existing.get("prompt", ""),
        "source_file": existing.get("source_file", ""),
        "model": existing.get("model", ""),
        "resumed": True,
        "status": existing["status"],
        "date": date,
        "slot": slot,
        "done": False,
    }


def _slot_row(existing: dict, date: str, slot: int, **fields) -> dict:
    """A transition for an existing slot: identity carried, never re-drawn."""
    return {
        "date": date,
        "slot": slot,
        "prompt": existing.get("prompt", ""),
        "source_file": existing.get("source_file", ""),
        **fields,
    }


def _rebind(existing: dict, pinned: str, date: str, slot: int, runner) -> dict:
    """FR-891: an operator pin re-binds a resumed slot before generation.
    Past `drawn` a committed transition already guards a call in flight,
    so the pin is refused loudly rather than discarded silently."""
    bound = existing.get("model", "")
    if existing["status"] != "drawn":
        raise UnsafeRebind(
            f"pin {pinned!r} cannot rebind {date}#{slot} at status "
            f"{existing['status']!r} (bound {bound!r}): the transition past "
            "drawn guards an external call already in flight"
        )
    logger.info("draw: pin %s rebinds %s#%d from %s", pinned, date, slot, bound)
    record_transition(
        REPO_DIR,
        LEDGER,
        _slot_row(existing, date, slot, status="drawn", model=pinned),
        runner=runner,
    )
    return {**existing, "model": pinned}


def _admits(prompt: str, model_name: str) -> bool:
    """FR-894: a model whose filter would empty the prompt must never be bound;
    the resume path would re-raise on that binding forever."""
    try:
        apply_filter(prompt, model_name)
    except PromptFilterError:
        return False
    return True


def _route_candidate(candidates: list[dict], roster: dict) -> tuple[dict, str]:
    """Route-before-commit (FR-886): skipped candidates leave zero ledger
    rows; all-unroutable raises the typed exclusion."""
    axes = load_taxonomy()
    evidence = refusal_evidence(load_failure_rows(FAILURES), load_corpus(CORPUS), axes)
    order = list(candidates)
    random.shuffle(order)
    skipped = 0
    for candidate in order:
        try:
            bound = route(content_tuple(candidate, axes), evidence, roster)
            if not _admits(candidate["prompt"], bound):
                skipped += 1
                continue
            if skipped:
                logger.info("draw: skipped %d unroutable candidate(s)", skipped)
            return candidate, bound
        except UnroutablePrompt:
            skipped += 1
    raise UnroutablePrompt(
        f"all {len(order)} remaining candidates unroutable (skipped={skipped})"
    )


def draw_step(date: str = "", model: str = "", runner=subprocess.run) -> dict:
    """Roster check first (R-4: fail before any draw), then take the next
    slot, route (FR-886), and draw. A terminal slot is not a stop sign —
    the next run gets the next slot. The committed drawn row records the
    model binding; generation must consume it, never re-select.
    """
    roster = validate_roster()
    date = parse_date(date)

    entries = read_ledger(LEDGER)
    slot = latest_slot(entries, date)
    existing = entry_for_slot(entries, date, slot) if slot >= 0 else None
    pinned = parse_model(model)

    if existing and existing["status"] not in TERMINAL:
        if pinned and pinned != existing.get("model"):
            existing = _rebind(existing, pinned, date, slot, runner)
        logger.info(
            "draw: resuming %s#%d from status=%s", date, slot, existing["status"]
        )
        return _resumed(existing, date, slot)

    slot = slot + 1 if existing else 0
    candidates = unused_candidates(CORPUS, entries)
    if pinned:
        row, bound = random.choice(candidates), pinned  # pin bypasses routing
    else:
        row, bound = _route_candidate(candidates, roster)
    source_file = row_id(row)
    logger.info("draw: %s#%d from %s -> model=%s", date, slot, source_file, bound)
    record_transition(
        REPO_DIR,
        LEDGER,
        {
            "date": date,
            "slot": slot,
            "status": "drawn",
            "prompt": row["prompt"],
            "source_file": source_file,
            "model": bound,
        },
        runner=runner,
    )
    return {
        "prompt": row["prompt"],
        "source_file": source_file,
        "model": bound,
        "resumed": False,
        "status": None,
        "date": date,
        "slot": slot,
        "done": False,
    }


def _may_reroute(error_class: str, run_source: str, slot: int | None) -> bool:
    """FR-891: only a deterministic content refusal on a committed publish
    slot re-routes. Transport blips carry no evidence about content, and
    the FR-889 user path keeps the operator as the sole authority."""
    return error_class == "refusal" and run_source == "corpus" and slot is not None


def _next_binding(
    prompt: str, date: str, slot: int, existing: dict, attempted: list[str], runner
) -> tuple[str, dict] | None:
    """FR-891 R-3: evidence is loaded AFTER the refusal row is committed,
    so it includes it. Selection is the sorted eligible set minus this
    run's attempts — no RNG, so the retry sequence is testable.
    Returns None when the roster is exhausted, having terminalized the
    slot so the next run draws instead of resuming."""
    corpus = load_corpus(CORPUS)
    corpus_row = {prompt_sha(row["prompt"]): row for row in corpus}.get(
        prompt_sha(prompt)
    )
    if corpus_row is None:
        logger.info("generate: prompt not in corpus — no content tuple to route on")
        return None
    axes = load_taxonomy()
    evidence = refusal_evidence(load_failure_rows(FAILURES), corpus, axes)
    fingerprint = content_tuple(corpus_row, axes)
    candidates = [
        name
        for name in eligible_models(fingerprint, evidence, validate_roster())
        if name not in attempted and _admits(prompt, name)
    ]
    if not candidates:
        logger.info("generate: %s#%d exhausted for content %s", date, slot, fingerprint)
        record_transition(
            REPO_DIR,
            LEDGER,
            _slot_row(existing, date, slot, status="skipped", reason=EXHAUSTED),
            runner=runner,
        )
        return None
    logger.info("generate: rerouting %s#%d to %s", date, slot, candidates[0])
    record_transition(
        REPO_DIR,
        LEDGER,
        _slot_row(existing, date, slot, status="drawn", model=candidates[0]),
        runner=runner,
    )
    return choose_model(name=candidates[0])


def generate_step(
    prompt: str,
    date: str,
    model: str = "",
    source_file: str | None = None,
    slot: str | int | None = None,
    run_source: str = "corpus",
    runner=subprocess.run,
    out_path: str | None = None,
) -> dict:
    """Generate; on failure commit a FailureRecord row (FR-887). A ledger
    commit failure stays secondary: the provider failure is re-raised with
    it attached as cause + note (R-3).

    A content refusal is a routing event, not a dead end (FR-891): the
    committed binding is abandoned for the next model the evidence still
    permits, each new binding committed before its call. Exhaustion
    terminalizes the slot and re-raises, so the day is red but the next
    run is not condemned to repeat it.
    """
    parsed_slot = parse_slot(slot) if slot is not None else None
    existing = {"prompt": prompt, "source_file": source_file or ""}
    model_name, config = choose_model(name=parse_model(model))
    target = out_path or f"/tmp/deviant-daily-{date}.png"
    attempted: list[str] = []

    while True:
        attempted.append(model_name)
        # Per attempt: a re-route binds a different model with its own rule.
        sent = apply_filter(prompt, model_name) if run_source == "corpus" else prompt
        try:
            image_path = generate_image(sent, config, target)
        except Exception as exc:
            record = build_failure_record(
                exc=exc,
                date=date,
                slot=parsed_slot,
                model=model_name,
                slug=config["slug"],
                prompt=prompt,
                source_file=source_file or None,
                run_source=run_source,
            )
            try:
                append_failure_record(REPO_DIR, FAILURES, record, runner=runner)
            except Exception as ledger_exc:
                exc.add_note(f"failure-ledger write also failed: {ledger_exc}")
                raise exc from ledger_exc
            if not _may_reroute(record.error_class, run_source, parsed_slot):
                raise
            nxt = _next_binding(prompt, date, parsed_slot, existing, attempted, runner)
            if nxt is None:
                raise
            model_name, config = nxt
            continue
        return {"model_name": model_name, "image_path": image_path, "prompt_sent": sent}


def describe_step(image_path: str, prompt: str) -> dict:
    """Schema-shaped failures become a typed value the gate skips (FR-873);
    transport failures propagate and stay red."""
    try:
        return describe_image(image_path, prompt)
    except (InvalidDescription, ValidationError) as e:
        reason = getattr(e, "reason", None) or f"schema: {e.errors()[0]['msg']}"
        field = getattr(e, "field", None) or str(e.errors()[0]["loc"][0])
        logger.info("describe: unusable description (%s)", reason)
        return DescribeResult(valid=False, reason=reason, field=field).model_dump()


def gate_step(
    description: dict,
    date: str,
    prompt: str,
    source_file: str,
    slot: str | int = 0,
    runner=subprocess.run,
) -> dict:
    """Deterministic gate; a skip is committed BEFORE the green exit (R-5)."""
    slot = parse_slot(slot)
    result = evaluate_gate(description)
    if not result.publish:
        record_transition(
            REPO_DIR,
            LEDGER,
            {
                "date": date,
                "slot": slot,
                "status": "skipped",
                "reason": result.reason,
                "prompt": prompt,
                "source_file": source_file,
            },
            runner=runner,
        )
        logger.info("gate: SKIP (%s)", result.reason)
        return {"publish": False, "reason": result.reason}
    return {"publish": True, "post": result.post.model_dump()}


def publish_step(
    post: dict,
    image_path: str,
    date: str,
    prompt: str,
    source_file: str,
    model_name: str,
    slot: str | int = 0,
    runner=subprocess.run,
    session=None,
    prompt_sent: str | None = None,
) -> dict:
    """FR-822 flow with rotation-persist-first and committed transitions."""
    import requests

    slot = parse_slot(slot)
    session = session or requests
    env = {
        k: os.environ.get(k, "")
        for k in ("DA_CLIENT_ID", "DA_CLIENT_SECRET", "DA_REFRESH_TOKEN", "GH_PAT")
    }
    missing = [k for k, v in env.items() if not v]
    if missing:
        raise RuntimeError(f"missing secrets: {missing}")

    # 1. refresh (rotates) → 2. persist NEW token BEFORE any publish effect
    tok = da_api.refresh_token(
        env["DA_CLIENT_ID"],
        env["DA_CLIENT_SECRET"],
        env["DA_REFRESH_TOKEN"],
        session=session,
    )
    da_api.persist_refresh_secret(
        tok["refresh_token"], DA_REPO, env["GH_PAT"], runner=runner
    )
    access = tok["access_token"]
    da_api.placebo(access, session=session)

    # 3. ledger 'submitted' committed BEFORE the submit side effect
    record_transition(
        REPO_DIR,
        LEDGER,
        {
            "date": date,
            "slot": slot,
            "status": "submitted",
            "prompt": prompt,
            "source_file": source_file,
        },
        runner=runner,
    )
    itemid = da_api.stash_submit(
        access,
        image_path,
        post["title"],
        render_artist_comments(
            PostDescription.model_validate(post),
            prompt if prompt_sent is None else prompt_sent,
            model_name,
        ),
        post["tags"],
        session=session,
    )
    result = da_api.stash_publish(
        access,
        itemid,
        post["mature"],
        post.get("mature_level"),
        post.get("mature_classification"),
        session=session,
    )
    url = result.get("url")

    # 4. post MD + 'published' in one commit; failure here = RECOVERY_REQUIRED
    rel_post = post_path(date, slot)
    target = REPO_DIR / rel_post
    target.parent.mkdir(exist_ok=True)
    target.write_text(
        render_post_md(
            PostDescription.model_validate(post), prompt, model_name, url, date, slot
        )
    )
    try:
        record_transition(
            REPO_DIR,
            LEDGER,
            {
                "date": date,
                "slot": slot,
                "status": "published",
                "prompt": prompt,
                "source_file": source_file,
                "itemid": itemid,
                "url": url,
            },
            runner=runner,
            extra_paths=[rel_post],
        )
    except LedgerCommitError as e:
        raise RecoveryRequired(
            f"RECOVERY_REQUIRED: published itemid={itemid} url={url} "
            f"but ledger commit failed — repair state/published.jsonl before rerun. {e}"
        ) from e
    return {"url": url, "itemid": itemid}
