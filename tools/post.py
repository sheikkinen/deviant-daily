"""Post markdown rendering (FR-781 file-hook shape; FR-826 step 6)."""

from __future__ import annotations

import re

from tools.gate import PostDescription

# DA splits \n\n into <p> elements but the empty <p> collapses to zero
# height (live witness 2026-08-19) — NBSP on the separator line keeps the
# blank line visible.
PARA_SEP = "\n\u00a0\n"

# STYLE-CONTRACT.md §3 closing block — static, appended to every DA description
DESCRIPTION_FOOTER = (
    "\u2728 Visit also my DeviantArt Gallery! \u2728\n"
    "https://www.deviantart.com/sheikkinen/gallery"
    + PARA_SEP
    + "\U0001f4c2 Explore Premium Downloads, Galleries, Adoptables, or Commission "
    "Custom Work! The best of the best are reserved for Subscribers! Feel free "
    "to browse through my galleries, check out adoptable characters, or reach "
    "out for custom commissions. Let's bring a piece of my artistic vision "
    "into your world!"
    + PARA_SEP
    + "Thank you for your support and for being part of this creative journey! \U0001f389"
)


EPIGRAM = "Be Art. Be Unique."
PROMPT_DIVIDER = "\u2500" * 24


def render_artist_comments(post: PostDescription, prompt: str, model_name: str) -> str:
    """DA description: paragraphs, epigram, quote, footer, divider, prompt,
    model (STYLE-CONTRACT §3)."""
    parts = list(post.paragraphs)
    # The model ends the last paragraph with the epigram; it belongs on its own line.
    parts[-1] = parts[-1].rstrip().removesuffix(EPIGRAM).rstrip()
    parts = [p for p in parts if p]
    parts.append(EPIGRAM)
    if post.quote:
        parts.append(f"\u201c{post.quote}\u201d")
    parts.append(DESCRIPTION_FOOTER)
    if prompt.strip():  # publish-file may have no generation prompt (brief 649): then no prompt block
        parts += [PROMPT_DIVIDER, re.sub(r"\n\s*\n", PARA_SEP, prompt.strip())]
        if model_name:
            parts.append(f"Model: {model_name}")
    return PARA_SEP.join(parts)


def post_path(date: str, slot: int = 0) -> str:
    """Repo-relative post path; slot 0 keeps the original filename."""
    return f"posts/{date}.md" if slot == 0 else f"posts/{date}-{slot}.md"


def render_post_md(
    post: PostDescription,
    prompt: str,
    model_name: str,
    da_url: str | None,
    date: str,
    slot: int = 0,
) -> str:
    """Post markdown: title, paragraphs, quote, tags, provenance."""
    parts = [f"# {post.title}", ""]
    for para in post.paragraphs:
        parts += [para, ""]
    if post.quote:
        parts += [f"> {post.quote}", ""]
    parts += [" ".join(f"#{t}" for t in post.tags), ""]
    parts += [
        "---",
        "",
        f"- date: {date}",
        f"- slot: {slot}",
        f"- model: {model_name}",
        f"- deviation: {da_url or 'N/A'}",
        f"- prompt: {prompt}",
        "",
    ]
    return "\n".join(parts)
