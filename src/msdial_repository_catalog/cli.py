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

    args = parser.parse_args(argv)
    if args.command == "reparse":
        from .reparse import reparse_catalog

        selected = args.repository or list(REPOSITORIES)
        with Catalog(args.database) as catalog:
            result = reparse_catalog(
                catalog, selected, parser_version=args.parser_version, limit=args.limit
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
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
