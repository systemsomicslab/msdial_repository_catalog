"""A files-only refresh of named studies changes file rows and nothing a campaign depends on.

A crawl rewrites a whole study and can re-key its units, which deletes their Class proposals and run
records. These tests hold the refresh to what it promises instead: unit ids, samples, proposals and
runs stay byte for byte, a dry run writes nothing, a second run changes nothing, a campaign lock
refuses it, no row or checksum is lost only because the page stopped stating it, and no archive on the
page goes unmentioned. The studies and file names are invented.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from msdial_repository_catalog import cli
from msdial_repository_catalog.adapters.workbench import MetabolomicsWorkbenchAdapter
from msdial_repository_catalog.campaign_lock import (
    CampaignLockedError,
    acquire_campaign_lock,
    release_campaign_lock,
)
from msdial_repository_catalog.class_proposal import field_based_proposal
from msdial_repository_catalog.normalize import project_to_study
from msdial_repository_catalog.refresh_files import refresh_files
from msdial_repository_catalog.reindex_context import reindex_context
from msdial_repository_catalog.reparse import reparse_repository
from msdial_repository_catalog.storage import Catalog
from test_workbench_archives import MD5, StudyClient, entry, page

REPOSITORY = "metabolomics_workbench"
OTHER_MD5 = "f" * 32


class Pages:
    """Serves one download page per accession, and records what was asked."""

    def __init__(self, **pages: str) -> None:
        self.pages, self.requests = pages, []

    def get_text(self, url: str) -> str:
        accession = url.rsplit("=", 1)[1]
        self.requests.append(accession)
        value = self.pages[accession]
        if isinstance(value, Exception):
            raise value
        return value


class RefreshFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "catalog.sqlite"
        self.catalog = Catalog(self.database)
        self.addCleanup(self.catalog.close)
        self.catalog.initialize()

    def index(self, accession: str, *entries: str, modes: tuple[str, ...] = ("POSITIVE",)) -> list[str]:
        """Crawl a study whose page lists `entries`; its unit ids in payload order."""
        client = StudyClient(accession, page(accession, *entries), modes)
        payload = MetabolomicsWorkbenchAdapter(client).inspect_metadata(accession)
        study = project_to_study(payload, "0.6.0")
        self.catalog.ingest_study(study)
        return [unit.unit_id for unit in study.analysis_units]

    def refresh(self, accessions: list[str], apply: bool = True, **pages: str) -> dict:
        self.client = Pages(**pages)
        return refresh_files(
            self.catalog, accessions, apply=apply, pause_seconds=0,
            adapter=MetabolomicsWorkbenchAdapter(self.client),
        )

    def files(self, unit_id: str) -> dict[str, tuple]:
        return {
            row["path"]: (row["role"], row["checksum"], row["size_bytes"])
            for row in self.catalog.connection.execute(
                "SELECT * FROM raw_file WHERE unit_id = ?", (unit_id,)
            )
        }

    def dump(self, *without: str) -> list[str]:
        tables = [
            row[0] for row in self.catalog.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ) if row[0] not in without and not row[0].startswith("study_fts_")  # FTS5's own segments
        ]
        return [
            repr((table, tuple(row)))
            for table in tables for row in self.catalog.connection.execute(f"SELECT * FROM {table}")
        ]

    def test_only_the_file_rows_and_what_is_said_of_them_change(self) -> None:
        (unit_id,) = self.index("ST900001")
        proposal = field_based_proposal(self.catalog.get_unit(unit_id), "purpose", ["Group"])
        self.catalog.save_class_proposal(proposal)
        self.catalog.record_analysis_run(
            f"{unit_id}:job", unit_id=unit_id, status="failed", class_proposal_id=proposal.proposal_id
        )
        written = ("raw_file", "analysis_unit", "study", "source_snapshot", "source_blob")
        before = self.dump(*written)
        unit = dict(self.catalog.connection.execute("SELECT * FROM analysis_unit").fetchone())

        result = self.refresh(["ST900001"], ST900001=page("ST900001", entry("ST900001_Rawdata.zip")))

        self.assertEqual((1, 0, ""), (result["changed"], result["failed"], result["stopped"]))
        self.assertEqual({"ST900001_Rawdata.zip": ("raw_archive", "", int(1.5 * 1024**3))}, self.files(unit_id))
        self.assertEqual(before, self.dump(*written))
        after = dict(self.catalog.connection.execute("SELECT * FROM analysis_unit").fetchone())
        self.assertEqual({"warnings_json"}, {key for key in unit if unit[key] != after[key]})
        self.assertIn("No public raw-data archive", unit["warnings_json"])
        self.assertNotIn("No public raw-data archive", after["warnings_json"])
        self.assertIn("declares no checksum for ST900001_Rawdata.zip", after["warnings_json"])
        (change,) = result["studies"][0]["units"]
        self.assertEqual((0, 1, 1, 1), tuple(
            change[key] for key in ("files_before", "files_after", "class_proposals", "analysis_runs")
        ))

    def test_a_dry_run_reports_the_same_changes_and_writes_nothing(self) -> None:
        self.index("ST900001")
        listed = page("ST900001", entry("ST900001.7z"))
        before = self.dump()
        preview = self.refresh(["ST900001"], apply=False, ST900001=listed)
        self.assertEqual(before, self.dump())
        self.assertFalse(preview["applied"])
        applied = self.refresh(["ST900001"], ST900001=listed)
        self.assertEqual(preview["studies"], applied["studies"])

    def test_a_second_run_changes_nothing(self) -> None:
        self.index("ST900001", modes=("POSITIVE", "NEGATIVE"))
        listed = page("ST900001", entry("ST900001_all.7z"), entry("ST900001_more.zip", checksum=MD5))
        self.refresh(["ST900001"], ST900001=listed)
        before = self.dump()
        again = self.refresh(["ST900001"], ST900001=listed)
        self.assertEqual((0, 1), (again["changed"], again["unchanged"]))
        self.assertEqual(before, self.dump())

    def test_the_result_is_what_a_crawl_of_the_same_page_writes(self) -> None:
        modes = ("POSITIVE", "NEGATIVE")
        entries = (entry("ST900001_run_neg.7z"), entry("ST900001_run_pos.7z"), entry("ST900001_QC.zip"))
        unit_ids = self.index("ST900001", modes=modes)
        result = self.refresh(["ST900001"], ST900001=page("ST900001", *entries))
        refreshed = (self.dump("study", "source_snapshot", "source_blob"),
                     self.catalog.source_payload(REPOSITORY, "ST900001"))
        self.assertEqual(["ST900001_QC.zip"], result["studies"][0]["archives_of_no_unit"])
        self.assertEqual(unit_ids, self.index("ST900001", *entries, modes=modes))
        crawled = (self.dump("study", "source_snapshot", "source_blob"),
                   self.catalog.source_payload(REPOSITORY, "ST900001"))
        self.assertEqual(sorted(crawled[0]), sorted(refreshed[0]))
        self.assertEqual(crawled[1], refreshed[1])

    def test_a_shared_archive_marks_the_unit_for_review(self) -> None:
        unit_ids = self.index("ST900001", modes=("POSITIVE", "NEGATIVE"))
        self.refresh(["ST900001"], ST900001=page("ST900001", entry("ST900001_all.7z")))
        for unit_id in unit_ids:
            self.assertEqual("shared_raw_archive", self.files(unit_id)["ST900001_all.7z"][0])
            self.assertEqual("needs_review", self.catalog.get_unit(unit_id)["review_status"])

    def test_an_archive_named_for_the_units_polarity_replaces_the_shared_one(self) -> None:
        positive, negative = self.index(
            "ST900001", entry("ST900001_POS_mzml.zip", checksum=MD5), modes=("POSITIVE", "NEGATIVE")
        )
        self.assertEqual("shared_raw_archive", self.files(negative)["ST900001_POS_mzml.zip"][0])
        result = self.refresh(["ST900001"], ST900001=page(
            "ST900001", entry("ST900001_NEG_mzml.zip"), entry("ST900001_POS_mzml.zip", checksum=MD5)
        ))
        self.assertEqual(["ST900001_POS_mzml.zip"], list(self.files(positive)))
        self.assertEqual(["ST900001_NEG_mzml.zip"], list(self.files(negative)))
        unchanged, changed = result["studies"][0]["units"]
        self.assertEqual(([], []), (unchanged["added"], unchanged["removed"]))
        self.assertEqual(["ST900001_POS_mzml.zip"], [item["path"] for item in changed["removed"]])

    def about_no_unit(self, unit_id: str) -> tuple[str, str]:
        """What a unit says of the archives that went to none, and its review status."""
        row = self.catalog.connection.execute(
            "SELECT warnings_json, review_status FROM analysis_unit WHERE unit_id = ?", (unit_id,)
        ).fetchone()
        found = [item for item in json.loads(row["warnings_json"]) if "match no analysis unit" in item]
        return "".join(found), row["review_status"]

    def test_a_main_archive_beside_qc_archives_is_named_on_every_unit(self) -> None:
        """The study was indexed without a file. The units must not pass for complete on the QC alone."""
        unit_ids = self.index("ST900001", modes=("POSITIVE", "NEGATIVE"))
        self.assertEqual([("", "unreviewed")] * 2, [self.about_no_unit(item) for item in unit_ids])
        result = self.refresh(["ST900001"], ST900001=page(
            "ST900001", entry("ST900001_PositiveQC.zip"), entry("ST900001_NegativeQC.zip"),
            entry("ST900001_Samples.zip", "9.6G"),
        ))
        self.assertEqual(["ST900001_Samples.zip"], result["studies"][0]["archives_of_no_unit"])
        for unit_id, change, qc in zip(
            unit_ids, result["studies"][0]["units"], ("PositiveQC", "NegativeQC"), strict=True
        ):
            self.assertEqual([f"ST900001_{qc}.zip"], list(self.files(unit_id)))
            warning, status = self.about_no_unit(unit_id)
            self.assertIn("ST900001_Samples.zip", warning)
            self.assertEqual("needs_review", status)
            self.assertIn(warning, change["warnings_added"])
            self.assertEqual(["unreviewed", "needs_review"], change["review_status"])

    def test_a_stored_archive_that_would_go_to_no_unit_is_kept(self) -> None:
        """New archives named for a polarity must not take away the one archive with a checksum."""
        modes = ("POSITIVE", "NEGATIVE")
        entries = [entry("ST900001_mzml.zip", "2G", MD5)]
        unit_ids = self.index("ST900001", *entries, modes=modes)
        entries += [entry("ST900001_RP_pos.zip"), entry("ST900001_RP_neg.zip")]
        result = self.refresh(["ST900001"], ST900001=page("ST900001", *entries))
        for unit_id, change, own in zip(unit_ids, result["studies"][0]["units"], ("pos", "neg"), strict=True):
            self.assertEqual(
                {
                    f"ST900001_RP_{own}.zip": ("raw_archive", "", int(1.5 * 1024**3)),
                    "ST900001_mzml.zip": ("shared_raw_archive", MD5, 2 * 1024**3),
                },
                self.files(unit_id),
            )
            self.assertEqual((["ST900001_mzml.zip"], []), (change["kept_of_no_unit"], change["removed"]))
            self.assertIn("ST900001_mzml.zip", self.about_no_unit(unit_id)[0])
            self.assertEqual("needs_review", self.about_no_unit(unit_id)[1])
        before = self.dump()
        self.assertEqual(1, self.refresh(["ST900001"], ST900001=page("ST900001", *entries))["unchanged"])
        self.assertEqual(before, self.dump())

        # A crawl does not know the stored rows and drops this one, but it says so.
        self.index("ST900001", *entries, modes=modes)
        for unit_id in unit_ids:
            self.assertNotIn("ST900001_mzml.zip", self.files(unit_id))
            self.assertIn("ST900001_mzml.zip", self.about_no_unit(unit_id)[0])

    def test_a_new_warning_alone_is_written_and_leaves_the_file_rows(self) -> None:
        entries = [entry("ST900001_pos.zip", checksum=MD5), entry("ST900001_neg.zip", checksum=MD5)]
        unit_ids = self.index("ST900001", *entries, modes=("POSITIVE", "NEGATIVE"))
        rows = "SELECT rowid, * FROM raw_file ORDER BY rowid"
        before = [tuple(row) for row in self.catalog.connection.execute(rows)]
        listed = page("ST900001", *entries, entry("ST900001_more.zip"), entry("ST900001_readme.md", "1K"))
        result = self.refresh(["ST900001"], ST900001=listed)
        self.assertEqual(1, result["changed"])
        self.assertEqual(["ST900001_readme.md"], result["studies"][0]["unrecognised_on_page"])
        self.assertEqual(before, [tuple(row) for row in self.catalog.connection.execute(rows)])
        for unit_id, unit in zip(unit_ids, result["studies"][0]["units"], strict=True):
            self.assertEqual(2, len(unit["warnings_added"]))
            self.assertEqual("needs_review", self.about_no_unit(unit_id)[1])
        self.assertEqual(1, self.refresh(["ST900001"], ST900001=listed)["unchanged"])

    def test_a_row_the_page_no_longer_lists_is_kept_and_reported(self) -> None:
        (unit_id,) = self.index("ST900001", entry("ST900001_old.zip", checksum=MD5))
        result = self.refresh(["ST900001"], ST900001=page("ST900001", entry("ST900001_new.zip")))
        self.assertEqual({"ST900001_old.zip", "ST900001_new.zip"}, set(self.files(unit_id)))
        self.assertEqual(["ST900001_old.zip"], result["studies"][0]["units"][0]["kept_not_on_page"])

        before = self.dump()
        empty = self.refresh(["ST900001"], ST900001=page("ST900001"))
        self.assertEqual(1, empty["no_archive_on_page"])
        self.assertEqual(before, self.dump())

    def test_a_checksum_the_page_drops_is_kept_only_for_an_archive_of_the_same_size(self) -> None:
        (unit_id,) = self.index("ST900001", entry("ST900001.zip", "2G", MD5))
        before = self.dump()
        result = self.refresh(["ST900001"], ST900001=page("ST900001", entry("ST900001.zip", "2G")))
        self.assertEqual(before, self.dump())
        self.assertEqual(["ST900001.zip"], result["studies"][0]["units"][0]["kept_checksum"])

        # Nor does a page without the size say that the archive is another one.
        no_size = entry("ST900001.zip").split(" <b>")[0]
        result = self.refresh(["ST900001"], ST900001=page("ST900001", no_size))
        self.assertEqual(before, self.dump())
        self.assertEqual(["ST900001.zip"], result["studies"][0]["units"][0]["kept_checksum"])

        result = self.refresh(["ST900001"], ST900001=page("ST900001", entry("ST900001.zip", "3G")))
        self.assertEqual({"ST900001.zip": ("raw_archive", "", 3 * 1024**3)}, self.files(unit_id))
        self.assertEqual(
            [{"path": "ST900001.zip", "size_bytes": [2 * 1024**3, 3 * 1024**3], "checksum": [MD5, ""]}],
            result["studies"][0]["units"][0]["changed"],
        )

    def test_a_new_checksum_replaces_the_stored_one(self) -> None:
        (unit_id,) = self.index("ST900001", entry("ST900001.zip", "2G", MD5))
        self.refresh(["ST900001"], ST900001=page("ST900001", entry("ST900001.zip", "2G", OTHER_MD5)))
        self.assertEqual(OTHER_MD5, self.files(unit_id)["ST900001.zip"][1])

    def test_a_re_parse_after_a_refresh_keeps_the_refreshed_rows(self) -> None:
        """A re-parse rebuilds raw_file from the stored payload, so the refresh is written there too."""
        accession = "ST900001"
        names = ["S1_POS", "S2_POS", "S1_NEG", "S2_NEG"]
        samples = [{"sample_id": name, "raw_file": f"{name}.mzML", "values": {}} for name in names]
        self.catalog.ingest_study(project_to_study({
            "repository": REPOSITORY, "accession": accession, "title": "Fixture",
            "repository_metadata": {"factors": [
                {"local_sample_id": name, "raw_data": f"{name}.mzML", "factors": "Group:A"} for name in names
            ]},
            "analysis_units": [
                {"source_subrecord_id": f"AN{index}", "ion_mode": mode, "separation": "LC-MS",
                 "sample_metadata": samples, "files": [], "warnings": []}
                for index, mode in enumerate(("Positive", "Negative"), start=1)
            ],
        }, "0.5.0"))
        self.refresh([accession], **{accession: page(accession, entry(f"{accession}_all.7z"))})
        summary = reparse_repository(self.catalog, REPOSITORY, parser_version="0.6.0")
        self.assertEqual(1, summary.reparsed, summary.as_dict())
        self.assertEqual(2, self.catalog.stats()["raw_files"])
        self.assertEqual(4, self.catalog.stats()["samples"])

    def test_the_handoff_calls_undeclared_what_the_refreshed_page_never_stated(self) -> None:
        """A refresh writes the mark the handoff repeats: on a new archive, not on one whose value is known."""
        old, new = entry("ST900001_old.zip", "2G", MD5), entry("ST900001_new.zip")
        silent = {("ST900001_new.zip", f"{MetabolomicsWorkbenchAdapter.base}/studydownload/ST900001_new.zip")}
        (unit_id,) = self.index("ST900001", old)
        self.refresh(["ST900001"], ST900001=page("ST900001", old, new))
        self.assertEqual(silent, self.catalog.undeclared_checksums(REPOSITORY, "ST900001"))
        # The page stops stating the value: the refresh keeps it.
        dropped = page("ST900001", entry("ST900001_old.zip", "2G"), new)
        self.refresh(["ST900001"], ST900001=dropped)
        self.assertEqual(MD5, self.files(unit_id)["ST900001_old.zip"][1])
        self.assertEqual(silent, self.catalog.undeclared_checksums(REPOSITORY, "ST900001"))
        # The value is lost from the row: the refresh cannot keep it, and an earlier snapshot still says so.
        with self.catalog.connection:
            self.catalog.connection.execute("UPDATE raw_file SET checksum = ''")
        self.refresh(["ST900001"], ST900001=dropped)
        self.assertEqual("", self.files(unit_id)["ST900001_old.zip"][1])
        self.assertEqual(silent, self.catalog.undeclared_checksums(REPOSITORY, "ST900001"))

    def test_a_context_re_index_after_a_refresh_finds_nothing_to_change(self) -> None:
        """Both write without a crawl. The refreshed payload must still give the species it gave before."""
        accession = "ST900001"
        self.catalog.ingest_study(project_to_study({
            "repository": REPOSITORY, "accession": accession, "title": "Fixture",
            "repository_metadata": {"summary": [{"species": "Mus musculus"}]},
            "analysis_units": [{
                "source_subrecord_id": "AN1", "ion_mode": "Positive", "separation": "LC-MS", "files": [],
                "sample_metadata": [{"sample_id": "S1", "raw_file": "S1.mzML", "values": {"Group": "A"}}],
            }],
        }, "0.5.0"))
        self.refresh([accession], **{accession: page(accession, entry(f"{accession}_all.7z"))})
        before = self.dump()
        counts = reindex_context(self.catalog, [REPOSITORY], apply=True)["repositories"][REPOSITORY]["counts"]
        self.assertEqual((0, 1), (counts["studies_changed"], counts["units_with_sample_species_after"]))
        self.assertEqual(before, self.dump())
        self.assertEqual(1, self.catalog.stats()["raw_files"])

    def test_one_failing_study_is_reported_and_the_others_are_written(self) -> None:
        for accession in ("ST900001", "ST900002", "ST900003"):
            self.index(accession)
        result = self.refresh(
            ["ST900001", "ST900002", "st900003", "ST900009", "ST900003"],
            ST900001=OSError("HTTP Error 503"),
            ST900002="<html>Down for maintenance</html>",
            ST900003=page("ST900003", entry("ST900003.zip")),
        )
        self.assertEqual((1, 3), (result["changed"], result["failed"]))
        errors = {item["accession"]: item.get("error", "") for item in result["studies"]}
        self.assertIn("503", errors["ST900001"])
        self.assertIn("not the download page", errors["ST900002"])
        self.assertIn("not in this catalog", errors["ST900009"])
        self.assertEqual(["ST900001", "ST900002", "ST900003"], self.client.requests)
        self.assertEqual(1, self.catalog.stats()["raw_files"])

    def test_a_payload_that_does_not_describe_the_units_is_refused(self) -> None:
        self.index("ST900001")
        with self.catalog.connection:
            self.catalog.connection.execute("DELETE FROM analysis_unit")
        before = self.dump()
        result = self.refresh(["ST900001"], ST900001=page("ST900001", entry("ST900001.zip")))
        self.assertIn("does not describe its indexed units", result["studies"][0]["error"])
        self.assertEqual(before, self.dump())

    def test_a_campaign_lock_refuses_it_before_any_request(self) -> None:
        self.index("ST900001")
        acquire_campaign_lock(self.database, "approval")
        self.addCleanup(release_campaign_lock, self.database, "approval")
        before = self.dump()
        for apply in (False, True):
            with self.assertRaises(CampaignLockedError):
                self.refresh(["ST900001"], apply=apply, ST900001=page("ST900001", entry("ST900001.zip")))
            self.assertEqual([], self.client.requests)
        self.assertEqual(before, self.dump())

    def test_a_lock_taken_between_two_studies_stops_it_and_keeps_the_report(self) -> None:
        for accession in ("ST900001", "ST900002"):
            self.index(accession)
        database = self.database

        class Taking(Pages):
            def get_text(self, url: str) -> str:
                if url.endswith("ST900002"):
                    acquire_campaign_lock(database, "approval")
                return super().get_text(url)

        self.addCleanup(release_campaign_lock, database, "approval")
        client = Taking(**{name: page(name, entry(f"{name}.zip")) for name in ("ST900001", "ST900002")})
        result = refresh_files(
            self.catalog, ["ST900001", "ST900002"], apply=True, pause_seconds=0,
            adapter=MetabolomicsWorkbenchAdapter(client),
        )
        self.assertEqual(["ST900001"], [item["accession"] for item in result["studies"]])
        self.assertIn("campaign lock", result["stopped"])
        self.assertEqual(1, self.catalog.stats()["raw_files"])

    def test_the_command_writes_only_with_apply(self) -> None:
        self.index("ST900001")
        listed = self.database.parent / "accessions.txt"
        listed.write_text("ST900001\n", encoding="utf-8")
        client = Pages(ST900001=page("ST900001", entry("ST900001.zip")))

        def run(*arguments: str) -> tuple[int, dict]:
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()), mock.patch(
                "msdial_repository_catalog.adapters.workbench.RepositoryHttpClient", return_value=client
            ):
                code = cli.main(["--database", str(self.database), "refresh-files", *arguments])
            return code, json.loads(output.getvalue())

        code, preview = run("--accession-file", str(listed))
        self.assertEqual((0, 1, False), (code, preview["changed"], preview["applied"]))
        self.assertEqual(0, self.catalog.stats()["raw_files"])
        code, applied = run("--accession", "ST900001", "--apply")
        self.assertEqual((0, 1, True), (code, applied["changed"], applied["applied"]))
        self.assertEqual(1, self.catalog.stats()["raw_files"])

        missing = self.database.parent / "missing.sqlite"
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["--database", str(missing), "refresh-files", "--accession", "ST900001"])
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
