"""`python -m sat_engine --options-doc`: SAT_CATEGORY_OPTIONS.md/.csv = every categorisation and its allowed options (EN + TR meaning)."""
from __future__ import annotations

import csv
from pathlib import Path

from . import remediation as rm
from . import taxonomy as tx
from .schema import TAXONOMY

# value -> (English meaning, Turkce anlam)
DOMAINS = {
    "Craft and Structure": ("How words, text structure and multiple texts build meaning", "Kelime, metin yapısı ve metinler arası ilişki"),
    "Information and Ideas": ("Understanding, inferring from and using evidence in a text", "Metinden bilgi, çıkarım ve kanıt kullanma"),
    "Standard English Conventions": ("Grammar, punctuation and sentence structure", "Dil bilgisi, noktalama ve cümle yapısı"),
    "Expression of Ideas": ("Making writing effective: synthesis and transitions", "Yazıyı etkili kılma: sentez ve geçişler"),
    "Algebra": ("Linear equations, functions, systems and inequalities", "Doğrusal denklem, fonksiyon, sistem ve eşitsizlikler"),
    "Advanced Math": ("Equivalent expressions, nonlinear equations and functions", "Denk ifadeler, doğrusal olmayan denklem ve fonksiyonlar"),
    "Problem-Solving and Data Analysis": ("Ratios, percentages, statistics and probability", "Oran, yüzde, istatistik ve olasılık"),
    "Geometry and Trigonometry": ("Area, volume, lines, angles, triangles, trigonometry, circles", "Alan, hacim, doğru, açı, üçgen, trigonometri, çember"),
}
SKILLS = {
    "Cross-Text Connections": ("Relate two short texts to each other", "İki kısa metin arasındaki ilişkiyi kurma"),
    "Text Structure and Purpose": ("Why the author built the text this way / what a part does", "Metnin yapısı ve yazarın amacı"),
    "Words in Context": ("Pick the word or phrase that fits the context best", "Bağlama en uygun kelime/ifadeyi seçme"),
    "Central Ideas and Details": ("Find the main idea or a supporting detail", "Ana fikir veya destekleyici ayrıntıyı bulma"),
    "Command of Evidence": ("Choose the evidence (text or data) that supports a claim", "Bir iddiayı destekleyen kanıtı (metin/veri) seçme"),
    "Inferences": ("Draw the logical conclusion the text supports", "Metnin desteklediği mantıksal sonucu çıkarma"),
    "Boundaries": ("Punctuation and sentence boundaries", "Noktalama ve cümle sınırları"),
    "Form, Structure, and Sense": ("Verb forms, agreement, pronouns, modifiers", "Fiil biçimi, uyum, zamir, niteleyiciler"),
    "Rhetorical Synthesis": ("Combine given notes into a sentence that meets a goal", "Verilen notları bir amaca uygun cümlede birleştirme"),
    "Transitions": ("Choose the logical connecting word or phrase", "Mantıksal bağlaç/geçiş ifadesini seçme"),
    "Linear equations in one variable": ("Solve and interpret one-variable linear equations", "Tek bilinmeyenli doğrusal denklemler"),
    "Linear functions": ("Slope, intercept and models given as f(x)", "Eğim, kesişim ve f(x) modelleri"),
    "Linear equations in two variables": ("Lines, their equations and meaning", "Doğrular, denklemleri ve anlamları"),
    "Systems of two linear equations in two variables": ("Solve and analyse two-equation systems", "İki denklemli sistemleri çözme/inceleme"),
    "Linear inequalities in one or two variables": ("Solve and graph linear inequalities", "Doğrusal eşitsizlikleri çözme/çizme"),
    "Equivalent expressions": ("Rewrite expressions in equivalent forms", "İfadeleri denk biçimlere dönüştürme"),
    "Nonlinear equations in one variable and systems of equations in two variables": ("Quadratic/radical/rational/exponential equations and mixed systems", "İkinci derece, köklü, rasyonel, üstel denklemler ve karma sistemler"),
    "Nonlinear functions": ("Quadratic, exponential, polynomial functions and transformations", "İkinci derece, üstel, polinom fonksiyonlar ve dönüşümler"),
    "Ratios, rates, proportional relationships, and units": ("Ratios, rates, proportions, unit conversion", "Oran, hız, orantı, birim dönüşümü"),
    "Percentages": ("Percent of, percent change, interest and growth", "Yüzde, yüzde değişim, faiz ve büyüme"),
    "One-variable data: distributions and measures of center and spread": ("Mean, median, spread and distribution shape", "Ortalama, ortanca, yayılım ve dağılım şekli"),
    "Two-variable data: models and scatterplots": ("Scatterplots, lines of best fit and models", "Saçılım grafiği, en iyi uyum doğrusu ve modeller"),
    "Probability and conditional probability": ("Probability of events, tables, compound events", "Olay olasılığı, tablolar, bileşik olaylar"),
    "Inference from sample statistics and margin of error": ("Estimate a population from a sample, margin of error", "Örneklemden popülasyon tahmini, hata payı"),
    "Evaluating statistical claims: observational studies and experiments": ("Judge study design and causal claims", "Çalışma tasarımı ve nedensellik iddialarını değerlendirme"),
    "Area and volume": ("Areas, volumes, surface area, scaling", "Alan, hacim, yüzey alanı, ölçekleme"),
    "Lines, angles, and triangles": ("Angle relations, triangle properties, similarity", "Açı ilişkileri, üçgen özellikleri, benzerlik"),
    "Right triangles and trigonometry": ("Pythagorean theorem, sine/cosine/tangent", "Pisagor, sinüs/kosinüs/tanjant"),
    "Circles": ("Arcs, sectors, circle equations, angles, tangents", "Yay, daire dilimi, çember denklemi, açılar, teğet"),
}
PASSAGE_TOPICS = {
    "literature": ("Fiction, poetry or literary prose", "Kurgu, şiir veya edebi düzyazı"),
    "history_social_studies": ("History, civics, economics, sociology, psychology, geography", "Tarih, yurttaşlık, ekonomi, sosyoloji, psikoloji, coğrafya"),
    "humanities": ("Arts, music, architecture, philosophy, linguistics", "Sanat, müzik, mimari, felsefe, dilbilim"),
    "science": ("Natural, physical, life or earth science, technology", "Doğa, fizik, yaşam veya yer bilimleri, teknoloji"),
}
PASSAGE_GENRES = {
    "fiction": ("Story or novel excerpt", "Hikâye veya roman parçası"), "biography": ("Account of a real person's life", "Gerçek bir kişinin yaşam öyküsü"),
    "essay": ("Argumentative or reflective essay", "Savunmacı veya düşünsel deneme"), "research_summary": ("Summary of a study and its findings", "Bir araştırmanın ve bulgularının özeti"),
    "poetry": ("Poem or verse", "Şiir"), "speech": ("Spoken address or lecture", "Konuşma veya ders metni"),
    "informational": ("Neutral explanatory text", "Tarafsız açıklayıcı metin"), "other": ("None of the above", "Diğerleri"),
}
STEM_FORMS = {
    "word_meaning": ("Which word best completes the text", "Metni en iyi tamamlayan kelime"), "main_idea": ("What is the main idea", "Ana fikir nedir"),
    "text_structure": ("Function or structure of the text/part", "Metnin/bölümün işlevi veya yapısı"), "cross_text": ("How text 2 responds to text 1", "2. metnin 1. metne yaklaşımı"),
    "evidence_textual": ("Which quotation supports the claim", "Hangi alıntı iddiayı destekler"), "evidence_quantitative": ("Which data point from the table/graph supports the claim", "Tablo/grafikteki hangi veri iddiayı destekler"),
    "inference": ("What logically follows from the text", "Metinden mantıksal olarak ne çıkar"), "boundaries": ("Choose the correctly punctuated version", "Doğru noktalanmış seçeneği seç"),
    "form_structure_sense": ("Choose the grammatically correct form", "Dil bilgisi açısından doğru biçimi seç"), "transition": ("Choose the logical transition", "Mantıklı geçiş ifadesini seç"),
    "rhetorical_synthesis": ("Which sentence best uses the notes to reach a goal", "Notları amaca uygun kullanan cümle hangisi"), "other": ("Any other form", "Diğer kalıplar"),
}
DISTRACTOR_TYPES = {
    "too_extreme": ("Wrong choice goes too far (absolute wording)", "Aşırı/mutlak ifade nedeniyle yanlış"), "out_of_scope": ("Not supported by the text", "Metinde dayanağı yok"),
    "wrong_inference": ("Illogical conclusion from the text", "Metinden yanlış çıkarım"), "partial_truth": ("Correct in part, wrong overall", "Kısmen doğru, bütün olarak yanlış"),
    "reversed_relation": ("Reverses cause/effect or comparison", "Neden-sonuç/karşılaştırmayı tersine çevirir"), "wrong_register": ("Wrong tone or word level", "Yanlış üslup/ton"),
    "grammar_violation": ("Breaks a grammar or punctuation rule", "Dil bilgisi/noktalama kuralını bozar"), "other": ("Any other flaw", "Diğer"),
}
CONTEXTS = {
    "pure_math": ("No story: abstract numbers, equations, figures", "Hikâyesiz, soyut matematik"), "science": ("Set in a science scenario", "Bilim senaryosu içinde"),
    "social_science": ("Set in a social-studies scenario", "Sosyal bilimler senaryosu içinde"), "real_life": ("Set in a real-world scenario", "Gerçek hayat senaryosu içinde"),
}
VISUAL_KINDS = {
    "none": ("No figure", "Şekil yok"), "function_graph": ("Graph of a function", "Fonksiyon grafiği"), "scatter_with_line": ("Scatterplot with a fitted line", "Doğru uydurulmuş saçılım grafiği"),
    "bar_chart": ("Bar chart", "Sütun grafiği"), "histogram": ("Histogram", "Histogram"), "dot_plot": ("Dot plot", "Nokta grafiği"), "table": ("Data table", "Veri tablosu"),
    "number_line": ("Number line", "Sayı doğrusu"), "coordinate_lines": ("Lines on the coordinate plane", "Koordinat düzleminde doğrular"),
    "geometry": ("Geometric figure (triangle, polygon, solid...)", "Geometrik şekil (üçgen, çokgen, katı...)"), "circle_sector": ("Circle with a sector/arc", "Daire dilimi/yay içeren çember"),
}
BANDS = {"easy": ("Official Easy: score-report levels 1-3", "Resmi Kolay: skor raporu 1-3"), "medium": ("Official Medium: levels 4-5", "Resmi Orta: 4-5"),
         "hard": ("Official Hard: levels 6-7", "Resmi Zor: 6-7")}
MATH_TOPICS = {
    "solving_equations": ("Solve for the unknown", "Bilinmeyeni bulma"), "no_or_infinite_solutions": ("When an equation has no / infinitely many solutions", "Çözümsüz / sonsuz çözümlü denklem"),
    "word_problems": ("Set up and solve from a story", "Hikâyeden denklem kurup çözme"), "literal_equations": ("Solve for one letter in a formula", "Formülde bir harfi çekme"),
    "slope": ("Slope / rate of change", "Eğim / değişim hızı"), "intercepts": ("x- and y-intercepts", "Eksenleri kesim noktaları"), "linear_models": ("Interpret a linear model", "Doğrusal modeli yorumlama"),
    "function_evaluation": ("Evaluate or compose f(x)", "f(x) değeri hesaplama"), "line_equations": ("Write the equation of a line", "Doğru denklemi yazma"),
    "interpreting_lines": ("Meaning of line features in context", "Doğrunun bağlamdaki anlamı"), "parallel_perpendicular": ("Parallel / perpendicular lines", "Paralel / dik doğrular"),
    "solving_systems": ("Find the solution of a system", "Sistemin çözümünü bulma"), "number_of_solutions": ("How many solutions a system has", "Sistemin çözüm sayısı"),
    "system_word_problems": ("System from a story", "Hikâyeden sistem kurma"), "system_parameters": ("Find a parameter for a given outcome", "İstenen sonuç için parametre bulma"),
    "one_variable": ("One-variable inequality", "Tek değişkenli eşitsizlik"), "two_variable_regions": ("Solution region of a two-variable inequality", "İki değişkenli eşitsizlik bölgesi"),
    "inequality_word_problems": ("Inequality from a story", "Hikâyeden eşitsizlik"), "factoring": ("Factor an expression", "Çarpanlara ayırma"),
    "expanding_simplifying": ("Expand and simplify", "Açma ve sadeleştirme"), "exponents_radicals": ("Exponent and radical rules", "Üs ve kök kuralları"),
    "rational_expressions": ("Simplify/combine rational expressions", "Rasyonel ifadeleri sadeleştirme"), "quadratics": ("Solve quadratic equations", "İkinci derece denklemleri çözme"),
    "radical_rational_equations": ("Radical or rational equations", "Köklü veya rasyonel denklemler"), "line_parabola_systems": ("Line-and-parabola system", "Doğru-parabol sistemi"),
    "exponential_equations": ("Solve exponential equations", "Üstel denklemleri çözme"), "quadratic_functions": ("Vertex, roots, forms of a quadratic", "Parabolün tepe/kökleri/biçimleri"),
    "exponential_functions": ("Growth/decay functions", "Büyüme/azalma fonksiyonları"), "polynomial_functions": ("Zeros and factors of polynomials", "Polinom kökleri ve çarpanları"),
    "function_transformations": ("Shifts, stretches, reflections", "Öteleme, esnetme, yansıma"), "unit_conversion": ("Convert units", "Birim dönüştürme"),
    "rates": ("Rates such as speed or price per unit", "Hız/birim fiyat gibi oranlar"), "proportions": ("Proportional reasoning", "Orantısal düşünme"), "ratio_word_problems": ("Ratios in stories", "Hikâyelerde oran"),
    "percent_change": ("Percent increase/decrease", "Yüzde artış/azalış"), "percent_of": ("Find a percent or the whole", "Yüzde veya bütünü bulma"), "interest_growth": ("Simple/compound interest and growth", "Basit/bileşik faiz ve büyüme"),
    "percent_tables": ("Percentages from a table", "Tablodan yüzde"), "mean_median": ("Mean, median, mode", "Ortalama, ortanca, tepe değer"), "spread": ("Range, standard deviation, IQR", "Açıklık, standart sapma, çeyrekler açıklığı"),
    "distribution_shape": ("Skew and shape of a distribution", "Dağılımın çarpıklığı/şekli"), "data_changes": ("Effect of changing the data", "Veri değişince istatistiğin değişimi"),
    "line_of_best_fit": ("Line of best fit", "En iyi uyum doğrusu"), "scatterplot_interpretation": ("Read a scatterplot", "Saçılım grafiğini okuma"), "model_prediction": ("Predict with a model", "Modelle tahmin"),
    "model_choice": ("Choose linear/quadratic/exponential model", "Uygun modeli seçme"), "simple_probability": ("Probability of one event", "Tek olay olasılığı"),
    "conditional_table": ("Conditional probability from a table", "Tablodan koşullu olasılık"), "compound_events": ("Several events together", "Birleşik olaylar"),
    "sample_estimates": ("Estimate a population value", "Popülasyon değeri tahmini"), "margin_of_error": ("Use the margin of error", "Hata payını kullanma"),
    "population_generalization": ("Who a conclusion applies to", "Sonucun kime genellenebileceği"), "study_design": ("Judge a study's design", "Çalışma tasarımını değerlendirme"),
    "causation_vs_association": ("Cause versus correlation", "Nedensellik / ilişki ayrımı"), "random_sampling_assignment": ("Random sampling vs random assignment", "Rastgele örnekleme / atama"),
    "area": ("Area of plane figures", "Düzlemsel şekillerin alanı"), "volume": ("Volume of solids", "Katı cisimlerin hacmi"), "surface_area_composite": ("Surface area / composite solids", "Yüzey alanı / bileşik cisimler"),
    "scale_similarity": ("Scaling lengths, areas, volumes", "Uzunluk/alan/hacim ölçekleme"), "angle_relationships": ("Angles at lines and points", "Doğru ve noktada açılar"),
    "triangle_properties": ("Angle sum, inequality, isosceles", "Açı toplamı, eşitsizlik, ikizkenar"), "similarity_congruence": ("Similar and congruent triangles", "Benzer ve eş üçgenler"),
    "parallel_lines": ("Parallel lines cut by a transversal", "Kesenli paralel doğrular"), "pythagorean": ("Pythagorean theorem", "Pisagor teoremi"), "trig_ratios": ("Sine, cosine, tangent", "Sinüs, kosinüs, tanjant"),
    "special_right_triangles": ("30-60-90 and 45-45-90", "30-60-90 ve 45-45-90 üçgenleri"), "similar_right_triangles": ("Similar right triangles", "Benzer dik üçgenler"),
    "arcs_sectors": ("Arc length and sector area", "Yay uzunluğu ve daire dilimi alanı"), "circle_equations": ("Equation of a circle", "Çember denklemi"),
    "central_inscribed_angles": ("Central and inscribed angles", "Merkez ve çevre açılar"), "tangents_chords": ("Tangents and chords", "Teğet ve kirişler"),
}
SOLVE_STEPS = {str(n): (f"About {n} step(s) to solve", f"Çözüm için yaklaşık {n} adım") for n in range(tx.SOLVE_STEPS_RANGE[0], tx.SOLVE_STEPS_RANGE[1] + 1)}
SCALE = {str(n): ((f"Official score-report level {n} ({b})", f"Resmi skor raporu seviyesi {n} ({b})")) for b, (lo, hi) in tx.DIFFICULTY_BANDS.items() for n in range(lo, hi + 1)}

_HEAD = ("category", "option", "applies_to", "source", "meaning_en", "anlam_tr")


def rows() -> list[tuple]:
    """(category, option, applies_to, source, EN, TR). source: official = College Board's own category; ours = our own categorisation."""
    r = []
    add = lambda cat, opts, to, src, extra=lambda k: "": r.extend((cat, k, to if not callable(to) else to(k), src, v[0] + extra(k), v[1]) for k, v in opts.items())  # noqa: E731
    for sec, doms in TAXONOMY.items():
        for dom, skills in doms.items():
            r.append(("domain", dom, sec, "official", *DOMAINS[dom]))
            r += [("skill", s, f"{sec} / {dom}", "official", *SKILLS[s]) for s in skills]
    add("passage_topic", PASSAGE_TOPICS, "rw", "official")
    add("passage_genre", PASSAGE_GENRES, "rw", "ours")
    add("stem_form", STEM_FORMS, lambda k: "rw: " + (", ".join(s for s, f in tx.SKILL_STEM_FORMS.items() if k in f) or "any skill (fallback)"), "ours")
    add("distractor_types", DISTRACTOR_TYPES, "rw (mcq)", "ours")
    for dom, skills in TAXONOMY["math"].items():
        for s in skills:
            r += [("math_topic", t, f"math / {s}", "ours", *MATH_TOPICS[t]) for t in tx.MATH_TOPICS[s]]
    add("context", CONTEXTS, "math", "ours", lambda k: f" (target share {tx.CONTEXT_SHARES[k]:.0%})")
    add("solve_steps", SOLVE_STEPS, "math", "ours")
    add("visual_kind", VISUAL_KINDS, "math (figure)", "ours")
    for sk, ts in rm.MATH_SUBSKILLS.items():
        r += [("math_subskill", v.id, f"math / {sk} / {t}", "ours", v.desc, "") for t, vs in ts.items() for v in vs]
    for sk, vs in rm.RW_TECHNIQUES.items():
        r += [("rw_technique", v.id, f"rw / {sk}", "ours", v.desc, "") for v in vs]
    for sk, vs in rm.RW_SUBSKILLS.items():
        r += [("rw_subskill", v.id, f"rw / {sk}", "ours", v.desc, "") for v in vs]
    for sec, vs in rm.MISTAKE_TYPES.items():
        r += [("mistake_type", v.id, sec, "ours", v.desc, "") for v in vs]
    for pt, d in rm.READING_SUGGESTIONS.items():
        r += [("reading_suggestion", x, f"rw / passage_topic={pt} / {f}", "ours", "STUDY SUGGESTION (not exam content)", "") for f in ("areas", "example_authors_works", "techniques") for x in d[f]]
    add("difficulty", BANDS, "both", "official")
    add("difficulty_score", SCALE, "both", "official-scale")
    return r


def options_doc_files(out_dir) -> list[Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rs = rows()
    esc = lambda s: str(s).replace("|", "\\|")  # noqa: E731
    md = ["# SAT category options", "",
          "Generated by `python -m sat_engine --options-doc` from `sat_engine/taxonomy.py` and `sat_engine/optionsdoc.py`. Do not edit by hand.", "",
          "source: official = a College Board category | official-scale = follows the official 1-7 score-report scale (Easy 1-3, Medium 4-5, Hard 6-7) | ours = our own categorisation. "
          "All generated questions are ORIGINAL (never copied). Official facts: ~30% of Math items are set in context; questions are ordered easiest to hardest inside each module.", ""]
    cat = None
    for row in rs:
        if row[0] != cat:
            cat = row[0]
            md += ["", f"## {cat}", "", "| " + " | ".join(_HEAD[1:]) + " |", "|" + "---|" * (len(_HEAD) - 1)]
        md.append("| " + " | ".join(esc(c) for c in row[1:]) + " |")
    p_md, p_csv = out / "SAT_CATEGORY_OPTIONS.md", out / "SAT_CATEGORY_OPTIONS.csv"
    p_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    with p_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(_HEAD)
        w.writerows(rs)
    return [p_md, p_csv]
