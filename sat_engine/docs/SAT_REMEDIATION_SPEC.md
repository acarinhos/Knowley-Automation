# SAT remediation data contract (for app developers)

Goal: when a user answers wrong, show how to close the gap: what to study, which sub-ability is missing, why the picked option was tempting, a refreshed explanation and study suggestions. All keys and values are English. Questions are original. Reading suggestions are STUDY SUGGESTIONS, not exam content. All fields below are OPTIONAL: docs without them (`taxonomy_version` 1 or 2) must keep working; docs that carry them have `taxonomy_version` 3. Vocabularies (ids never renamed, only added): `sat_engine/remediation.py`, listed with meanings in `SAT_CATEGORY_OPTIONS.md` (`math_subskill`, `rw_technique`, `rw_subskill`, `mistake_type`, `reading_suggestion`).

## Fields

| field | type | notes |
|---|---|---|
| `gap_subskills` | list[str] 1-4 | abilities needed to solve it. math: ids of `math_topic`; rw: technique / grammar-rule ids of `skill` |
| `option_diagnostics` | map A-D, mcq only | (an option's `gap_subskill` may differ from `gap_subskills`: it names the specific prerequisite that wrong option reveals; for the user's weakness profile use the picked option's `gap_subskill` when a wrong option was chosen, else `gap_subskills`) each `{is_correct: bool, mistake_type: id\|null, why_tempting: str<=220, gap_subskill: id\|null, fix: str<=220}`; exactly one `is_correct`, equal to `correct_answer`; `mistake_type`/`gap_subskill` are null only for the correct option |
| `common_wrong_answers` | list<=3, grid_in only | each `{value, mistake_type, why<=220, gap_subskill}`; `value` never equals `correct_answer` |
| `remediation` | map | `{headline<=120, study_topics[1-3], techniques[<=4 ids or short phrases], practice_tip<=250, reading_suggestions: {areas[<=4], example_authors_works[<=6]} \| null}`; `reading_suggestions` only for rw (null for math) |
| `explanation_v2` | map | `{key_idea<=200, steps[2-6 x <=200], common_trap<=200}`; the original `explanation` stays |

Existing fields you will also use: `skill`, `domain`, `math_topic`, `passage_topic`, `difficulty_score` (1-7), `correct_answer`, `answer_type`.

## Wrong-answer screen (recommended)

1. Look up `picked = option_diagnostics[<picked letter>]` and show ONLY that entry: `why_tempting` ("Why this looks right"), the mistake as a label from `mistake_type`, and `fix` ("Do this instead"). Never show the diagnostics of the correct option as if it were the picked one; show the correct option's text and `explanation_v2` for it. Guard: if `picked.is_correct` is true the answer was right, so skip this screen.
2. Show `explanation_v2`: `key_idea`, numbered `steps`, then `common_trap` highlighted. Fall back to `explanation` when `explanation_v2` is missing.
3. Show `remediation`: `headline` as the title, `study_topics` as chips (skill / topic), `techniques` as a checklist (map ids to the `name` in the vocabulary), `practice_tip`, and for rw `reading_suggestions` (areas and example authors/works, labelled "study suggestions").
4. `grid_in`: there are no options. If the typed value equals a `common_wrong_answers[i].value` show that entry's `why` and its `mistake_type` / `gap_subskill`; otherwise show `explanation_v2` and `remediation` only.
5. Every field can be missing: render each block only when present.

## Weakness profile and next questions

On each WRONG answer increment counters per user for: `skill`, `math_topic` (math), `gap_subskill` (from the picked option's diagnostic, or the matching `common_wrong_answers` entry, else every id in `gap_subskills`) and `mistake_type` (picked option). Also count attempts per key so you can show an error rate and ignore keys with fewer than about 3 attempts. Rank keys by error rate then count: top `skill` / `math_topic` = "what to study", top `gap_subskill` = "the specific sub-ability", top `mistake_type` = "the habit to fix" (for example many `sign_error` = slow down on signs).

Choosing the next practice question: filter by the top `gap_subskill` (`gap_subskills` contains it), else by the top `math_topic` / `skill`; order easy to hard by `difficulty_score` (1-7; start 1-2 levels below the user's recent level, move up after two correct in a row, back down after two wrong); avoid questions already answered. Decay old counts (for example weight the last 30 days double) so the profile follows progress.

## Example: math (grid_in)

```json
{"section": "math", "skill": "Linear functions", "math_topic": "slope", "answer_type": "grid_in", "correct_answer": "3", "difficulty_score": 3,
 "taxonomy_version": 3, "gap_subskills": ["compute_slope_from_two_points"],
 "common_wrong_answers": [{"value": "-3", "mistake_type": "sign_error", "why": "Computed (2 - 8)/(3 - 1) = -3 by subtracting the coordinates in opposite orders.", "gap_subskill": "compute_slope_from_two_points"}],
 "remediation": {"headline": "Practise finding slope from two points", "study_topics": ["Linear functions"], "techniques": ["compute_slope_from_two_points"],
   "practice_tip": "Label the points (x1, y1) and (x2, y2) first, then subtract in the same order on top and bottom.", "reading_suggestions": null},
 "explanation_v2": {"key_idea": "Slope is rise over run.", "steps": ["Pick two points.", "Compute (y2 - y1)/(x2 - x1)."], "common_trap": "Mixing the order of subtraction flips the sign."}}
```

## Example: R&W (mcq, picked option C)

```json
{"section": "rw", "skill": "Words in Context", "passage_topic": "literature", "answer_type": "mcq", "correct_answer": "B", "difficulty_score": 2,
 "taxonomy_version": 3, "gap_subskills": ["use_surrounding_clues", "match_connotation_and_tone"],
 "option_diagnostics": {
   "A": {"is_correct": false, "mistake_type": "word_connotation_confusion", "why_tempting": "Close in meaning but too harsh for the calm scene.", "gap_subskill": "match_connotation_and_tone", "fix": "Check the tone of nearby words before choosing."},
   "B": {"is_correct": true, "mistake_type": null, "why_tempting": "Fits the calm tone set by the surrounding sentences.", "gap_subskill": null, "fix": "Keep testing each option in the sentence."},
   "C": {"is_correct": false, "mistake_type": "ignored_context", "why_tempting": "A common meaning of the word, but not the sense used here.", "gap_subskill": "use_surrounding_clues", "fix": "Underline the clue words, then predict a word first."},
   "D": {"is_correct": false, "mistake_type": "too_extreme", "why_tempting": "Sounds strong and confident, which the text never claims.", "gap_subskill": "match_connotation_and_tone", "fix": "Prefer the choice the text actually supports."}},
 "remediation": {"headline": "Practise reading context clues for word meaning", "study_topics": ["Words in Context"], "techniques": ["use_surrounding_clues", "predict_before_looking"],
   "practice_tip": "For each blank, write your own word first, then compare it with the choices.",
   "reading_suggestions": {"areas": ["poetry"], "example_authors_works": ["Langston Hughes (poems)"]}},
 "explanation_v2": {"key_idea": "The sentences around the blank reveal the meaning.", "steps": ["Find the clue words.", "Predict a word.", "Test each option."], "common_trap": "Choosing a familiar meaning that does not fit this context."}}
```

## How the data is produced (phase 2)

- New questions: after a question passes verify + originality, `sat_engine/remedy.py` makes ONE separate LLM call (JSON mode, judge provider different from the generator when available) that returns the five fields. Output is validated with the schema models and a deterministic consistency check (`check_remediation`); up to 2 retries with the error fed back. If it still fails the question stays accepted WITHOUT remediation (never a rejection; counted as `remediation_failed`). Docs carrying the fields get `taxonomy_version` 3. Switch: `--remediation/--no-remediation` (default on).
- Quality rules enforced for every wrong option: `why_tempting` >= 25 chars, must mention the option's content (math: its value), must not copy another option's text; a numeric math option equal to the correct value can never be marked wrong; `common_wrong_answers` values are distinct and differ from the answer; ids must belong to the question's skill / math_topic; `reading_suggestions` only for rw and only from the pool of its `passage_topic`.
- Existing docs: `python -m sat_engine --backfill-remediation [--limit N] [--ids a,b] [--plan-out PATH]` writes a plan only (read-only on Firestore, plan file `{plan_version 1, kind "remediation", summary, updates}`); `--plan-in PATH [--save]` applies a reviewed plan with no LLM calls. Writes need `--save` AND `KNOWLEY_GENERATION_WRITES_ENABLED`, are update-only and add-only (a non-null value of the five keys is never overwritten), touch only the five keys plus `taxonomy_version`, which is raised 2 -> 3 only for a v2 doc whose remediation is complete (v1 docs keep their version). Docs whose merged set fails validation are skipped, reported, never partially written.
- App rule unchanged: every field may be missing; fall back to `explanation`.

## Option letters and reordering (consistency rules)

- `option_diagnostics` is keyed by option letter; exactly one entry has `is_correct` true and it MUST equal `correct_answer`. For grid_in there is no `option_diagnostics`.
- Remediation free texts (`why_tempting`, `fix`, `why`, `headline`, `study_topics`, `practice_tip`, `key_idea`, `steps`, `common_trap`) must NOT reference option letters ('Option B', 'choice C', '(A)', 'answer A'); they quote the option's content or value instead. Letters appear only as keys of `option_diagnostics`. Enforced in the remediation prompt, in `check_remediation` and by `consistency.assert_consistent`.
- Generation order: options and key letter are FINAL (position balancing) before remediation runs; remediation is the last content step. The only place that reorders options is `pipeline.balance.permute_options(q, mapping)`, which atomically remaps `options`, `correct_answer`, the explanation letters, `option_diagnostics` keys and letter references inside remediation texts (a test scans the code for any other assignment). Rewriting distractor texts drops the (now stale) remediation.
- Guard: before anything is saved/written (`session` finalisation, `store.build_doc`/`save_questions`, `--plan-in`) inconsistent remediation is DROPPED (fields missing, `taxonomy_version` 2, warning "remediation dropped: inconsistent"), never written. `--audit` reports `inconsistent_diagnostics`; `--report` prints 'N docs with inconsistent diagnostics'.
- Apps: do NOT reorder/shuffle the options of a doc. If you must, remap the `option_diagnostics` KEYS together with `options`/`correct_answer`.
- Older docs: 64 existing Firestore docs have texts that mention option letters ('Option B', '(A)'); they are untouched and consistent today (0 mismatches), but break if options are ever reordered. `--report` lists their count as `docs_with_letter_references`.
