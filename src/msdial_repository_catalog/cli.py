from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .class_proposal import build_class_proposal_request, field_based_proposal
from .class_selection import select_class_fields
from .crawler import CatalogCrawler
from .normalize import project_to_study
from .storage import Catalog
from .schema import SCHEMA_VERSION
from .update_jobs import REPOSITORIES, UpdateJobManager


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local MS-DIAL public repository metadata catalog")
    parser.add_argument("--database", default="catalog-data/msdial-repository-catalog.sqlite")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create or migrate the local SQLite catalog")

    ingest = commands.add_parser("ingest-json", help="Ingest normalized project JSON files")
    ingest.add_argument("paths", nargs="+")

    crawl = commands.add_parser(
        "crawl-interactive", help="Crawl through the validated MS-DIAL Interactive adapters"
    )
    crawl.add_argument(
        "repository",
        choices=["metabolomics_workbench", "metabolights", "mb_post", "metabobank"],
    )
    crawl.add_argument("--accession", action="append")
    crawl.add_argument("--limit", type=int)
    crawl.add_argument("--interactive-app-root", default="")

    native = commands.add_parser(
        "crawl", help="Crawl repository metadata with the native analysis-unit adapters"
    )
    native.add_argument(
        "repository",
        choices=["metabolomics_workbench", "metabolights", "mb_post", "metabobank"],
    )
    native.add_argument("--accession", action="append")
    native.add_argument("--limit", type=int)

    update = commands.add_parser(
        "update", help="Refresh indexed metadata or discover and crawl current repository records"
    )
    update.add_argument(
        "--repository", action="append", choices=list(REPOSITORIES),
        help="Repository to update; repeat as needed. Defaults to all repositories.",
    )
    update.add_argument(
        "--mode", choices=["indexed", "unindexed", "discover"], default="indexed"
    )
    update.add_argument("--limit", type=int)

    reparse = commands.add_parser(
        "reparse",
        help="Re-apply adapter fixes to stored payloads without contacting any repository service",
    )
    reparse.add_argument(
        "--repository", action="append", choices=list(REPOSITORIES),
        help="Repository to re-parse; repeat as needed. Defaults to all repositories.",
    )
    reparse.add_argument(
        "--parser-version", required=True,
        help="The parser version to stamp on re-parsed records; must differ from the stored one.",
    )
    reparse.add_argument("--limit", type=int)

    reindex = commands.add_parser(
        "reindex-context",
        help="Rebuild species, tissue and the other sample contexts from the stored records; nothing else",
    )
    reindex.add_argument(
        "--repository", action="append", choices=list(REPOSITORIES),
        help="Repository to re-index; repeat as needed. Defaults to all repositories.",
    )
    reindex.add_argument("--apply", action="store_true", help="Write the changes; without it they are only counted.")

    refresh = commands.add_parser(
        "refresh-files",
        help=(
            "Re-read the download page of named Metabolomics Workbench studies and update only their "
            "file rows. Prints the row changes; writes nothing without --apply"
        ),
    )
    refresh.add_argument("--accession", action="append", default=[], help="Repeat as needed.")
    refresh.add_argument("--accession-file", help="A text file with one accession per line.")
    refresh.add_argument("--apply", action="store_true", help="Write the changes.")

    search = commands.add_parser("search", help="Search local analysis units")
    for name in (
        "text", "repository", "separation", "chromatography", "ion-mode",
        "acquisition-mode", "target-omics", "biological-context", "review-status",
    ):
        search.add_argument(f"--{name}", default="")
    search.add_argument("--max-download-gb", type=float)
    search.add_argument("--limit", type=int, default=50)

    show = commands.add_parser("show-unit", help="Show one analysis unit and its samples")
    show.add_argument("unit_id")

    request = commands.add_parser("class-request", help="Create an agent-readable Class proposal request")
    request.add_argument("unit_id")
    request.add_argument("--purpose", required=True)

    selection = commands.add_parser(
        "class-selection",
        help="Report which declared experimental factor would define Class, or why none does",
    )
    selection.add_argument("unit_id")
    selection.add_argument("--purpose", default="")

    proposal = commands.add_parser("propose-fields", help="Create and save a deterministic Class proposal")
    proposal.add_argument("unit_id")
    proposal.add_argument("--purpose", required=True)
    proposal.add_argument("--field", action="append", required=True)

    snapshot = commands.add_parser("snapshot", help="Create a compressed release snapshot and manifest")
    snapshot.add_argument("output")
    snapshot.add_argument("--include-local-decisions", action="store_true")
    snapshot.add_argument("--profile", choices=["full", "thin"], default="thin")
    snapshot.add_argument("--repository", choices=list(REPOSITORIES), default="")

    compact = commands.add_parser(
        "compact-storage", help="Migrate legacy JSON copies into deduplicated compressed blobs"
    )
    compact.add_argument("--vacuum", action="store_true")
    compact.add_argument("--batch-size", type=int, default=100)

    commands.add_parser("storage-report", help="Report database and source-payload storage sizes")

    release = commands.add_parser(
        "release-bundle", help="Create repository-sharded thin catalog assets and a manifest"
    )
    release.add_argument("output_directory")
    release.add_argument("--include-provenance", action="store_true")

    classify_report = commands.add_parser(
        "classify-report",
        help=(
            "Classify every unit from its stored payload with the evidence-level engine and write a "
            "JSON/TSV report beside the stored columns; opens the database strictly read-only"
        ),
    )
    classify_report.add_argument("output_directory")
    classify_report.add_argument(
        "--repository", action="append", choices=list(REPOSITORIES),
        help="Repository to report; repeat as needed. Defaults to all repositories.",
    )
    classify_report.add_argument("--limit", type=int, help="Report only the first N studies.")

    classify_report.add_argument("--source-store", help="External cached sources; offline, read-only")
    classify_report.add_argument("--header-store", help="Offline per-file header evidence; read-only")
    classify_report.add_argument('--member-store', help='Offline member inventory; read-only')
    headers = commands.add_parser('collect-headers', help='Build a NEW metadata-only file-observation store')
    headers.add_argument('output_database')
    headers.add_argument('--analysis-root', action='append', default=[])
    headers.add_argument('--ledger', action='append', default=[])
    headers.add_argument('--workspace-list', help='Optional JSON workspace-path index; ledger workspaces are included too')
    members=commands.add_parser('collect-members',help='Build a NEW member inventory from retained metadata listings')
    members.add_argument('output_database')
    members.add_argument('--analysis-root',action='append',default=[])
    members.add_argument('--header-store')
    members.add_argument('--workspace-list')
    members.add_argument('--seed-member-store',help='Read-only existing inventory; replay roles and additional fallback listings into a NEW file')
    collect = commands.add_parser("collect-sources", help="Cache bounded Workbench metadata outside the Catalog")
    collect.add_argument("output_directory")
    collect.add_argument("--limit", type=int, default=1, help="Maximum studies, defaults to 1; no raw data")
    collect.add_argument("--accession", action="append")
    retry = commands.add_parser('retry-invalid-sources', help='Retry rejected metadata once in a NEW source store')
    retry.add_argument('output_directory')
    retry.add_argument('--source-store', required=True)

    schema4 = commands.add_parser("build-schema4", help="Build a NEW schema-4 database from read-only sources; no cutover")
    schema4.add_argument("output_database")
    schema4.add_argument("--source-store", required=True)
    schema4.add_argument("--report-directory", required=True)
    schema4.add_argument("--dependent-unit-list", action="append", default=[])
    schema4.add_argument("--ledger", action="append", default=[])
    schema4.add_argument('--header-store')
    schema4.add_argument('--member-store')

    args = parser.parse_args(argv)
    if args.command=='collect-members':
        import sys
        from .file_members import collect_members
        result=collect_members(args.output_database,analysis_roots=args.analysis_root,header_store=args.header_store,
            seed_member_store=args.seed_member_store,
            workspaces=json.loads(Path(args.workspace_list).read_text(encoding='utf-8-sig')) if args.workspace_list else None,
            progress=lambda message:print(message,file=sys.stderr,flush=True))
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 1 if result['errors'] else 0
    if args.command == 'retry-invalid-sources':
        import sys
        from .stored_sources import retry_invalid_sources
        result = retry_invalid_sources(args.source_store, args.output_directory,
            progress=lambda message: print(message, file=sys.stderr, flush=True))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result['failures'] else 0
    if args.command == 'collect-headers':
        import sys
        from .raw_headers import collect_headers
        result = collect_headers(args.output_database, analysis_roots=args.analysis_root, ledgers=args.ledger,
            workspaces=json.loads(Path(args.workspace_list).read_text(encoding='utf-8-sig')) if args.workspace_list else None,
            progress=lambda message: print(message, file=sys.stderr, flush=True))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result['errors'] else 0
    if args.command == "build-schema4":
        import sys
        from .schema4_build import build_schema4

        result = build_schema4(args.database, args.source_store, args.output_database, args.report_directory,
            dependent_lists=args.dependent_unit_list, ledgers=args.ledger, header_store=args.header_store, member_store=args.member_store,
            progress=lambda message: print(message, file=sys.stderr, flush=True))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "collect-sources":
        import sys

        from .stored_sources import collect_workbench

        result = collect_workbench(args.database, args.output_directory,
                                   limit=args.limit, accessions=args.accession,
                                   progress=lambda message: print(message, file=sys.stderr, flush=True))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result["failures"] else 0
    if args.command == "classify-report":
        # Never construct Catalog here: its initialize() migrates and writes. The report opens the
        # file with an sqlite mode=ro URI and query_only, and takes no campaign lock.
        import sys

        from .classification.report import build_report

        result = build_report(
            args.database, args.output_directory, repositories=args.repository, limit=args.limit,
            source_store=args.source_store, header_store=args.header_store, member_store=args.member_store,
            progress=lambda message: print(message, file=sys.stderr, flush=True),
        )
        print(json.dumps({key: result[key] for key in (
            "schema", "rule_version", "code_version", "database", "opened", "totals", "files"
        )}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "reparse":
        from .reparse import reparse_catalog

        selected = args.repository or list(REPOSITORIES)
        with Catalog(args.database) as catalog:
            result = reparse_catalog(
                catalog, selected, parser_version=args.parser_version, limit=args.limit
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "reindex-context":
        import sys

        from .reindex_context import reindex_context

        with Catalog(args.database) as catalog:
            result = reindex_context(
                catalog, args.repository or list(REPOSITORIES), apply=args.apply,
                progress=lambda message: print(message, file=sys.stderr, flush=True),
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result["stopped"] or any(item["failures"] for item in result["repositories"].values()) else 0
    if args.command == "refresh-files":
        import sys

        from .campaign_lock import CampaignLockedError
        from .refresh_files import refresh_files

        accessions = list(args.accession)
        if args.accession_file:
            accessions += Path(args.accession_file).read_text(encoding="utf-8-sig").split()
        if not accessions:
            parser.error("refresh-files needs --accession or --accession-file")
        if not Path(args.database).is_file():
            parser.error(f"no catalog at {args.database}")  # Catalog() would create an empty one.
        with Catalog(args.database) as catalog:
            try:
                result = refresh_files(
                    catalog, accessions, apply=args.apply,
                    progress=lambda message: print(message, file=sys.stderr, flush=True),
                )
            except CampaignLockedError as error:
                print(str(error), file=sys.stderr)
                return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result["failed"] or result["stopped"] else 0
    if args.command == "update":
        manager = UpdateJobManager(args.database)
        manager.start(args.repository, mode=args.mode, limit=args.limit)
        result = manager.wait()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result["state"] in {"failed", "completed_with_errors"} else 0

    with Catalog(args.database) as catalog:
        catalog.initialize()
        if args.command == "init":
            result: Any = {
                "database": str(catalog.path), "schema": SCHEMA_VERSION, "fts": catalog.fts_enabled
            }
        elif args.command == "ingest-json":
            result = []
            for value in args.paths:
                path = Path(value).expanduser().resolve()
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
                result.append(catalog.ingest_study(project_to_study(payload)))
        elif args.command == "crawl-interactive":
            from .adapters import InteractiveAdapterBridge

            summary = CatalogCrawler(catalog).sync(
                InteractiveAdapterBridge(args.repository, args.interactive_app_root),
                accessions=args.accession,
                limit=args.limit,
            )
            result = {
                "repository": summary.repository,
                "discovered": summary.discovered,
                "hydrated": summary.hydrated,
                "unchanged": summary.unchanged,
                "failed": summary.failed,
                "failures": summary.failures,
            }
        elif args.command == "crawl":
            from .adapters import native_adapter

            summary = CatalogCrawler(catalog).sync(
                native_adapter(args.repository),
                accessions=args.accession,
                limit=args.limit,
            )
            result = {
                "repository": summary.repository,
                "discovered": summary.discovered,
                "hydrated": summary.hydrated,
                "unchanged": summary.unchanged,
                "failed": summary.failed,
                "failures": summary.failures,
            }
        elif args.command == "search":
            result = catalog.search(
                text=args.text,
                repository=args.repository,
                separation=args.separation,
                chromatography=args.chromatography,
                ion_mode=args.ion_mode,
                acquisition_mode=args.acquisition_mode,
                target_omics=args.target_omics,
                biological_context=args.biological_context,
                review_status=args.review_status,
                max_download_bytes=(
                    int(args.max_download_gb * 1024**3) if args.max_download_gb is not None else None
                ),
                limit=args.limit,
            )
        elif args.command == "show-unit":
            result = catalog.get_unit(args.unit_id)
        elif args.command == "class-request":
            result = build_class_proposal_request(catalog.get_unit(args.unit_id), args.purpose)
        elif args.command == "class-selection":
            result = select_class_fields(catalog.get_unit(args.unit_id), args.purpose)
        elif args.command == "propose-fields":
            proposal_value = field_based_proposal(
                catalog.get_unit(args.unit_id), args.purpose, list(args.field)
            )
            catalog.save_class_proposal(proposal_value)
            result = proposal_value.as_dict()
        elif args.command == "snapshot":
            result = catalog.snapshot(
                args.output,
                args.include_local_decisions,
                profile=args.profile,
                repository=args.repository,
            )
        elif args.command == "compact-storage":
            result = catalog.compact_source_storage(
                vacuum=args.vacuum, batch_size=args.batch_size
            )
        elif args.command == "storage-report":
            result = catalog.storage_report()
        elif args.command == "release-bundle":
            result = catalog.release_bundle(
                args.output_directory, include_provenance=args.include_provenance
            )
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
