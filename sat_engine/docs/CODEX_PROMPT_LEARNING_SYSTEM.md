# Codex prompt: SAT learning system

Copy everything below the line into Codex (run it in the `Knowley-Automation-main` repo).

---

You are a senior Python engineer. Build the first version of a **student-facing SAT learning engine** on top of an existing, finished question bank. Read these files first and follow them exactly:

1. `sat_engine/docs/LEARNING_SYSTEM_BRIEF.md` (state, gaps, constraints, open questions)
2. `sat_engine/docs/SAT_REMEDIATION_SPEC.md` (the data contract and the weakness-profile algorithm you must implement)
3. `sat_engine/docs/SAT_DATA_FIELDS.md` (every question field and allowed value)
4. `sat_engine/remediation.py` (controlled vocabularies of sub-skills, techniques, mistake types) and `sat_engine/taxonomy.py`

## Goal

Given a student, the system must (a) serve practice questions, (b) record every attempt, (c) show targeted guidance after a wrong answer using the stored remediation fields, (d) maintain a weakness profile, and (e) choose the next question from that profile.

## Scope (version 1, keep it small)

Create a new package `learning_engine/` (do NOT modify `sat_engine/`, `ui_tkinter.py`, or existing pipelines). Pure Python, no new heavy dependencies; Firestore access only through a thin store module so everything else is testable without a network.

1. **Question access (read-only)**: load questions from collection `generated_sat_questions`; filter by `tur`, `section`, `skill`, `math_topic`, `difficulty_score`, `gap_subskills`; never mutate this collection.
2. **Attempt log**: new collection `sat_attempts` with `{user_id, question_id, picked (A-D or the typed number), correct, time_s, ts, skill, math_topic, difficulty_score, gap_subskill, mistake_type}`. `gap_subskill` and `mistake_type` are taken from the picked option's `option_diagnostics` entry (mcq) or the matching `common_wrong_answers` entry (grid_in), else null.
3. **Weakness profile**: implement exactly the algorithm in the remediation spec ("Weakness profile and next questions"): counters per `skill`, `math_topic`, `gap_subskill`, `mistake_type`; attempts per key; ignore keys with fewer than 3 attempts; rank by error rate then count; decay (last 30 days weighted double). Store in `sat_user_profiles/{user_id}`.
4. **Next-question selector**: filter by top `gap_subskill`, else top `math_topic`/`skill`; order by `difficulty_score` (1-7); start 1-2 levels below the user's recent level, step up after two correct in a row, down after two wrong; skip already answered questions; fall back gracefully when the pool is empty.
5. **Wrong-answer view model**: a pure function returning a JSON-serialisable structure (headline, why the picked option was tempting, the fix, `explanation_v2` key_idea/steps/common_trap, study_topics, techniques, practice_tip, and for R&W `reading_suggestions`). Handle `remediation == null` by falling back to `explanation`. Remember grid_in has no options: use `common_wrong_answers`.
6. **Thin CLI** (`python -m learning_engine ...`) to simulate a student against a local JSON file of questions (a fixture or a local export), so the whole loop can be demoed without Firestore.

## Hard rules

- **Never reorder or shuffle options.** Diagnostics are keyed A-D and older texts mention letters.
- Tests must be hermetic: no real Firestore, no LLM, no claude CLI. Reuse the safety net in `tests/conftest.py`. Put tests in `tests/learning_engine/`. Provide fixtures with 10-20 hand-written fake questions covering mcq math, grid_in math and R&W mcq, including a question with `remediation: null`.
- Writes to `sat_attempts` / `sat_user_profiles` go through the store module and are disabled unless env `KNOWLEY_LEARNING_WRITES_ENABLED=true`; default is dry run (print what would be written).
- Do not write to `generated_sat_questions`. Do not commit secrets, `.env`, service accounts, or anything under `local_backups/`, `sat_engine/output/`, `sat_engine/reference/`.
- Treat `difficulty_score` as an uncalibrated prior; log correct rate and time per question so it can be recalibrated later (add an aggregation function, no recalibration yet).
- Keep est. time at the stored value (60 s); do not invent timing logic.

## Out of scope (list what you skipped at the end)

UI screens, adaptive module-2 routing, scoring/score prediction, spaced repetition, question reporting, and any change to question generation.

## Done means

`python -m pytest -q` passes, the CLI simulation runs end-to-end on the fixture questions and prints: per-attempt guidance, the evolving weakness profile, and the chosen next question with the reason. Finish with a short report: files created, tests run, what you did not do, and any assumption you made about the open questions in the brief.
