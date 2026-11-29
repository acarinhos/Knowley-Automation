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
python -m ap_engine --fields-doc                   # regenerate docs/AP_DATA_FIELDS.md/.csv
```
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
