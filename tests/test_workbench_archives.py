"""The archives a Metabolomics Workbench download page lists, with and without a checksum.

The page states a checksum for some archives and none for others. The parser used to require one, so
an archive listed without it was dropped and the study read as having deposited nothing. The fixture
has the page's markup: an unquoted link, a form, results tables, and the footer's link to 7-zip. Its
accessions and file names are invented.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from msdial_repository_catalog.adapters.workbench import (
    MetabolomicsWorkbenchAdapter,
    _download_list,
)
from msdial_repository_catalog.mcp_server import msdial_catalog_reanalysis_handoff
from msdial_repository_catalog.normalize import project_to_study
from msdial_repository_catalog.storage import Catalog

BASE = "https://www.metabolomicsworkbench.org"
MD5 = "0123456789abcdef0123456789abcdef"


def entry(name: str, size: str = "1.5G", checksum: str = "") -> str:
    declared = f"(Checksum:{checksum})" if checksum else ""
    return f'<a href="/studydownload/{name}" download>{name}</a> <b>({size})</b>{declared}'


def page(accession: str, *entries: str) -> str:
    listed = "\n".join(f"<li>{item}</li>" for item in entries)
    return f"""<h1>Download data</h1>
You have selected to download data for study <b>{accession}</b>. The following data file(s) are available for download:<br/>
<ul class="list-item">
<li><a href=show_archive_contents.php?STUDY_ID={accession}>View archive contents</a></li>
<li>
<form method='post' action='show_archive_contents_link.php'>
<input type='hidden' name='STUDY_ID' value='{accession}'>
<input type='submit'  value='Download individual raw files'>
</form></li>
{listed}
</ul>
<li>In case you encounter problems extracting data form these files, consider using <a href=http://www.7-zip.org/>7-zip</a> to perform an integrity check (1) and to extract data from the files.</li>
"""


def archives(download_page: str) -> list[dict]:
    files, unrecognised = _download_list(download_page, BASE)
    assert not unrecognised, unrecognised
    return files


def names(files: list[dict]) -> list[str]:
    return [item["name"] for item in files]


class StudyClient:
    """The four metadata responses and the download page of one study with a unit per ion mode."""

    def __init__(self, accession: str, download_page: str, modes: tuple[str, ...]) -> None:
        self.accession, self.download_page, self.modes = accession, download_page, modes

    def get_text(self, url: str) -> str:
        if "/summary/json" in url:
            return f"study_id\t{self.accession}\nstudy_title\tFixture\nstudy_summary\tLC-MS\n"
        if "/analysis/json" in url:
            return "\n".join(
                f"analysis_id\tAN{index}\nanalysis_type\tMS\nchromatography_type\tHILIC\n"
                f"ms_instrument_name\tTOF\nion_mode\t{mode}\n"
                for index, mode in enumerate(self.modes, start=1)
            )
        if "/factors/json" in url:
            return "\n".join(
                f"local_sample_id\t{name}\nfactors\tGroup:A\nraw_data\t{name}.raw\n"
                for name in ("S1_POS", "S1_NEG")
            )
        if "SetupRawDataDownload" in url:
            return self.download_page
        return "<html>untargeted LC-MS</html>"


def crawl(accession: str, download_page: str, *modes: str) -> dict:
    client = StudyClient(accession, download_page, modes or ("POSITIVE",))
    return MetabolomicsWorkbenchAdapter(client).inspect_metadata(accession)


class DownloadListTests(unittest.TestCase):
    def test_an_archive_without_a_checksum_is_kept_and_says_none_was_declared(self) -> None:
        self.assertEqual(
            [
                {
                    "name": "ST900001_Rawdata.zip",
                    "size_bytes": int(1.5 * 1024**3),
                    "url": f"{BASE}/studydownload/ST900001_Rawdata.zip",
                    "checksum": "",
                    "role": "raw_archive",
                    "checksum_status": "not_declared",
                }
            ],
            archives(page("ST900001", entry("ST900001_Rawdata.zip"))),
        )

    def test_an_archive_with_a_checksum_reads_exactly_as_before(self) -> None:
        """No new key: a re-crawl of a study that did not change must still read unchanged."""
        self.assertEqual(
            [
                {
                    "name": "ST900001_mzml.zip",
                    "size_bytes": int(424.5 * 1024**2),
                    "url": f"{BASE}/studydownload/ST900001_mzml.zip",
                    "checksum": MD5,
                    "role": "raw_archive",
                }
            ],
            archives(page("ST900001", entry("ST900001_mzml.zip", "424.5M", MD5.upper()))),
        )

    def test_a_page_may_state_a_checksum_for_some_archives_only(self) -> None:
        files = archives(
            page(
                "ST900002",
                entry("ST900002_Rawfiles.7z", "8.2G"),
                entry("ST900002_mzml.zip", "1.8G", MD5),
                entry("ST900002_batch#2.tar.gz"),
                entry("ST900002_extra.rar"),
            )
        )
        self.assertEqual(
            [
                ("ST900002_Rawfiles.7z", ""), ("ST900002_mzml.zip", MD5),
                ("ST900002_batch#2.tar.gz", ""), ("ST900002_extra.rar", ""),
            ],
            [(item["name"], item["checksum"]) for item in files],
        )

    def test_documents_and_other_links_are_not_archives(self) -> None:
        listed = page(
            "ST900003",
            entry("ST900003_AN900001_Results.txt", "35.5M"),
            entry("ST900003_Metadata.PDF", "1.1M"),
            entry("ST900003_identifications.xlsx", "20K"),
            "<a href=https://example.org/ST900003/>View processed results</a></li><li>"
            + entry("ST900003.zip"),
        )
        self.assertEqual(["ST900003.zip"], names(archives(listed)))
        self.assertEqual([], archives(page("ST900003")))


    def test_an_entry_of_unknown_kind_is_named_and_not_stored(self) -> None:
        listed = page(
            "ST900003", entry("ST900003.zip"), entry("ST900003_readme.md", "1K"),
            entry("ST900003.mwTab", "9K"), entry("ST900003_S1.mzML", "80M"),
            entry("ST900003_bundle.bin", "2G", MD5),
        )
        files, unrecognised = _download_list(listed, BASE)
        # An entry with a checksum is kept whatever its suffix, unless it is a document.
        self.assertEqual(["ST900003.zip", "ST900003_S1.mzML", "ST900003_bundle.bin"], names(files))
        self.assertEqual(["ST900003_readme.md", "ST900003.mwTab"], unrecognised)

    def test_an_archive_without_a_size_is_kept_as_one_of_unknown_size(self) -> None:
        link = '<a href="/studydownload/ST900003_{0}.zip" download>ST900003_{0}.zip</a>'
        files = archives(page(
            "ST900003", link.format("a"), link.format("b") + " <b>()</b>",
            link.format("c") + f"(Checksum:{MD5})",
            # A link of the page's own, and one to somewhere else, are no entries of the list.
            '<a href="/data/index.php">Overview</a>', "<a href='https://example.org/x.zip'>x.zip</a>",
        ))
        self.assertEqual(
            [("ST900003_a.zip", 0, ""), ("ST900003_b.zip", 0, ""), ("ST900003_c.zip", 0, MD5)],
            [(item["name"], item["size_bytes"], item["checksum"]) for item in files],
        )


class CrawlTests(unittest.TestCase):
    def test_the_unit_names_the_archives_no_checksum_is_declared_for(self) -> None:
        unit = crawl(
            "ST900004",
            page("ST900004", entry("ST900004_a.zip"), entry("ST900004_b.zip", checksum=MD5)),
        )["analysis_units"][0]
        self.assertEqual(["ST900004_a.zip", "ST900004_b.zip"], names(unit["files"]))
        (warning,) = [item for item in unit["warnings"] if "checksum" in item]
        self.assertIn("ST900004_a.zip", warning)
        self.assertNotIn("ST900004_b.zip", warning)
        self.assertFalse(any("No public raw-data archive" in item for item in unit["warnings"]))

    def test_archives_without_a_checksum_are_assigned_by_polarity_like_any_other(self) -> None:
        positive, negative = crawl(
            "ST900005",
            page("ST900005", entry("ST900005_run_neg.7z"), entry("ST900005_run_pos.7z")),
            "POSITIVE", "NEGATIVE",
        )["analysis_units"]
        self.assertEqual(["ST900005_run_pos.7z"], names(positive["files"]))
        self.assertEqual(["ST900005_run_neg.7z"], names(negative["files"]))

    def test_every_unit_names_the_archives_that_went_to_none(self) -> None:
        """Two shapes of one loss: archives that name a polarity leave the one that names none."""
        polar = (entry("ST900008_RP_neg.zip"), entry("ST900008_RP_pos.zip"))
        for silent in (
            entry("ST900008_all_samples.zip", "9.6G"),  # The main archive, beside QC archives.
            entry("ST900008_mzml.zip", checksum=MD5),  # The only archive with a checksum.
        ):
            name = silent.split('"')[1].rsplit("/", 1)[1]
            payload = crawl("ST900008", page("ST900008", silent, *polar), "POSITIVE", "NEGATIVE")
            for unit, given in zip(payload["analysis_units"], ("RP_pos", "RP_neg"), strict=True):
                with self.subTest(silent=name, unit=unit["source_subrecord_id"]):
                    self.assertEqual([f"ST900008_{given}.zip"], names(unit["files"]))
                    (warning,) = [item for item in unit["warnings"] if "match no analysis unit" in item]
                    self.assertIn(name, warning)
                    self.assertNotIn("RP_", warning)
                    self.assertEqual("needs_review", unit["review_status"])
            # A re-parse derives the review status from the warnings, and must not clear this one.
            reparsed = MetabolomicsWorkbenchAdapter(None).reparse_units(payload)
            for before, after in zip(payload["analysis_units"], reparsed, strict=True):
                self.assertEqual("needs_review", after["review_status"])
                self.assertEqual(sorted(before["warnings"]), sorted(after["warnings"]))

    def test_a_study_whose_archives_all_have_a_unit_is_not_marked_for_review(self) -> None:
        for listed, modes in (
            ([entry("ST900008_neg.zip"), entry("ST900008_pos.zip")], ("POSITIVE", "NEGATIVE")),
            ([entry("ST900008_all.zip"), entry("ST900008_QC_pos.zip")], ("POSITIVE",)),
        ):
            for unit in crawl("ST900008", page("ST900008", *listed), *modes)["analysis_units"]:
                self.assertEqual("unreviewed", unit["review_status"])
                self.assertFalse([item for item in unit["warnings"] if "match no analysis unit" in item])

    def test_every_unit_names_the_entries_that_were_not_stored(self) -> None:
        listed = page("ST900009", entry("ST900009.zip"), entry("ST900009_readme.md", "1K"))
        for unit in crawl("ST900009", listed, "POSITIVE", "NEGATIVE")["analysis_units"]:
            self.assertEqual(["ST900009.zip"], names(unit["files"]))
            (warning,) = [item for item in unit["warnings"] if "were not stored" in item]
            self.assertIn("ST900009_readme.md", warning)

    def test_a_study_whose_page_lists_only_documents_still_has_no_archive(self) -> None:
        unit = crawl("ST900006", page("ST900006", entry("ST900006_AN900006_Results.txt", "374.6K")))[
            "analysis_units"
        ][0]
        self.assertEqual([], unit["files"])
        self.assertIn("No public raw-data archive was identified for this analysis unit.", unit["warnings"])

    def test_a_re_crawl_keeps_the_row_when_the_page_stops_stating_its_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with Catalog(Path(temporary) / "catalog.sqlite") as catalog:
                for checksum in (MD5, ""):
                    payload = crawl("ST900007", page("ST900007", entry("ST900007.zip", checksum=checksum)))
                    catalog.ingest_study(project_to_study(payload, "test"))
                rows = [
                    tuple(row) for row in catalog.connection.execute("SELECT path, checksum FROM raw_file")
                ]
                url = f"{BASE}/studydownload/ST900007.zip"
                (item,) = catalog.download_objects([url])
        self.assertEqual([("ST900007.zip", "")], rows)
        self.assertEqual(("none", "", True), (item["checksum_scope"], item["checksum"], item["size_known"]))


class HandoffTests(unittest.TestCase):
    """checksum_status in the reanalysis handoff: the only way a consumer can tell silence from a loss."""

    def handoff(self, *pages: str, lose: str = "") -> dict:
        with tempfile.TemporaryDirectory() as temporary:
            database = str(Path(temporary) / "catalog.sqlite")
            with Catalog(database) as catalog:
                for listed in pages:
                    study = project_to_study(crawl("ST900010", listed), "test")
                    catalog.ingest_study(study)
                if lose:
                    catalog.connection.execute("UPDATE raw_file SET checksum = '' WHERE path = ?", (lose,))
                    catalog.connection.commit()
            (unit,) = study.analysis_units
            path = msdial_catalog_reanalysis_handoff(unit.unit_id, database=database)["handoff_path"]
            handoff = json.loads(Path(path).read_text(encoding="utf-8"))
            sidecar = json.loads(Path(handoff["file_manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(handoff["files"], sidecar)
        return handoff

    def statuses(self, handoff: dict) -> dict[str, str | None]:
        return {item["path"]: item.get("checksum_status") for item in handoff["files"]}

    def test_only_the_archive_the_page_states_no_checksum_for_says_so(self) -> None:
        handoff = self.handoff(
            page("ST900010", entry("ST900010_a.zip"), entry("ST900010_b.zip", checksum=MD5))
        )
        self.assertEqual({"ST900010_a.zip": "not_declared", "ST900010_b.zip": None}, self.statuses(handoff))
        self.assertNotIn("checksum_status", handoff["files"][1])

    def test_a_checksum_lost_after_the_page_was_read_is_not_called_undeclared(self) -> None:
        listed = page("ST900010", entry("ST900010_a.zip"), entry("ST900010_b.zip", checksum=MD5))
        handoff = self.handoff(listed, lose="ST900010_b.zip")
        self.assertEqual({"ST900010_a.zip": "not_declared", "ST900010_b.zip": None}, self.statuses(handoff))
        self.assertEqual(["", ""], [item["checksum"] for item in handoff["files"]])

    def test_a_file_another_unit_lists_with_a_checksum_is_not_called_undeclared(self) -> None:
        payload = crawl("ST900010", page("ST900010", entry("ST900010_a.zip")), "POSITIVE", "NEGATIVE")
        with tempfile.TemporaryDirectory() as temporary, Catalog(Path(temporary) / "catalog.sqlite") as catalog:
            catalog.ingest_study(project_to_study(payload, "test"))
            self.assertEqual({("ST900010_a.zip", f"{BASE}/studydownload/ST900010_a.zip")},
                             catalog.undeclared_checksums("metabolomics_workbench", "ST900010"))
            payload["analysis_units"][1]["files"][0].update(checksum=MD5, checksum_status="", size_bytes=1)
            catalog.ingest_study(project_to_study(payload, "test"))
            self.assertEqual(set(), catalog.undeclared_checksums("metabolomics_workbench", "ST900010"))

    def test_a_checksum_an_earlier_crawl_read_for_the_same_file_is_not_called_undeclared(self) -> None:
        stated = page("ST900010", entry("ST900010_a.zip", "2G", MD5))
        for size, expected in (("2G", None), ("3G", "not_declared")):
            with self.subTest(size=size):
                handoff = self.handoff(stated, page("ST900010", entry("ST900010_a.zip", size)))
                self.assertEqual({"ST900010_a.zip": expected}, self.statuses(handoff))

    def test_a_size_one_of_the_two_pages_does_not_state_is_no_sign_of_another_file(self) -> None:
        link = '<a href="/studydownload/ST900010_a.zip" download>ST900010_a.zip</a>'
        for earlier, now, size in (
            (entry("ST900010_a.zip", "2G", MD5), link, 0),
            (f"{link} (Checksum:{MD5})", entry("ST900010_a.zip", "2G"), 2 * 1024**3),
        ):
            with self.subTest(now=now):
                handoff = self.handoff(page("ST900010", earlier), page("ST900010", now))
                self.assertEqual([(size, "")], [(item["size_bytes"], item["checksum"]) for item in handoff["files"]])
                self.assertEqual({"ST900010_a.zip": None}, self.statuses(handoff))

    def test_a_size_the_page_never_stated_does_not_hide_that_it_states_no_checksum(self) -> None:
        link = '<a href="/studydownload/ST900010_a.zip" download>ST900010_a.zip</a>'
        handoff = self.handoff(page("ST900010", entry("ST900010_a.zip", "2G")), page("ST900010", link))
        self.assertEqual({"ST900010_a.zip": "not_declared"}, self.statuses(handoff))


if __name__ == "__main__":
    unittest.main()
