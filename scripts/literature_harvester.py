#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from lit_harvest.pipeline import (
    load_config,
    load_manifest,
    run_pipeline,
    resume_pipeline,
    save_manifest,
)
from lit_harvest.coverage import (
    build_coverage,
    merge_coverage,
    render_coverage_markdown,
)
from lit_harvest.downloader import DownloadError, validate_pdf
from lit_harvest.downloader import sha256_file
from lit_harvest.identity import verify_pdf_identity
from lit_harvest.settings import section
from lit_harvest.outcomes import ARTICLE_TYPES, summarize_outcomes
from lit_harvest.reports import write_reports
from lit_harvest.zotero import (
    ZoteroError,
    ZoteroLocalClient,
    find_collection_key,
    import_records,
    plan_import,
)


def _common_config(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", help="TOML configuration file")
    parser.add_argument("--zotero-base-url", help="Override the loopback Zotero API URL")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="literature-harvester",
        description="Legal OA literature discovery, download, reporting, and Zotero import",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    discover = subparsers.add_parser("discover", help="Execute a bounded query plan; preserve all candidates and select a reading queue")
    discover.add_argument("--plan", required=True, help="Validated query-plan JSON")
    discover.add_argument("--queue-size", type=int, default=25)
    discover.add_argument("--article-type", action="append", choices=sorted(ARTICLE_TYPES), default=[])
    discover.add_argument("--output-dir", required=True)
    discover.add_argument("--download", action="store_true", help="Also run the existing permitted PDF acquisition for the selected queue")
    discover.add_argument("--original-only", action="store_true", help="Execute only the original plan without default complementary routes")
    _common_config(discover)
    content = subparsers.add_parser("content", help="Prepare source-linked article content without modifying the frozen manifest or PDF metrics")
    content.add_argument("--manifest", required=True)
    content.add_argument("--output-dir", required=True)
    content.add_argument("--max-records", type=int, help="Task budget; 0 processes the entire selected population")
    content.add_argument("--batch-size", type=int, help="Checkpoint batch size, not total task size")
    content.add_argument("--max-seconds", type=int, help="Stop between records at this time budget; 0 has no task deadline")
    content.add_argument("--resume-index", help="Resume a content index into a new output directory")
    content.add_argument("--repair-invalid", action="store_true",
                         help="Retry only invalid previously extracted documents from a complete resume index")
    content.add_argument("--local-only", action="store_true", help="No network; parse identity/hash-verified local PDFs or explicit --local-html")
    content.add_argument("--local-html", help="Read one saved HTML file for a single-record manifest; implies no network and requires citation identity/body checks")
    content.add_argument("--cache-dir", help="Opt-in local PDF extraction cache; does not certify reading")
    _common_config(content)
    screen = subparsers.add_parser("screen", help="Record project-specific screening decisions without deleting candidates")
    screen.add_argument("--manifest", required=True)
    screen.add_argument("--decisions", required=True)
    screen.add_argument("--output-dir", required=True)
    screen.add_argument("--include-uncertain", action="store_true", help="Obtain full text for assessment without changing uncertain to included")
    _common_config(screen)
    reading = subparsers.add_parser("reading-pack", help="Prepare ordered source chunks; preparation is not AI reading")
    reading.add_argument("--document", required=True)
    reading.add_argument("--question", required=True)
    reading.add_argument("--max-chars", type=int)
    reading.add_argument("--start-chunk", type=int, default=0)
    reading.add_argument("--output-dir", required=True)
    _common_config(reading)
    receipt = subparsers.add_parser("reading-receipt", help="Verify reported reading evidence against exact source chunks")
    receipt.add_argument("--pack", required=True)
    receipt.add_argument("--receipt", required=True)
    receipt.add_argument("--output-dir", required=True)
    _common_config(receipt)
    continuation = subparsers.add_parser("reading-next", help="Verify prior evidence and prepare the next ordered reading pack")
    continuation.add_argument("--receipt", required=True, help="Verified reading-receipt.json")
    continuation.add_argument("--output-dir", required=True)
    continuation.add_argument("--max-chars", type=int)
    _common_config(continuation)

    run = subparsers.add_parser("run", help="Search, deduplicate, download OA PDFs, and write reports")
    run.add_argument("--query", required=True, help="Research topic, title, DOI, PMID, PMCID, or arXiv ID")
    run.add_argument("--max-results", type=int, help="Maximum merged records")
    run.add_argument("--max-candidates", type=int, help="Maximum records discovered per source before filtering")
    run.add_argument("--article-type", action="append", choices=sorted(ARTICLE_TYPES), default=[],
                     help="Explicit metadata type; repeat for OR. This does not certify SCIE indexing")
    run.add_argument("--output-dir", help="Exact output directory for this run")
    run.add_argument("--no-download", action="store_true", help="Create a metadata-only run")
    run.add_argument(
        "--target-pdfs",
        type=int,
        help="Keep trying ranked candidates until this many legal OA PDFs are downloaded",
    )
    run.add_argument(
        "--required-term",
        action="append",
        default=[],
        help="Keep only records whose title, abstract, or DOI contains this term; repeat for OR synonyms",
    )
    _common_config(run)
    resume = subparsers.add_parser("resume", help="Recheck and retry a frozen manifest into a fresh output directory")
    resume.add_argument("--manifest", required=True)
    resume.add_argument("--output-dir")
    _common_config(resume)

    subparsers.add_parser("browser-status", help="Show supported manual browser handoff capabilities")
    queue = subparsers.add_parser("browser-queue", help="Return permitted manual routes without opening a browser")
    queue.add_argument("--manifest", required=True)
    local = subparsers.add_parser("browser-ingest", help="Verify one user-downloaded file and original-source evidence")
    local.add_argument("--manifest", required=True)
    local.add_argument("--record-id", required=True, help="Exact namespaced DOI, PMID, PMCID, arXiv or candidate ID")
    local.add_argument("--pdf", required=True)
    local.add_argument("--source-url", required=True)
    local.add_argument("--access-basis-json", required=True, help="Path to user-confirmed original-source evidence JSON")
    _common_config(local)

    diagnose = subparsers.add_parser(
        "diagnose",
        help="Benchmark retrieval coverage across several queries and report where full text is lost",
    )
    diagnose.add_argument(
        "--query",
        action="append",
        required=True,
        dest="queries",
        help="Benchmark query; repeat to average over several topics",
    )
    diagnose.add_argument("--max-results", type=int, default=25, help="Records per query")
    diagnose.add_argument(
        "--output-dir",
        required=True,
        help="Directory for the benchmark report and its per-query runs",
    )
    diagnose.add_argument(
        "--label",
        default="baseline",
        help="Name for this benchmark, e.g. baseline or after-fixes",
    )
    _common_config(diagnose)

    status = subparsers.add_parser("zotero-status", help="Check the Zotero 10+ local API")
    _common_config(status)

    plan = subparsers.add_parser("zotero-plan", help="Preview deduplicated Zotero actions without writing")
    plan.add_argument("--manifest", required=True)
    plan.add_argument("--collection", default="")
    plan.add_argument(
        "--pdf-only",
        action="store_true",
        help="Plan only records with an existing, validated downloaded PDF",
    )
    _common_config(plan)

    ingest = subparsers.add_parser("zotero-import", help="Execute a previously reviewed Zotero import plan")
    ingest.add_argument("--manifest", required=True)
    ingest.add_argument("--collection", default="")
    ingest.add_argument("--create-collection", action="store_true")
    ingest.add_argument(
        "--pdf-only",
        action="store_true",
        help="Import only records with an existing, validated downloaded PDF",
    )
    ingest.add_argument(
        "--confirm-write",
        action="store_true",
        help="Required acknowledgement that this command mutates the local Zotero library",
    )
    _common_config(ingest)
    for name, help_text in {
        "query-check": "Conservative syntax diagnostics; not a completeness certificate",
        "run-check": "Check a frozen run and optional content index offline",
        "coverage-plan": "Preserve original routes and add complementary search, or explicitly prepare a fixed-budget experiment",
        "work-families": "Non-destructive version families; retain every original record and DOI",
        "expand": "One-hop citation child run with resumable page state",
        "content-next": "Extract only unprocessed PDF pages into a new document",
        "content-find": "Local lexical lookup with source locators, not full-paper reading",
        "assets-resume": "Reuse hash-verified assets and retry the declared pending inventory",
        "evaluate": "Fixed judged-set retrieval metrics with explicit unknowns",
    }.items():
        extension = subparsers.add_parser(name, help=help_text)
        extension.add_argument("--output-dir", required=True)
        _common_config(extension)
        if name in {"query-check", "coverage-plan"}:
            extension.add_argument("--plan", required=True)
            if name == "coverage-plan":
                extension.add_argument("--per-source-budget", type=int, default=100)
                extension.add_argument("--mode", choices=["additive", "fixed-budget"], default="additive")
                extension.add_argument("--additional-per-source", type=int, help="Additive slots per supported source; default comes from discovery settings (50)")
        elif name in {"work-families", "run-check"}:
            extension.add_argument("--manifest", required=True)
            if name == "run-check":
                extension.add_argument("--content-index")
                extension.add_argument("--known-ids", help="JSON array of namespaced DOI, PMID, PMCID or OpenAlex IDs")
        elif name == "expand":
            extension.add_argument("--manifest", required=True)
            extension.add_argument("--seed", action="append", required=True, dest="seeds")
            extension.add_argument("--direction", choices=["both", "referenced", "citing"], default="both")
            extension.add_argument("--max-pages", type=int, default=5)
            extension.add_argument("--max-results", type=int, default=500, help="Budget per seed/direction per invocation")
            extension.add_argument("--resume-state")
        elif name == "evaluate":
            extension.add_argument("--manifest", required=True)
            extension.add_argument("--benchmark", required=True)
            extension.add_argument("--k", type=int, default=25)
        else:
            extension.add_argument("--document", required=True)
            if name == "content-next":
                extension.add_argument("--max-pages", type=int, default=0)
                extension.add_argument("--cache-dir", default="")
            elif name == "content-find":
                extension.add_argument("--query", required=True)
                extension.add_argument("--section", default="")
                extension.add_argument("--limit", type=int, default=10)
            else:
                extension.add_argument("--local-only", action="store_true")
    return parser


def _client(args: argparse.Namespace, config: dict[str, Any]) -> ZoteroLocalClient:
    base_url = args.zotero_base_url or config["zotero"]["base_url"]
    return ZoteroLocalClient(base_url=base_url, timeout=section(config, "zotero")["timeout_seconds"])


def command_run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    max_results = args.max_results if args.max_results is not None else int(config["general"]["max_results"])
    if args.target_pdfs is not None:
        if args.no_download:
            raise ValueError("--target-pdfs cannot be combined with --no-download")
        if args.target_pdfs < 1:
            raise ValueError("--target-pdfs must be positive")
        if args.max_results is None:
            max_results = max(args.target_pdfs, int(config["general"]["max_candidates"]))
    if not 1 <= max_results <= section(config, "search")["max_records"]:
        raise ValueError("--max-results exceeds the configured search budget")
    run_dir, manifest, records = run_pipeline(
        args.query,
        config,
        max_results,
        args.output_dir,
        not args.no_download,
        args.target_pdfs,
        args.required_term,
        article_types=args.article_type,
        max_candidates=args.max_candidates,
    )
    write_reports(run_dir, manifest, records)
    result = {
        "run_dir": str(run_dir),
        "manifest": str(run_dir / "manifest.json"),
        "records": len(records),
        **summarize_outcomes(records, args.target_pdfs),
        "source_status": manifest.get("source_status", {}),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if result["target_met"] is False else 0


def command_research(args: argparse.Namespace) -> int:
    from lit_harvest.reading import read_json, prepare_content, screen_candidates, prepare_reading, verify_receipt, next_reading
    from lit_harvest.query_plan import validate_plan
    config = load_config(args.config)
    if args.command == "discover":
        plan = read_json(args.plan)
        validate_plan(plan, section(config, "plan_limits"))
        directory, manifest, records = run_pipeline(plan["question"], config, args.queue_size,
            args.output_dir, args.download, article_types=args.article_type, query_plan=plan,
            original_only=getattr(args, "original_only", False))
        write_reports(directory, manifest, records)
        states = manifest["source_status"]
        result = {"run_dir": str(directory), "manifest": str(directory / "manifest.json"),
                  "selected_records": len(records), "candidate_records": len(records.candidates),
                  "source_status": states, "research_context": manifest["research_context"]}
        executed = read_json(manifest["research_context"]["query-plan.json"]["path"])
        failed = any(states[r["id"]]["status"] in {"error", "partial", "disabled"} for r in executed["routes"])
    elif args.command == "content":
        if args.cache_dir is not None:
            config.setdefault("content", {})["cache_dir"] = args.cache_dir
        directory, index = prepare_content(args.manifest, args.output_dir, config,
            local_only=args.local_only, max_records=args.max_records, batch_size=args.batch_size,
            max_seconds=args.max_seconds, resume_index=args.resume_index, local_html=args.local_html,
            repair_invalid=args.repair_invalid)
        result = {"run_dir": str(directory), "content_index": str(directory / "content-index.json"), **index["metrics"]}
        failed = any(r["status"] != "extracted" for r in index["records"])
    elif args.command == "screen":
        directory, ledger = screen_candidates(args.manifest, args.decisions, args.output_dir, config,
            include_uncertain=args.include_uncertain)
        result = {"ledger": str(directory / "screening.json"), "manifest": str(directory / "manifest.json"),
                  "selected_for_reading": len(ledger["included_ids"]) + len(ledger["assessment_ids"]),
                  "included": len(ledger["included_ids"]), "uncertain_for_assessment": len(ledger["assessment_ids"]),
                  "decisions": len(ledger["decisions"]), "unreviewed": len(ledger["unreviewed_ids"])}
        failed = False
    elif args.command == "reading-pack":
        directory, pack = prepare_reading(args.document, args.output_dir, config, question=args.question,
            max_chars=args.max_chars, start_chunk=args.start_chunk)
        result = {"pack": str(directory / "reading-pack.json"), "reader": str(directory / "reading-pack.md"),
                  "state": pack["state"], "chunks": len(pack["chunks"]), "next_start_chunk": pack["next_start_chunk"],
                  "remaining_chunks": pack["remaining_chunks"]}
        failed = False
    elif args.command == "reading-next":
        directory, pack = next_reading(args.receipt, args.output_dir, config, max_chars=args.max_chars)
        result = {"pack": str(directory / "reading-pack.json") if directory else None, **pack}
        failed = False
    else:
        directory, receipt = verify_receipt(args.pack, args.receipt, args.output_dir, config)
        result = {"receipt": str(directory / "reading-receipt.json"), "state": receipt["state"],
                  "article_text_coverage": receipt["article_text_coverage"], "semantic_accuracy_verified": False}
        failed = False
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if failed else 0


def command_resume(args: argparse.Namespace) -> int:
    run_dir, manifest, records = resume_pipeline(args.manifest, load_config(args.config), args.output_dir)
    write_reports(run_dir, manifest, records)
    result = {"run_dir": str(run_dir), "manifest": str(run_dir / "manifest.json"),
              **summarize_outcomes(records, manifest["settings"].get("target_pdfs"))}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if result["target_met"] is False else 0


def command_browser(args: argparse.Namespace) -> int:
    from lit_harvest.browser import browser_status, queue_records, select_record, ingest_local_pdf
    if args.command == "browser-status":
        print(json.dumps(browser_status(), ensure_ascii=False, indent=2))
        return 0
    manifest, records = load_manifest(args.manifest)
    if args.command == "browser-queue":
        print(json.dumps(queue_records(records), ensure_ascii=False, indent=2))
        return 0
    record = select_record(records, args.record_id)
    evidence = json.loads(Path(args.access_basis_json).expanduser().read_text(encoding="utf-8"))
    manifest_path = Path(args.manifest).expanduser().resolve()
    result = ingest_local_pdf(record, Path(args.pdf), manifest_path.parent / "pdfs",
                              args.source_url, evidence, records,
                              max_pdf_mb=load_config(getattr(args, "config", None))["general"]["max_pdf_mb"])
    manifest["schema_version"] = 2
    manifest.pop("download_attempts", None)
    manifest["records"] = [item.to_dict() for item in records]
    manifest["metrics"] = summarize_outcomes(records, manifest.get("settings", {}).get("target_pdfs"))
    manifest.setdefault("settings", {})["target_met"] = manifest["metrics"]["target_met"]
    save_manifest(manifest_path, manifest)
    write_reports(manifest_path.parent, manifest, records)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["outcome"] in {"downloaded", "already_downloaded"} else 2


def command_diagnose(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    if not 1 <= args.max_results <= 500:
        raise ValueError("--max-results must be between 1 and 500")
    root = Path(args.output_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)

    reports: list[dict[str, Any]] = []
    for index, query in enumerate(args.queries, 1):
        run_dir, manifest, records = run_pipeline(
            query,
            config,
            args.max_results,
            str(root / f"{args.label}_{index:02d}"),
            download=True,
        )
        write_reports(run_dir, manifest, records)
        reports.append(build_coverage(manifest, records))

    benchmark = merge_coverage(reports)
    benchmark["label"] = args.label
    (root / f"benchmark_{args.label}.json").write_text(
        json.dumps(benchmark, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (root / f"benchmark_{args.label}.md").write_text(
        render_coverage_markdown(benchmark), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "label": args.label,
                "records": benchmark["record_count"],
                "downloaded": benchmark["downloaded"],
                "download_rate": benchmark["download_rate"],
                "recoverable": benchmark["recoverable"],
                "report": str(root / f"benchmark_{args.label}.md"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def command_zotero_status(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    status = _client(args, config).status()
    print(json.dumps(status.to_dict(), ensure_ascii=False, indent=2))
    return 0 if status.reachable else 2


def _select_zotero_records(records: list[Any], pdf_only: bool) -> list[Any]:
    if not pdf_only:
        return records
    selected: list[Any] = []
    for record in records:
        if record.download_status not in {"downloaded", "already_downloaded"} or not record.local_pdf:
            continue
        path = Path(record.local_pdf)
        if not path.is_file():
            continue
        try:
            validate_pdf(path)
            identity = verify_pdf_identity(path, record)
            checksum = sha256_file(path)
            if identity.status != "verified" or (record.sha256 and record.sha256 != checksum):
                continue
        except (DownloadError, OSError):
            continue
        record.identity_status = "verified"
        record.sha256 = checksum
        record.extra["pdf_identity"] = identity.to_dict()
        selected.append(record)
    return selected


def command_zotero_plan(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    client = _client(args, config)
    status = client.status()
    if not status.reachable:
        raise ZoteroError(status.message)
    manifest, all_records = load_manifest(args.manifest)
    records = _select_zotero_records(all_records, args.pdf_only)
    if not records:
        raise ZoteroError("No records matched the requested Zotero import filter")
    if args.pdf_only:
        selected_ids = {id(record) for record in records}
        for record in all_records:
            if id(record) not in selected_ids:
                record.zotero = {}
    counts = plan_import(records, client.get_items(), client=client)
    collection_name = args.collection or config["zotero"].get("collection", "")
    collection_key = find_collection_key(client.get_collections(), collection_name)
    manifest["records"] = [record.to_dict() for record in all_records]
    manifest_path = Path(args.manifest).expanduser().resolve()
    save_manifest(manifest_path, manifest)
    write_reports(manifest_path.parent, manifest, all_records)
    option = " --pdf-only" if args.pdf_only else ""
    preview = {
        "write_performed": False,
        "actions": counts,
        "selected_records": len(records),
        "excluded_records": len(all_records) - len(records),
        "pdf_only": bool(args.pdf_only),
        "collection": collection_name,
        "collection_exists": bool(collection_key) if collection_name else None,
        "manifest": str(manifest_path),
        "next_command": (
            f"zotero-import{option} --confirm-write"
            if not collection_name or collection_key
            else f"zotero-import{option} --create-collection --confirm-write"
        ),
    }
    print(json.dumps(preview, ensure_ascii=False, indent=2))
    return 0


def command_zotero_import(args: argparse.Namespace) -> int:
    if not args.confirm_write:
        raise ZoteroError(
            "Refusing to mutate Zotero without --confirm-write. Run zotero-plan and review it first."
        )
    config = load_config(args.config)
    client = _client(args, config)
    manifest_path = Path(args.manifest).expanduser().resolve()
    manifest, all_records = load_manifest(manifest_path)
    records = _select_zotero_records(all_records, args.pdf_only)
    if not records:
        raise ZoteroError("No records matched the requested Zotero import filter")
    collection_name = args.collection or config["zotero"].get("collection", "")
    create_collection = bool(args.create_collection)

    def checkpoint(_current: list[Any]) -> None:
        manifest["records"] = [record.to_dict() for record in all_records]
        save_manifest(manifest_path, manifest)

    counts = import_records(
        client,
        records,
        query=str(manifest.get("query", "")),
        collection_name=collection_name,
        create_collection=create_collection,
        checkpoint=checkpoint,
    )
    checkpoint(records)
    write_reports(manifest_path.parent, manifest, all_records)
    print(
        json.dumps(
            {
                "write_performed": True,
                "results": counts,
                "selected_records": len(records),
                "excluded_records": len(all_records) - len(records),
                "pdf_only": bool(args.pdf_only),
                "collection": collection_name,
                "manifest": str(manifest_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def command_extension(args):
    from lit_harvest.pipeline import create_run_dir
    from lit_harvest.reading import read_json, write_json
    config = load_config(args.config)
    failed = False
    if args.command == "coverage-plan":
        from lit_harvest.coverage_plan import build_coverage_plan
        result = build_coverage_plan(read_json(args.plan), args.per_source_budget, mode=args.mode,
            additional_per_source=(args.additional_per_source if args.additional_per_source is not None else
                                   section(config, "discovery")["additional_per_source"]),
            limits=section(config, "plan_limits"))
        directory = create_run_dir("coverage-plan", config, args.output_dir)
        write_json(directory / "coverage-plan.json", result)
        write_json(directory / "query-plan.json", result["query_plan"])
    elif args.command == "work-families":
        from lit_harvest.work_families import build_work_families
        from lit_harvest.outcomes import collect_population
        manifest, records = load_manifest(Path(args.manifest))
        families = build_work_families(collect_population(manifest, records))
        families["source_manifest_sha256"] = sha256_file(Path(args.manifest))
        directory = create_run_dir("work-families", config, args.output_dir)
        write_json(directory / "work-families.json", families)
        result = {"counts": families["counts"], "record_population_unchanged": True}
    elif args.command == "query-check":
        from lit_harvest.query_plan import QuerySyntaxError, validate_plan
        try:
            plan = validate_plan(read_json(args.plan), section(config, "plan_limits"))
            result = plan["query_validation"]
        except QuerySyntaxError as exc:
            result = exc.diagnostics
            failed = True
        except ValueError as exc:
            result = {"schema_version": 1, "routes": [], "plan_error": str(exc),
                      "scientific_completeness_verified": False}
            failed = True
        directory = create_run_dir("query-check", config, args.output_dir)
        write_json(directory / "query-validation.json", result)
    elif args.command == "run-check":
        from lit_harvest.run_check import check_run
        try:
            report = check_run(args.manifest, args.content_index, known_ids=args.known_ids)
            result = {key: report[key] for key in ("selected_records", "discovered_records",
                "outside_selected_queue", "search_status_counts", "pdf_status_counts", "content_status_counts",
                "content_summary")}
            result["outside_current_selection"] = report["inventory"]["inventory_outside_current_selection"]
            failed = (bool({"changed_pdf", "missing_pdf", "unreadable_pdf"} & report["pdf_status_counts"].keys())
                      or "content_integrity_error" in report["content_status_counts"]
                      or bool(report["content_summary"]["legacy_unbound"])
                      or "seed_identity_error" in report["search_status_counts"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            report = {"schema_version": 1, "status": "input_error", "error": str(exc)}
            result = report
            failed = True
        directory = create_run_dir("run-check", config, args.output_dir)
        known = report.get("inventory", {}).get("known")
        if known:
            from lit_harvest.inventory import recovery_plans
            for number, plan in enumerate(recovery_plans(known, section(config, "plan_limits")), 1):
                path = directory / f"known-lookup-{number}.json"
                write_json(path, plan)
                result.setdefault("lookup_plans", []).append(str(path))
            known["lookup_plans"] = result.get("lookup_plans", [])
            result["known_id_status_counts"] = known["identifier_status_counts"]
            if known["assessment_decisions"]:
                path = directory / "assessment-decisions.json"
                write_json(path, known["assessment_decisions"])
                result["proposed_assessment"] = str(path)
        write_json(directory / "run-check.json", report)
        result = {"report": str(directory / "run-check.json"), **result}
    elif args.command == "expand":
        from lit_harvest.relations import expand
        directory, manifest = expand(args.manifest, args.output_dir, config, seeds=args.seeds,
            direction=args.direction, max_pages=args.max_pages, max_results=args.max_results, resume_state=args.resume_state)
        result = {"manifest": str(directory / "manifest.json"), "records": len(manifest["records"]),
                  "source_status": manifest["source_status"]}
        failed = any(s["status"] != "complete" for s in manifest["source_status"].values())
    elif args.command == "content-next":
        from lit_harvest.content_store import next_pages
        directory, document = next_pages(args.document, args.output_dir, config, max_pages=args.max_pages,
            cache_dir=args.cache_dir or section(config, "content")["cache_dir"])
        result = {"document": str(directory / "document.json"), "coverage": document["coverage"], "gaps": document["gaps"]}
        failed = any(g.get("reason") == "page_limit" for g in document["gaps"])
    elif args.command == "assets-resume":
        from lit_harvest.assets import resume_assets
        directory, document = resume_assets(args.document, args.output_dir, config, local_only=args.local_only)
        result = {"document": str(directory / "document.json"), **document["asset_summary"]}
        failed = bool(result["pending"])
    else:
        if args.command == "content-find":
            from lit_harvest.content_store import find_content
            result = find_content(args.document, args.query, limit=args.limit, section_filter=args.section)
            filename = "content-hits.json"
        else:
            from lit_harvest.evaluation import evaluate
            result = evaluate(args.benchmark, args.manifest, k=args.k)
            filename = "evaluation.json"
        directory = create_run_dir(args.command, config, args.output_dir)
        write_json(directory / filename, result)
    print(json.dumps({"run_dir": str(directory), **result}, ensure_ascii=False, indent=2))
    return 2 if failed else 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command in {"query-check", "run-check", "coverage-plan", "work-families", "expand", "content-next", "content-find", "assets-resume", "evaluate"}:
            return command_extension(args)
        if args.command in {"discover", "content", "screen", "reading-pack", "reading-receipt", "reading-next"}:
            return command_research(args)
        if args.command == "run":
            return command_run(args)
        if args.command == "resume":
            return command_resume(args)
        if args.command.startswith("browser-"):
            return command_browser(args)
        if args.command == "diagnose":
            return command_diagnose(args)
        if args.command == "zotero-status":
            return command_zotero_status(args)
        if args.command == "zotero-plan":
            return command_zotero_plan(args)
        if args.command == "zotero-import":
            return command_zotero_import(args)
        raise ValueError(f"Unknown command: {args.command}")
    except (ValueError, ZoteroError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc), "command": args.command}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
