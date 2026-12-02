"""Remediation vocabularies (controlled, stable ASCII snake_case ids - NEVER rename an id, only add): math sub-skills per (skill, math_topic),
R&W techniques / grammar sub-skills per skill, mistake types and reading STUDY SUGGESTIONS. Pure data: no imports from the rest of the package.
Each entry = Vocab(id, name, desc); `name` is derived from the id, `desc` is the one-line meaning. Source strings are `id: description`."""
from __future__ import annotations

import re
from typing import NamedTuple


class Vocab(NamedTuple):
    id: str
    name: str
    desc: str


SubSkill = Technique = MistakeType = Vocab
ID_RE = re.compile(r"[a-z][a-z0-9_]{2,60}")


def _v(block: str) -> list[Vocab]:
    out = []
    for line in block.strip().splitlines():
        i, d = (x.strip() for x in line.split(":", 1))
        out.append(Vocab(i, i.replace("_", " ").capitalize(), d))
    return out


# ------------------------------------------------------------------ math: MATH_SUBSKILLS[skill][math_topic] -> list[SubSkill]
# (keyed by skill first because some topic names, e.g. word_problems, exist under several skills; sub-skill ids are globally unique)
_M = {
    "Linear equations in one variable": {
        "solving_equations": """
isolate_variable_with_inverse_operations: undo operations in the right order to get the variable alone
distribute_and_combine_like_terms: expand brackets and collect like terms before solving
variables_on_both_sides: move variable terms to one side without sign mistakes
clear_fractions_and_decimals: multiply through by a common denominator or power of ten""",
        "no_or_infinite_solutions": """
recognize_no_solution_form: after simplifying, variable terms match but constants differ
recognize_infinite_solutions_form: both sides simplify to the identical expression
find_parameter_for_solution_count: choose the constant that makes the equation have no or infinitely many solutions""",
        "word_problems": """
translate_words_to_one_variable_equation: turn a verbal statement into a single-variable equation
define_variable_for_unknown: state clearly what the variable stands for
interpret_solution_in_context: say what the solved value means in the situation
check_solution_reasonableness: test the answer against the story (units, sign, size)""",
        "literal_equations": """
isolate_variable_in_formula: solve a formula for one named letter
treat_other_letters_as_constants: keep the other letters as if they were numbers while rearranging
rearrange_formula_with_fractions: clear denominators or invert correctly when the target letter sits in a fraction""",
    },
    "Linear functions": {
        "slope": """
compute_slope_from_two_points: rise over run using (y2-y1)/(x2-x1) with consistent order
read_slope_from_graph: count rise and run between two clear lattice points
interpret_slope_as_rate_of_change: say what the slope means per one unit of x in context
slope_sign_and_steepness: link positive/negative/zero slope and steepness to the line's look""",
        "intercepts": """
find_y_intercept_from_equation: set x = 0 or read b in y = mx + b
find_x_intercept_by_setting_y_zero: solve for x when y = 0
read_intercepts_from_graph: read where the line crosses each axis
interpret_y_intercept_as_starting_value: explain the y-intercept as the value at x = 0 in context""",
        "linear_models": """
build_linear_model_from_context: write f(x) = mx + b from a starting value and constant rate
interpret_model_parameters: explain what m and b mean in the situation
predict_with_linear_model: substitute an input to get an output
solve_model_for_input: find the input that gives a stated output""",
        "function_evaluation": """
substitute_input_into_function: replace x with the given value and compute
solve_f_of_x_equals_value: set f(x) equal to a number and solve for x
read_function_value_from_table_or_graph: pull f(a) from a table or graph
evaluate_expression_inputs: evaluate f(a + b), f(2x) or f(x) + c correctly""",
    },
    "Linear equations in two variables": {
        "line_equations": """
write_line_from_slope_and_point: use point-slope or solve for b
write_line_from_two_points: find slope first, then the intercept
convert_standard_and_slope_intercept_forms: rearrange Ax + By = C and y = mx + b
write_line_equation_from_graph: read slope and intercept from a plotted line""",
        "interpreting_lines": """
interpret_point_on_line_in_context: explain what an (x, y) pair on the line means
interpret_coefficients_in_standard_form: explain what A and B represent as per-unit amounts
interpret_intercepts_of_line_in_context: explain each axis crossing in the story
find_missing_coordinate_on_line: use the equation to find a missing x or y""",
        "parallel_perpendicular": """
parallel_lines_have_equal_slopes: recognize that parallel lines share a slope
perpendicular_slopes_are_negative_reciprocals: find the slope of a perpendicular line
write_parallel_or_perpendicular_line_through_point: build the new equation from slope and point""",
        "word_problems": """
model_two_quantity_constraint: write ax + by = c from a situation with two item types
identify_fixed_and_per_unit_amounts: separate a fixed fee from a per-unit rate
interpret_variable_meanings: say what x and y each count
find_solution_pair_meeting_condition: choose the (x, y) pair that satisfies the stated condition""",
    },
    "Systems of two linear equations in two variables": {
        "solving_systems": """
solve_system_by_substitution: replace one variable using the other equation
solve_system_by_elimination: add or subtract equations to cancel a variable
read_system_solution_from_graph: use the intersection point as the solution
solve_for_expression_of_variables: find a combination such as x + y directly without solving for each""",
        "number_of_solutions": """
compare_slopes_and_intercepts_of_system: decide the solution count from slopes and intercepts
recognize_parallel_lines_no_solution: same slope, different intercept means no solution
recognize_identical_lines_infinite_solutions: proportional equations mean infinitely many solutions""",
        "system_word_problems": """
translate_context_to_two_equations: write one equation for each given relationship
set_up_total_and_value_equations: pair a count equation with a price or value equation
interpret_solution_pair_in_context: say what each value of the solution means""",
        "system_parameters": """
find_constant_for_no_solution: choose the constant making the lines parallel and distinct
find_constant_for_infinite_solutions: choose the constant making the equations equivalent
find_coefficient_for_given_solution: substitute a known solution to solve for an unknown coefficient""",
    },
    "Linear inequalities in one or two variables": {
        "one_variable": """
solve_linear_inequality: isolate the variable using inequality-safe steps
reverse_sign_when_multiplying_by_negative: flip the inequality when multiplying or dividing by a negative
solve_compound_inequality: handle both bounds of a three-part inequality
interpret_solution_set_on_number_line: translate between the inequality and its graph""",
        "two_variable_regions": """
graph_boundary_line_solid_or_dashed: use solid for inclusive and dashed for strict inequalities
choose_shaded_side_with_test_point: decide the shaded half-plane by testing a point
check_point_in_solution_region: substitute a point to see whether it satisfies the inequality
interpret_feasible_region_in_context: read what points inside the region represent""",
        "inequality_word_problems": """
translate_at_least_at_most_phrases: map verbal limits to the right inequality sign
set_up_budget_or_capacity_constraint: write the constraint from totals and unit costs
interpret_greatest_or_least_whole_solution: choose the extreme integer that satisfies the constraint""",
    },
    "Equivalent expressions": {
        "factoring": """
factor_out_greatest_common_factor: pull out the largest shared factor first
factor_quadratic_trinomial: find two numbers that multiply and add to the needed values
factor_difference_of_squares: recognize a^2 - b^2 and factor it
factor_by_grouping: group terms to reveal a common binomial factor""",
        "expanding_simplifying": """
distribute_over_polynomials: multiply every term inside the brackets
foil_binomials: multiply two binomials without dropping the middle terms
combine_like_terms_carefully: add only terms with identical variable parts
handle_negative_signs_when_expanding: distribute a minus sign to every term""",
        "exponents_radicals": """
apply_product_quotient_power_rules: combine exponents correctly for the matching operation
negative_and_zero_exponents: rewrite x^-n as 1/x^n and x^0 as 1
simplify_radicals: pull perfect-square factors out of a root
rational_exponents_as_radicals: convert x^(m/n) to a root and a power""",
        "rational_expressions": """
cancel_common_factors_only: factor first, then cancel whole factors rather than terms
add_rational_expressions_with_common_denominator: add expressions that already share a denominator by combining the numerators over it
rewrite_rational_expression_as_quotient_plus_remainder: divide to expose the equivalent form
identify_excluded_values: find the inputs that make a denominator zero""",
    },
    "Nonlinear equations in one variable and systems of equations in two variables": {
        "quadratics": """
solve_quadratic_by_factoring: set to zero, factor, and use the zero-product property
apply_quadratic_formula: substitute a, b, c carefully with correct signs
complete_the_square: rewrite a quadratic to vertex or circle-ready form
use_discriminant_for_solution_count: relate b^2 - 4ac to the number of real solutions""",
        "radical_rational_equations": """
isolate_radical_then_square: get the root alone before squaring both sides
check_for_extraneous_solutions: substitute answers back to reject false ones
solve_rational_equation_by_clearing_denominators: multiply by the common denominator
find_excluded_values_in_rational_equation: rule out solutions that zero a denominator""",
        "line_parabola_systems": """
substitute_line_into_parabola: set the two expressions equal to find intersections
count_intersections_of_line_and_parabola: use the discriminant of the combined quadratic
interpret_intersection_points: report coordinates or just x or y as asked""",
        "exponential_equations": """
rewrite_with_common_base: express both sides with the same base
equate_exponents: set exponents equal once the bases match
apply_exponent_rules_while_solving: combine powers before comparing exponents
solve_for_unknown_exponent_in_context: find a time or exponent from a growth equation""",
    },
    "Nonlinear functions": {
        "quadratic_functions": """
read_vertex_from_vertex_form: take (h, k) from a(x - h)^2 + k with the right sign of h
find_zeros_from_factored_form: set each factor to zero
convert_between_quadratic_forms: move among standard, factored and vertex forms
interpret_maximum_or_minimum_in_context: explain the vertex as the greatest or least value""",
        "exponential_functions": """
identify_growth_or_decay_factor: tell growth from decay using the base or rate
interpret_initial_value_and_rate: explain a and b in a*b^x in context
build_exponential_model_from_context: write f(t) = a(1 + r)^t from a description
evaluate_exponential_at_time: substitute a time value and compute accurately""",
        "polynomial_functions": """
relate_zeros_to_factors: connect x = r to the factor (x - r)
apply_factor_and_remainder_theorem: use f(r) to test a factor or find a remainder
read_zeros_from_graph: find x-intercepts and their multiplicity
determine_end_behavior_and_degree: link leading term to the ends of the graph""",
        "function_transformations": """
horizontal_and_vertical_shifts: tell f(x - h) + k shifts correctly (including the sign of h)
reflections_across_axes: use -f(x) and f(-x) correctly
stretches_and_compressions: apply a factor to the output or the input
combine_transformations_into_equation: write the equation of a multi-step transformed graph""",
    },
    "Ratios, rates, proportional relationships, and units": {
        "unit_conversion": """
set_up_conversion_factor_with_cancelling_units: arrange fractions so unwanted units cancel
convert_squared_or_cubed_units: square or cube the conversion factor for area and volume
chain_multiple_conversions: link several conversion factors in one setup
convert_compound_rate_units: convert both numerator and denominator units of a rate""",
        "rates": """
compute_unit_rate: divide to get the amount per one unit
use_distance_rate_time_relationship: apply d = rt in any direction
compare_rates: put rates on the same unit before comparing
use_rate_to_find_total: multiply a rate by time or quantity to get a total""",
        "proportions": """
set_up_proportion_with_matching_units: place corresponding quantities in matching positions
cross_multiply_to_solve: solve a/b = c/d for the unknown
recognize_direct_proportion: see that y/x stays constant
scale_a_quantity_by_constant_factor: multiply by the scale factor consistently""",
        "ratio_word_problems": """
split_total_by_ratio_parts: divide a total using the sum of the ratio parts
distinguish_part_to_part_from_part_to_whole: read which two quantities the ratio compares
scale_mixture_or_recipe: scale all ingredients by one factor
find_missing_quantity_from_ratio: use the ratio and one known amount""",
    },
    "Percentages": {
        "percent_change": """
compute_percent_increase_or_decrease: use (new - old)/old as a percent
apply_percent_change_as_multiplier: use 1 + r or 1 - r as a single factor
chain_successive_percent_changes: multiply factors rather than adding percents
find_original_value_after_change: divide the final value by the multiplier""",
        "percent_of": """
convert_between_percent_and_decimal: move the decimal two places the right way
find_percent_of_a_quantity: multiply the whole by the decimal form
find_whole_from_part_and_percent: divide the part by the percent
distinguish_percent_from_percentage_points: tell a relative change from an absolute difference""",
        "interest_growth": """
apply_simple_interest: use principal times rate times time
apply_compound_interest_formula: use P(1 + r/n)^(nt) with the right n and t
interpret_growth_rate_per_period: say what r means for each time period
match_rate_period_to_compounding_period: align the rate and number of periods""",
        "percent_tables": """
read_percent_from_table_cell: locate the right row and column
compute_percent_of_row_or_column_total: choose the correct total as the denominator
compare_percentages_across_groups: compare shares, not raw counts""",
    },
    "One-variable data: distributions and measures of center and spread": {
        "mean_median": """
compute_mean: add values and divide by the count
find_median_of_ordered_data: order the data first and handle an even count
identify_mode_and_its_limits: find the most frequent value and know it may be absent, repeated or not central
find_missing_value_for_target_mean: use the total implied by the target mean""",
        "spread": """
compute_range: subtract the minimum from the maximum
compare_standard_deviation_by_spread: judge which data set is more spread out around its mean
interpret_interquartile_range: use Q3 - Q1 as the spread of the middle half
spread_unchanged_by_shifting: know that adding a constant to all values keeps the spread""",
        "distribution_shape": """
identify_skew_from_graph: tell left from right skew by the tail
relate_mean_and_median_to_skew: expect the mean to be pulled toward the tail
read_histogram_or_dot_plot: read counts from the bars or dots
describe_symmetry_and_outliers: spot symmetric shapes and extreme values""",
        "data_changes": """
effect_of_adding_or_removing_value_on_mean: judge how a new value shifts the mean
effect_of_outlier_on_mean_versus_median: know the mean moves more than the median
effect_of_scaling_or_shifting_all_values: track how center and spread change under transformations
effect_on_spread_of_a_change: decide whether a change widens or narrows the data""",
    },
    "Two-variable data: models and scatterplots": {
        "line_of_best_fit": """
interpret_slope_of_best_fit_line: explain the predicted change in y per unit of x
interpret_intercept_of_best_fit_line: explain the predicted y at x = 0 and when it makes sense
compare_point_to_line_residual: find whether a point lies above or below the line
choose_best_fit_line_from_scatterplot: pick the line that balances the points""",
        "scatterplot_interpretation": """
describe_association_direction_and_strength: tell positive, negative or weak association
read_values_from_scatterplot: read coordinates of plotted points accurately
identify_outliers_and_clusters: spot unusual points and groupings""",
        "model_prediction": """
substitute_into_model_to_predict: plug in an input to estimate an output
distinguish_interpolation_from_extrapolation: judge whether a prediction is inside the data range
compare_prediction_with_observed_value: compute the gap between model and data""",
        "model_choice": """
recognize_linear_pattern: see a constant difference in equal steps
recognize_exponential_pattern: see a constant ratio in equal steps
recognize_quadratic_pattern: see constant second differences (the differences themselves change by the same amount)
match_model_type_to_table_or_graph: pick linear, quadratic or exponential from data""",
    },
    "Probability and conditional probability": {
        "simple_probability": """
favorable_over_total_outcomes: divide favorable outcomes by all outcomes
use_complement_rule: use 1 - P(event) when it is easier
probability_from_counts_or_percentages: convert a table or percents into a probability""",
        "conditional_table": """
restrict_to_given_condition: use only the row or column named by 'given that'
compute_conditional_probability_from_table: divide the joint count by the restricted total
distinguish_conditional_from_joint_probability: choose the right denominator""",
        "compound_events": """
multiply_independent_event_probabilities: multiply for 'and' with independent events
add_mutually_exclusive_probabilities: add for 'or' with disjoint events
at_least_one_using_complement: compute 1 minus the chance of none""",
    },
    "Inference from sample statistics and margin of error": {
        "sample_estimates": """
scale_sample_proportion_to_population: multiply the sample share by the population size
compute_sample_mean_or_proportion: summarize the sample before estimating
recognize_estimate_is_not_exact: treat the estimate as approximate""",
        "margin_of_error": """
build_interval_from_estimate_and_margin: estimate minus and plus the margin
interpret_interval_as_plausible_values: say which population values are reasonable
effect_of_sample_size_on_margin: know a larger sample gives a smaller margin
judge_whether_a_value_is_plausible: check if a value lies inside the interval""",
        "population_generalization": """
identify_target_population: name the group the conclusion is about
judge_sample_representativeness: decide whether the sample can speak for the population
limit_conclusion_to_sampled_population: avoid generalizing beyond who was sampled""",
    },
    "Evaluating statistical claims: observational studies and experiments": {
        "study_design": """
distinguish_observational_study_from_experiment: check whether treatments were assigned
identify_treatment_and_control_groups: name who received what
spot_bias_or_confounding_in_design: notice features that undermine a conclusion""",
        "causation_vs_association": """
association_does_not_imply_causation: avoid causal wording for observational data
recognize_when_causal_claim_is_supported: require random assignment for causation
match_claim_wording_to_evidence: choose the conclusion the data actually allow""",
        "random_sampling_assignment": """
random_sampling_supports_generalization: link random selection to population claims
random_assignment_supports_causation: link random assignment to cause-and-effect claims
match_conclusion_to_design: pair the allowed conclusion with the sampling and assignment used""",
    },
    "Area and volume": {
        "area": """
area_of_basic_polygons: use the right formula for rectangles, triangles, parallelograms and trapezoids
area_of_circle: use pi r^2 with the radius, not the diameter
area_of_composite_figure: add or subtract simple shapes
find_missing_length_from_area: solve the area formula backward""",
        "volume": """
volume_of_prisms_and_cylinders: use base area times height
volume_of_cones_pyramids_and_spheres: use the correct fraction or formula
find_missing_dimension_from_volume: solve the volume formula backward
track_units_of_volume: report cubic units and convert carefully""",
        "surface_area_composite": """
surface_area_of_prisms_and_cylinders: add the areas of every face
decompose_composite_solid: split a solid into known solids
account_for_hidden_or_shared_faces: leave out faces that are joined or not exposed""",
        "scale_similarity": """
scale_factor_for_lengths: multiply lengths by the scale factor k
scale_factor_squared_for_areas: multiply areas by k^2
scale_factor_cubed_for_volumes: multiply volumes by k^3""",
    },
    "Lines, angles, and triangles": {
        "angle_relationships": """
use_supplementary_and_complementary_angles: sum to 180 or 90 degrees
use_vertical_angles_are_equal: match opposite angles
use_angles_around_a_point_and_on_a_line: sum to 360 or 180 degrees
use_polygon_interior_angle_sum: apply (n - 2) times 180""",
        "triangle_properties": """
use_triangle_angle_sum: three angles sum to 180 degrees
use_isosceles_base_angles: equal sides face equal angles
apply_triangle_inequality: bound the third side by the sum and difference
use_exterior_angle_theorem: exterior angle equals the two remote interior angles""",
        "similarity_congruence": """
identify_similar_triangles_by_angles: find matching angles to prove similarity
set_up_proportions_of_corresponding_sides: match sides in the right order
use_corresponding_parts_of_congruent_triangles: transfer equal sides and angles""",
        "parallel_lines": """
use_corresponding_and_alternate_interior_angles: find equal angles at a transversal
use_same_side_interior_angles: recognize that they sum to 180 degrees
combine_parallel_line_angles_with_triangles: chain angle facts across a figure""",
    },
    "Right triangles and trigonometry": {
        "pythagorean": """
find_hypotenuse_with_pythagorean_theorem: compute sqrt(a^2 + b^2)
find_leg_with_pythagorean_theorem: compute sqrt(c^2 - a^2)
recognize_pythagorean_triples: spot 3-4-5, 5-12-13 and multiples
apply_pythagorean_theorem_to_distance_or_diagonal: use it for diagonals and coordinate distances""",
        "trig_ratios": """
define_sine_cosine_tangent_as_side_ratios: use opposite, adjacent and hypotenuse correctly
find_side_using_trig_ratio: set up and solve a ratio equation
use_sine_cosine_complementary_relationship: sin(x) equals cos(90 - x)
choose_correct_ratio_for_given_sides: pick the ratio from the sides that are known""",
        "special_right_triangles": """
use_45_45_90_side_ratios: legs equal, hypotenuse is leg times sqrt(2)
use_30_60_90_side_ratios: short leg, long leg times sqrt(3), hypotenuse twice the short leg
recognize_special_triangle_from_angles_or_sides: identify which special triangle applies""",
        "similar_right_triangles": """
altitude_to_hypotenuse_creates_similar_triangles: identify the three similar triangles
set_up_proportions_in_similar_right_triangles: match corresponding sides
equal_trig_ratios_in_similar_triangles: reuse a ratio across similar triangles""",
    },
    "Circles": {
        "arcs_sectors": """
arc_length_from_central_angle: use (angle/360) times circumference
sector_area_from_central_angle: use (angle/360) times area of the circle
convert_between_degrees_and_radians: apply the pi radians = 180 degrees conversion
use_fraction_of_circle: express a part as a fraction of the whole circle""",
        "circle_equations": """
read_center_and_radius_from_standard_form: take (h, k) and r with correct signs
complete_the_square_for_circle_equation: rewrite a general equation to standard form
write_circle_equation_from_center_and_radius: write (x - h)^2 + (y - k)^2 = r^2
decide_if_point_is_on_inside_or_outside_circle: compare distance with the radius""",
        "central_inscribed_angles": """
central_angle_equals_intercepted_arc: match the angle measure to its arc
inscribed_angle_is_half_the_arc: halve the intercepted arc
use_angle_in_a_semicircle: an angle on a diameter is 90 degrees
inscribed_angles_on_same_arc_are_equal: equate angles subtending the same arc""",
        "tangents_chords": """
tangent_is_perpendicular_to_radius: build a right angle at the point of tangency
equal_tangent_segments_from_external_point: use two equal tangents
perpendicular_from_center_bisects_chord: use half-chord right triangles
use_chord_and_segment_relationships: relate chords and segments inside a circle""",
    },
}
MATH_SUBSKILLS: dict[str, dict[str, list[SubSkill]]] = {s: {t: _v(b) for t, b in ts.items()} for s, ts in _M.items()}

# ------------------------------------------------------------------ R&W: RW_TECHNIQUES[skill] (study habits) + RW_SUBSKILLS[skill] (conventions rules)
RW_TECHNIQUES: dict[str, list[Technique]] = {k: _v(b) for k, b in {
    "Words in Context": """
use_surrounding_clues: look for context hints such as contrast, example or definition near the blank
substitute_each_option: plug every choice into the sentence and test the meaning
predict_before_looking: guess a fitting word before reading the choices
match_connotation_and_tone: choose the word with the right positive, negative or neutral shade
watch_for_multiple_meaning_words: check which sense of a familiar word the text uses""",
    "Text Structure and Purpose": """
summarize_each_sentence_function: note what each sentence does (claim, example, contrast, result)
name_the_overall_purpose_with_a_verb: state the passage purpose as an action such as argue, describe or explain
distinguish_main_claim_from_support: separate the point from its evidence
track_shifts_with_signal_words: use words like however or for example to find structure""",
    "Cross-Text Connections": """
summarize_each_text_separately: state each author's position before comparing
compare_authors_positions: decide whether the texts agree, extend or challenge
describe_relationship_precisely: match the precise verb (qualifies, rejects, supports)
avoid_importing_ideas_between_texts: keep claims attached to the text that makes them""",
    "Central Ideas and Details": """
separate_main_idea_from_detail: tell the overall point from an example
paraphrase_the_passage_in_own_words: restate before looking at choices
cover_the_whole_passage: check the answer fits the beginning, middle and end
reject_too_narrow_or_too_broad_choices: match the scope of the passage""",
    "Command of Evidence": """
match_claim_to_evidence_scope: pick evidence that is as specific or as general as the claim
check_every_part_of_the_claim: make sure each piece of the claim is supported
read_data_labels_units_and_axes: read titles, labels and units before choosing data
predict_the_evidence_needed: decide what would prove the claim before reading options
reject_related_but_irrelevant_evidence: discard true statements that do not bear on the claim""",
    "Inferences": """
stay_within_the_text: choose only what the passage supports
eliminate_too_strong_words: be wary of always, never, all, only
complete_the_logic_of_the_sentence: use the text to predict the missing conclusion
identify_what_must_be_true: prefer the choice that necessarily follows""",
    "Boundaries": """
identify_independent_clauses: find where a full sentence (subject plus verb) begins and ends
match_punctuation_to_clause_type: pair each punctuation mark with the clause pattern it needs
read_each_side_of_the_punctuation: test whether each side stands alone
simplify_by_removing_nonessential_phrases: take out interrupters to see the core sentence""",
    "Form, Structure, and Sense": """
find_the_subject_and_verb: locate the core subject and its verb
cut_intervening_phrases_to_test: ignore phrases between subject and verb
check_the_noun_each_pronoun_refers_to: link each pronoun to a clear antecedent
use_surrounding_sentences_for_tense_and_number: pick forms that match the context""",
    "Rhetorical Synthesis": """
identify_the_goal_first: read the stated goal before the notes
use_only_the_required_notes: include just the information the goal needs
check_audience_and_emphasis: match tone and focus to the audience named
eliminate_options_missing_required_information: drop choices that skip a required point""",
    "Transitions": """
identify_the_relationship_between_sentences: decide contrast, addition, cause, example or sequence
predict_the_transition_type: guess the logical word before looking at the choices
reread_the_sentences_before_and_after: use both sides to confirm the relationship
know_transition_categories: recognize which connectors signal which relationship""",
}.items()}

RW_SUBSKILLS: dict[str, list[SubSkill]] = {k: _v(b) for k, b in {
    "Boundaries": """
comma_splice_fix: repair two independent clauses joined only by a comma
run_on_sentence_fix: separate clauses fused with no punctuation
semicolon_and_colon_use: use semicolons between clauses and colons after a complete clause
dash_and_parenthetical_pairing: keep paired dashes or commas consistent around an interrupter
comma_with_nonessential_phrases: set off nonessential information and not essential information
no_comma_between_subject_and_verb: avoid separating a subject from its verb""",
    "Form, Structure, and Sense": """
subject_verb_agreement: match the verb to the true subject
pronoun_antecedent_agreement: match a pronoun to its antecedent in number and person
verb_tense_consistency: keep tense logical across the sentence or paragraph
parallel_structure: keep items in a list or comparison in the same grammatical form
modifier_placement: place a modifier next to the word it describes
possessive_versus_plural: choose between plural s, possessive 's and contractions
pronoun_case: choose subject or object form such as who versus whom
verb_form_finite_versus_nonfinite: choose between finite verbs and -ing, to or participle forms
noun_number_agreement: match singular and plural nouns to quantity words
comparative_and_superlative_forms: use -er, more, -est and most correctly""",
}.items()}

# ------------------------------------------------------------------ mistake types
MISTAKE_TYPES: dict[str, list[MistakeType]] = {k: _v(b) for k, b in {
    "math": """
arithmetic_slip: the setup is right but a calculation is off
sign_error: a plus or minus (or negative) is handled wrongly
misread_question: the question asked for something else than what was solved
wrong_formula: a formula that does not fit the problem was used
formula_misapplied: the right formula was used with wrong values or steps
conceptual_confusion: a key idea is misunderstood
incomplete_solution: stopped one step early or answered a partial quantity
setup_error: the equation or model was set up incorrectly
unit_or_scale_error: units, scale or a factor such as 2, 100 or 1000 was mishandled
graph_or_table_misread: a value was read wrongly from a graph or table
rounding_or_estimation: rounding or estimating led to a near but wrong value
guessed: no clear reasoning; likely a guess""",
    "rw": """
too_extreme: goes beyond the text with absolute or exaggerated wording
out_of_scope: introduces information the text does not discuss
partial_truth: true in part but wrong or incomplete overall
reversed_relation: swaps cause and effect or the direction of a comparison
wrong_inference: draws a conclusion the text does not support
grammar_rule_confusion: breaks or misapplies a grammar rule
punctuation_confusion: uses punctuation that does not fit the clause structure
word_connotation_confusion: picks a word with the wrong shade of meaning
wrong_register: has the wrong tone or level of formality
ignored_context: overlooks a clue in the surrounding text
misread_passage: misunderstands what the passage says
guessed: no clear reasoning; likely a guess""",
}.items()}

# ------------------------------------------------------------------ reading suggestions (STUDY SUGGESTIONS only; never exam content)
SUGGESTIONS_NOTE = "These are study suggestions for practice reading, not exam content and not a list of what appears on the test."
READING_SUGGESTIONS: dict[str, dict[str, list[str]]] = {
    "literature": {
        "areas": ["19th- and 20th-century American and British novels", "short stories", "poetry"],
        "example_authors_works": ["Jane Austen (Pride and Prejudice)", "Edith Wharton (short stories)", "Toni Morrison (Beloved)", "Langston Hughes (poems)",
                                  "Kate Chopin (short stories)", "Emily Dickinson (poems)"],
        "techniques": ["track the narrator's attitude", "note how a character changes", "paraphrase figurative language"]},
    "history_social_studies": {
        "areas": ["primary sources and speeches", "founding documents", "essays on society and economics"],
        "example_authors_works": ["Frederick Douglass (autobiographical writings)", "Abraham Lincoln (speeches)", "Susan B. Anthony (speeches)",
                                  "The Federalist Papers", "Martin Luther King Jr. (letters and speeches)"],
        "techniques": ["identify the author's claim and audience", "separate fact from opinion", "note the historical setting"]},
    "humanities": {
        "areas": ["essays on art, music and architecture", "philosophy and ethics essays", "literary and cultural criticism"],
        "example_authors_works": ["Virginia Woolf (essays)", "John Berger (Ways of Seeing)", "Aaron Copland (What to Listen for in Music)",
                                  "Henry David Thoreau (essays)", "Plato (Apology)"],
        "techniques": ["follow how an argument is built", "restate the thesis in one sentence", "notice evaluative word choice"]},
    "science": {
        "areas": ["research summaries", "science journalism", "popular science books"],
        "example_authors_works": ["Rachel Carson (Silent Spring)", "Carl Sagan (Cosmos)", "Oliver Sacks (case essays)",
                                  "science news articles that summarize a study"],
        "techniques": ["identify the question, method and finding", "read charts and captions closely", "separate result from interpretation"]},
}


def math_subskill_ids(skill, topic=None) -> set[str]:
    """Allowed math gap_subskill ids for a skill (restricted to the topic when given)."""
    t = MATH_SUBSKILLS.get(skill, {})
    return {v.id for k, vs in t.items() if topic in (None, k) for v in vs}


def rw_subskill_ids(skill) -> set[str]:
    return {v.id for v in RW_TECHNIQUES.get(skill, []) + RW_SUBSKILLS.get(skill, [])}


def mistake_ids(section) -> set[str]:
    return {v.id for v in MISTAKE_TYPES.get(section, [])}
