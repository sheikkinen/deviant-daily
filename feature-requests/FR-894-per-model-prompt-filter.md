# Feature Request: Per-model prompt filter — strip Pony/SDXL style tokens for prose models

**Priority:** MEDIUM
**Type:** Enhancement
**Status:** Implemented (judge skipped by operator instruction 2026-11-29 — no judgement artifact exists)
**Effort:** 0.5 day
**Requested:** 2026-11-29
**First consumer / first event:** the next `daily-publish` or `publish-now`
run that draws a tag-dialect corpus prompt and binds `recraft` or
`recraft-v4.1` — today the provider receives `score_9, score_8_up,
score_7_up, score_6_up, BREAK` verbatim; after this FR it receives the
prompt without them.

## Summary

The corpus is the operator's own generation history, written for local
Pony/SDXL checkpoints. 2,214 of 7,392 rows (30%) carry SDXL quality tokens
(`score_9`, `score_8_up`, …, `BREAK`) that only mean something to those
checkpoints. They are sent unchanged to every Replicate model, including
prose-oriented ones like Recraft where they are noise at best. This FR adds
a data-driven, per-model filter applied at the single provider-call
boundary.

## Value Statement

The operator controls, in one YAML file, which corpus tokens each provider
receives, so a prose model is never fed another model family's control
syntax.

## Problem

`generate_step` passes `prompt` untouched to `generate_image` for whichever
model the draw bound (`tools/steps.py`, `tools/generate.py`). The corpus
`dialect` field (FR-883) records the problem but nothing consumes it:

| Measurement over `prompts/corpus.jsonl` (7,392 rows) | Count |
|---|---|
| rows the proposed rule would change | 2,214 (2,169 `tags`, 45 `prose`) |
| rows containing `BREAK` (any case, word-bounded) | 2,139; 2,138 are uppercase |
| rows with a lowercase English "break" (e.g. "cramped break room") | 1 — must survive |
| rows with grouped/weighted score tags, e.g. `(score_9_up)` | 20 |
| score variants outside the operator's list (`score_5_up`, `score_4_up`, `score_9_up`, `score_8`) | 10–21 each |

Consequences for the design: an exact-string list leaks variants (use
`score_\d+(_up)?`); `BREAK` must match case-sensitively; grouped and
weighted forms need paren cleanup.

## Ideal Result

Every provider call carries a prompt the target model can use. What each
model is spared is declared in one reviewable file, applied at one place,
and visible in the artefacts: the ledger still identifies the drawn corpus
row exactly, and the published description shows the prompt that was
actually sent.

## Proposed Solution

### 1. Rules as data — `data/prompt_filters.yaml`

```yaml
rules:
  - models: ["recraft*"]          # fnmatch against roster names
    strip_tokens:
      - 'score_\d+(_up)?'         # score_9, score_8_up, score_9_up, ...
      - 'BREAK'                   # case-sensitive: "break room" survives
```

Loader contract (drift is rejected, never coerced — as `load_taxonomy`):
unknown keys raise; every `models` glob must match at least one name in
`ACTIVE_MODELS`; every `strip_tokens` entry must compile and be non-empty;
an empty `rules` or empty `strip_tokens` list raises. Initial scope is
Recraft only (operator example); other models are a one-line addition.

### 2. Pure function — `tools/prompt_filter.py`

`apply_filter(prompt: str, model_name: str, rules=None) -> str`

- A token matches only as a whole token: not preceded or followed by a word
  character, optionally wrapped as `(token)` or `(token:1.2)`.
- After removal: collapse repeated commas and spaces, repair groups left
  empty or dangling (`(, a:1.1)` → `(a:1.1)`, `()` → removed), strip
  leading/trailing commas and whitespace.
- A model with no matching rule returns the prompt byte-identical.
- If filtering leaves an empty prompt, raise `PromptFilterError`. Never
  substitute the unfiltered prompt (Commandment 6).

### 3. Application point — `generate_step`

Inside the `while True` loop, immediately before `generate_image`, for
`run_source == "corpus"` only:

```python
sent = apply_filter(prompt, model_name) if run_source == "corpus" else prompt
image_path = generate_image(sent, config, target)
```

Per attempt, so an FR-891 re-route re-filters for the new model. The return
value gains `prompt_sent`. `run_source` in `("user", "probe")` is never
filtered: FR-889 defines the user prompt as passed VERBATIM and FR-888's
fan-out compares models on identical input.

### 4. What carries which prompt (frozen)

| Consumer | Prompt | Reason |
|---|---|---|
| Replicate call | `prompt_sent` | the point of the FR |
| `describe_step` (vision) | `prompt_sent` | "prompt as intent" should be what was asked |
| DA description (`render_artist_comments`) | `prompt_sent` | the published "actual prompt" |
| ledger rows, `source_file`, `prompt_sha`, failure rows | original corpus prompt | FR-887 sha contract and corpus join (`_next_binding`) are on exact corpus bytes |
| `posts/<date>.md` provenance line | original corpus prompt | provenance of the draw |

`graph.yaml`: `describe.args.prompt` reads `state.generated.result.prompt_sent`;
`publish` gains a `prompt_sent` arg consumed only by `render_artist_comments`.
`publish_step`'s `prompt` argument keeps its ledger meaning.

## Acceptance Criteria

- [x] AC-1 `apply_filter("score_9, score_8_up, score_7_up, score_6_up, BREAK, 1girl, forest", "recraft")` returns `"1girl, forest"`.
- [x] AC-2 `(score_9_up)`, `(score_9:1.2)` and `(score_9, 1girl:1.1)` are removed/repaired with no stray commas or empty parens.
- [x] AC-3 `break room`, `Breakfast`, `outbreak`, `scores` and `score_9_upper` are untouched (case-sensitive `BREAK`; whole-token match).
- [x] AC-4 A model with no matching rule (e.g. `grok`) gets a byte-identical prompt; a prompt without stripped tokens is byte-identical for `recraft`.
- [x] AC-5 A prompt that filters to empty raises `PromptFilterError`; the provider is never called.
- [x] AC-6 `data/prompt_filters.yaml` is validated: unknown key, glob matching no roster model, uncompilable or empty pattern, and empty rule list each raise; the shipped file loads.
- [x] AC-7 `generate_step(run_source="corpus")` with a Recraft binding sends the filtered prompt to `generate_image` and returns `prompt_sent`; with a non-Recraft binding sends the original.
- [x] AC-8 After an FR-891 refusal re-route from `grok` to `recraft`, the retry call receives the filtered prompt; after a re-route from `recraft` to `grok`, the original.
- [x] AC-9 `run_source="user"` and `"probe"` send the prompt verbatim to a Recraft binding.
- [x] AC-10 Failure rows and ledger transitions written during a filtered generation carry the original corpus prompt / `prompt_sha`.
- [x] AC-11 `describe_step` input and the DA description render `prompt_sent`; the ledger `prompt` and `posts/*.md` prompt line carry the original.
- [x] AC-12 Over the shipped corpus, `apply_filter(·, "recraft")` leaves no `score_\d` or standalone `BREAK` token except in one named row, and raises for exactly one named row (see Implementation record).
- [x] AC-13 Tests tagged `@pytest.mark.req("REQ-DD-124…128")`; `python scripts/req_coverage.py --strict` passes; `CAP-20` registered; full suite green.
- [~] AC-14 Live witness (split, see Implementation record): the publish leg and the filter leg were witnessed on different prompts.

## Implementation record (2026-11-29)

Files: `tools/prompt_filter.py`, `data/prompt_filters.yaml`,
`tools/steps.py`, `graph.yaml`, `capabilities/CAP-20-per-model-prompt-filter.yaml`
(REQ-DD-124..128), `tests/test_prompt_filter.py` (RED commit `ef87c36`).

**Judgement:** none. The judge route (`scripts/judge.sh`) failed because its
adapter pins `gpt-5.5`, which the local Copilot CLI reports as unavailable
(`gpt-5.6-sol`, `gpt-6.1-sol`, `claude-opus-5`, `claude-opus-4.8` likewise;
`claude-sonnet-5.5` and `auto` work). The operator chose to skip judging and
leave the adapter unchanged. This FR therefore carries no authority from an
independent verdict; the adapter's dead model pin is an open toolchain defect.

**Decisions and deviations from the proposal:**

- **R-1 empty-filter poisoning (new, found by AC-12).** One corpus row
  (`00001-475700307`) is nothing but stripped tokens. Bound to a filtering
  model it would raise in `generate_step`, leave the slot at `drawn`, and be
  resumed into the same raise forever (the FR-891 composition pattern).
  Fix at the two binding sites, not by weakening the raise: draw-time routing
  skips a candidate whose bound model cannot receive it (zero ledger writes,
  like an unroutable prompt), and an FR-891 re-route never binds such a
  model. An operator pin bypasses routing by design, so a pinned
  `recraft` on that row still raises loudly; the FR-891 re-pin is the lever.
  Odds of the unpinned case are about 1 in 26,000 draws.
- **AC-12 revised.** `00125-1139815510` contains `score_6_up1.` (a glued
  corpus artefact); the whole-token rule intentionally leaves it. The test
  pins the exact two row ids so the exception set cannot grow silently.
- `publish_step` gained a trailing keyword `prompt_sent` (defaults to
  `prompt` for callers that never filtered).
- README roster section not extended; this FR is the reference.

**Verification:** full suite green (local venv has ruff 0.16.8, CI pins
0.8.6; findings from the newer ruff are all in untouched files);
`scripts/req_coverage.py --strict` green.

**AC-14 live witness (2026-11-29), two legs, honestly split:**

- *Publish leg:* `publish-now` run 46240993929 pinned to `recraft-v4.1`
  published slot `2026-11-29#2` ("Ember Throne of the Lilac Dusk"). The drawn
  prompt (`00175-2036114959`) carried no stripped tokens, so the filter was a
  no-op there: this proves the new `prompt_sent` wiring end to end, not the
  stripping.
- *Filter leg:* the real `generate_step` (only the HTTP call swapped for a
  direct Replicate REST call) ran corpus row `00424-775513624`, which the
  filter changes, bound to `recraft-v4.1`. The input Replicate recorded for
  the succeeded prediction contained no `score_` or `BREAK` and equalled the
  returned `prompt_sent`. Nothing was published for this leg.
- A single run showing both (a tag-dialect prompt on a published post) is not
  witnessed: `publish-now` cannot select a prompt, and about 30% of draws
  carry tokens.

## Alternatives Considered

- **Filter by corpus `dialect` instead of model.** Rejected: the operator's
  need is model-specific, and a tag-dialect prompt is fine for a model that
  understands tags.
- **Rewrite the prompt with an LLM** (prose-ify tag prompts). Out of scope;
  a different, costlier FR. A deterministic strip is the minimal path.
- **Sanitize the corpus file.** Rejected: the corpus is shared by all
  models and its provenance contract (FR-826 R-2, FR-883) is the operator's
  history, not a per-provider view.
- **Filter inside `generate_image`.** Rejected: it has no model name, only
  a config dict, and would hide the transformation from callers.

## Related

- `tools/steps.py` `generate_step`, `tools/generate.py`, `tools/route.py`
  (`load_taxonomy` precedent), `tools/post.py` (`render_artist_comments`)
- FR-883 (corpus `dialect`), FR-887 (failure ledger sha), FR-888 / FR-889
  (verbatim user and fan-out paths), FR-891 (re-route)
- Out of scope, noted: `rating_*`, `masterpiece`, `source_*` tokens (1,391 /
  488 / 42 rows) — not requested, and `rating_explicit` interacts with
  content routing; add via data if wanted.
