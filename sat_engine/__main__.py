"""python -m sat_engine --section rw|math|both --seed N --limit N --save"""
import argparse
import json
import logging
import os
from pathlib import Path

from . import llm
from .pipeline import run_session
from .pipeline.importer import import_questions
from .pipeline.session import OUTPUT_DIR, audit_session, existing_counts, format_balance, open_slots
from .progress import Progress


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="sat_engine", description=__doc__)
    ap.add_argument("--section", choices=["rw", "math", "both"], default="both")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--limit", type=int, help="max slots per section")
    ap.add_argument("--workers", type=int, default=10, help="concurrent slots")
    ap.add_argument("--save", action="store_true", help="write to Firestore (also needs KNOWLEY_GENERATION_WRITES_ENABLED)")
    ap.add_argument("--session", help="session id, e.g. seed101-rw-math (default: from --seed/--section)")
    ap.add_argument("--import", dest="import_path", help="JSON list of externally authored SATQuestion dicts to verify and merge")
    ap.add_argument("--list-open", action="store_true", help="print and write output/open_slots.json, then exit")
    ap.add_argument("--audit", action="store_true", help="offline re-check of the accepted questions in --session (no LLM)")
    ap.add_argument("--drop-failed", action="store_true", help="with --audit: remove failing questions (backup <file>.bak)")
    ap.add_argument("--balance", action="store_true", help="rebalance the accepted questions in --session: key length bias, then key letters")
    ap.add_argument("--dry-run", action="store_true", help="with --balance/--clean: no LLM calls, no writes")
    ap.add_argument("--clean", action="store_true", help="mechanical formatting clean-up of --session (backup <file>.pre_clean.bak)")
    ap.add_argument("--dedupe-topics", action="store_true", help="with --clean: regenerate later items of near-duplicate scenario pairs")
    ap.add_argument("--save-plan", action="store_true", help="print what --save would write to Firestore for --session (read-only, writes nothing)")
    ap.add_argument("--report", action="store_true", help="read-only Firestore report of the SAT collection (counts, breakdowns); add --json for JSON")
    ap.add_argument("--backfill-tur", action="store_true", help="set missing/wrong `tur` on existing Firestore docs (dry run unless --save + env flag)")
    ap.add_argument("--backfill-taxonomy", action="store_true", help="add the new metadata keys to existing Firestore docs (dry run unless --save + env flag; honours --limit/--ids/--plan-out)")
    ap.add_argument("--ids", help="with --backfill-taxonomy/--backfill-remediation: comma list of document ids")
    ap.add_argument("--plan-out", help="with --backfill-taxonomy/--backfill-remediation: plan file (default sat_engine/output/taxonomy_backfill_plan.json)")
    ap.add_argument("--plan-in", help="with --backfill-taxonomy/--backfill-remediation: apply this reviewed plan file exactly (no LLM; still dry run unless --save + env flag)")
    ap.add_argument("--force-plan-overwrite", action="store_true", help="with --backfill-remediation: overwrite an existing --plan-out file (default: write a timestamped sibling)")
    ap.add_argument("--merge-plans", nargs="+", metavar="PLAN", help="with --backfill-remediation --plan-out C.json: union of remediation plans (later file wins per doc id)")
    ap.add_argument("--backfill-remediation", action="store_true", help="add gap_subskills/option_diagnostics/remediation/explanation_v2 to existing docs: LLM plan (read-only, --limit/--ids/--plan-out) or `--plan-in PATH [--save]` (no LLM; writes need the env flag)")
    ap.add_argument("--remediation", action=argparse.BooleanOptionalAction, default=True, help="generation: one extra LLM pass per accepted question producing the remediation fields (never blocks acceptance)")
    ap.add_argument("--migrate-taxonomy-v2", action="store_true", help="migrate old docs to taxonomy v2 (1-7 difficulty_score, order_in_module): plan only unless --plan-in PATH --save + env flag")
    ap.add_argument("--recalibrate-difficulty", action="store_true", help="difficulty calibration from real attempts: plan only (--attempts-in PATH [--plan-out]) unless --plan-in PATH --save + env flag")
    ap.add_argument("--attempts-in", help="with --recalibrate-difficulty: JSON/JSONL of attempts {question_id,user_id,correct,time_s} or aggregates")
    ap.add_argument("--options-doc", action="store_true", help="write sat_engine/docs/SAT_CATEGORY_OPTIONS.md/.csv (every category and its allowed options) and exit")
    ap.add_argument("--fields-doc", action="store_true", help="write sat_engine/docs/SAT_DATA_FIELDS.md/.csv from taxonomy.FIELD_DOCS and exit")
    ap.add_argument("--balance-with-existing", action=argparse.BooleanOptionalAction, default=True,
                    help="plan balance targets against the distribution already in Firestore (read-only) and in the session file (default on)")
    ap.add_argument("--allow-no-references", action="store_true", help="UNSAFE: run/save even with 0 reference pages (originality check vs reference tests disabled)")
    ap.add_argument("--json", action="store_true", help="with --report: print JSON")
    ap.add_argument("--providers", help="comma list, order = preference (gemini,groq,cohere,nvidia,claude); default: all configured")
    ap.add_argument("--models", help="model overrides for this run only, e.g. gemini=gemini-2.5-pro,groq=openai/gpt-oss-20b")
    ap.add_argument("--output-dir", help="directory holding the session files (default: sat_engine/output)")
    a = ap.parse_args(argv)
    providers, models = None, {}
    try:
        if a.providers:
            providers, warns = llm.parse_providers(a.providers)
            for w in warns:
                print("uyarı: " + w, flush=True)
            if len(providers) == 1:
                print(f"bilgi: tek sağlayıcı seçili ({providers[0]}): hakem üreticiyle aynı olacak.", flush=True)
        if a.models:
            models = llm.parse_models(a.models)
    except ValueError as e:
        ap.error(str(e))
    saved = {k: os.environ.get(k) for k in (llm.model_env_name(p) for p in models)}
    try:
        os.environ.update({llm.model_env_name(p): m for p, m in models.items()})  # this process only
        return _dispatch(a, ap, providers)
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _dispatch(a, ap, providers) -> int:
    sid = a.session or (f"seed{a.seed}-{'-'.join(('rw', 'math') if a.section == 'both' else (a.section,))}" if a.seed is not None else None)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    gen = not (a.report or a.audit or a.clean or a.save_plan or a.balance or a.list_open or a.import_path or a.fields_doc or a.options_doc
               or a.migrate_taxonomy_v2 or a.backfill_remediation or a.merge_plans or a.backfill_taxonomy or a.backfill_tur)
    nref = 0
    if gen or (a.save and not a.migrate_taxonomy_v2):  # (v2 migration only rewrites score/order fields, no content) generation needs the plagiarism reference set; store writes refuse without it (never silent)
        from .pipeline.originality import NoReferencesError, require_references
        try:
            nref = require_references(a.allow_no_references)
        except NoReferencesError as e:
            print(f"ABORT: {e}", flush=True)
            return 1
        if not nref:
            print("WARNING: --allow-no-references: ORIGINALITY CHECK AGAINST REFERENCE TESTS IS DISABLED (originality_references: 0)", flush=True)
    if a.report:  # read-only: never reaches run_session/save
        from .report import build_report, fetch_docs, format_text
        try:
            r = build_report(fetch_docs())
        except Exception as e:  # noqa: BLE001
            print(f"rapor alınamadı: {type(e).__name__}: {str(e)[:200]}")
            return 1
        print(json.dumps(r, ensure_ascii=False, indent=1) if a.json else format_text(r))
        return 0
    if a.backfill_tur:  # only touches the single `tur` field; never reaches run_session
        from .store import backfill_tur
        try:
            r = backfill_tur(dry_run=not a.save)
        except Exception as e:  # noqa: BLE001
            print(f"backfill başarısız: {type(e).__name__}: {str(e)[:200]}")
            return 1
        print(f"backfill-tur ({'DRY RUN' if r['dry_run'] else 'WRITE'}): toplam {r['total']}, zaten doğru {r['ok']}, güncellenecek {r['to_update']}, "
              f"bilinmeyen section {r['unknown_section']}, güncellenen {r['updated']}")
        return 0
    if a.fields_doc:
        from .taxonomy import fields_doc_files
        print("\n".join(map(str, fields_doc_files(Path(__file__).parent / "docs"))))
        return 0
    if a.options_doc:
        from .optionsdoc import options_doc_files
        print("\n".join(map(str, options_doc_files(Path(__file__).parent / "docs"))))
        return 0
    if a.recalibrate_difficulty and a.migrate_taxonomy_v2:
        print("--recalibrate-difficulty and --migrate-taxonomy-v2 cannot be combined; run them separately")
        return 1
    if a.recalibrate_difficulty:  # updates only difficulty_score/difficulty/calibration; never reaches run_session
        from .calibrate import apply_calibration_plan, recalibrate_difficulty
        try:
            r = apply_calibration_plan(a.plan_in, dry_run=not a.save) if a.plan_in else recalibrate_difficulty(a.attempts_in, a.plan_out)
            print(f"recalibrate-difficulty ({'apply' if a.plan_in else 'PLAN ONLY, nothing written'}): {r}")
        except Exception as e:  # noqa: BLE001
            print(f"recalibrate-difficulty failed/refused: {type(e).__name__}: {str(e)[:200]}")
            return 1
        return 0
    if a.migrate_taxonomy_v2:  # the only command that may overwrite difficulty_score/taxonomy_version; never reaches run_session
        from .migrate_v2 import apply_v2_plan, migrate_taxonomy_v2
        try:
            if a.plan_in:
                r = apply_v2_plan(a.plan_in, dry_run=not a.save)
                print(f"migrate-taxonomy-v2 --plan-in ({'DRY RUN' if r['dry_run'] else 'WRITE'}): plandaki doc {r['plan_docs']}, yazilacak doc {r['to_update']}, "
                      f"zaten v2 {r['already_v2']}, yok {r['missing']}, gecersiz deger {r['invalid']}, yazilan {r['updated']}, basarisiz {r['failed']}\nkeys: {r['keys']}")
            else:
                r = migrate_taxonomy_v2(plan_out=a.plan_out)
                print(f"migrate-taxonomy-v2 (PLAN ONLY, nothing written): total {r['total']}, to_update {r['to_update']}, already v2 {r['skipped_v2']}, "
                      f"other skipped {r['skipped_other']}, no score {r['no_score']}, bad score {r['bad_score']}, no order {r['no_order']}\n"
                      f"before: {r['difficulty_by_band_before']}\nafter:  {r['difficulty_by_band_after']}\norder_in_module ranges: {r['order_in_module_ranges']}\nplan: {r['plan_file']}")
        except Exception as e:  # noqa: BLE001
            print(f"migrate-taxonomy-v2 failed/refused: {type(e).__name__}: {str(e)[:200]}")
            return 1
        return 0
    if a.backfill_remediation or a.merge_plans:  # update-only, add-only; never reaches run_session
        from .remedy_backfill import apply_remediation_plan, backfill_remediation, merge_plans
        try:
            if a.merge_plans:
                if not a.plan_out:
                    print("backfill-remediation --merge-plans needs --plan-out")
                    return 1
                r = merge_plans(a.merge_plans, a.plan_out)
                print(f"backfill-remediation --merge-plans: {len(a.merge_plans)} plans -> {a.plan_out}: updates {r['to_update']}, still failed {r['failed']}, per field {r['per_field']}")
                return 0
            if a.plan_in:
                r = apply_remediation_plan(a.plan_in, dry_run=not a.save)
                print(f"backfill-remediation --plan-in ({'DRY RUN' if r['dry_run'] else 'WRITE'}): plandaki doc {r['plan_docs']}, yazilacak doc {r['to_update']}, yok {r['missing']}, "
                      f"gecersiz {r['invalid']}, degismeyen {r['unchanged']}, yazilan {r['updated']}, basarisiz {r['failed']}\nkeys: {r['keys']}")
                for x in r["invalid_docs"][:10]:
                    print(f"  invalid {x['id']}: {x['reason']}")
                return 0
            if a.save:
                print("backfill-remediation: generation never writes; review the plan, then run with --plan-in PLAN --save")
                return 1
            r = backfill_remediation(limit=a.limit, ids=a.ids.split(",") if a.ids else None, plan_out=a.plan_out, providers=providers, workers=min(a.workers, 6),
                                     force_plan_overwrite=a.force_plan_overwrite, progress=lambda m: print(m, flush=True))
        except Exception as e:  # noqa: BLE001
            print(f"backfill-remediation failed/refused: {type(e).__name__}: {str(e)[:200]}")
            return 1
        print(f"backfill-remediation (PLAN ONLY, nothing written): total {r['total']}, needed {r['needed']}, planned {r['to_update']}, failed {r['failed']}, "
              f"consistency-check rejections {r['check_failed']}\ncoverage before: {r['coverage_before']}\ncoverage after: {r['coverage_after']}\nper field: {r['per_field']}\n"
              f"mistake types: {r['mistake_types']}\ngap subskills: {r['gap_subskills']}\nplan: {r['plan_file']}")
        for x in r["failures"][:15]:
            print(f"  failed {x['id']}: {x['reason'][:160]}")
        return 0
    if a.backfill_taxonomy:  # only adds the new metadata keys; never reaches run_session
        from .store import apply_taxonomy_plan, backfill_taxonomy
        if a.plan_in:
            try:
                r = apply_taxonomy_plan(a.plan_in, dry_run=not a.save)
            except Exception as e:  # noqa: BLE001
                print(f"backfill-taxonomy plan reddedildi/başarısız: {type(e).__name__}: {str(e)[:200]}")
                return 1
            print(f"backfill-taxonomy --plan-in ({'DRY RUN' if r['dry_run'] else 'WRITE'}): plandaki doc {r['plan_docs']}, yazılacak doc {r['to_update']}, "
                  f"yok/atlanan {r['missing']}, değişmeyen {r['unchanged']}, geçersiz değer {r['invalid']}, yazılan {r['updated']}, başarısız {r['failed']}\nkeys: {r['keys']}")
            return 0
        try:
            r = backfill_taxonomy(dry_run=not a.save, limit=a.limit, ids=a.ids.split(",") if a.ids else None, plan_out=a.plan_out, providers=providers)
        except Exception as e:  # noqa: BLE001
            print(f"backfill-taxonomy başarısız: {type(e).__name__}: {str(e)[:200]}")
            return 1
        print(f"backfill-taxonomy ({'DRY RUN' if r['dry_run'] else 'WRITE'}): toplam {r['total']}, sınıflandırılan {r['classified_now']}, sınıflanamayan {r['unclassified']}, "
              f"güncellenecek {r['to_update']}, değişmeyen {r['unchanged']}, yazılan {r['updated']}\nfallbacks: {r['fallbacks']}\nplan: {r['plan_file']}")
        for k, v in r["distribution"].items():
            print(f"  {k}: {v}")
        print(f"  difficulty_score by band: {r['difficulty_by_band']}")
        for x in r["sample"]:
            print("  " + json.dumps(x, ensure_ascii=False)[:220])
        return 0
    if a.audit:
        if not sid:
            ap.error("--audit needs --session or --seed")
        r = audit_session(sid, Path(a.output_dir) if a.output_dir else OUTPUT_DIR, drop_failed=a.drop_failed)
        print(f"audit {sid}: {r['failed']}/{r['total']} failed {r['by_check']}; dropped {r['dropped']}; letter_refs {r.get('letter_refs', 0)} (reported only)")
        return 0
    if a.clean:
        if not sid:
            ap.error("--clean needs --session or --seed")
        od = Path(a.output_dir) if a.output_dir else OUTPUT_DIR
        if a.dedupe_topics:
            from .pipeline.dedupe import dedupe_session, format_report as fmt
            logging.basicConfig(level=logging.WARNING, handlers=[logging.FileHandler(od / "clean_debug.log", encoding="utf-8")])
            print(fmt(dedupe_session(sid, od, dry_run=a.dry_run, workers=min(a.workers, 3), providers=providers, progress=lambda m: print(m, flush=True))))
        else:
            from .pipeline.clean import clean_session, format_report as fmt
            print(fmt(clean_session(sid, od, dry_run=a.dry_run)))
        return 0
    if a.save_plan:
        if not sid:
            ap.error("--save-plan needs --session or --seed")
        from .saveplan import save_plan
        print(save_plan(sid, Path(a.output_dir) if a.output_dir else OUTPUT_DIR))
        return 0
    if a.balance:
        if not sid:
            ap.error("--balance needs --session or --seed")
        from .pipeline.balance import balance_session, format_report
        logging.basicConfig(level=logging.WARNING, handlers=[logging.FileHandler(OUTPUT_DIR / "balance_debug.log", encoding="utf-8")])
        print(format_report(balance_session(sid, Path(a.output_dir) if a.output_dir else OUTPUT_DIR, dry_run=a.dry_run, providers=providers, workers=min(a.workers, 3),
                                            progress=lambda m: print(m, flush=True))))
        return 0
    if a.list_open or a.import_path:
        if not sid:
            ap.error("--list-open/--import need --session or --seed")
        if a.import_path:
            r = import_questions(a.import_path, sid, providers=providers)
            print(f"imported {r['accepted']}/{r['input']} into {sid}; open slots left {r['open_left']}")
            for p in r["placed"]:
                loose = f" (LOOSE match: {p['difficulty']} item in {p['slot_difficulty']} slot, difficulty kept)" if p["loose"] else ""
                print(f"  item {p['item']} -> slot {p['slot']}{loose}")
            for x in r["rejected"]:
                print(f"  rejected item {x['item']}: {x['reason'][:200]}")
        slots = open_slots(sid)
        (OUTPUT_DIR / "open_slots.json").write_text(json.dumps(slots, indent=1), encoding="utf-8")
        print(f"{len(slots)} open slots in {sid} -> {OUTPUT_DIR / 'open_slots.json'}")
        if a.list_open:
            for x in slots:
                print(f"  {x['index']:>3} {x['section']} m{x['module']} {x['domain']} | {x['skill']} | {x['difficulty']}"
                      f"{' visual' if x['needs_visual'] else ''}{' grid' if x['answer_type'] == 'grid_in' else ''}")
        return 0  # full log (incl. SDK/HTTP retries) goes to a file, console shows progress only
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=[logging.FileHandler(OUTPUT_DIR / "session.log", encoding="utf-8")])
    print(f"originality_references: {nref}", flush=True)
    prog = Progress(OUTPUT_DIR / "progress.json", echo=True, heartbeat=30)
    existing = existing_counts() if a.balance_with_existing else None
    r = run_session(("rw", "math") if a.section == "both" else (a.section,), a.seed, a.limit, dry_run=not a.save, providers=providers,
                    workers=a.workers, progress=prog, existing_counts=existing, remediation=a.remediation)
    for sec, v in r["sections"].items():
        print(f"{sec}: {v['accepted']}/{v['target']} accepted{'' if v['complete'] else ' (INCOMPLETE)'}")
    for f in r["failures"]:
        print(f"failed slot {f['slot']} ({f['skill']}): {f['reason']}")
    for why, n in r.get("rejections", {}).items():
        print(f"rejected x{n}: {why}")
    if a.remediation and "remediation" in r:
        print(f"remediation: ok {r['remediation']['ok']}, failed {r['remediation']['failed']}, already had {r['remediation']['skipped']}, dropped_inconsistent {r['remediation'].get('dropped_inconsistent', 0)}, letter_refs {r['remediation'].get('letter_refs', 0)}")
    if "balance" in r:
        print(format_balance(r["balance"], r["balance_flags"], r.get("balance_session")))
    if a.save and (a.limit or r.get("resumed")):  # limitation: save_questions skips existing docs and cannot read their numbers
        print("WARNING: order_in_module numbering is final only after the whole session is saved in one run (this run was resumed or used --limit)")
    n = r.get("originality_references", nref)
    print(f"originality_references: {n}" + ("  WARNING: NO REFERENCE CHECK WAS DONE" if not n else ""))
    print(f"session={r['session_id']} store={r['store']}")
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
