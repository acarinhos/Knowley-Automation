# ap_engine

Generates ORIGINAL AP (Advanced Placement) multiple-choice study questions for 10 courses. Independent of `sat_engine` (no imports, separate Firestore collection, separate env flags).

Courses: ap_english_language, ap_us_history, ap_psychology, ap_calculus_ab, ap_english_literature, ap_physics_1, ap_biology, ap_world_history, ap_statistics, ap_precalculus.

## Usage
```
python -m ap_engine --list-courses                 # units + approximate weights
python -m ap_engine --validate                     # validate all blueprints
python -m ap_engine --course ap_biology --count 20 --seed 1 [--providers gemini,groq] [--workers 4]
python -m ap_engine --course all --count 10
python -m ap_engine --course ap_biology --count 20 --save   # real write (see flags)
python -m ap_engine --report [--course ap_biology] [--json] [--local]   # read-only coverage report vs blueprint
python -m ap_engine --fields-doc                   # regenerate docs/AP_DATA_FIELDS.md/.csv
```
Flags: `--dry-run` (explicit, default; incompatible with `--save`), `--report` (+ `--json`, `--local` = never touch Firestore), `--seed`, `--workers`, `--providers`.

Pilot: (1) `python -m ap_engine --course ap_biology --count 10 --dry-run` and inspect `ap_engine/output/<session>.json`; (2) `python -m ap_engine --report` to see gaps; (3) real write: set `AP_GENERATION_WRITES_ENABLED=1` and run the same command with `--save`.

Output of every session: `ap_engine/output/<session>.json` (git-ignored). Tests: `pytest tests/ap_engine`.

## Firestore
- Collection: `ap_questions` (defined once in `ap_engine/config.py`). `generated_sat_questions` and `questions` are refused by code.
- Write flag: `AP_GENERATION_WRITES_ENABLED=1` AND `--save`. Default is a dry run. The SAT flag `KNOWLEY_GENERATION_WRITES_ENABLED` has no effect here.
- Credentials: `FIREBASE_CREDENTIALS_PATH` (shared name). Other env: `AP_ENV_PATH`, `AP_CLAUDE_MODEL`, `AP_CLAUDE_CMD`, `AP_REQUEST_TIMEOUT`, `AP_REF_DIR` (optional reference *.txt for the originality check).
- Document id = hash of course + stem + stimulus (idempotent).

## Data model
Fields: exam=AP, course, unit, skill, question_type (mcq only in v1; frq/dbq/leq/saq are defined in the enum but rejected by the schema until enabled: `taxonomy.ENABLED_QUESTION_TYPES`), stimulus_type, stimulus, stem, options A-D, correct_answer, explanation, difficulty + difficulty_score (1-5), cognitive_level, distractor_types, calculator_allowed, est_time_s (75), order_in_set, tags (max 6), taxonomy_version, language=en. Full reference: `docs/AP_DATA_FIELDS.md`.

Per-course units, skills, stimulus mix and calculator rule are in `ap_engine/blueprints/<course>.json` (single source, validated by `blueprint/model.py`). Unit weights are approximate and must be verified against the current CED.

## Originality
Prompts require original questions and forbid reproducing College Board material. Checks: independent solver must agree with the key, 5-gram originality check (vs session and optional `AP_REF_DIR`), TF-IDF scenario similarity between questions.

## Cross-session dedupe, coverage report, balancing
- Dedupe: each new question is checked against existing ones of the same course: identical content hash, then TF-IDF scenario similarity (`pipeline/dedupe.py`). Existing = local `ap_engine/output/*.json` (other sessions) always, plus `ap_questions` read through `store.load_existing` (read-only) when `--save` is used (a Firestore read failure aborts a real save run; in dry runs it is only a warning).
- Balancing: `planner.plan_course(..., existing=counts)` gives each unit the slots that bring existing + new questions closest to the blueprint weights, and picks the least-covered skill inside a unit. `--course all` plans every course separately against its own gaps.
- `--report`: per course total, per unit count/target/gap, difficulty vs target mix, uncovered skills. Reads Firestore if `FIREBASE_CREDENTIALS_PATH` is set, else (or on failure, or with `--local`) local session outputs. Targets are relative to the current total, so the gap shows distribution skew, not progress to a fixed quota.
- Dry-run vs save: a dry run (default) NEVER reads Firestore for dedupe/planning, only local `output/*.json`; `--save` also reads `ap_questions`, so the plan can differ between the two. `--save` exits before generating if `AP_GENERATION_WRITES_ENABLED=1` or `FIREBASE_CREDENTIALS_PATH` is missing.
- Local dry-run outputs count as "existing" for dedupe and coverage even if they were never written to Firestore. Delete `output/*.json` you do not want counted. Malformed local files/items are skipped with a warning.

## Answer-key balance and quality gates
- Key shuffle (`pipeline/shuffle.py`): after verify, accepted questions get deterministic (seed + stem hash) option order; key letters are assigned to the least-used letter so counts stay within +-1 per set. Explanation letter mentions ("Option B", "(C)", "A is ...") are remapped. Questions with options that refer to other options ("All of the above", "A and B") are never shuffled; the generator prompt also forbids them.
- Length gate: verify rejects a key that is the longest option and > `config.KEY_LEN_RATIO` (1.35) x the mean of the other three; reason appears in `rejected` after retries.
- Unit gate: the existing judge call also returns the unit number the question tests; a clear mismatch with the slot's unit is rejected (missing answer is tolerated). No extra LLM call.
- Balance caveat: questions that cannot be shuffled (referential options such as "All of the above"/bare "Both", or explanations with ambiguous letter mentions) keep their key letter; only the movable ones are balanced around them, so the set-wide +-1 claim holds for the movable ones. Only "Option/Choice/Answer/Distractor X" and "(X)" in explanations are remapped; the prompt asks for that form.
- Length gate also needs key >= `KEY_LEN_MIN_CHARS` chars and >= `KEY_LEN_MIN_GAP` above the mean, so short/numeric options ("12" vs "3") are never flagged.
- Unit gate: blueprint flag `unit_gate: false` (English Literature/Language, whose units cannot be told apart by content) skips it; placeholder "teacher-titled" unit titles are shown as just "Unit N". A judge unit that is out of range or not a single number ("1-2") counts as no answer.
- `weights_note` must contain "verified against CED" or "UNVERIFIED".
- Stem gate: verify rejects (no LLM) a stem whose last sentence has no question mark, "____" or directive word (which/what/identify/select/most likely/...). The prompt requires the question sentence last.
- Key-length visibility: `run_session` result and the session JSON carry `key_longest` {n, longest, rate}; a warning is logged when the rate exceeds `KEY_LONGEST_WARN` (40%) with at least `KEY_LONGEST_MIN_N` (10) questions. Nothing is rejected on it; random expectation is ~25%.
