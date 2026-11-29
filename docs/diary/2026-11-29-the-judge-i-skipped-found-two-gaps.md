# 2026-11-29 — The judge I skipped found two gaps I had already shipped

**Arc:** roster gains `nano-banana-2.1` and `recraft-v4.1`, both published
live; FR-894 per-model prompt filter filed, implemented RED → GREEN, deployed
(`ef87c36`, `8d08823`); judge route repaired (`gpt-5.5` → `gpt-6.2-sol`) and
run afterwards on the finished FR.

**Insight:** The judge adapter pinned a model the CLI did not offer, the graph
returned rc 0 with `output=''`, and only the wrapper's artifact check turned
that into a failure. With the gate dead I did the cheaper thing and built
anyway when told to skip it. The late judgement then returned APPROVED WITH
REVISIONS and named two defects I had written into the FR myself:

- R-1: the FR said hashing the original corpus prompt "preserves" FR-887.
  FR-887 defines `prompt_sha` over the bytes sent to the provider. I asserted
  continuity without reading the sentence I was claiming to preserve.
- R-2: the empty-filter poisoning fix (draw-time skip, re-route exclusion, pin
  as the only recovery) lived in the implementation record, not in the
  normative scope. Found by a corpus-wide assertion, not by thought.

**Second catch, same session:** I told the operator `nano-banana-2` had no
newer version because the vendor's recommendation page still listed it. A
recommendation page is a curated list, not an inventory; one `GET` on a guessed
slug found `nano-banana-2.1`. The operator supplied the slug; I had not tried.

**Trap:** `gate_checks_shape_not_substance` inverted — here the gate was absent,
so the substance checks (corpus-wide test, live Replicate read-back) carried
the whole load, and they found a real row (`00001-475700307`) that no unit test
imagined. Also `quick_confidence`: every green run made the FR feel judged.

**Heuristic:** Before claiming an FR "preserves" a contract, quote the
contract's sentence in the FR. Before claiming "no newer version", probe the
slug, do not read the shelf. When a gate is down, the corpus-wide assertion
over real data is the nearest substitute, and it still is not the gate.

**Seed:** Which other pinned model ids in this repo (`VISION_MODEL`, the judge
graph) would fail silently the day a vendor retires them, and what is the
cheapest preflight that turns the silence into a message?
