from __future__ import annotations

import copy
import gzip
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .campaign_lock import refuse_while_campaign_locked
from .context import context_values, normalize_field_name, normalize_value
from .models import ClassProposal, StudyRecord, stable_id
from .ratification import ACCEPTED_STATUS, ratification_record
from .schema import BASE_SCHEMA, FTS_SCHEMA, SCHEMA_VERSION


def _normalize_publications(records: list[dict[str, Any]]) -> list[dict[str, str]]:
    normalized: dict[str, dict[str, str]] = {}
    for record in records:
        title = str(record.get("title") or "").strip()
        doi = str(record.get("doi") or "").strip()
        pubmed = str(record.get("pubmed_id") or "").strip()
        if pubmed.casefold().startswith("10.") and "/" in pubmed:
            doi = doi or pubmed
            pubmed = ""
        key = doi.casefold() or (
            f"pmid:{pubmed.casefold()}" if pubmed else f"title:{title.casefold()}"
        )
        if key not in normalized:
            normalized[key] = {"title": title, "doi": doi, "pubmed_id": pubmed}
        elif title and not normalized[key]["title"]:
            normalized[key]["title"] = title
    return list(normalized.values())


class Catalog:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.fts_enabled = False

    def __enter__(self) -> "Catalog":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def initialize(self) -> None:
        with self.connection:
            self.connection.executescript(BASE_SCHEMA)
            current = self.connection.execute("SELECT version FROM schema_info LIMIT 1").fetchone()
            if current is None:
                self.connection.execute("INSERT INTO schema_info(version) VALUES (?)", (SCHEMA_VERSION,))
            elif int(current["version"]) > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Catalog schema {current['version']} is incompatible with {SCHEMA_VERSION}."
                )
            elif int(current["version"]) < SCHEMA_VERSION:
                self._migrate_schema(int(current["version"]))
            self.connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_source_snapshot_blob "
                "ON source_snapshot(source_blob_hash)"
            )
        try:
            with self.connection:
                self.connection.executescript(FTS_SCHEMA)
            self.fts_enabled = True
        except sqlite3.OperationalError:
            self.fts_enabled = False

    def _migrate_schema(self, version: int) -> None:
        if version not in (1, 2):
            raise RuntimeError(f"No catalog migration is available from schema {version}.")
        # Every step is additive and checks for its column first, so a database whose tables were
        # created by a newer BASE_SCHEMA and then labelled older migrates without error.
        if version < 2:
            if "current_snapshot_id" not in _columns(self.connection, "study"):
                self.connection.execute(
                    "ALTER TABLE study ADD COLUMN current_snapshot_id TEXT NOT NULL DEFAULT ''"
                )
            if "source_blob_hash" not in _columns(self.connection, "source_snapshot"):
                self.connection.execute(
                    "ALTER TABLE source_snapshot ADD COLUMN source_blob_hash TEXT NOT NULL DEFAULT ''"
                )
        # Schema 3: who ratified a Class proposal (a campaign approval standing in for boundary 3),
        # and the analysis_run columns its writer fills. Existing proposals read unratified: they
        # were confirmed in a conversation, and nothing recorded which one.
        for table, column, definition in (
            ("class_proposal", "ratified_by", "TEXT NOT NULL DEFAULT ''"),
            ("class_proposal", "ratification_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("analysis_run", "status", "TEXT NOT NULL DEFAULT ''"),
            ("analysis_run", "gate_verdict", "TEXT NOT NULL DEFAULT ''"),
            ("analysis_run", "gate_exit_code", "INTEGER"),
            ("analysis_run", "output_paths_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("analysis_run", "recorded_at", "TEXT NOT NULL DEFAULT ''"),
            ("analysis_run", "updated_at", "TEXT NOT NULL DEFAULT ''"),
        ):
            if column not in _columns(self.connection, table):
                self.connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        self.connection.execute("UPDATE schema_info SET version = ?", (SCHEMA_VERSION,))

    def source_hash(self, repository: str, accession: str) -> str:
        self.initialize()
        row = self.connection.execute(
            "SELECT source_hash FROM study WHERE repository = ? AND accession = ?",
            (repository, accession),
        ).fetchone()
        return str(row["source_hash"]) if row else ""

    def source_state(self, repository: str, accession: str) -> dict[str, str]:
        self.initialize()
        row = self.connection.execute(
            "SELECT source_hash, parser_version FROM study WHERE repository = ? AND accession = ?",
            (repository, accession),
        ).fetchone()
        return dict(row) if row else {"source_hash": "", "parser_version": ""}

    def start_crawl(
        self, repository: str, crawler_version: str, discovered_count: int
    ) -> str:
        self.initialize()
        started = datetime.now(timezone.utc).isoformat()
        crawl_run_id = stable_id("crawl", repository, started)
        with self.connection:
            self.connection.execute(
                "INSERT INTO crawl_run(crawl_run_id, repository, started_at, crawler_version, status, discovered_count) "
                "VALUES (?, ?, ?, ?, 'running', ?)",
                (crawl_run_id, repository, started, crawler_version, discovered_count),
            )
        return crawl_run_id

    def finish_crawl(self, crawl_run_id: str, summary: Any) -> None:
        with self.connection:
            self.connection.execute(
                """
                UPDATE crawl_run SET completed_at = ?, status = ?, hydrated_count = ?,
                    unchanged_count = ?, failed_count = ?, details_json = ?
                WHERE crawl_run_id = ?
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    (
                        "cancelled" if getattr(summary, "cancelled", False)
                        else "completed_with_errors" if summary.failed else "completed"
                    ),
                    summary.hydrated, summary.unchanged, summary.failed,
                    _json({"failures": summary.failures}), crawl_run_id,
                ),
            )

    def accessions(self, repository: str) -> list[str]:
        """Return the locally indexed accessions for a repository."""
        self.initialize()
        rows = self.connection.execute(
            "SELECT accession FROM study WHERE repository = ? ORDER BY accession COLLATE NOCASE",
            (repository,),
        ).fetchall()
        return [str(row["accession"]) for row in rows]

    def stats(self) -> dict[str, Any]:
        self.initialize()
        return {
            "database": str(self.path),
            "schema_version": SCHEMA_VERSION,
            "fts_enabled": self.fts_enabled,
            "studies": self.connection.execute("SELECT COUNT(*) FROM study").fetchone()[0],
            "analysis_units": self.connection.execute("SELECT COUNT(*) FROM analysis_unit").fetchone()[0],
            "samples": self.connection.execute("SELECT COUNT(*) FROM sample").fetchone()[0],
            "raw_files": self.connection.execute("SELECT COUNT(*) FROM raw_file").fetchone()[0],
            "class_proposals": self.connection.execute("SELECT COUNT(*) FROM class_proposal").fetchone()[0],
            "analysis_runs": self.connection.execute("SELECT COUNT(*) FROM analysis_run").fetchone()[0],
            "source_blobs": self.connection.execute("SELECT COUNT(*) FROM source_blob").fetchone()[0],
        }

    def overview(self) -> dict[str, Any]:
        """Return compact aggregates and filter values for the local GUI."""
        self.initialize()
        repository_rows = self.connection.execute(
            """
            SELECT s.repository, COUNT(DISTINCT s.study_id) AS studies,
                   COUNT(DISTINCT u.unit_id) AS analysis_units,
                   COUNT(DISTINCT sm.sample_pk) AS samples
            FROM study s
            LEFT JOIN analysis_unit u ON u.study_id = s.study_id
            LEFT JOIN sample sm ON sm.unit_id = u.unit_id
            GROUP BY s.repository
            ORDER BY s.repository
            """
        ).fetchall()
        review_rows = self.connection.execute(
            "SELECT review_status, COUNT(*) AS count FROM analysis_unit "
            "GROUP BY review_status ORDER BY review_status"
        ).fetchall()
        latest_crawls = self.connection.execute(
            """
            SELECT repository, started_at, completed_at, status, discovered_count,
                   hydrated_count, unchanged_count, failed_count, crawler_version
            FROM crawl_run ORDER BY started_at DESC LIMIT 12
            """
        ).fetchall()
        filters = {}
        for key, column in (
            ("repositories", "s.repository"),
            ("separations", "u.separation"),
            ("chromatographies", "u.chromatography"),
            ("ion_modes", "u.ion_mode"),
            ("acquisition_modes", "u.acquisition_mode"),
            ("target_omics", "u.target_omics"),
            ("review_statuses", "u.review_status"),
        ):
            rows = self.connection.execute(
                f"SELECT DISTINCT {column} AS value FROM analysis_unit u "
                "JOIN study s ON s.study_id = u.study_id "
                f"WHERE {column} <> '' ORDER BY {column} COLLATE NOCASE"
            ).fetchall()
            filters[key] = [str(row["value"]) for row in rows]
        return {
            **self.stats(),
            "repositories": [dict(row) for row in repository_rows],
            "review_status": [dict(row) for row in review_rows],
            "latest_crawls": [dict(row) for row in latest_crawls],
            "filters": filters,
        }

    def ingest_study(self, study: StudyRecord) -> dict[str, int | str]:
        # Every catalog update reaches the database through here -- the update job, both crawl
        # commands, ingest-json and reparse -- so this is where a campaign lock is enforced; the
        # callers check earlier only so that a refused update contacts no repository service. The one
        # other writer is a files-only refresh (refresh_files.py), which enforces the lock the same way.
        action = f"the upsert of {study.repository} / {study.accession}"
        refuse_while_campaign_locked(self.path, action)
        self.initialize()
        source_hash = study.source_hash()
        source_payload_json = _json(study.source_payload)
        snapshot_id = stable_id(study.study_id, source_hash, study.parser_version)
        with self.connection:
            # The write lock first, then the campaign lock read again under it. acquire_campaign_lock
            # takes this same write lock once its file exists, so an upsert that passes the check
            # below commits before acquire returns, and one that reaches it later sees the file and
            # refuses. The read above cannot promise that: a campaign can start between it and the
            # commit.
            self.connection.execute("BEGIN IMMEDIATE")
            refuse_while_campaign_locked(self.path, action)
            self._store_source_blob(source_hash, source_payload_json)
            self.connection.execute(
                """
                INSERT INTO study(
                    study_id, repository, accession, title, description, public_url, license,
                    source_hash, source_updated_at, retrieved_at, parser_version,
                    current_snapshot_id, source_payload_json, source_urls_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(study_id) DO UPDATE SET
                    title=excluded.title, description=excluded.description,
                    public_url=excluded.public_url, license=excluded.license,
                    source_hash=excluded.source_hash, source_updated_at=excluded.source_updated_at,
                    retrieved_at=excluded.retrieved_at, parser_version=excluded.parser_version,
                    current_snapshot_id=excluded.current_snapshot_id,
                    source_payload_json='',
                    source_urls_json=excluded.source_urls_json
                """,
                (
                    study.study_id, study.repository, study.accession, study.title,
                    study.description, study.public_url, study.license, source_hash,
                    study.source_updated_at, study.retrieved_at, study.parser_version,
                    snapshot_id, "", _json(study.source_urls),
                ),
            )
            self._store_snapshot(
                snapshot_id, study.study_id, source_hash, study.retrieved_at,
                study.parser_version, _json(study.source_urls),
            )
            self.connection.execute("DELETE FROM publication WHERE study_id = ?", (study.study_id,))
            for publication in _normalize_publications(study.publications):
                publication_id = stable_id(
                    study.study_id, publication.get("doi"), publication.get("pubmed_id"),
                    publication.get("title"),
                )
                self.connection.execute(
                    "INSERT INTO publication VALUES (?, ?, ?, ?, ?)",
                    (
                        publication_id, study.study_id, str(publication.get("title") or ""),
                        str(publication.get("doi") or ""), str(publication.get("pubmed_id") or ""),
                    ),
                )

            # THE UPSERT CASCADE: WHAT AN UPDATE DOES TO LOCAL DECISIONS AND RUN RECORDS.
            #
            # A unit_id is stable_id(repository, accession, source subrecord, technical signature), so
            # it survives a re-crawl only while every technical field reads the same.
            #
            # 1. A unit the adapter no longer produces -- including one whose signature changed, which
            #    comes back under a new unit_id -- is deleted below, and ON DELETE CASCADE takes with it
            #    its class_proposal rows (ratified ones included) with their class_assignment rows, and
            #    its analysis_run rows with their contrast, metabolite_observation and
            #    metabolite_response rows. The new unit starts with no proposal and no run record.
            # 2. A unit that keeps its id is updated in place (_ingest_unit): its class_proposal and
            #    analysis_run rows survive, but its sample and raw_file rows are deleted and rewritten.
            #    class_assignment names samples by sample_id text, so a saved assignment can outlive the
            #    sample it names, and a proposal id is a hash of the proposal payload, so the proposal a
            #    campaign approved by digest may no longer be the one Class selection would build now.
            #    Nothing here re-validates a saved proposal; the handoff reads it as it was saved.
            # 3. analysis_run.class_proposal_id is ON DELETE SET NULL, but a proposal only disappears
            #    with its unit, which takes the run record too, so in practice it is never nulled.
            #
            # That is why a catalog update refuses while a campaign lock exists (campaign_lock.py), and
            # why a campaign copies its handoffs rather than re-reading the catalog mid-run.
            incoming_units = {unit.unit_id for unit in study.analysis_units}
            existing_units = {
                str(row["unit_id"])
                for row in self.connection.execute(
                    "SELECT unit_id FROM analysis_unit WHERE study_id = ?", (study.study_id,)
                )
            }
            for stale in existing_units - incoming_units:
                self.connection.execute("DELETE FROM analysis_unit WHERE unit_id = ?", (stale,))

            sample_count = 0
            file_count = 0
            for unit in study.analysis_units:
                self._ingest_unit(study.study_id, unit)
                sample_count += len(unit.samples)
                file_count += len(unit.files)
            self._index_study(study)
        return {
            "study_id": study.study_id,
            "source_hash": source_hash,
            "analysis_units": len(study.analysis_units),
            "samples": sample_count,
            "files": file_count,
        }

    def _store_source_blob(self, source_hash: str, payload_json: str) -> tuple[int, int]:
        raw = payload_json.encode("utf-8")
        compressed = gzip.compress(raw, compresslevel=9, mtime=0)
        self.connection.execute(
            """
            INSERT OR IGNORE INTO source_blob(
                source_hash, encoding, payload, uncompressed_bytes, compressed_bytes, created_at
            ) VALUES (?, 'gzip-json-v1', ?, ?, ?, ?)
            """,
            (
                source_hash, compressed, len(raw), len(compressed),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        return len(raw), len(compressed)

    def _store_snapshot(
        self, snapshot_id: str, study_id: str, source_hash: str, retrieved_at: str,
        parser_version: str, source_urls_json: str,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO source_snapshot(
                snapshot_id, study_id, source_hash, retrieved_at, parser_version,
                source_blob_hash, source_payload_json, source_urls_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(snapshot_id) DO UPDATE SET
                retrieved_at=excluded.retrieved_at,
                source_blob_hash=excluded.source_blob_hash,
                source_payload_json='',
                source_urls_json=excluded.source_urls_json
            """,
            (
                snapshot_id, study_id, source_hash, retrieved_at, parser_version, source_hash, "",
                source_urls_json,
            ),
        )

    def source_payload(self, repository: str, accession: str) -> dict[str, Any]:
        """Return the archived source payload from compact or legacy storage."""
        self.initialize()
        return self._stored_payload(repository, accession)

    def _stored_payload(self, repository: str, accession: str) -> dict[str, Any]:
        """source_payload without initialize, whose script would commit the caller's transaction."""
        row = self.connection.execute(
            """
            SELECT b.encoding, b.payload, s.source_payload_json
            FROM study s
            LEFT JOIN source_snapshot ss ON ss.snapshot_id = s.current_snapshot_id
            LEFT JOIN source_blob b ON b.source_hash = ss.source_blob_hash
            WHERE s.repository = ? AND s.accession = ?
            """,
            (repository, accession),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown study: {repository} / {accession}")
        if row["payload"] is not None:
            if row["encoding"] != "gzip-json-v1":
                raise RuntimeError(f"Unsupported source blob encoding: {row['encoding']}")
            return json.loads(gzip.decompress(row["payload"]).decode("utf-8"))
        legacy = str(row["source_payload_json"] or "{}").strip() or "{}"
        return json.loads(legacy)

    def undeclared_checksums(self, repository: str, accession: str) -> set[tuple[str, str]]:
        """(name, URL) of each file of a study whose repository page stated no checksum for it.

        raw_file keeps an empty checksum, which reads the same whether the page stated none or the value
        was lost on the way in. The adapter's word on it is checksum_status not_declared in the stored
        payload. That word is not taken for a URL the payload also lists with a checksum, nor for one an
        earlier snapshot listed with a checksum, unless the two stated sizes differ: a value was published
        for that file, and the page stopped stating it. A size of 0 is unknown and differs from nothing.
        """
        def listed(payload: dict[str, Any]) -> list[tuple[str, str, int, str, bool]]:
            return [
                (
                    str(item.get("name") or item.get("path") or ""),
                    str(item.get("url") or item.get("download_url") or ""),
                    int(item.get("size_bytes") or 0),
                    str(item.get("checksum") or "").strip(),
                    item.get("checksum_status") == "not_declared",
                )
                for unit in payload.get("analysis_units") or []
                for item in unit.get("files") or []
            ]

        current = listed(self.source_payload(repository, accession))
        marked = {(name, url): size for name, url, size, checksum, silent in current if silent and not checksum}
        if not marked:
            return set()
        declared = {url for _name, url, _size, checksum, _silent in current if checksum}
        earlier: dict[str, set[int]] = {}
        for row in self.connection.execute(
            "SELECT b.payload FROM source_snapshot ss JOIN source_blob b ON b.source_hash = ss.source_blob_hash "
            "JOIN study s ON s.study_id = ss.study_id "
            "WHERE s.repository = ? AND s.accession = ? AND b.encoding = 'gzip-json-v1'",
            (repository, accession),
        ):
            for _name, url, size, checksum, _silent in listed(json.loads(gzip.decompress(row["payload"]))):
                if checksum:
                    earlier.setdefault(url, set()).add(size)

        def published(url: str, size: int) -> bool:
            sizes = earlier.get(url, set())
            return bool(sizes) and (not size or size in sizes or 0 in sizes)

        return {
            (name, url) for (name, url), size in marked.items()
            if url not in declared and not published(url, size)
        }

    def compact_source_storage(
        self, *, vacuum: bool = False, batch_size: int = 100
    ) -> dict[str, Any]:
        """Move legacy JSON copies into deduplicated gzip blobs.

        Run this only when no catalog update is writing to the same database.
        """
        self.initialize()
        active_crawls = self.connection.execute(
            "SELECT COUNT(*) FROM crawl_run WHERE status = 'running'"
        ).fetchone()[0]
        if active_crawls:
            raise RuntimeError(
                "Source compaction is disabled while a catalog crawl is marked as running."
            )
        before = self.storage_report()
        migrated = 0
        size = max(1, int(batch_size))
        while True:
            rows = self.connection.execute(
                """
                SELECT snapshot_id, study_id, source_hash, parser_version, source_payload_json
                FROM source_snapshot
                WHERE source_blob_hash = '' OR source_payload_json NOT IN ('', '{}')
                ORDER BY retrieved_at
                LIMIT ?
                """,
                (size,),
            ).fetchall()
            if not rows:
                break
            with self.connection:
                for row in rows:
                    payload_json = str(row["source_payload_json"] or "").strip()
                    if not payload_json:
                        current = self.connection.execute(
                            "SELECT source_payload_json FROM study WHERE study_id = ?",
                            (row["study_id"],),
                        ).fetchone()
                        payload_json = str(current[0] or "{}").strip() if current else "{}"
                    self._store_source_blob(str(row["source_hash"]), payload_json or "{}")
                    self.connection.execute(
                        "UPDATE source_snapshot SET source_blob_hash = ?, source_payload_json = '' "
                        "WHERE snapshot_id = ?",
                        (row["source_hash"], row["snapshot_id"]),
                    )
                    migrated += 1
        with self.connection:
            self.connection.execute(
                """
                UPDATE study SET
                    current_snapshot_id = COALESCE((
                        SELECT ss.snapshot_id FROM source_snapshot ss
                        WHERE ss.study_id = study.study_id
                          AND ss.source_hash = study.source_hash
                          AND ss.parser_version = study.parser_version
                        ORDER BY ss.retrieved_at DESC LIMIT 1
                    ), current_snapshot_id),
                    source_payload_json = ''
                WHERE EXISTS (
                    SELECT 1 FROM source_snapshot ss
                    WHERE ss.study_id = study.study_id AND ss.source_blob_hash <> ''
                )
                """
            )
            self.connection.execute("UPDATE sample SET attributes_json = '{}' ")
        self.connection.commit()
        if vacuum:
            self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.connection.execute("VACUUM")
        after = self.storage_report()
        return {"migrated_snapshots": migrated, "vacuumed": vacuum, "before": before, "after": after}

    def storage_report(self) -> dict[str, Any]:
        self.initialize()
        row = self.connection.execute(
            """
            SELECT COUNT(*) AS blobs,
                   COALESCE(SUM(uncompressed_bytes), 0) AS uncompressed_bytes,
                   COALESCE(SUM(compressed_bytes), 0) AS compressed_bytes
            FROM source_blob
            """
        ).fetchone()
        legacy = self.connection.execute(
            """
            SELECT
                COALESCE((SELECT SUM(LENGTH(source_payload_json)) FROM study), 0) +
                COALESCE((SELECT SUM(LENGTH(source_payload_json)) FROM source_snapshot), 0) +
                COALESCE((SELECT SUM(LENGTH(attributes_json)) FROM sample), 0)
            """
        ).fetchone()[0]
        return {
            "database": str(self.path),
            "database_bytes": self.path.stat().st_size if self.path.exists() else 0,
            "source_blobs": int(row["blobs"]),
            "source_uncompressed_bytes": int(row["uncompressed_bytes"]),
            "source_compressed_bytes": int(row["compressed_bytes"]),
            "legacy_json_bytes": int(legacy),
        }

    def _ingest_unit(self, study_id: str, unit: Any) -> None:
        self.connection.execute(
            """
            INSERT INTO analysis_unit(
                unit_id, study_id, source_subrecord_id, label, separation, chromatography,
                ion_mode, acquisition_mode, ion_mobility, instrument, target_omics,
                untargeted, review_status, signature, warnings_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(unit_id) DO UPDATE SET
                label=excluded.label, separation=excluded.separation,
                chromatography=excluded.chromatography, ion_mode=excluded.ion_mode,
                acquisition_mode=excluded.acquisition_mode, ion_mobility=excluded.ion_mobility,
                instrument=excluded.instrument, target_omics=excluded.target_omics,
                untargeted=excluded.untargeted, review_status=excluded.review_status,
                signature=excluded.signature, warnings_json=excluded.warnings_json
            """,
            (
                unit.unit_id, study_id, unit.source_subrecord_id, unit.label,
                unit.separation, unit.chromatography, unit.ion_mode,
                unit.acquisition_mode, unit.ion_mobility, unit.instrument,
                unit.target_omics, _db_bool(unit.untargeted), unit.review_status,
                unit.signature, _json(unit.warnings),
            ),
        )
        for table in ("analysis_unit_evidence", "analysis_unit_context", "sample", "raw_file"):
            self.connection.execute(f"DELETE FROM {table} WHERE unit_id = ?", (unit.unit_id,))
        for position, evidence in enumerate(unit.evidence):
            evidence_id = stable_id(unit.unit_id, "evidence", position, evidence.source, evidence.note)
            self.connection.execute(
                "INSERT INTO analysis_unit_evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    evidence_id, unit.unit_id, evidence.source, evidence.source_field,
                    evidence.source_value, evidence.method, evidence.confidence, evidence.note,
                ),
            )
        for index, assertion in enumerate(unit.contexts):
            evidence = assertion.evidence
            context_id = stable_id(unit.unit_id, "unit-context", index, assertion.category, assertion.value)
            self.connection.execute(
                "INSERT INTO analysis_unit_context VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    context_id, unit.unit_id, assertion.category, assertion.value,
                    assertion.normalized_value, assertion.ontology_id,
                    evidence.source if evidence else "", evidence.source_field if evidence else "",
                    evidence.source_value if evidence else "", evidence.method if evidence else "",
                    evidence.confidence if evidence else 0.6, evidence.note if evidence else "",
                ),
            )
        for position, sample in enumerate(_deduplicate_samples(unit.samples)):
            sample_pk = stable_id(unit.unit_id, sample.sample_id, sample.raw_file, position)
            self.connection.execute(
                "INSERT INTO sample VALUES (?, ?, ?, ?, ?, ?)",
                (
                    sample_pk, unit.unit_id, sample.sample_id, sample.source_name,
                    sample.raw_file, "{}",
                ),
            )
            for field_name, raw_value in sample.attributes.items():
                value = normalize_value(raw_value)
                attribute_id = stable_id(sample_pk, "attribute", field_name)
                self.connection.execute(
                    "INSERT INTO sample_attribute VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        attribute_id, sample_pk, str(field_name), normalize_field_name(field_name),
                        value, value, "repository", "repository", 1.0,
                    ),
                )
            for index, assertion in enumerate(sample.contexts):
                evidence = assertion.evidence
                context_id = stable_id(sample_pk, "context", index, assertion.category, assertion.value)
                self.connection.execute(
                    "INSERT INTO sample_context VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        context_id, sample_pk, assertion.category, assertion.value,
                        assertion.normalized_value, assertion.ontology_id,
                        evidence.source if evidence else "", evidence.source_field if evidence else "",
                        evidence.source_value if evidence else "", evidence.method if evidence else "",
                        evidence.confidence if evidence else 1.0, evidence.note if evidence else "",
                    ),
                )
        self._insert_files(unit.unit_id, unit.files)

    def _insert_files(self, unit_id: str, files: list[Any]) -> None:
        for position, item in enumerate(files):
            file_id = stable_id(unit_id, item.path, item.role, position)
            self.connection.execute(
                "INSERT INTO raw_file VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    file_id, unit_id, item.path, item.role, item.size_bytes,
                    item.checksum, item.download_url, item.sample_id,
                ),
            )

    def _index_study(self, study: StudyRecord) -> None:
        if not self.fts_enabled:
            return
        self.connection.execute("DELETE FROM study_fts WHERE study_id = ?", (study.study_id,))
        context_text = " ".join(
            " ".join(
                [
                    context_values(unit.samples),
                    *(assertion.normalized_value or assertion.value for assertion in unit.contexts),
                ]
            )
            for unit in study.analysis_units
        )
        self.connection.execute(
            "INSERT INTO study_fts(study_id, title, description, biological_context) VALUES (?, ?, ?, ?)",
            (study.study_id, study.title, study.description, context_text),
        )

    def search(
        self,
        *,
        text: str = "",
        repository: str = "",
        accessions: list[str] | None = None,
        separation: str = "",
        chromatography: str = "",
        ion_mode: str = "",
        acquisition_mode: str = "",
        target_omics: str = "",
        biological_context: str = "",
        review_status: str = "",
        max_download_bytes: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self.initialize()
        joins = []
        where = []
        params: list[Any] = []
        normalized_accessions = [str(item).strip() for item in (accessions or []) if str(item).strip()]
        if normalized_accessions:
            placeholders = ",".join("?" for _ in normalized_accessions)
            where.append(f"s.accession IN ({placeholders}) COLLATE NOCASE")
            params.extend(normalized_accessions)
        if text:
            if self.fts_enabled:
                joins.append("JOIN study_fts fts ON fts.study_id = s.study_id")
                where.append("study_fts MATCH ?")
                params.append(text)
            else:
                where.append("(s.title LIKE ? OR s.description LIKE ?)")
                params.extend((f"%{text}%", f"%{text}%"))
        for column, value in (
            ("s.repository", repository), ("u.separation", separation),
            ("u.chromatography", chromatography), ("u.ion_mode", ion_mode),
            ("u.acquisition_mode", acquisition_mode), ("u.target_omics", target_omics),
            ("u.review_status", review_status),
        ):
            if value:
                where.append(f"{column} = ? COLLATE NOCASE")
                params.append(value)
        if biological_context:
            where.append(
                "(EXISTS (SELECT 1 FROM sample sm JOIN sample_context sc ON sc.sample_pk = sm.sample_pk "
                "WHERE sm.unit_id = u.unit_id AND (sc.normalized_value LIKE ? OR sc.value LIKE ?)) "
                "OR EXISTS (SELECT 1 FROM analysis_unit_context uc WHERE uc.unit_id = u.unit_id "
                "AND (uc.normalized_value LIKE ? OR uc.value LIKE ?)))"
            )
            params.extend((f"%{biological_context}%",) * 4)
        if max_download_bytes is not None:
            where.append("COALESCE((SELECT SUM(size_bytes) FROM raw_file WHERE unit_id = u.unit_id), 0) <= ?")
            params.append(max_download_bytes)
        clause = " AND ".join(where) if where else "1 = 1"
        params.append(max(1, min(int(limit), 500)))
        rows = self.connection.execute(
            f"""
            SELECT s.repository, s.accession, s.title, s.public_url, u.*,
                   (SELECT COUNT(*) FROM sample WHERE unit_id = u.unit_id) AS sample_count,
                   COALESCE((SELECT SUM(size_bytes) FROM raw_file WHERE unit_id = u.unit_id), 0) AS download_bytes
            FROM analysis_unit u JOIN study s ON s.study_id = u.study_id
            {' '.join(joins)}
            WHERE {clause}
            ORDER BY s.repository, s.accession, u.source_subrecord_id
            LIMIT ?
            """,
            params,
        ).fetchall()
        result = [dict(row) for row in rows]
        for item in result:
            item["sample_count"], item["analysis_file_count"] = self._analysis_counts(
                str(item["unit_id"])
            )
        return result

    def _analysis_counts(self, unit_id: str) -> tuple[int, int]:
        """The unit's sample rows and analysis inputs, as the projected view counts them."""
        from .class_proposal import normalize_analysis_unit

        samples = [
            dict(row)
            for row in self.connection.execute(
                "SELECT sample_id, raw_file FROM sample WHERE unit_id = ? ORDER BY sample_id, raw_file",
                (unit_id,),
            )
        ]
        files = [
            dict(row)
            for row in self.connection.execute(
                "SELECT path, role, sample_id FROM raw_file WHERE unit_id = ? ORDER BY path",
                (unit_id,),
            )
        ]
        if not files:
            return len(samples), 0
        view = normalize_analysis_unit({"samples": samples, "files": files})
        return int(view["sample_count"]), int(view["analysis_file_count"])

    def get_unit(self, unit_id: str) -> dict[str, Any]:
        self.initialize()
        unit = self.connection.execute(
            "SELECT u.*, s.repository, s.accession, s.title, s.description, s.public_url "
            "FROM analysis_unit u JOIN study s ON s.study_id = u.study_id WHERE u.unit_id = ?",
            (unit_id,),
        ).fetchone()
        if unit is None:
            raise KeyError(f"Unknown analysis unit: {unit_id}")
        result = dict(unit)
        result["warnings"] = json.loads(result.pop("warnings_json"))
        samples = []
        for sample in self.connection.execute(
            "SELECT * FROM sample WHERE unit_id = ? ORDER BY sample_id, raw_file", (unit_id,)
        ):
            item = dict(sample)
            legacy_attributes = json.loads(item.pop("attributes_json") or "{}")
            normalized_attributes = {
                str(row["field_name"]): str(row["raw_value"])
                for row in self.connection.execute(
                    "SELECT field_name, raw_value FROM sample_attribute "
                    "WHERE sample_pk = ? ORDER BY field_name",
                    (item["sample_pk"],),
                )
            }
            item["attributes"] = normalized_attributes or legacy_attributes
            item["contexts"] = [
                dict(row)
                for row in self.connection.execute(
                    "SELECT category, value, normalized_value, ontology_id, source, source_field, "
                    "source_value, method, confidence, note FROM sample_context WHERE sample_pk = ?",
                    (item["sample_pk"],),
                )
            ]
            samples.append(item)
        result["samples"] = samples
        result["contexts"] = [
            dict(row) for row in self.connection.execute(
                "SELECT category, value, normalized_value, ontology_id, source, source_field, "
                "source_value, method, confidence, note FROM analysis_unit_context WHERE unit_id = ?",
                (unit_id,),
            )
        ]
        result["files"] = [
            dict(row) for row in self.connection.execute(
                "SELECT path, role, size_bytes, checksum, download_url, sample_id "
                "FROM raw_file WHERE unit_id = ? ORDER BY path", (unit_id,)
            )
        ]
        result["publications"] = _normalize_publications(
            [
                dict(row)
                for row in self.connection.execute(
                    "SELECT title, doi, pubmed_id FROM publication "
                    "WHERE study_id = ? ORDER BY publication_id",
                    (result["study_id"],),
                )
            ]
        )
        from .class_proposal import normalize_analysis_unit
        from .ion_mobility import ion_mobility_evidence

        view = normalize_analysis_unit(result)
        # ion_mobility above is the stored column, the crawl's reading; this is the unit-level one
        # the handoff and the campaign read (ion_mobility.py says why the column is left as it is).
        view["ion_mobility_evidence"] = ion_mobility_evidence(view)
        return view

    def ion_mobility_evidence(self, unit_id: str) -> dict[str, Any]:
        """A unit's ion-mobility state from its own evidence, for a caller that reads only that."""
        return dict(self.get_unit(unit_id)["ion_mobility_evidence"])

    def download_scope(self, urls: list[str]) -> dict[str, Any]:
        """The download a unit's URLs amount to: per-URL objects, and the totals a person approves.

        `urls` holds one entry per file, as the handoff passes it, so a blank entry is a file that
        carries no URL. `bundle_bytes` and `urls` are what they always were. `objects` is
        download_objects for the same URLs, and the totals are computed from it, so the figure a person
        approves and the objects a store claims cannot disagree. `bundle_size_known` is false when any
        object's size is not known, a URL is not indexed at all, a file carries no URL, or there is no
        URL: `bundle_bytes` then counts only what the listings state and is a lower bound, never the
        size. A file listed at 0 with the digest of empty content is a known 0 bytes, and
        `empty_digest_object_count` counts the objects holding one.
        """
        listed = [str(value or "").strip() for value in urls]
        values = sorted({value for value in listed if value})
        objects = download_objects(self.connection, values)
        found = {item["url"] for item in objects}
        unindexed = [value for value in values if value not in found]
        without_url = sum(1 for value in listed if not value)
        totals = _byte_totals(objects)
        unknown = totals["unknown_size_objects"]
        return {
            "bundle_bytes": totals["distinct_bytes_lower_bound"],
            "bundle_size_known": bool(values) and not unknown and not unindexed and not without_url,
            "bundle_shared_unit_count": max(
                (item["shared_unit_count"] for item in objects), default=0
            ),
            "urls": [
                {
                    "url": item["url"],
                    "bytes": item["known_bytes"],
                    "shared_unit_count": item["shared_unit_count"],
                }
                for item in objects
            ],
            "object_count": len(objects),
            "unknown_size_object_count": unknown,
            "empty_digest_object_count": totals["empty_digest_objects"],
            "unindexed_urls": unindexed,
            "files_without_url": without_url,
            "objects": objects,
        }

    def download_objects(self, urls: list[str]) -> list[dict[str, Any]]:
        """One object per indexed URL; see the module-level download_objects."""
        return download_objects(self.connection, urls)

    def download_plan(self, unit_ids: list[str]) -> dict[str, Any]:
        """Distinct objects and sharing groups for a list of units; see the module-level download_plan."""
        return download_plan(self.connection, unit_ids)

    def save_class_proposal(
        self, proposal: ClassProposal, *, ratification: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Save a proposal; with `ratification`, record the campaign approval that accepted it.

        Returns the ratification record stored with it, or None. A ratified proposal must already
        read accepted: the ratification is the acceptance, and a ratified "proposed" row would say
        both that it was and was not agreed to.
        """
        from .class_proposal import is_abstention, validate_class_proposal

        record = None
        if ratification is not None:
            record = ratification_record(
                ratification, proposal.proposal_id, abstention=is_abstention(proposal)
            )
            if proposal.status != ACCEPTED_STATUS:
                raise ValueError(
                    f"A ratified Class proposal is an accepted one; this one reads {proposal.status!r}."
                )
        validate_class_proposal(self.get_unit(proposal.unit_id), proposal)
        with self.connection:
            # An unratified save of a proposal that stays accepted keeps the ratification already
            # recorded for it: a person confirming the same grouping again does not un-ratify it. A
            # save that leaves it anything but accepted clears it.
            self.connection.execute(
                """
                INSERT INTO class_proposal(
                    proposal_id, unit_id, purpose, selected_fields_json, rationale,
                    contrast_definition_json, model, prompt_hash, status, warnings_json,
                    created_at, ratified_by, ratification_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(proposal_id) DO UPDATE SET
                    selected_fields_json=excluded.selected_fields_json,
                    rationale=excluded.rationale,
                    contrast_definition_json=excluded.contrast_definition_json,
                    model=excluded.model, prompt_hash=excluded.prompt_hash,
                    status=excluded.status, warnings_json=excluded.warnings_json,
                    ratified_by=CASE
                        WHEN excluded.ratified_by <> '' THEN excluded.ratified_by
                        WHEN excluded.status = 'accepted' THEN class_proposal.ratified_by
                        ELSE '' END,
                    ratification_json=CASE
                        WHEN excluded.ratified_by <> '' THEN excluded.ratification_json
                        WHEN excluded.status = 'accepted' THEN class_proposal.ratification_json
                        ELSE '{}' END
                """,
                (
                    proposal.proposal_id, proposal.unit_id, proposal.purpose,
                    _json(proposal.selected_fields), proposal.rationale,
                    _json(proposal.contrast_definition), proposal.model, proposal.prompt_hash,
                    proposal.status, _json(proposal.warnings), datetime.now(timezone.utc).isoformat(),
                    record["approval_id"] if record else "", _json(record or {}),
                ),
            )
            self.connection.execute(
                "DELETE FROM class_assignment WHERE proposal_id = ?", (proposal.proposal_id,)
            )
            self.connection.executemany(
                "INSERT INTO class_assignment VALUES (?, ?, ?, ?)",
                [
                    (proposal.proposal_id, item.sample_id, item.class_label, _json(item.values))
                    for item in proposal.assignments
                ],
            )
        return record

    def get_class_proposal(self, proposal_id: str) -> dict[str, Any]:
        self.initialize()
        row = self.connection.execute(
            "SELECT * FROM class_proposal WHERE proposal_id = ?", (proposal_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown Class proposal: {proposal_id}")
        result = dict(row)
        for source, target in (
            ("selected_fields_json", "selected_fields"),
            ("contrast_definition_json", "contrast_definition"),
            ("warnings_json", "warnings"),
        ):
            result[target] = json.loads(result.pop(source))
        # None, not {}, for a proposal confirmed in a conversation: nothing recorded who confirmed it.
        result["ratification"] = json.loads(result.pop("ratification_json") or "{}") or None
        result["assignments"] = [
            {
                **dict(assignment),
                "values": json.loads(assignment["values_json"]),
            }
            for assignment in self.connection.execute(
                "SELECT sample_id, class_label, values_json FROM class_assignment "
                "WHERE proposal_id = ? ORDER BY sample_id", (proposal_id,)
            )
        ]
        for assignment in result["assignments"]:
            assignment.pop("values_json", None)
        return result

    def record_analysis_run(
        self,
        run_id: str,
        *,
        unit_id: str,
        status: str,
        class_proposal_id: str = "",
        msdial_version: str = "",
        interactive_version: str = "",
        parameter_hash: str = "",
        parameter_file: str = "",
        mztab_path: str = "",
        mztab_sha256: str = "",
        qa_status: str = "",
        gate_verdict: str = "",
        gate_exit_code: int | None = None,
        output_paths: dict[str, str] | None = None,
        started_at: str = "",
        completed_at: str = "",
        provenance: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write one production run's record into analysis_run, idempotently on `run_id`.

        `run_id` is '<unit>[-part]:<production_job_id>' and `unit_id` the catalog unit, the parent for
        a split part. Recording the same values again changes nothing, updated_at included. A later
        call for the same run id updates it: every value it passes replaces the stored one, a value it
        leaves empty keeps what is stored, and output_paths and provenance merge key by key -- so a
        runner can record a run when it starts and complete the record when the gate has read it.

        Paths are relative to the unit's workspace, and no value may carry an absolute location:
        these rows live beside the catalog, and a drive, UNC or file:// path (a private library's,
        above all) must not travel with it. `completed` is reserved for a run whose gate --strict
        exited 0; a run held only for a person's reading is not completed, and its status says so.
        """
        run = str(run_id or "").strip()
        unit = str(unit_id or "").strip()
        head, separator, job = run.partition(":")
        if (
            not unit or not separator or not job or any(character.isspace() for character in run)
            or not (head == unit or (head.startswith(unit + "-") and len(head) > len(unit) + 1))
        ):
            raise ValueError(
                f"A run id is '<unit>[-part]:<production_job_id>' for unit {unit or '(none)'}; got {run!r}."
            )
        values: dict[str, Any] = {
            "class_proposal_id": class_proposal_id, "msdial_version": msdial_version,
            "interactive_version": interactive_version, "parameter_hash": parameter_hash,
            "parameter_file": _relative_path(parameter_file, "parameter_file"),
            "mztab_path": _relative_path(mztab_path, "mztab_path"),
            "mztab_sha256": str(mztab_sha256 or "").strip().casefold(),
            "qa_status": _run_token(qa_status, "qa_status"),
            "gate_verdict": _run_token(gate_verdict, "gate_verdict"),
            "started_at": started_at, "completed_at": completed_at,
        }
        values = {key: str(value or "").strip() for key, value in values.items()}
        if values["mztab_sha256"] and not re.fullmatch(r"[0-9a-f]{64}", values["mztab_sha256"]):
            raise ValueError("mztab_sha256 is 64 hex digits.")
        state = _run_token(status, "status")
        if not state:
            raise ValueError("A run record states the run's status.")
        for name, value in (("output_paths", output_paths), ("provenance", provenance)):
            if value is not None and not isinstance(value, dict):
                raise ValueError(f"{name} is an object keyed by name.")
        paths = {
            str(key).strip(): _relative_path(value, f"output_paths[{key}]")
            for key, value in dict(output_paths or {}).items()
        }
        if "" in paths:
            raise ValueError("Each output path is named.")
        for value in [*values.values(), *_strings(provenance or {})]:
            if _ABSOLUTE_LOCATION.search(value):
                raise ValueError(
                    f"A run record carries no absolute location, and {value!r} is one; record paths "
                    "relative to the workspace, and libraries by name and sha256."
                )
        if gate_exit_code is not None and (isinstance(gate_exit_code, bool) or not isinstance(gate_exit_code, int)):
            raise ValueError("gate_exit_code is the gate's integer exit code.")

        self.initialize()
        if self.connection.execute(
            "SELECT 1 FROM analysis_unit WHERE unit_id = ?", (unit,)
        ).fetchone() is None:
            raise KeyError(f"Unknown analysis unit: {unit}")
        stored = self.connection.execute(
            "SELECT * FROM analysis_run WHERE run_id = ?", (run,)
        ).fetchone()
        stored = dict(stored) if stored is not None else None
        if stored is not None and stored["unit_id"] != unit:
            raise ValueError(f"Run {run} is recorded for unit {stored['unit_id']}, not {unit}.")
        previous = stored or {}
        row = {
            key: value or str(previous.get(key) or "")
            for key, value in values.items()
        }
        row["qa_status"] = row["qa_status"] or "not_evaluated"
        if row["class_proposal_id"]:
            owner = self.connection.execute(
                "SELECT unit_id FROM class_proposal WHERE proposal_id = ?", (row["class_proposal_id"],)
            ).fetchone()
            if owner is None or owner[0] != unit:
                raise ValueError(
                    f"Class proposal {row['class_proposal_id']} is not a saved proposal of unit {unit}."
                )
        exit_code = gate_exit_code if gate_exit_code is not None else previous.get("gate_exit_code")
        if state == "completed" and exit_code != 0:
            raise ValueError(
                "A run is completed only when the gate --strict exited 0; this one's gate exit code is "
                f"{exit_code}. Record the state it is in instead."
            )
        row.update(
            run_id=run,
            unit_id=unit,
            status=state,
            gate_exit_code=exit_code,
            catalog_schema_version=SCHEMA_VERSION,
            output_paths_json=_json({**json.loads(previous.get("output_paths_json") or "{}"), **paths}),
            provenance_json=_json({**json.loads(previous.get("provenance_json") or "{}"), **(provenance or {})}),
        )
        row["class_proposal_id"] = row["class_proposal_id"] or None
        unchanged = stored is not None and all(stored.get(key) == value for key, value in row.items())
        if not unchanged:
            now = datetime.now(timezone.utc).isoformat()
            row["recorded_at"] = previous.get("recorded_at") or now
            row["updated_at"] = now
            columns = list(row)
            with self.connection:
                self.connection.execute(
                    f"INSERT INTO analysis_run({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) "
                    "ON CONFLICT(run_id) DO UPDATE SET "
                    + ", ".join(f"{column}=excluded.{column}" for column in columns if column != "run_id"),
                    [row[column] for column in columns],
                )
        return {"created": stored is None, "written": not unchanged, "run": self.get_analysis_run(run)}

    def get_analysis_run(self, run_id: str) -> dict[str, Any]:
        self.initialize()
        row = self.connection.execute(
            "SELECT * FROM analysis_run WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown analysis run: {run_id}")
        result = dict(row)
        result["class_proposal_id"] = result["class_proposal_id"] or ""
        result["output_paths"] = json.loads(result.pop("output_paths_json") or "{}")
        result["provenance"] = json.loads(result.pop("provenance_json") or "{}")
        return result

    def snapshot(
        self,
        destination: str | Path,
        include_local_decisions: bool = False,
        *,
        profile: str = "full",
        repository: str = "",
    ) -> dict[str, Any]:
        if profile not in {"full", "thin"}:
            raise ValueError("Snapshot profile must be 'full' or 'thin'.")
        self.connection.commit()
        destination = Path(destination).expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as temporary:
            compact = Path(temporary) / "catalog.sqlite"
            target = sqlite3.connect(compact)
            try:
                self.connection.backup(target)
            finally:
                target.close()
            target = sqlite3.connect(compact)
            try:
                target.execute("PRAGMA foreign_keys = ON")
                if repository:
                    target.execute("DELETE FROM study WHERE repository <> ?", (repository,))
                    target.execute("DELETE FROM crawl_run WHERE repository <> ?", (repository,))
                    try:
                        target.execute(
                            "DELETE FROM study_fts WHERE study_id NOT IN (SELECT study_id FROM study)"
                        )
                    except sqlite3.OperationalError:
                        pass
                if profile == "thin":
                    target.execute("DELETE FROM source_blob")
                    target.execute("UPDATE source_snapshot SET source_blob_hash = '', source_payload_json = ''")
                    target.execute("UPDATE study SET source_payload_json = ''")
                    target.execute("UPDATE sample SET attributes_json = '{}'")
                if not include_local_decisions:
                    target.execute("DELETE FROM class_assignment")
                    target.execute("DELETE FROM class_proposal")
                    target.execute("DELETE FROM manual_override")
                    # A run record is this machine's reanalysis, not repository metadata, and it
                    # names local workspaces: it travels only with the other local decisions.
                    target.execute("DELETE FROM analysis_run")
                target.commit()
                target.execute("VACUUM")
                study_count = target.execute("SELECT COUNT(*) FROM study").fetchone()[0]
                analysis_unit_count = target.execute(
                    "SELECT COUNT(*) FROM analysis_unit"
                ).fetchone()[0]
            finally:
                target.close()
            with compact.open("rb") as source, gzip.open(destination, "wb", compresslevel=9) as output:
                shutil.copyfileobj(source, output)
        sha256 = hashlib.sha256(destination.read_bytes()).hexdigest()
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "asset": destination.name,
            "size_bytes": destination.stat().st_size,
            "sha256": sha256,
            "study_count": study_count,
            "analysis_unit_count": analysis_unit_count,
            "includes_local_decisions": include_local_decisions,
            "profile": profile,
            "repository": repository or "all",
        }
        manifest_path = destination.with_suffix(destination.suffix + ".manifest.json")
        manifest_path.write_text(_json(manifest, indent=2), encoding="utf-8")
        manifest["manifest_path"] = str(manifest_path)
        return manifest

    def release_bundle(
        self, output_directory: str | Path, *, include_provenance: bool = False
    ) -> dict[str, Any]:
        """Create repository-sharded thin assets plus an aggregate release manifest."""
        self.initialize()
        output = Path(output_directory).expanduser().resolve()
        output.mkdir(parents=True, exist_ok=True)
        repositories = [
            str(row[0])
            for row in self.connection.execute(
                "SELECT DISTINCT repository FROM study ORDER BY repository"
            )
        ]
        assets: list[dict[str, Any]] = []
        for repository in repositories:
            thin = output / f"catalog-{repository}-thin-v{SCHEMA_VERSION}.sqlite.gz"
            assets.append(
                self.snapshot(thin, profile="thin", repository=repository)
            )
            if include_provenance:
                full = output / f"catalog-{repository}-provenance-v{SCHEMA_VERSION}.sqlite.gz"
                assets.append(
                    self.snapshot(full, profile="full", repository=repository)
                )
        manifest = {
            "format": "msdial-repository-catalog-release.v1",
            "schema_version": SCHEMA_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_database": str(self.path),
            "repositories": repositories,
            "assets": [
                {key: value for key, value in asset.items() if key != "manifest_path"}
                for asset in assets
            ],
        }
        manifest_path = output / "catalog-release-manifest.json"
        manifest_path.write_text(_json(manifest, indent=2), encoding="utf-8")
        return {**manifest, "manifest_path": str(manifest_path)}


# DOWNLOAD OBJECTS: WHAT IS FETCHED, ONCE, AND WHO NEEDS IT.
#
# A campaign fetches each repository object once and links it into every unit that needs it
# (Interactive's download_store.py). That needs, per URL, what the store will hold and which units
# claim it, and the figure a person approves has to be the same objects counted once. These two
# functions are that one computation: the reanalysis handoff (download_scope.objects) and a campaign
# planner both call them. They take a plain sqlite3 connection and only read, so a planner can run
# them on a read-only connection (mode=ro) without opening a Catalog, which would migrate the schema.
_ARCHIVE_ROLES = frozenset({"raw_archive", "shared_raw_archive"})
_CHECKSUM_ALGORITHMS = {32: "md5", 40: "sha1", 64: "sha256"}
# The digests of zero bytes. MetaboBank lists every Bruker .d marker (lock.file, SyncHelper, the .d
# file itself) at size 0 with the empty MD5. A 0 that such a checksum vouches for is a known 0 bytes,
# as the user decided on 2026-09-30, and is counted apart (empty_digest_paths); a 0 without one is
# still no size.
_EMPTY_DIGESTS = frozenset({
    hashlib.md5(b"").hexdigest(), hashlib.sha1(b"").hexdigest(), hashlib.sha256(b"").hexdigest(),
})
_HEX = re.compile(r"[0-9a-f]+")
_QUERY_CHUNK = 500


def download_objects(connection: sqlite3.Connection, urls: list[str]) -> list[dict[str, Any]]:
    """One object per indexed URL, in URL order. A URL no raw_file row names yields nothing.

    Each object says:
    - `name`: the file name the object is stored under. MB-POST serves a whole project as one tar
      and Interactive names it <accession>.tar; everything else keeps the last segment of its URL
      path, unquoted: a Workbench study archive, a MetaboLights per-file object or per-sample
      container zip, a MetaboBank file.
    - `kind`: bundle (one transfer carrying several listed paths: MB-POST), archive (a study
      archive Workbench lists as raw_archive or shared_raw_archive), or file.
    - `bytes`, `known_bytes`, `size_known`: each listed path counts once, at the largest size any
      row gives it (see ONE CONTRIBUTION PER DISTINCT FILE below). A path whose rows all say 0 has
      no listed size, and then `size_known` is false and `bytes` is None -- never 0 -- while
      `known_bytes` is the part the listings do state, a lower bound. `unknown_size_paths` counts
      those paths. The exception is a 0 whose declared checksum is the digest of empty content
      (MD5, SHA-1 or SHA-256), with no other checksum declared for the path: that path is a known
      0 bytes, and `empty_digest_paths` counts such paths, which are not among the unknown. Sizes
      are the repository's own listing: Workbench prints them rounded ("12.3 GB").
    - `checksum`, `checksum_algorithm`, `checksum_scope`: the declared checksum of the object's own
      bytes (scope object), none for a bundle whose checksums are its members' (scope members), or
      none when the rows disagree (scope conflicting, with `declared_checksums`).
    - `consumer_unit_ids`: every analysis unit whose files list the URL, across polarities and units
      of the same accession -- the claims a store must hold before it may release the object.
    """
    values = sorted({str(value).strip() for value in urls if str(value).strip()})
    found: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(values):
        placeholders = ",".join("?" for _ in chunk)
        for url, path, size, checksum, role, unit_id, repository, accession in connection.execute(
            f"""
            SELECT r.download_url, r.path, r.size_bytes, r.checksum, r.role, r.unit_id,
                   s.repository, s.accession
              FROM raw_file r
              JOIN analysis_unit u ON u.unit_id = r.unit_id
              JOIN study s ON s.study_id = u.study_id
             WHERE r.download_url IN ({placeholders})
            """,
            chunk,
        ):
            entry = found.setdefault(
                str(url), {"paths": {}, "units": set(), "repositories": set(), "accessions": set()}
            )
            listed = entry["paths"].setdefault(str(path), {"size": 0, "checksums": set(), "roles": set()})
            listed["size"] = max(listed["size"], int(size or 0))
            if str(checksum or "").strip():
                listed["checksums"].add(str(checksum).strip().casefold())
            listed["roles"].add(str(role or "raw"))
            entry["units"].add(str(unit_id))
            entry["repositories"].add(str(repository))
            entry["accessions"].add(str(accession))
    return [_download_object(url, found[url]) for url in values if url in found]


def _download_object(url: str, entry: dict[str, Any]) -> dict[str, Any]:
    # ONE CONTRIBUTION PER DISTINCT FILE, NOT PER ROW.
    #
    # raw_file holds one row per (unit, file), so a download_url that several analysis units
    # share produced one row per unit and SUM(size_bytes) multiplied the archive by the number
    # of units. Measured against the index: ST004151_Rawfiles.zip is 38.0 GB and was reported as
    # 380.1 GB across its ten units; ST002965_Rawdata.zip is 54.0 GB and was reported as
    # 216.0 GB across four. 5,355 download URLs are shared by more than one unit.
    #
    # The project contract names this figure "the download approval and safety-limit quantity",
    # so the number a person is asked to approve was an order of magnitude too large for the
    # majority of candidates -- which rejects units that would have fitted, and teaches whoever
    # reads it that the figure cannot be trusted.
    #
    # SUM is right for one shape and wrong for the other, and `path` is what tells them apart.
    # An MB-POST download_url serves a whole project in one transfer: MPST000003.0 carries 120 rows
    # with 120 distinct paths and 120 different sizes, all genuinely downloaded. A Metabolomics
    # Workbench download_url is one archive: ST004151_Rawfiles.zip carries 10 rows with ONE distinct
    # path and one repeated size, downloaded once. Grouping by path first counts each file once in
    # both shapes; MAX would have been correct for the archive and would have reported one file of a
    # hundred and twenty for the endpoint.
    #
    # A SIZE OF 0 IS NOT A SIZE. In the declared pool 17,082 MetaboLights objects are listed at 0
    # bytes -- per-sample container zips, mzML, Waters members -- because the public index gave none.
    # Summed as 0 they made a unit look free, and a disk guard would admit it on that figure.
    #
    # UNLESS THE CHECKSUM SAYS IT IS EMPTY. MetaboBank lists 1,421 declared-pool files at 0 too,
    # Bruker .d markers (lock.file, SyncHelper, the .d file) each carrying the MD5 of zero bytes, and
    # they held four MTBKS219/220 units at unknown size although nothing else in them was. The listed
    # 0 and a declared digest of empty content agree, and the digest is what the download is verified
    # against: a file of any other length fails it. On 2026-09-30 the user decided that such a path is
    # a known 0 bytes. Only that: a 0 with no checksum, or with any checksum besides an empty digest,
    # is still no size, and empty_digest_paths keeps the paths known empty by digest in view.
    paths = entry["paths"]
    empty = [item for item in paths.values() if item["size"] <= 0 and _empty_by_digest(item)]
    unknown_paths = sum(1 for item in paths.values() if item["size"] <= 0) - len(empty)
    empty_digest_paths = len(empty)
    known_bytes = sum(item["size"] for item in paths.values() if item["size"] > 0)
    repositories = sorted(entry["repositories"])
    accessions = sorted(entry["accessions"])
    repository = repositories[0] if len(repositories) == 1 else ""
    accession = accessions[0] if len(accessions) == 1 else ""
    roles = sorted({role for item in paths.values() for role in item["roles"]})
    single = next(iter(paths)) if len(paths) == 1 else ""
    if repository == "mb_post" or len(paths) > 1:
        kind = "bundle"
    elif _ARCHIVE_ROLES & set(roles):
        kind = "archive"
    else:
        kind = "file"
    # Not a fragment: Workbench lists ST001957_Method#1_HILIC_Pos_Raw.7z with the '#' unencoded.
    name = PurePosixPath(urllib.parse.unquote(urllib.parse.urlsplit(url, allow_fragments=False).path)).name
    if repository == "mb_post" and accession:
        name = f"{accession}.tar"  # Interactive's name for the project tar (repository_reanalysis.py).
    elif not name and single:
        name = PurePosixPath(single.replace("\\", "/")).name
    declared = sorted({value for item in paths.values() for value in item["checksums"]})
    checksum, algorithm, scope = "", "", "none"
    if kind == "bundle":
        scope = "members" if declared else "none"
    elif len(declared) == 1:
        checksum, scope = declared[0], "object"
        algorithm = _CHECKSUM_ALGORITHMS.get(len(checksum), "") if _HEX.fullmatch(checksum) else ""
        algorithm = algorithm or "unknown"
    elif declared:
        scope = "conflicting"
    result: dict[str, Any] = {
        "url": url,
        "name": name,
        "kind": kind,
        "repository": repository,
        "accession": accession,
        "path": single,
        "path_count": len(paths),
        "roles": roles,
        "bytes": known_bytes if not unknown_paths else None,
        "known_bytes": known_bytes,
        "size_known": not unknown_paths,
        "unknown_size_paths": unknown_paths,
        "empty_digest_paths": empty_digest_paths,
        "checksum": checksum,
        "checksum_algorithm": algorithm,
        "checksum_scope": scope,
        "consumer_unit_ids": sorted(entry["units"]),
        "shared_unit_count": len(entry["units"]),
    }
    if scope == "conflicting":
        result["declared_checksums"] = declared
    if not accession:
        result["accessions"] = accessions
    return result


def _empty_by_digest(listed: dict[str, Any]) -> bool:
    """Whether a listed path's declared checksums are all, and at least one, a digest of zero bytes."""
    return bool(listed["checksums"]) and listed["checksums"] <= _EMPTY_DIGESTS


def download_plan(connection: sqlite3.Connection, unit_ids: list[str]) -> dict[str, Any]:
    """What fetching a list of units amounts to when each object is fetched once.

    Returns the distinct objects the units need; per unit, its objects, its bytes and how many of its
    objects have no listed size; the distinct totals; and the sharing groups -- units joined, directly
    or through other selected units, by an object more than one of them needs, which is the scope of
    one store claim set and the order a runner keeps together. Bytes follow download_objects: `bytes`
    and `distinct_bytes` count only objects whose size is known, the `_lower_bound` figures add the
    stated part of the others, and an object of unknown size is counted, never priced at 0. A file
    listed at 0 with the digest of empty content is a known 0 bytes, and `empty_digest_objects`
    counts the objects holding one.

    A unit's `size_known` is false, and its `bytes` None, when one of its objects has no listed size,
    when one of its files carries no URL (`files_without_url`), or when it lists no file at all:
    nothing then says what it needs, and that is not 0 bytes. `units_of_unknown_size` counts them.
    Units that list no file, and ids the catalog does not know, are reported rather than dropped.
    """
    requested = list(dict.fromkeys(str(value).strip() for value in unit_ids if str(value).strip()))
    identity: dict[str, tuple[str, str]] = {}
    unit_urls: dict[str, set[str]] = {}
    without_url: dict[str, int] = {}
    for chunk in _chunks(requested):
        placeholders = ",".join("?" for _ in chunk)
        for unit_id, repository, accession in connection.execute(
            "SELECT u.unit_id, s.repository, s.accession FROM analysis_unit u "
            f"JOIN study s ON s.study_id = u.study_id WHERE u.unit_id IN ({placeholders})",
            chunk,
        ):
            identity[str(unit_id)] = (str(repository), str(accession))
            unit_urls.setdefault(str(unit_id), set())
        for unit_id, url in connection.execute(
            f"SELECT unit_id, download_url FROM raw_file WHERE unit_id IN ({placeholders})", chunk
        ):
            value = str(url or "").strip()
            if value:
                unit_urls[str(unit_id)].add(value)
            else:
                without_url[str(unit_id)] = without_url.get(str(unit_id), 0) + 1
    objects = download_objects(connection, sorted(set().union(*unit_urls.values())))
    by_url = {item["url"]: item for item in objects}
    for item in objects:
        item["selected_consumer_unit_ids"] = [
            unit for unit in item["consumer_unit_ids"] if unit in unit_urls
        ]

    # Sharing groups: connected components of the selected units, joined by the objects they share.
    parent = {unit: unit for unit, urls in unit_urls.items() if urls}

    def root(unit: str) -> str:
        while parent[unit] != unit:
            parent[unit] = parent[parent[unit]]
            unit = parent[unit]
        return unit

    for item in objects:
        consumers = item["selected_consumer_unit_ids"]
        for other in consumers[1:]:
            left, right = root(consumers[0]), root(other)
            if left != right:
                parent[max(left, right)] = min(left, right)
    members: dict[str, list[str]] = {}
    for unit in sorted(parent):
        members.setdefault(root(unit), []).append(unit)
    group_of: dict[str, str] = {}
    groups = []
    for units in members.values():
        group_id = stable_id("download-group", *units)
        urls = sorted(set().union(*(unit_urls[unit] for unit in units)))
        groups.append(
            {
                "group_id": group_id,
                "unit_ids": units,
                "unit_count": len(units),
                "repositories": sorted({identity[unit][0] for unit in units}),
                "accessions": sorted({identity[unit][1] for unit in units}),
                "object_count": len(urls),
                "shared_object_count": sum(
                    1 for url in urls if len(by_url[url]["selected_consumer_unit_ids"]) > 1
                ),
                **_byte_totals([by_url[url] for url in urls]),
                "per_unit_known_bytes": sum(
                    by_url[url]["known_bytes"] for unit in units for url in unit_urls[unit]
                ),
                "files_without_url": sum(without_url.get(unit, 0) for unit in units),
            }
        )
        group_of.update((unit, group_id) for unit in units)
    groups.sort(key=lambda item: (-item["unit_count"], -item["distinct_bytes_lower_bound"], item["group_id"]))

    units = []
    for unit in requested:
        if unit not in identity:
            continue
        needed = [by_url[url] for url in sorted(unit_urls[unit])]
        totals = _byte_totals(needed)
        size_known = bool(needed) and not without_url.get(unit) and not totals["unknown_size_objects"]
        units.append(
            {
                "unit_id": unit,
                "repository": identity[unit][0],
                "accession": identity[unit][1],
                "object_count": len(needed),
                "bytes": totals["distinct_bytes"] if size_known else None,
                "known_bytes": totals["distinct_bytes_lower_bound"],
                "size_known": size_known,
                "unknown_size_objects": totals["unknown_size_objects"],
                "empty_digest_objects": totals["empty_digest_objects"],
                "shared_object_count": sum(
                    1 for item in needed if len(item["selected_consumer_unit_ids"]) > 1
                ),
                "files_without_url": without_url.get(unit, 0),
                "group_id": group_of.get(unit, ""),
            }
        )
    return {
        "unit_count": len(requested),
        "unknown_unit_ids": [unit for unit in requested if unit not in identity],
        "units_without_objects": [unit["unit_id"] for unit in units if not unit["object_count"]],
        "units_of_unknown_size": sum(1 for unit in units if not unit["size_known"]),
        "distinct_objects": len(objects),
        **_byte_totals(objects),
        "per_unit_known_bytes": sum(unit["known_bytes"] for unit in units),
        "shared_objects": sum(1 for item in objects if len(item["selected_consumer_unit_ids"]) > 1),
        "group_count": len(groups),
        "groups": groups,
        "units": units,
        "objects": objects,
    }


def _byte_totals(objects: list[dict[str, Any]]) -> dict[str, int]:
    unknown = [item for item in objects if not item["size_known"]]
    return {
        "distinct_bytes": sum(item["known_bytes"] for item in objects if item["size_known"]),
        "distinct_bytes_lower_bound": sum(item["known_bytes"] for item in objects),
        "unknown_size_objects": len(unknown),
        # The objects holding a path listed at 0 whose checksum is the digest of zero bytes, a known
        # 0 since 2026-09-30. Such an object is of unknown size only if another of its paths is.
        "empty_digest_objects": sum(1 for item in objects if item["empty_digest_paths"]),
    }


def _chunks(values: list[str]) -> list[list[str]]:
    return [values[index:index + _QUERY_CHUNK] for index in range(0, len(values), _QUERY_CHUNK)]


# A drive path (D:\ or D:/, not the "s:/" of https://), a UNC or \\?\ prefix, or a file:// URI.
_ABSOLUTE_LOCATION = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]|\\\\[^\\\s]|file://", re.IGNORECASE)
_RUN_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.:-]*")


def _relative_path(value: Any, field: str) -> str:
    """A path relative to the unit's workspace, in POSIX form, or ValueError."""
    text = str(value or "").strip().replace("\\", "/")
    if not text:
        return ""
    if text.startswith("/") or ":" in text or ".." in PurePosixPath(text).parts:
        raise ValueError(f"{field} is a path relative to the unit's workspace, not {text!r}.")
    return text


def _run_token(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if text and not _RUN_TOKEN.fullmatch(text):
        raise ValueError(f"{field} is one lowercase token such as 'completed' or 'failed', not {text!r}.")
    return text


def _strings(value: Any) -> list[str]:
    """Every string in a JSON-shaped value, keys included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for key, item in value.items() for text in (*_strings(str(key)), *_strings(item))]
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in _strings(item)]
    return []


def _json(value: Any, indent: int | None = None) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=indent)


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _deduplicate_samples(samples: list[Any]) -> list[Any]:
    """Merge repeated repository rows that identify the same sample and raw file."""
    result: list[Any] = []
    by_key: dict[tuple[str, str], Any] = {}
    context_keys: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
    for sample in samples:
        key = (str(sample.sample_id).strip(), str(sample.raw_file).strip())
        if key not in by_key:
            merged = copy.deepcopy(sample)
            by_key[key] = merged
            result.append(merged)
            context_keys[key] = {
                (item.category, item.value, item.normalized_value) for item in merged.contexts
            }
            continue
        merged = by_key[key]
        if not merged.source_name and sample.source_name:
            merged.source_name = sample.source_name
        for field_name, value in sample.attributes.items():
            if field_name not in merged.attributes or not normalize_value(merged.attributes[field_name]):
                merged.attributes[field_name] = value
        for assertion in sample.contexts:
            context_key = (assertion.category, assertion.value, assertion.normalized_value)
            if context_key not in context_keys[key]:
                merged.contexts.append(copy.deepcopy(assertion))
                context_keys[key].add(context_key)
    return result


def _db_bool(value: bool | None) -> int | None:
    return None if value is None else int(value)
