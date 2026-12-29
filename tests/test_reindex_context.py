"""A repaired field rule reaches the stored samples, and only their context rows are written.

Reading a study again gives a unit whose fields read differently a new id, and its Class proposals and
run records go with the old one. The re-index is for the catalog that has such records: these tests hold
it to the rows it may write, to what a crawl would have written, and to the campaign lock.
"""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from msdial_repository_catalog import context, reindex_context as module
from msdial_repository_catalog.campaign_lock import CampaignLockedError, acquire_campaign_lock, release_campaign_lock
from msdial_repository_catalog.class_proposal import field_based_proposal
from msdial_repository_catalog.cli import main
from msdial_repository_catalog.normalize import project_to_study
from msdial_repository_catalog.species import StudySpecies
from msdial_repository_catalog.storage import Catalog

OLD_RULES = (("species", ("species", "organism")), ("intervention", ("treatment",)), ("organ", ("sample source",)))
CONTEXT_TABLES = {"sample_context", "analysis_unit_context"}


def sample(name: str, **values: str) -> dict:
    return {"sample_id": name, "raw_file": f"{name}.raw", "values": values}


PROJECT = {
    "repository": "metabolomics_workbench",
    "accession": "ST000001",
    "title": "Liver lipids in aging",
    "public_url": "https://example.org/ST000001",
    "repository_metadata": {"summary": [{"species": "Mus musculus"}]},
    "analysis_units": [{
        "source_subrecord_id": "AN1", "separation": "LC-MS", "ion_mode": "Negative",
        "files": [{"name": "a.raw"}],
        "sample_metadata": [
            sample("a", **{"Organism part": "liver", "Treatment": "vehicle"}),
            sample("b", **{"Organism part": "liver", "Treatment": "drug"}),
            sample("b", **{"Organism part": "liver", "Treatment": "drug and diet"}),
            sample("c", **{"Sample source": "_BLANK_", "Treatment": "none"}),
        ],
    }],
}


class ReindexTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "catalog.sqlite"
        self.addCleanup(context.context_category.cache_clear)
        with (
            mock.patch.object(context, "FIELD_RULES", OLD_RULES),
            mock.patch("msdial_repository_catalog.normalize.study_species", return_value=StudySpecies()),
        ):
            context.context_category.cache_clear()
            study = project_to_study(PROJECT)
        context.context_category.cache_clear()
        self.unit_id = study.analysis_units[0].unit_id
        with Catalog(self.database) as catalog:
            catalog.ingest_study(study)
            catalog.save_class_proposal(field_based_proposal(catalog.get_unit(self.unit_id), "Drug", ["Treatment"]))
            catalog.record_analysis_run(f"{self.unit_id}:job-1", unit_id=self.unit_id, status="running")
            with catalog.connection:  # A reviewed correction: the stored payload does not say this.
                catalog.connection.execute("UPDATE analysis_unit SET ion_mode = 'Positive'")

    def tables(self, database: Path | None = None) -> dict[str, list[tuple]]:
        with Catalog(database or self.database) as catalog:
            names = [row[0] for row in catalog.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'study_fts%'"
            )]
            return {
                name: sorted(map(tuple, catalog.connection.execute(f"SELECT * FROM {name}")), key=repr)
                for name in [*names, "study_fts"]
            }

    def reindex(self, apply: bool) -> dict:
        with Catalog(self.database) as catalog:
            return module.reindex_context(catalog, ["metabolomics_workbench"], apply=apply)

    def test_it_writes_what_a_crawl_writes_and_only_the_context(self) -> None:
        before = self.tables()
        self.assertEqual({"liver"}, {row[3] for row in before["sample_context"] if row[2] == "species"})
        result = self.reindex(apply=True)
        after = self.tables()
        self.assertEqual(CONTEXT_TABLES | {"study_fts"}, {name for name in after if after[name] != before[name]})
        self.assertEqual([], result["repositories"]["metabolomics_workbench"]["failures"])

        crawled = self.database.with_name("crawled.sqlite")
        with Catalog(crawled) as catalog:
            catalog.ingest_study(project_to_study(PROJECT))
        fresh = self.tables(crawled)
        for table in CONTEXT_TABLES:  # Without context_id, which numbers the rows of a sample.
            self.assertEqual(sorted(row[1:] for row in fresh[table]), sorted(row[1:] for row in after[table]))
        with Catalog(self.database) as catalog:
            self.assertEqual([self.unit_id], [row["unit_id"] for row in catalog.search(biological_context="Mus musculus")])

    def test_a_dry_run_counts_the_same_and_writes_nothing_and_a_second_run_changes_nothing(self) -> None:
        before = self.tables()
        dry = self.reindex(apply=False)
        self.assertEqual(before, self.tables())
        self.assertEqual(dry["repositories"], self.reindex(apply=True)["repositories"])
        written = self.tables()
        counts = self.reindex(apply=True)["repositories"]["metabolomics_workbench"]["counts"]
        self.assertEqual((0, 1), (counts["studies_changed"], counts["units_with_species_before"]))
        self.assertEqual(written, self.tables())

    def test_a_thin_catalog_keeps_what_only_the_source_said(self) -> None:
        self.reindex(apply=True)
        packed = self.database.with_name("thin.sqlite.gz")
        with Catalog(self.database) as catalog:
            catalog.snapshot(packed, profile="thin")
        self.database = packed.with_suffix("")
        self.database.write_bytes(gzip.decompress(packed.read_bytes()))
        before = self.tables()
        self.assertIn("Mus musculus", {row[3] for row in before["sample_context"]})
        for apply in (False, True):
            result = self.reindex(apply)["repositories"]["metabolomics_workbench"]
            self.assertEqual((["ST000001"], {}), ([item["accession"] for item in result["failures"]], result["counts"]))
        self.assertEqual(before, self.tables())

    def test_a_campaign_lock_refuses_it_and_stops_it(self) -> None:
        before = self.tables()
        acquire_campaign_lock(self.database, "approval")
        for apply in (False, True):
            with self.assertRaises(CampaignLockedError):
                self.reindex(apply)
        release_campaign_lock(self.database, "approval")
        # The campaign takes the lock after the first check: the check inside the transaction sees it.
        with mock.patch.object(module, "refuse_while_campaign_locked", side_effect=[None, CampaignLockedError("held", {})]):
            self.assertEqual("held", self.reindex(apply=True)["stopped"])
        self.assertEqual(before, self.tables())

    def test_the_command_writes_only_when_told(self) -> None:
        for arguments, changed in (([], 1), (["--apply"], 1), (["--apply"], 0)):
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(0, main(["--database", str(self.database), "reindex-context", *arguments]))
            counts = json.loads(output.getvalue())["repositories"]["metabolomics_workbench"]["counts"]
            self.assertEqual(changed, counts["studies_changed"])


if __name__ == "__main__":
    unittest.main()
