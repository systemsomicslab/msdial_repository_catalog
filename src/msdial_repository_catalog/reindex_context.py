"""Rebuild what the Catalog says about the samples' biology, from what it already stores, and nothing else.

WHY THIS EXISTS. The context rows are written when a study is read, so a repaired field rule does not
reach the studies already stored. Reading them again is not harmless: a unit whose technical fields read
differently today gets a new unit_id, and its Class proposals and run records are deleted with the old
one. A re-parse (reparse.py) rebuilds the units in the same way.

WHAT IT WRITES. sample_context, the species rows of analysis_unit_context, and the study's line in the
text index. It reads the stored sample attributes and the stored source payload, and sends no request.
Units, samples, attributes, files, Class proposals and run records are not written.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any

from .campaign_lock import CampaignLockedError, refuse_while_campaign_locked
from .classification.report import _payload
from .context import extract_contexts
from .models import AnalysisUnit, ContextAssertion, SampleRecord, StudyRecord
from .schema import SCHEMA_VERSION
from .species import STUDY_SPECIES, add_study_species, study_species
from .storage import Catalog, context_rows


def reindex_context(
    catalog: Catalog,
    repositories: Iterable[str],
    *,
    apply: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Report, and with `apply` write, the context rows as today's rules read the stored record.

    Refuses while a campaign lock exists, dry run included. Each study is one transaction, which reads
    the lock again under the write lock; a campaign that takes the lock in between stops the work, and
    `stopped` says so. A second run changes nothing.
    """
    refuse_while_campaign_locked(catalog.path, "a context re-index")
    connection = catalog.connection
    version = connection.execute("SELECT version FROM schema_info").fetchone()
    if version is None or int(version[0]) != SCHEMA_VERSION:
        raise RuntimeError(f"A context re-index writes schema {SCHEMA_VERSION} catalogs only.")
    catalog.initialize()
    result: dict[str, Any] = {"database": str(catalog.path), "applied": apply, "stopped": "", "repositories": {}}
    accessions = {repository: catalog.accessions(repository) for repository in repositories}
    if apply:  # The rows lie all over a file of gigabytes: read a page once and write it back in bulk.
        connection.execute("PRAGMA cache_size = -500000")
        connection.execute("PRAGMA wal_autocheckpoint = 200000")
    else:
        connection.execute("PRAGMA query_only = ON")
    try:
        for repository in accessions:
            counts: Counter[str] = Counter()
            failures: list[dict[str, str]] = []
            result["repositories"][repository] = {"counts": counts, "failures": failures}
            for accession in accessions[repository]:
                try:
                    if apply:
                        with connection:
                            connection.execute("BEGIN IMMEDIATE")
                            refuse_while_campaign_locked(catalog.path, f"the context re-index of {accession}")
                            counts.update(_reindex_study(catalog, repository, accession, write=True))
                    else:
                        counts.update(_reindex_study(catalog, repository, accession, write=False))
                except CampaignLockedError as error:
                    result["stopped"] = str(error)
                    return result
                except Exception as error:  # One unreadable study must not stop the others.
                    failures.append({"accession": accession, "error": str(error)})
            result["repositories"][repository]["counts"] = dict(sorted(counts.items()))
            if progress:
                progress(f"{repository}: {counts['studies']} studies, {counts['studies_changed']} changed")
    finally:
        connection.execute("PRAGMA query_only = OFF")
    return result


def _reindex_study(catalog: Catalog, repository: str, accession: str, *, write: bool) -> Counter[str]:
    connection = catalog.connection
    row = connection.execute(
        "SELECT study_id, title, description, public_url FROM study WHERE repository = ? AND accession = ?",
        (repository, accession),
    ).fetchone()
    payload = _payload(connection, row["study_id"])
    if not payload:  # A thin snapshot has none. What was read from it stands in the rows and nowhere else.
        raise ValueError("The catalog holds no source payload of this study; its context rows are left as they are.")
    study = StudyRecord(repository, accession, row["title"], row["description"], row["public_url"])
    source = study.public_url or row["study_id"]
    stored = []
    for (unit_id,) in connection.execute(
        "SELECT unit_id FROM analysis_unit WHERE study_id = ? ORDER BY rowid", (row["study_id"],)
    ).fetchall():
        samples = _stored_samples(connection, unit_id)
        old = [tuple(item) for item in connection.execute(
            "SELECT c.* FROM sample s JOIN sample_context c USING(sample_pk) WHERE s.unit_id = ? ORDER BY c.rowid",
            (unit_id,),
        )]
        for sample in samples.values():
            sample.contexts = extract_contexts(sample, source)
        _keep_merged_rows(samples, old, source)
        topics = [ContextAssertion(*item) for item in connection.execute(
            "SELECT category, value, normalized_value FROM analysis_unit_context "
            "WHERE unit_id = ? AND category <> 'species' ORDER BY rowid", (unit_id,)
        )]
        unit = AnalysisUnit(unit_id, "", samples=list(samples.values()), contexts=topics)
        study.analysis_units.append(unit)
        stored.append((unit, samples, old, len(topics)))
    add_study_species(study, study_species(payload))

    counts: Counter[str] = Counter(studies=1)
    changed = False
    for unit, samples, old, topics in stored:
        new = [item for key, sample in samples.items() for item in context_rows(key, "context", sample.contexts, 1.0)]
        old_unit = [tuple(item) for item in connection.execute(
            "SELECT * FROM analysis_unit_context WHERE unit_id = ? AND category = 'species'", (unit.unit_id,)
        )]
        new_unit = context_rows(unit.unit_id, "unit-context", unit.contexts, 0.6)[topics:]
        for name, samples_rows, unit_rows in (("before", old, old_unit), ("after", new, new_unit)):
            of_samples = any(item[2] == "species" for item in samples_rows)
            counts[f"sample_rows_{name}"] += len(samples_rows)
            counts[f"units_with_sample_species_{name}"] += of_samples
            counts[f"units_with_species_{name}"] += of_samples or bool(unit_rows)
        counts["units"] += 1
        for table, before, after in (("sample_context", old, new), ("analysis_unit_context", old_unit, new_unit)):
            stale, missing = set(before) - set(after), set(after) - set(before)
            changed = changed or bool(stale or missing)
            if write:
                connection.executemany(f"DELETE FROM {table} WHERE context_id = ?", [item[:1] for item in stale])
                catalog.insert_context_rows(table, [item for item in after if item in missing])
    counts["studies_changed"] += changed
    if changed and write:
        catalog._index_study(study)
    return counts


def _keep_merged_rows(samples: dict[str, SampleRecord], old: list[tuple[Any, ...]], source: str) -> None:
    """A repository row that repeats a sample was merged into it. Its other values are only in the old rows."""
    for row in old:
        sample, field_name, value, method = samples[row[1]], row[7], row[8], row[9]
        if method == STUDY_SPECIES or sample.attributes.get(field_name) == value:
            continue
        known = {(item.category, item.value) for item in sample.contexts}
        repeated = extract_contexts(SampleRecord(sample.sample_id, attributes={field_name: value}), source)
        sample.contexts += [item for item in repeated if (item.category, item.value) not in known]


def _stored_samples(connection: Any, unit_id: str) -> dict[str, SampleRecord]:
    samples = {
        item["sample_pk"]: SampleRecord(item["sample_id"], item["source_name"], item["raw_file"])
        for item in connection.execute("SELECT * FROM sample WHERE unit_id = ? ORDER BY rowid", (unit_id,))
    }
    for key, name, value in connection.execute(
        "SELECT a.sample_pk, a.field_name, a.raw_value FROM sample s JOIN sample_attribute a USING(sample_pk) "
        "WHERE s.unit_id = ? ORDER BY a.rowid", (unit_id,)
    ):
        samples[key].attributes[name] = value
    return samples
