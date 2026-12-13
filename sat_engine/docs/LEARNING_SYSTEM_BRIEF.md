# SAT learning system: starting brief

Audience: the engineer (or Codex) who builds the student-facing learning system on top of the SAT question bank. Written from the state of `main` at commit `2f2264c`. Read this first, then `SAT_REMEDIATION_SPEC.md` (data contract for wrong-answer guidance) and `SAT_DATA_FIELDS.md` (every field, allowed values, who fills it).

## 1. What already exists (do not rebuild)

- **Question bank**: Firestore collection `generated_sat_questions` (project `knowley-1`), ~266 documents, all original questions (never copied). `sat_engine/` generates, verifies and writes them. A further ~96-question session (seed 9001) sits in `sat_engine/output/seed9001-rw-math.json`, reviewed but NOT written.
- **Per-question metadata** (all English): `tur` (eng|math), `section`, `module`, `domain`, `skill`, `difficulty` (easy|medium|hard), `difficulty_score` (official 1-7 scale: easy 1-3, medium 4-5, hard 6-7), `order_in_module` (easy to hard), `answer_type` (mcq|grid_in), R&W: `passage_topic`, `passage_genre`, `stem_form`, `distractor_types`, `reading_level`; Math: `math_topic`, `context`, `solve_steps`, `calculator`, `visual_kind`, `visual` (spec + svg), `est_time_s` (fixed 60), `tags`.
- **Mistake remediation data** (taxonomy_version 3, ~261/266 stored docs, 93/96 in the pending session): `gap_subskills`, `option_diagnostics` (per wrong option: mistake_type, why_tempting, gap_subskill, fix), `common_wrong_answers` (grid_in), `remediation` (headline, study_topics, techniques, practice_tip, reading_suggestions for R&W), `explanation_v2` (key_idea, steps, common_trap). All ids come from controlled vocabularies in `sat_engine/remediation.py` (math sub-skills per skill/topic, R&W techniques and sub-skills, 12 mistake types per section). Full vocab tables: `SAT_CATEGORY_OPTIONS.md`.
- **A weakness-profile algorithm is specified** (not implemented) in `SAT_REMEDIATION_SPEC.md`, section "Weakness profile and next questions".

## 2. Gaps in question generation (what is still missing)

Ranked by how much each blocks a good learning product.

1. **No real difficulty calibration.** `difficulty_score` is LLM-assigned and planner-balanced, not measured. Nothing yet records how real students perform. The learning system must log per-question outcomes (correct rate, time) so scores can later be recalibrated. Treat the current score as a prior, not truth.
2. **Remediation is incomplete.** ~5 stored docs and 3 pending R&W questions have no remediation (they failed the strict quality gate; the gate was deliberately not loosened). The app must handle `remediation == null` gracefully (fall back to `explanation`).
3. **Bank balance is off-target.** Math `context`: pure_math is ~53% after the pending session (target 70%), real_life ~22% (target 9%). R&W `stem_form` is skewed by skill (some forms rarely appear). Not a bug: the planner steers toward the target across sessions, but several more math sessions are needed.
4. **Generation yield and speed.** About 40% of attempts are rejected (originality, solver-disagrees-with-key, figure-spec validation errors on hard geometry/nonlinear items). Remediation is the slowest phase because only the `claude` CLI provider is reliably available (Gemini credits exhausted, NVIDIA returns 410, Groq rate-limited). A full 98-question session takes ~15 min generation + 20-60 min remediation.
5. **Visuals are limited** to the kinds in `visual_kind` (function graph, scatter with line, bar chart, histogram, dot plot, table, number line, coordinate lines, geometry, circle sector). Hard geometry figures fail validation often, so Geometry/Trigonometry hard items are under-represented.
6. **`est_time_s` is a constant 60.** A pacing/timing feature needs per-skill estimates (or measured times).
7. **No human review loop.** Verification is automated (solver + per-option judge + originality n-gram check). There is no reviewer UI or "report a problem with this question" flow feeding back into the bank.
8. **Not verified against official sources**: R&W domain percentages, adaptive module-2 routing rules, and scoring. Do not hard-code them; keep configurable.
9. **Legacy docs mention option letters in text** (~64 older docs). The app must NEVER reorder or shuffle SAT options, or diagnostics keys (A-D) and text will disagree. See "Option letters and reordering" in the remediation spec.

## 3. Hard constraints for whoever builds on this

- Never write to Firestore from tests. The repo's `tests/conftest.py` blocks real Firestore, real LLM HTTP, the claude CLI, and write flags; keep that safety net.
- Writes to `generated_sat_questions` require an explicit user approval and the temporary env flag `KNOWLEY_GENERATION_WRITES_ENABLED`. The learning system should write its OWN collections (e.g. `sat_attempts`, `sat_user_profiles`) and treat the question bank as read-only.
- Reference test material is local-only and must never be committed or stored. Questions are original.
- No secrets in the repo; `.env`, service accounts, `local_backups/`, `sat_engine/output/`, `sat_engine/reference/` are gitignored.
- Existing Tkinter app and pipelines must not be affected; new code goes in its own package.

## 4. Open questions to confirm with the owner before building

- Where does the student UI live: the existing Tkinter app, a web app, or the mobile app that already reads Firestore?
- Per-user identity: reuse the app's existing user ids?
- Which skills/modes first (Math only, R&W only, both)? Timed full modules or untimed practice?
- Language of student-facing text (the bank is English; UI and explanations may be Turkish).
