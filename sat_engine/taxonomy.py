"""Metadata taxonomy (enums, math topics, deterministic derivations) + FIELD_DOCS (single source of the field reference doc).
All names and values are English snake_case slugs."""
from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Optional

TAXONOMY_VERSION = 1
DEFAULT_EST_TIME_S = 60  # owner decision: every question is 60 s for now
EST_TIME_RANGE = (1, 600)

PASSAGE_TOPICS = ("literature", "history_social_studies", "humanities", "science")
PASSAGE_GENRES = ("fiction", "biography", "essay", "research_summary", "poetry", "speech", "informational", "other")
STEM_FORMS = ("word_meaning", "main_idea", "text_structure", "cross_text", "evidence_textual", "evidence_quantitative", "inference",
              "boundaries", "form_structure_sense", "transition", "rhetorical_synthesis", "other")
DISTRACTOR_TYPES = ("too_extreme", "out_of_scope", "wrong_inference", "partial_truth", "reversed_relation", "wrong_register",
                    "grammar_violation", "other")
CONTEXTS = ("pure_math", "science", "social_science", "real_life")
VISUAL_KINDS = ("none", "function_graph", "scatter_with_line", "bar_chart", "histogram", "dot_plot", "table", "number_line",
                "coordinate_lines", "geometry", "circle_sector")
DIFFICULTY_BANDS = {"easy": (1, 3), "medium": (4, 7), "hard": (8, 10)}
SOLVE_STEPS_RANGE = (1, 8)
MAX_TAGS = 6

RW_ONLY = ("passage_topic", "passage_genre", "stem_form", "distractor_types")
MATH_ONLY = ("math_topic", "context", "solve_steps")
# fields the LLM classifier assigns / fields computed by code
CLASSIFIED = RW_ONLY + MATH_ONLY + ("tags", "difficulty_score")
DERIVED = ("visual_kind", "reading_level", "est_time_s", "taxonomy_version", "calculator")
NEW_FIELDS = ("passage_topic", "passage_genre", "reading_level", "stem_form", "distractor_types", "math_topic", "context", "visual_kind",
              "solve_steps", "calculator", "est_time_s", "difficulty_score", "tags", "taxonomy_version")

# NB: TAXONOMY has 19 math skills (not 14); all are covered (a test enforces it).
MATH_TOPICS: dict[str, tuple[str, ...]] = {
    "Linear equations in one variable": ("solving_equations", "no_or_infinite_solutions", "word_problems", "literal_equations"),
    "Linear functions": ("slope", "intercepts", "linear_models", "function_evaluation"),
    "Linear equations in two variables": ("line_equations", "interpreting_lines", "parallel_perpendicular", "word_problems"),
    "Systems of two linear equations in two variables": ("solving_systems", "number_of_solutions", "system_word_problems", "system_parameters"),
    "Linear inequalities in one or two variables": ("one_variable", "two_variable_regions", "inequality_word_problems"),
    "Equivalent expressions": ("factoring", "expanding_simplifying", "exponents_radicals", "rational_expressions"),
    "Nonlinear equations in one variable and systems of equations in two variables": (
        "quadratics", "radical_rational_equations", "line_parabola_systems", "exponential_equations"),
    "Nonlinear functions": ("quadratic_functions", "exponential_functions", "polynomial_functions", "function_transformations"),
    "Ratios, rates, proportional relationships, and units": ("unit_conversion", "rates", "proportions", "ratio_word_problems"),
    "Percentages": ("percent_change", "percent_of", "interest_growth", "percent_tables"),
    "One-variable data: distributions and measures of center and spread": ("mean_median", "spread", "distribution_shape", "data_changes"),
    "Two-variable data: models and scatterplots": ("line_of_best_fit", "scatterplot_interpretation", "model_prediction", "model_choice"),
    "Probability and conditional probability": ("simple_probability", "conditional_table", "compound_events"),
    "Inference from sample statistics and margin of error": ("sample_estimates", "margin_of_error", "population_generalization"),
    "Evaluating statistical claims: observational studies and experiments": ("study_design", "causation_vs_association", "random_sampling_assignment"),
    "Area and volume": ("area", "volume", "surface_area_composite", "scale_similarity"),
    "Lines, angles, and triangles": ("angle_relationships", "triangle_properties", "similarity_congruence", "parallel_lines"),
    "Right triangles and trigonometry": ("pythagorean", "trig_ratios", "special_right_triangles", "similar_right_triangles"),
    "Circles": ("arcs_sectors", "circle_equations", "central_inscribed_angles", "tangents_chords"),
}


SKILL_STEM_FORMS = {  # allowed stem_form values per R&W skill; a single value is filled in by code
    "Words in Context": ("word_meaning",), "Text Structure and Purpose": ("text_structure",), "Cross-Text Connections": ("cross_text",),
    "Central Ideas and Details": ("main_idea",), "Command of Evidence": ("evidence_textual", "evidence_quantitative"),
    "Inferences": ("inference",), "Boundaries": ("boundaries",), "Form, Structure, and Sense": ("form_structure_sense",),
    "Rhetorical Synthesis": ("rhetorical_synthesis",), "Transitions": ("transition",)}


def band_for(score: int) -> Optional[str]:
    return next((k for k, (lo, hi) in DIFFICULTY_BANDS.items() if lo <= score <= hi), None)


def visual_kind_of(visual) -> str:
    """visual.spec.kind -> enum slug (geometry shapes are all `geometry`); `none` when there is no visual."""
    k = ((visual or {}).get("spec") or {}).get("kind") if isinstance(visual, dict) else None
    return k if k in VISUAL_KINDS else "none"


def _syllables(w: str) -> int:
    w = w.lower()
    w = w[:-1] if len(w) > 3 and w.endswith("e") else w
    return max(1, len(re.findall(r"[aeiouy]+", w)))


def reading_level(text: str) -> Optional[float]:
    """Flesch-Kincaid grade level (1 decimal, floored at 0); None for empty text."""
    words = re.findall(r"[A-Za-z][A-Za-z'-]*", text or "")
    if not words:
        return None
    sentences = max(1, len(re.findall(r"[.!?]+(?:\s|$)", text)))
    gl = 0.39 * len(words) / sentences + 11.8 * sum(map(_syllables, words)) / len(words) - 15.59
    return round(max(0.0, gl), 1)


def derive(d: dict) -> dict:
    """Deterministic fields from a (raw) question/doc dict: pure, no LLM. reading_level is None without a passage (or for math)."""
    math_ = d.get("section") == "math"
    p = d.get("passage")
    return {"visual_kind": visual_kind_of(d.get("visual")),
            "reading_level": reading_level(f"{p}\n{d.get('stem') or ''}") if (p and not math_) else None,
            "est_time_s": DEFAULT_EST_TIME_S, "taxonomy_version": TAXONOMY_VERSION, "calculator": True if math_ else None}


# ---------------------------------------------------------------- field reference (SAT_DATA_FIELDS.md / .csv)
def F(type_, allowed, who, section, purpose, tr):
    return {"type": type_, "allowed": allowed, "who": who, "section": section, "purpose": purpose, "tr": tr}


_E = " | ".join
FIELD_DOCS: dict[str, dict] = {
    "id": F("string", "any", "pipeline", "both", "Slot id inside a generation session (the Firestore document id is a content hash of stem+passage).", "Oturumdaki soru sıra no; Firestore belge kimliği ayrıca içerik özetidir."),
    "section": F("string", "rw | math", "pipeline", "both", "Test section: Reading and Writing or Math (set by code from the plan slot).", "Sorunun Okuma-Yazma mı Matematik mi olduğunu söyler."),
    "tur": F("string", "eng | math", "derived", "both", "Subject type derived from section (rw -> eng, math -> math).", "Ders türü; section alanından otomatik türer, filtrelemeyi kolaylaştırır."),
    "module": F("int", "1 | 2", "pipeline", "both", "Adaptive module of the test the question belongs to.", "Sorunun hangi modülde (1 veya 2) yer aldığı."),
    "difficulty": F("string", "easy | medium | hard", "pipeline", "both", "Coarse difficulty requested by the blueprint.", "Kaba zorluk seviyesi; soru dengesi için kullanılır."),
    "domain": F("string", "official SAT domain name", "pipeline", "both", "Official SAT content domain (see TAXONOMY).", "Resmi SAT alanı (ör. Algebra)."),
    "skill": F("string", "official SAT skill name", "pipeline", "both", "Official SAT skill inside the domain.", "Resmi SAT konu başlığı."),
    "passage": F("string | null", "free text", "generator", "rw", "Passage or text the question refers to (null for math and stand-alone items).", "Soruya eşlik eden metin; matematikte genelde boş."),
    "stem": F("string", "free text", "generator", "both", "The question text itself.", "Soru kökü (asıl soru metni)."),
    "answer_type": F("string", "mcq | grid_in", "pipeline", "both", "Multiple choice (A-D) or student-produced numeric response.", "Çoktan seçmeli mi yoksa sayı yazılan cevap mı."),
    "options": F("map | null", "keys A-D", "generator", "both", "Answer choices; null for grid_in.", "Seçenekler; grid_in sorularda boştur."),
    "options.A": F("string", "free text", "generator", "both", "Choice A text.", "A şıkkının metni."),
    "options.B": F("string", "free text", "generator", "both", "Choice B text.", "B şıkkının metni."),
    "options.C": F("string", "free text", "generator", "both", "Choice C text.", "C şıkkının metni."),
    "options.D": F("string", "free text", "generator", "both", "Choice D text.", "D şıkkının metni."),
    "correct_answer": F("string", "A-D, or number/fraction for grid_in", "generator", "both", "The key.", "Doğru cevap."),
    "explanation": F("string", "free text", "generator", "both", "Worked rationale shown after answering.", "Çözüm açıklaması."),
    "visual": F("map | null", "spec + svg", "generator", "both", "Optional figure (graph, table, geometry) attached to the question.", "Soruya eklenen şekil/grafik; yoksa boş."),
    "visual.spec": F("map", "kind-specific spec", "generator", "math", "Machine-readable figure description; its kind drives visual_kind.", "Şeklin makine tarafından okunur tarifi."),
    "visual.svg": F("string", "SVG markup", "pipeline", "math", "Rendered SVG of the figure.", "Şeklin çizilmiş SVG hâli."),
    "session_id": F("string", "free text", "pipeline", "both", "Generation session that wrote the document.", "Sorunun hangi üretim oturumundan geldiği."),
    "passage_topic": F("string | null", _E(PASSAGE_TOPICS), "classifier", "rw", "Subject area of the passage.", "Metnin konu alanı; konu dengesini ölçer."),
    "passage_genre": F("string | null", _E(PASSAGE_GENRES), "classifier", "rw", "Literary/text genre of the passage.", "Metnin türü (kurgu, deneme, şiir...)."),
    "reading_level": F("float | null", "Flesch-Kincaid grade, >= 0", "derived", "rw", "Reading difficulty of passage + stem, computed by formula (null without passage).", "Metin+soru okuma zorluğu (okul sınıfı düzeyi), formülle hesaplanır."),
    "stem_form": F("string | null", _E(STEM_FORMS), "classifier", "rw", "Question form / what the stem asks the student to do (skills with a single form get it from code).", "Soru kalıbı (ana fikir, çıkarım, geçiş...)."),
    "distractor_types": F("list[string] | null", _E(DISTRACTOR_TYPES), "classifier", "rw", "How the wrong choices are wrong (rw multiple choice only).", "Yanlış şıkların nasıl yanlış olduğu; çeldirici kalitesini izler."),
    "math_topic": F("string | null", "see MATH_TOPICS[skill]", "classifier", "math", "Finer sub-topic within the math skill.", "Matematik konusunun alt başlığı."),
    "context": F("string | null", _E(CONTEXTS), "classifier", "math", "Setting of the math problem.", "Problemin bağlamı (saf matematik, bilim, gerçek hayat...)."),
    "visual_kind": F("string", _E(VISUAL_KINDS), "derived", "both", "Kind of figure; derived from visual.spec.kind, none without visual.", "Şeklin türü; görselin spec alanından türer."),
    "solve_steps": F("int | null", "1-8", "classifier", "math", "Approximate number of solution steps.", "Çözüm için yaklaşık adım sayısı."),
    "calculator": F("bool | null", "true", "derived", "math", "Calculator allowed. Always true for math questions for now (every digital-SAT math item allows one); null for rw.", "Hesap makinesi serbest mi (dijital SAT'ta hep evet)."),
    "est_time_s": F("int", "1-600 (currently always 60)", "derived", "both", "Estimated solving time in seconds. FIXED at 60 for every question for now (owner decision); not estimated per question.", "Tahmini çözüm süresi (şimdilik hepsi 60 sn)."),
    "difficulty_score": F("int | null", "1-10; easy 1-3, medium 4-7, hard 8-10", "classifier", "both", "Fine difficulty consistent with `difficulty`. A RELATIVE RANK within the band (not an absolute scale): backfilled scores are re-spread evenly inside the band by a computable proxy when they cluster.", "1-10 ince zorluk puanı; difficulty bandıyla uyumlu."),
    "tags": F("list[string] | null", f"up to {MAX_TAGS} snake_case slugs", "classifier", "both", "Short free-form English keywords.", "Kısa İngilizce anahtar kelimeler."),
    "taxonomy_version": F("int", "1", "derived", "both", "Version of this metadata scheme the fields follow.", "Bu alan şemasının sürümü."),
    "meta.blueprint_id": F("string | null", "free text", "pipeline", "both", "Blueprint the question was generated from.", "Sorunun üretildiği şablonun kimliği."),
    "meta.provider": F("string | null", "gemini | groq | cohere | nvidia | claude | ...", "pipeline", "both", "LLM provider that wrote the question.", "Soruyu yazan LLM sağlayıcı."),
    "meta.model": F("string | null", "free text", "pipeline", "both", "Model name used.", "Kullanılan model adı."),
    "meta.created_at": F("string", "ISO-8601 UTC", "pipeline", "both", "Creation time.", "Oluşturulma zamanı."),
    "meta.originality_score": F("float | null", "0-1", "pipeline", "both", "Similarity-based originality score.", "Özgünlük puanı (1 = tamamen özgün)."),
}
_HEAD = ("key", "type", "allowed_values", "filled_by", "section", "purpose", "ne_ise_yarar")


def fields_doc_files(out_dir) -> list[Path]:
    """Write SAT_DATA_FIELDS.md and .csv from FIELD_DOCS; returns the paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rows = [(k, v["type"], v["allowed"], v["who"], v["section"], v["purpose"], v["tr"]) for k, v in FIELD_DOCS.items()]
    esc = lambda s: str(s).replace("|", "\\|")  # noqa: E731
    md = ["# SAT data fields", "", "Generated by `python -m sat_engine --fields-doc` from `FIELD_DOCS` in `sat_engine/taxonomy.py`. Do not edit by hand.", "",
          "filled_by: generator (LLM question writer) | derived (computed in code from other fields) | classifier (LLM metadata pass: backfill for old docs, and any soft field a new question left empty) | pipeline (set by code from the plan slot / session).", "",
          "| " + " | ".join(_HEAD) + " |", "|" + "---|" * len(_HEAD)] + ["| " + " | ".join(esc(c) for c in r) + " |" for r in rows]
    p_md, p_csv = out / "SAT_DATA_FIELDS.md", out / "SAT_DATA_FIELDS.csv"
    p_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    with p_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(_HEAD)
        w.writerows(rows)
    return [p_md, p_csv]
