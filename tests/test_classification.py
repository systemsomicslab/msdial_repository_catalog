"""The evidence-level classification engine (docs/classification_reorganization.md, step 1).

Each fixture is cut to the shape the adapters store in source_blob for one repository -- the
Workbench analysis record and summary, a MetaboLights ISA assay with its assay table, MetaboBank
SDRF rows and IDF properties, an MB-POST file preset -- with synthetic values shaped on the units the
audit of 2026-12-03 named. Nothing here reads a repository service or the live catalog database.

The defect classes covered: Workbench GC words in study text against an ESI/HILIC analysis (D1);
"SRM 1950" against real SRM (D2, PR #16); "non-targeted" (D7); a MetaboLights single Scan polarity
beside "Negative control" text (D4); the MetaboBank chromatograph read as the mass spectrometer
(D6); HILIC declared with an HSS T3 column (D9); CE, IC, SFC and NMR vocabulary (D8).
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from msdial_repository_catalog.classification import (
    Evidence,
    classify,
    extract,
    resolve,
    strip_reference_materials,
)
from msdial_repository_catalog.classification.engine import _combine_ion_mode
from msdial_repository_catalog.classification.report import (
    build_report,
    classify_unit,
    new_pool,
    open_read_only,
)
from msdial_repository_catalog.classification.vocabulary import (
    acquisition_in_text,
    chromatography_from_column,
    instrument_class,
    ion_mode_in_text,
    untargeted_in_text,
)


def run(repository: str, payload: dict[str, Any], subrecord: str, *, files=(), stored=None):
    unit = {"source_subrecord_id": subrecord, "instrument": "", "ion_mobility": "Unknown",
            "title": payload.get("title", ""), "description": payload.get("description", "")}
    unit.update(stored or {})
    classification, unit_input, found = classify_unit(repository, payload, unit, files)
    return classification, unit_input, found


# ---------------------------------------------------------------------------------------------
# Fixtures.

def workbench_payload(**analysis: Any) -> dict[str, Any]:
    record = {
        "analysis_id": "AN007548",
        "analysis_summary": "HILIC POSITIVE ION MODE",
        "analysis_type": "MS",
        "chromatography system": "Thermo Vanquish",
        "chromatography_type": "HILIC",
        "column_name": "Waters ACQUITY UPLC BEH Amide (100 x 2.1 mm, 1.7 um)",
        "ion_mode": "POSITIVE",
        "ms_instrument_name": "Thermo Orbitrap ID-X Tribrid",
        "ms_instrument_type": "Orbitrap",
        "ms_type": "ESI",
        "study_id": "ST000001",
        "units": "normalized intensity",
    }
    record.update(analysis)
    return {
        "repository": "metabolomics_workbench",
        "accession": "ST000001",
        "title": "Plasma metabolomics",
        "description": "",
        "analysis_units": [{
            "source_subrecord_id": record["analysis_id"],
            "sample_metadata": [
                {"sample_id": "s1", "raw_file": "plasma_hilic_pos_01.raw", "values": {"batch": "1"}},
                {"sample_id": "s2", "raw_file": "plasma_hilic_pos_02.raw", "values": {"batch": "1"}},
            ],
            "files": [],
        }],
        "repository_metadata": {
            "analysis": [record],
            "summary": [{"analysis_type": "LC-MS", "study_title": "Plasma metabolomics", "study_id": "ST000001"}],
            "factors": [],
        },
    }


def metabolights_payload(rows: list[dict[str, str]], *, platform: str = "Liquid Chromatography MS - positive - reverse phase",
                         measurement: str = "metabolite profiling", descriptors=(), title: str = "Serum study",
                         description: str = "") -> dict[str, Any]:
    assay = "a_MTBLS9999_LC-MS_positive_reverse-phase_metabolite_profiling.txt"
    return {
        "repository": "metabolights",
        "accession": "MTBLS9999",
        "title": title,
        "description": description,
        "analysis_units": [{"source_subrecord_id": assay, "sample_metadata": [], "files": []}],
        "repository_metadata": {
            "study_api": {"isaInvestigation": {"studies": [{
                "title": title,
                "description": description,
                "studyDesignDescriptors": [{"annotationValue": item} for item in descriptors],
                "protocols": [],
                "assays": [{
                    "filename": assay,
                    "technologyPlatform": platform,
                    "technologyType": {"annotationValue": "mass spectrometry assay"},
                    "measurementType": {"annotationValue": measurement},
                }],
            }]}},
            "assays": {assay: {"data": {"rows": rows}}},
        },
    }


def metabolights_row(sample: str, polarity: str = "positive", **extra: str) -> dict[str, str]:
    row = {
        "Sample Name": sample,
        "MS Assay Name": sample,
        "Metabolite Assignment File": "m_MTBLS9999_neg_maf.tsv",
        "Parameter Value[Chromatography Instrument]": "Waters ACQUITY UPLC system",
        "Parameter Value[Column model]": "ACQUITY UPLC BEH C18 (1.7 um, 2.1 mm x 100 mm; Waters)",
        "Parameter Value[Column type]": "reverse phase",
        "Parameter Value[Instrument]": "Thermo Scientific Q Exactive",
        "Parameter Value[Ion source]": "electrospray ionization",
        "Parameter Value[Mass analyzer]": "orbitrap",
        "Parameter Value[Scan m/z range]": "70-1050",
        "Parameter Value[Scan polarity]": polarity,
        "Raw Spectral Data File": f"FILES/{sample}.raw",
    }
    row.update(extra)
    return row


def metabobank_payload(rows: list[dict[str, str]], *, properties: dict[str, Any] | None = None,
                       description: str = "") -> dict[str, Any]:
    return {
        "repository": "metabobank",
        "accession": "MTBKS9999",
        "title": "Lipidome atlas",
        "description": description,
        "analysis_units": [{
            "source_subrecord_id": "sdrf-1-00000000",
            "sample_metadata": [
                {"sample_id": f"s{index}", "raw_file": f"raw/s{index}.d/", "values": row}
                for index, row in enumerate(rows, start=1)
            ],
            "files": [],
        }],
        "repository_metadata": {
            "search_entry": {"title": "Lipidome atlas", "description": description, "properties": properties or {}},
            "sdrf_rows": rows,
        },
    }


def mbpost_payload(conditions: list[dict[str, str]], *, title: str = "MB-POST project",
                   preset: str = "condition") -> dict[str, Any]:
    details = {}
    samples = []
    for index, condition in enumerate(conditions, start=1):
        name = f"file_{index}.raw"
        details[name.casefold()] = {"presets": [{"category": "analyticalCondition", "presets": [
            {"key": key, "value": value} for key, value in {"presetName": preset, **condition}.items()
        ]}]}
        samples.append({"sample_id": f"file_{index}", "raw_file": name, "values": {}})
    return {
        "repository": "mb_post",
        "accession": "MPST999999",
        "title": title,
        "description": "",
        "analysis_units": [{"source_subrecord_id": preset, "sample_metadata": samples, "files": []}],
        "repository_metadata": {"project": {"title": title, "keywords": ""}, "raw_file_details": details},
    }


# ---------------------------------------------------------------------------------------------

class ResolverTests(unittest.TestCase):
    def test_a_lower_level_never_overrides_a_higher_one(self) -> None:
        evidence = [
            Evidence("ion_mode", "unit_structured", "s", "ion_mode", "POSITIVE", "Positive", "r"),
            Evidence("ion_mode", "study_text", "s", "title", "positive and negative ion modes", "Positive", "r"),
            Evidence("ion_mode", "study_text", "s", "title", "positive and negative ion modes", "Negative", "r"),
        ]
        result = resolve("ion_mode", evidence, combine=_combine_ion_mode)
        self.assertEqual(("Positive", "unit_structured", "decided"), (result.value, result.level, result.state))
        self.assertEqual(["Negative"], [item["value"] for item in result.conflicts])

    def test_a_lower_level_fills_unknown(self) -> None:
        evidence = [
            Evidence("ion_mode", "unit_structured", "s", "ion_mode", "UNSPECIFIED", None, "r"),
            Evidence("ion_mode", "study_text", "s", "title", "negative ion mode", "Negative", "r"),
        ]
        result = resolve("ion_mode", evidence, combine=_combine_ion_mode)
        self.assertEqual(("Negative", "study_text", "decided"), (result.value, result.level, result.state))
        # The raw value that mapped to nothing is kept.
        self.assertIn("UNSPECIFIED", [item.raw_value for item in result.evidence])

    def test_disagreement_at_a_unit_level_is_contested(self) -> None:
        evidence = [
            Evidence("separation", "unit_structured", "s", "chromatography_type", "GC", "GC-MS", "r"),
            Evidence("separation", "unit_structured", "s", "methodType", "LC-MS", "LC-MS", "r"),
        ]
        result = resolve("separation", evidence)
        self.assertEqual("contested", result.state)
        self.assertEqual({"GC-MS", "LC-MS"}, {item["value"] for item in result.candidates})

    def test_disagreement_at_a_study_level_leaves_the_unit_unknown(self) -> None:
        evidence = [
            Evidence("separation", "study_structured", "s", "analysis_type", "GC-MS/LC-MS", "GC-MS", "r"),
            Evidence("separation", "study_structured", "s", "analysis_type", "GC-MS/LC-MS", "LC-MS", "r"),
            Evidence("separation", "study_text", "s", "title", "LC-MS of plasma", "LC-MS", "r"),
        ]
        result = resolve("separation", evidence)
        self.assertEqual(("Unknown", "unknown"), (result.value, result.state))
        self.assertEqual(2, len(result.candidates))

    def test_an_exclusion_contests_the_value_it_rules_out(self) -> None:
        evidence = [
            Evidence("separation", "unit_structured", "s", "ms_type", "ESI", None, "r", excludes=("GC-MS",)),
            Evidence("separation", "study_structured", "s", "analysis_type", "GC-MS", "GC-MS", "r"),
        ]
        result = resolve("separation", evidence)
        self.assertEqual("contested", result.state)


class WorkbenchTests(unittest.TestCase):
    def test_gc_words_in_study_text_do_not_beat_the_analysis(self) -> None:
        payload = workbench_payload()
        payload["repository_metadata"]["summary"][0]["study_title"] = "GC-MS and LC-MS profiling of plasma"
        payload["title"] = "GC-MS and LC-MS profiling of plasma"
        classification, unit_input, found = run("metabolomics_workbench", payload, "AN007548")
        self.assertTrue(found)
        separation = classification["separation"]
        self.assertEqual(("LC-MS", "unit_structured", "decided"), (separation.value, separation.level, separation.state))
        self.assertIn("GC-MS", [item["value"] for item in separation.conflicts])
        self.assertEqual("HILIC", classification["chromatography"].value)
        self.assertEqual("Positive", classification["ion_mode"].value)
        self.assertEqual(("FT", "decided"), (classification["instrument_class"].value, classification["instrument_class"].state))

    def test_ei_analysis_is_gc_and_esi_rules_out_gc(self) -> None:
        payload = workbench_payload(chromatography_type="GC", ms_type="EI", column_name="DB-5MS",
                                    analysis_summary="GC-MS", ms_instrument_type="GC-TOF",
                                    ms_instrument_name="LECO Pegasus HT",
                                    **{"chromatography system": "Agilent 7890B GC"})
        classification, _, _ = run("metabolomics_workbench", payload, "AN007548")
        self.assertEqual("GC-MS", classification["separation"].value)
        self.assertEqual("Not applicable", classification["chromatography"].value)

        payload = workbench_payload(chromatography_type="", column_name="", analysis_summary="",
                                    ms_instrument_type="Orbitrap", **{"chromatography system": ""})
        payload["repository_metadata"]["summary"][0]["analysis_type"] = "GC-MS"
        classification, _, _ = run("metabolomics_workbench", payload, "AN007548")
        self.assertEqual("contested", classification["separation"].state)

    def test_hilic_declared_with_an_hss_t3_column_is_contested(self) -> None:
        # PR002464 ST004501: chromatography_type HILIC, column Waters ACQUITY UPLC HSS T3.
        payload = workbench_payload(column_name="Waters ACQUITY UPLC HSS T3 (100 x 2.1 mm, 1.8 um)")
        classification, _, _ = run("metabolomics_workbench", payload, "AN007548")
        chromatography = classification["chromatography"]
        self.assertEqual("contested", chromatography.state)
        self.assertEqual({"HILIC", "Reversed phase"}, {item["value"] for item in chromatography.candidates})
        # The separation is not in doubt.
        self.assertEqual("LC-MS", classification["separation"].value)

    def test_acquisition_has_no_stored_source_and_is_header_pending(self) -> None:
        payload = workbench_payload()
        payload["title"] = "Untargeted DDA metabolomics"
        classification, unit_input, _ = run("metabolomics_workbench", payload, "AN007548")
        acquisition = classification["acquisition_mode"]
        self.assertEqual(("Unknown", "unknown"), (acquisition.value, acquisition.state))
        self.assertTrue(any("header-pending" in note for note in unit_input.notes))
        self.assertEqual("acquisition_unknown", new_pool(classification)[0])

        payload = workbench_payload(analysis_summary="HILIC POSITIVE ION MODE, DDA")
        classification, _, _ = run("metabolomics_workbench", payload, "AN007548")
        self.assertEqual(("DDA", "unit_text"), (classification["acquisition_mode"].value, classification["acquisition_mode"].level))
        self.assertEqual("declared", new_pool(classification)[0])

    def test_unspecified_polarity_is_filled_from_files_not_from_study_prose(self) -> None:
        payload = workbench_payload(ion_mode="UNSPECIFIED", analysis_summary="Reversed phase")
        classification, _, _ = run("metabolomics_workbench", payload, "AN007548")
        ion_mode = classification["ion_mode"]
        self.assertEqual(("Positive", "unit_text"), (ion_mode.value, ion_mode.level))

    def test_nmr_and_ce_vocabulary(self) -> None:
        payload = workbench_payload(analysis_type="NMR", chromatography_type="", ms_type="", column_name="",
                                    ms_instrument_type="", ms_instrument_name="Bruker Avance III 600 MHz NMR",
                                    analysis_summary="", **{"chromatography system": ""})
        classification, _, _ = run("metabolomics_workbench", payload, "AN007548")
        self.assertEqual("NMR", classification["separation"].value)
        payload = workbench_payload(chromatography_type="CE", column_name="fused silica capillary",
                                    ms_instrument_type="CE-TOF", analysis_summary="CE-MS cation",
                                    **{"chromatography system": "Agilent 7100 CE"})
        classification, _, _ = run("metabolomics_workbench", payload, "AN007548")
        self.assertEqual(("CE-MS", "decided"), (classification["separation"].value, classification["separation"].state))
        self.assertEqual("Not applicable", classification["chromatography"].value)
        self.assertEqual("separation CE-MS", new_pool(classification)[1][0])


class ReferenceMaterialTests(unittest.TestCase):
    """PR #16 folded in: "SRM <catalogue number>" is a reference material, not selected reaction
    monitoring, for acquisition and for untargeted alike."""

    def test_every_written_form_of_a_reference_material_is_removed(self) -> None:
        for text in (
            "SRM 1950", "SRM1950", "SRM-1957", "SRM 2378", "NIST SRM 1950 plasma", "NIST-SRM-1950",
            "nist srm1950", "SRM® 1950", "SRM 1849a infant formula", "SRM 909c human serum",
            "QC_SRM1950_pos_01.raw", "NIST SRM 1950 MS/MS spectra",
        ):
            with self.subTest(text=text):
                self.assertNotIn("srm", strip_reference_materials(text.casefold()))
                self.assertEqual(set(), acquisition_in_text(text))
                self.assertEqual(set(), untargeted_in_text(text))
                self.assertEqual({"true"}, untargeted_in_text(f"untargeted lipidomics {text}"))

    def test_selected_reaction_monitoring_is_still_srm(self) -> None:
        for text in (
            "SRM transitions were optimised for each analyte", "acquired in SRM mode",
            "scheduled SRM on a triple quadrupole", "SRM 100 ms dwell time", "SRM 50 transitions",
        ):
            with self.subTest(text=text):
                self.assertEqual({"SRM"}, acquisition_in_text(text))
                self.assertEqual({"false"}, untargeted_in_text(text))
        self.assertEqual({"MRM"}, acquisition_in_text("scheduled_MRM_pos"))
        self.assertEqual({"SRM"}, acquisition_in_text("NIST SRM 1950 was quantified by scheduled SRM"))

    def test_non_targeted_and_identifiers(self) -> None:
        for text in ("non-targeted metabolomics", "non targeted metabolomics", "nontargeted metabolomics"):
            with self.subTest(text=text):
                self.assertEqual({"true"}, untargeted_in_text(text))
        self.assertEqual({"true", "false"}, untargeted_in_text("untargeted and targeted analysis"))
        for text in ("similar to simulated data", "simvastatin treated mice", "MS/MS similarity search",
                     "line: SIM-006 | sex: females"):
            with self.subTest(text=text):
                self.assertEqual(set(), untargeted_in_text(text))
                self.assertEqual(set(), acquisition_in_text(text))
        self.assertEqual({"SIM"}, acquisition_in_text("20210623_SIM_SCFA_SH_1022.cdf"))

    def test_msdial_name_is_not_dia(self) -> None:
        text = ("We present Mass Spectrometry-Data Independent Analysis software version 4 (MS-DIAL 4), "
                "a lipidome atlas.")
        self.assertEqual(set(), acquisition_in_text(text))
        self.assertEqual({"DIA"}, acquisition_in_text("data-independent acquisition (DIA)"))

    def test_mpst000004_reference_material_title_with_dda_units(self) -> None:
        payload = mbpost_payload(
            [{"methodType": "LC-MS", "chromatographyType": "LC_HILIC", "polarity": "Positive",
              "instrument": "LC, Nexera X2 (Shimadzu Co.); MS, Q Exactive HF (Thermo Fisher Scientific Inc.)",
              "instrumentMode": "DDA-high res.", "ionization": "ESI", "ionMobility": "No",
              "fragmentationMethod": "HCD"}],
            title="Annotation of various metabolites in SRM 1950 human serum",
            preset="HILIC/AEX/HRMS/MS (positive)",
        )
        classification, _, _ = run("mb_post", payload, "HILIC/AEX/HRMS/MS (positive)")
        self.assertEqual("DDA", classification["acquisition_mode"].value)
        self.assertNotEqual("false", classification["untargeted"].value)
        self.assertEqual("Q Exactive HF (Thermo Fisher Scientific Inc.)", classification["instrument"].value)
        self.assertEqual("FT", classification["instrument_class"].value)
        self.assertEqual("CID/HCD", classification["fragmentation"].value)
        self.assertEqual("Disabled", classification["ion_mobility"].value)
        self.assertEqual("declared", new_pool(classification)[0])

    def test_srm_unit_is_targeted_whatever_the_study_says(self) -> None:
        payload = mbpost_payload(
            [{"methodType": "SFC-MS", "chromatographyType": "SFC_Normal phase", "polarity": "Positive and Negative",
              "instrument": "SFC, Nexera UC (Shimadzu Co.); MS, LCMS-8060 (Shimadzu Co.)",
              "instrumentMode": "SRM", "ionization": "ESI", "fragmentationMethod": "CID"}],
            title="Untargeted-style lipid profiling by SFC",
            preset="NP-SFC/MS/MS",
        )
        classification, _, _ = run("mb_post", payload, "NP-SFC/MS/MS")
        self.assertEqual("SFC-MS", classification["separation"].value)
        self.assertEqual("Normal phase", classification["chromatography"].value)
        self.assertEqual(("false", "unit_structured"), (classification["untargeted"].value, classification["untargeted"].level))
        self.assertEqual("QqQ", classification["instrument_class"].value)
        self.assertEqual("Both", classification["ion_mode"].value)


class MetaboLightsTests(unittest.TestCase):
    def test_single_scan_polarity_beside_negative_control_text(self) -> None:
        rows = [
            metabolights_row("Negative control 1"),
            metabolights_row("Negative control 2"),
            metabolights_row("Treated 1"),
        ]
        payload = metabolights_payload(rows, description="Negative controls were untreated. Gram-negative bacteria.")
        subrecord = payload["analysis_units"][0]["source_subrecord_id"]
        classification, _, _ = run("metabolights", payload, subrecord)
        ion_mode = classification["ion_mode"]
        self.assertEqual(("Positive", "unit_structured", "decided"), (ion_mode.value, ion_mode.level, ion_mode.state))
        self.assertEqual([], ion_mode.conflicts)
        self.assertEqual("Reversed phase", classification["chromatography"].value)
        self.assertEqual("LC-MS", classification["separation"].value)
        self.assertEqual("Thermo Scientific Q Exactive", classification["instrument"].value)

    def test_alternating_scan_polarity_is_switching(self) -> None:
        payload = metabolights_payload([metabolights_row("a", "alternating"), metabolights_row("b", "alternating")],
                                       platform="Liquid Chromatography MS - alternating - hilic")
        subrecord = payload["analysis_units"][0]["source_subrecord_id"]
        classification, _, _ = run("metabolights", payload, subrecord)
        self.assertEqual("Switching", classification["ion_mode"].value)
        self.assertNotIn("ion_mode Switching", new_pool(classification)[1])

    def test_separate_polarity_rows_are_both(self) -> None:
        payload = metabolights_payload([metabolights_row("a", "positive"), metabolights_row("b", "negative")])
        subrecord = payload["analysis_units"][0]["source_subrecord_id"]
        classification, _, _ = run("metabolights", payload, subrecord)
        self.assertEqual("Both", classification["ion_mode"].value)

    def test_measurement_type_and_design_descriptors(self) -> None:
        payload = metabolights_payload([metabolights_row("a")], measurement="untargeted analysis",
                                       descriptors=("targeted metabolites",))
        subrecord = payload["analysis_units"][0]["source_subrecord_id"]
        classification, _, _ = run("metabolights", payload, subrecord)
        self.assertEqual(("true", "unit_structured"), (classification["untargeted"].value, classification["untargeted"].level))
        payload = metabolights_payload([metabolights_row("a")], descriptors=("targeted metabolites",))
        classification, _, _ = run("metabolights", payload, subrecord)
        self.assertEqual(("false", "study_structured"), (classification["untargeted"].value, classification["untargeted"].level))

    def test_mrm_scan_range_and_gc_ion_source(self) -> None:
        payload = metabolights_payload([metabolights_row("a", **{"Parameter Value[Scan m/z range]": "MRM"})])
        subrecord = payload["analysis_units"][0]["source_subrecord_id"]
        classification, _, _ = run("metabolights", payload, subrecord)
        self.assertEqual("MRM", classification["acquisition_mode"].value)
        self.assertEqual("false", classification["untargeted"].value)
        payload = metabolights_payload(
            [metabolights_row("a", **{
                "Parameter Value[Ion source]": "electron ionization",
                "Parameter Value[Chromatography Instrument]": "Agilent 6890N GC",
                "Parameter Value[Column type]": "low polarity",
                "Parameter Value[Column model]": "DB-5MS (30 m x 0.25 mm)",
            })],
            platform="Gas Chromatography MS - positive",
        )
        classification, _, _ = run("metabolights", payload, subrecord)
        self.assertEqual(("GC-MS", "decided"), (classification["separation"].value, classification["separation"].state))
        self.assertEqual("Not applicable", classification["chromatography"].value)


class MetaboBankTests(unittest.TestCase):
    ROW = {
        "Assay Name": "Pooled_Pos_DDA-r001_Pos",
        "Comment[sample_title]": "NIST SRM 1950 human plasma metabolites measured with Xevo G2 QTOF",
        "Parameter Value[Autosampler model]": "Waters Acquity Autosampler",
        "Parameter Value[Chromatography instrument]": "Waters Acquity UPLC system",
        "Parameter Value[Column model]": "Acquity UPLC Peptide BEH C18 (50 x 2.1 mm; 1.7 micrometer)",
        "Parameter Value[Column type]": "reverse phase",
        "Parameter Value[Instrument]": "Xevo G2 QTOF MS (Waters, Milford, MA, USA)",
        "Parameter Value[Ion source]": "ESI",
        "Parameter Value[Mass analyzer]": "QTOF",
        "Parameter Value[Scan polarity]": "Positive",
        "Parameter Value[Sectioning instrument]": "",
    }

    def test_the_mass_spectrometer_not_the_chromatograph(self) -> None:
        payload = metabobank_payload([self.ROW, dict(self.ROW, **{"Assay Name": "Pooled_Pos_DDA-r002_Pos"})])
        classification, unit_input, _ = run("metabobank", payload, "sdrf-1-00000000",
                                            stored={"instrument": "Waters Acquity UPLC system"})
        self.assertEqual("Xevo G2 QTOF MS (Waters, Milford, MA, USA)", classification["instrument"].value)
        self.assertEqual("QTOF-type", classification["instrument_class"].value)
        self.assertEqual(["Waters Acquity UPLC system"], unit_input.chromatographs)
        self.assertEqual("LC-MS", classification["separation"].value)
        self.assertEqual("Positive", classification["ion_mode"].value)
        # "SRM 1950" in the sample title is the material; the assay name says DDA.
        self.assertEqual(("DDA", "unit_text"), (classification["acquisition_mode"].value, classification["acquisition_mode"].level))

    def test_two_mass_spectrometers_in_one_unit_are_contested(self) -> None:
        other = dict(self.ROW, **{"Parameter Value[Instrument]": "Triple Quad 5500 (SCIEX)"})
        payload = metabobank_payload([self.ROW, other])
        classification, _, _ = run("metabobank", payload, "sdrf-1-00000000")
        self.assertEqual("contested", classification["instrument"].state)

    def test_msdial_abstract_does_not_set_dia_and_study_type_fills_untargeted(self) -> None:
        row = dict(self.ROW, **{"Assay Name": "Pooled_Pos-r001", "Comment[sample_title]": "plasma"})
        payload = metabobank_payload(
            [row],
            properties={
                "Comment[Experiment type]": ["data-dependent acquisition"],
                "Comment[Study type]": ["untargeted metabolite profiling"],
                "Comment[Submission type]": ["LC-MS"],
            },
            description="Mass Spectrometry-Data Independent Analysis software version 4 (MS-DIAL 4) with "
                        "ion mobility tandem mass spectrometry, run on a Xevo G2 QTOF.",
        )
        classification, _, _ = run("metabobank", payload, "sdrf-1-00000000")
        self.assertEqual(("DDA", "study_structured"), (classification["acquisition_mode"].value, classification["acquisition_mode"].level))
        self.assertEqual("true", classification["untargeted"].value)
        # The abstract's mention of ion mobility is not evidence about this unit.
        self.assertEqual(("Unknown", "unknown"), (classification["ion_mobility"].value, classification["ion_mobility"].state))

    def test_timstof_row_is_ion_mobility_and_ce_is_ce(self) -> None:
        row = dict(self.ROW, **{
            "Parameter Value[Instrument]": "hybrid trapped ion mobility-quadrupole time-of-flight mass spectrometer (timsTOF Pro)",
            "Parameter Value[Data acquisition method]": "PASEF",
        })
        classification, _, _ = run("metabobank", metabobank_payload([row]), "sdrf-1-00000000")
        self.assertEqual("Enabled", classification["ion_mobility"].value)
        self.assertEqual("DDA", classification["acquisition_mode"].value)
        ce = {key: value for key, value in self.ROW.items() if "Chromatography" not in key and "Column" not in key}
        ce["Parameter Value[CE instrument]"] = "Agilent 7100 capillary electrophoresis system"
        ce["Parameter Value[Column type]"] = "fused silica capillary"
        classification, _, _ = run("metabobank", metabobank_payload([ce]), "sdrf-1-00000000")
        self.assertEqual("CE-MS", classification["separation"].value)


class MbPostVocabularyTests(unittest.TestCase):
    def test_ic_and_scan(self) -> None:
        payload = mbpost_payload([{
            "methodType": "IC-MS", "chromatographyType": "IC_Anion exchage mode", "polarity": "Negative",
            "instrument": "Dionex ICS-5000+ system coupled with a Q Exactive Orbitrap MS system",
            "instrumentMode": "Scan", "ionization": "ESI",
        }], preset="Capillary IC-MS")
        classification, _, _ = run("mb_post", payload, "Capillary IC-MS")
        self.assertEqual("IC-MS", classification["separation"].value)
        self.assertEqual("Ion exchange", classification["chromatography"].value)
        self.assertEqual("FullScan", classification["acquisition_mode"].value)
        self.assertEqual("FT", classification["instrument_class"].value)

    def test_oad_file_names(self) -> None:
        payload = mbpost_payload([{"methodType": "LC-MS", "chromatographyType": "LC_Reversed phase",
                                   "polarity": "Positive", "instrumentMode": "DDA-high res.",
                                   "instrument": "LCMS-9030"}], preset="Lipidomics OAD")
        payload["analysis_units"][0]["sample_metadata"][0]["raw_file"] = "liver_OAD_pos_01.lcd"
        payload["repository_metadata"]["raw_file_details"]["liver_oad_pos_01.lcd"] = \
            payload["repository_metadata"]["raw_file_details"].pop("file_1.raw")
        classification, _, _ = run("mb_post", payload, "Lipidomics OAD")
        self.assertEqual(("OAD", "unit_text"), (classification["fragmentation"].value, classification["fragmentation"].level))
        self.assertEqual("QTOF-type", classification["instrument_class"].value)
        self.assertEqual("Lipidomics", classification["target_omics"].value)


class VocabularyTests(unittest.TestCase):
    def test_columns(self) -> None:
        self.assertEqual({"Reversed phase"}, chromatography_from_column("ACQUITY UPLC HSS T3 (1.8 um)"))
        self.assertEqual({"HILIC"}, chromatography_from_column("ACQUITY UPLC BEH Amide"))
        self.assertEqual({"HILIC"}, chromatography_from_column("SeQuant ZIC-pHILIC"))
        self.assertEqual({"Mixed mode"}, chromatography_from_column("GL-HilicAex (2.1x150 mm)"))
        self.assertEqual({"Not applicable"}, chromatography_from_column("DB-WAX 30 m"))
        self.assertEqual({"HILIC", "Reversed phase"}, chromatography_from_column("BEH C18 and BEH Amide"))
        self.assertEqual({"Mixed mode"}, chromatography_from_column("Intrada Amino Acid"))

    def test_instrument_classes(self) -> None:
        for name, expected in (
            ("Thermo Scientific Q Exactive Plus", "FT"), ("Orbitrap Exploris 480", "FT"),
            ("TripleTOF 6600", "QTOF-type"), ("Agilent 6546 Q-TOF", "QTOF-type"), ("LCMS-9030", "QTOF-type"),
            ("AB SCIEX QTRAP 5500", "QqQ"), ("LCMS-8060NX", "QqQ"), ("TSQ Endura", "QqQ"),
            ("Agilent 5975C MSD", "other"), ("LTQ", "ion trap"), ("hybrid triple quadrupole-linear ion trap", "QqQ"),
            ("Waters Acquity UPLC system", ""),
        ):
            with self.subTest(name=name):
                self.assertEqual(expected, instrument_class(name))

    def test_polarity_text(self) -> None:
        self.assertEqual(set(), ion_mode_in_text("Negative control samples", strict=False))
        self.assertEqual({"Negative"}, ion_mode_in_text("ESI(-)", strict=True))
        self.assertEqual(set(), ion_mode_in_text("ESI-MS analysis", strict=True))
        self.assertEqual({"Positive", "Negative"}, ion_mode_in_text("in positive and negative ion modes", strict=True))
        self.assertEqual(set(), ion_mode_in_text("a positive association", strict=True))
        self.assertEqual({"Switching"}, ion_mode_in_text("with polarity switching", strict=True))


class ReadOnlyReportTests(unittest.TestCase):
    def test_report_opens_read_only_and_writes_nothing(self) -> None:
        from msdial_repository_catalog.normalize import project_to_study
        from msdial_repository_catalog.storage import Catalog

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "catalog.sqlite"
            payload = workbench_payload(column_name="Waters ACQUITY UPLC HSS T3")
            payload["analysis_units"][0].update({
                "label": "MS", "separation": "GC-MS", "chromatography": "HILIC", "ion_mode": "Both",
                "acquisition_mode": "DDA", "ion_mobility": "Unknown", "instrument": "Thermo Orbitrap ID-X Tribrid",
                "target_omics": "Metabolomics", "untargeted": False,
            })
            with Catalog(database) as catalog:
                catalog.ingest_study(project_to_study(copy.deepcopy(payload), "test"))
            before = hashlib.sha256(database.read_bytes()).hexdigest()

            connection = open_read_only(database)
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("CREATE TABLE should_fail(x)")
            connection.close()

            result = build_report(database, root / "report")
            self.assertEqual(before, hashlib.sha256(database.read_bytes()).hexdigest())
            self.assertEqual(1, result["totals"]["units"])
            records = [json.loads(line) for line in (root / "report" / "units.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(1, len(records))
            record = records[0]
            self.assertEqual("GC-MS", record["legacy"]["separation"])
            self.assertEqual("LC-MS", record["classification"]["separation"]["value"])
            self.assertEqual("contested", record["classification"]["chromatography"]["state"])
            self.assertIsNone(record["pool"]["legacy"])
            self.assertIsNone(record["pool"]["new"])
            self.assertIn('disposition untargeted_unresolved',record['pool']['new_out_reasons'])
            self.assertEqual([{'code':'untargeted_unresolved','scope':'review'}],record['review_dispositions'])
            changes = (root / "report" / "pool_changes.tsv").read_text(encoding="utf-8").splitlines()
            self.assertEqual(1, len(changes))
            summary = json.loads((root / "report" / "summary.json").read_text(encoding="utf-8"))
            self.assertIn("D1 separation GC-MS -> LC-MS", summary["defect_classes"]["metabolomics_workbench"])


if __name__ == "__main__":
    unittest.main()
