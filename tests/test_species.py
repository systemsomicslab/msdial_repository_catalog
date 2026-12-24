"""The species of a sample is an organism, and it reaches the samples that only the study names it for.

ISA calls the tissue "Organism part" and asks for an organism of blanks and standards too, so tissues and
"blank" were stored as species. Metabolomics Workbench names the species once, in the study summary, which
was stored and not read: 116 of 7,387 units had a species. The values below are from the stored records.
"""

from __future__ import annotations

import unittest

from msdial_repository_catalog.context import context_category
from msdial_repository_catalog.models import AnalysisUnit
from msdial_repository_catalog.normalize import project_to_study


def read(samples: list[tuple[str, dict]], repository: str = "metabolomics_workbench", **metadata: object) -> AnalysisUnit:
    return project_to_study({
        "repository": repository,
        "accession": "TEST1",
        "public_url": "https://example.org/TEST1",
        "repository_metadata": metadata,
        "analysis_units": [{
            "source_subrecord_id": "AN1",
            "sample_metadata": [{"sample_id": name, "values": values} for name, values in samples],
        }],
    }).analysis_units[0]


def values(record: object, category: str) -> list[str]:
    return [item.value for item in record.contexts if item.category == category]


class FieldTest(unittest.TestCase):
    def test_the_part_of_an_organism_is_a_tissue(self) -> None:
        for name in ("Characteristics[Organism part]", "Organism part", "Factor Value[Plant part]", "Brain region", "Body site"):
            self.assertEqual("organ", context_category(name), name)

    def test_an_organism_field_is_still_a_species(self) -> None:
        for name in ("Characteristics[Organism]", "sample / Species", "Broad taxon", "Factor Value[Bacteria Species]"):
            self.assertEqual("species", context_category(name), name)

    def test_neighbouring_names_are_left_alone(self) -> None:
        for name, category in (("Cell line", "cell_type"), ("Region", ""), ("Strain", "genotype"), ("Microorganism", "")):
            self.assertEqual(category, context_category(name), name)

    def test_a_blank_is_a_role_and_not_an_organism(self) -> None:
        names = ("blank", "reference compound", "Pooled Sample", "QC_MIX", "Growth Medium", "Solvent Blank", "STD")
        for name in names:
            sample = read([("s1", {"Characteristics[Organism]": name})], "metabolights").samples[0]
            self.assertEqual(([], [name]), (values(sample, "species"), values(sample, "sample_role")), name)
            self.assertEqual({"Characteristics[Organism]": name}, sample.attributes)

    def test_a_value_that_states_nothing_is_neither(self) -> None:
        for name in ("NA", "-", "None", "not applicable", "unidentified"):
            sample = read([("s1", {"Species": name})]).samples[0]
            self.assertEqual([], sample.contexts, name)

    def test_the_words_of_the_source_stay(self) -> None:
        for name in ("Plantago media", "sea water", "Escherichia coli BL21(DE3)", "microbial community"):
            sample = read([("s1", {"Organism": name})]).samples[0]
            self.assertEqual([name], values(sample, "species"))


class StudySpeciesTest(unittest.TestCase):
    def test_one_species_is_the_species_of_every_biological_sample(self) -> None:
        unit = read(
            [("L1", {"Diet": "standard diet"}), ("L2", {"Treatment": "Control"}), ("L3", {"Sample source": "Media"})],
            summary=[{"species": "Mus musculus"}],
        )
        for sample in unit.samples:
            self.assertEqual(["Mus musculus"], values(sample, "species"), sample.sample_id)
            self.assertNotIn("Mus musculus", sample.attributes.values())
        evidence = unit.samples[0].contexts[-1].evidence
        self.assertEqual(
            ("https://example.org/TEST1", "study summary: species", "Mus musculus", "study-species"),
            (evidence.source, evidence.source_field, evidence.source_value, evidence.method),
        )
        self.assertEqual(["Mus musculus"], values(unit, "species"))

    def test_a_blank_pool_or_reference_has_none(self) -> None:
        unit = read(
            [
                ("a", {"Sample source": "_BLANK_"}), ("b", {"Group": "QC-Pooled"}), ("c", {"Sample source": "Solvent"}),
                ("d", {"Sample Type": "NIST"}), ("Total_Pool_03", {}), ("Std_5", {}), ("e", {"Tissue": "Standard Curve"}),
                ("MtdBlank001_liver001.d", {}), ("190730_K1-MBlk_0", {}), ("171009_MediaBlk_002_1", {}), ("PoolQC001_x", {}),
                ("nist2_1", {}), ("NIST1958-10_dSPE_1", {}), ("20210223_003_SRM1950-pos", {}), ("f", {"Phenotype": "NIST"}),
                ("p180 Cal1", {}), ("cal 7_3_neg", {}), ("Cal_Curve_L1_rA", {}), ("g", {"Factor": "Calibration Level-3"}),
                ("STD002 (0.5 uM)", {}), ("Batch1_std10", {}), ("Standard_12C_DnCl_1", {}), ("ISTD-D-01", {}), ("Qstd_1_SZ_09", {}),
                ("h", {"Study type": "HHEAR reference material"}), ("i", {"Sample source": "No cells media_Glucose"}),
                ("j", {"Factor": "conditioning.meoh"}),
            ],
            summary=[{"species": "Homo sapiens"}],
        )
        self.assertEqual([], [sample.sample_id for sample in unit.samples if values(sample, "species")])

    def test_a_cell_line_strain_diet_or_place_is_no_reference(self) -> None:
        unit = read(
            [
                ("CAL120_BREAST", {}), ("CAL12T_LUNG", {}), ("a", {"Sample source": "CAL-27 cells"}), ("78_Nistri (India)", {}),
                ("b", {"Genotype": "C57BLKS/J"}), ("c", {"Tissue": "liver", "Diet": "Standard"}), ("Std_diet_4", {}),
                ("d", {"Treatment": "untreated + std. diet"}), ("e", {"Group": "normal weight reference group"}),
                ("f", {"Treatment": "oral administration"}), ("g", {"Treatment": "Without bacteria"}),
            ],
            summary=[{"species": "Homo sapiens"}],
        )
        self.assertEqual([], [sample.sample_id for sample in unit.samples if not values(sample, "species")])

    def test_several_species_are_kept_on_the_unit_and_not_divided(self) -> None:
        unit = read(
            [("a", {"Species": "Human"}), ("b", {"Tissue": "liver"}), ("c", {"Host": "Mus musculus"})],
            summary=[{"species": "Homo sapiens;Mus musculus"}],
        )
        self.assertEqual([["Human"], [], ["Mus musculus"]], [values(sample, "species") for sample in unit.samples])
        self.assertEqual("Host", unit.samples[2].contexts[0].evidence.source_field)
        self.assertEqual(["Homo sapiens", "Mus musculus"], values(unit, "species"))

    def test_a_samples_own_word_on_its_species_is_not_overwritten(self) -> None:
        for own in ("blank", "Media", "medium", "None", "-", "NA"):
            unit = read(
                [("a", {"Species": "Mus musculus"}), ("b", {"Species": own}), ("c", {"Species": ""}), ("d", {})],
                summary=[{"species": "Mus musculus"}],
            )
            mouse = ["Mus musculus"]
            self.assertEqual([mouse, [], mouse, mouse], [values(sample, "species") for sample in unit.samples], own)

    def test_a_study_whose_samples_name_another_species_has_several(self) -> None:
        unit = read(
            [("a", {"Species": "Rat"}), ("b", {}), ("c", {"Host": "Mus musculus"})], summary=[{"species": "Mus musculus"}]
        )
        self.assertEqual([["Rat"], [], ["Mus musculus"]], [values(sample, "species") for sample in unit.samples])
        self.assertEqual(["Mus musculus"], values(unit, "species"))

    def test_how_a_list_is_read(self) -> None:
        for text, names, given in (
            ("Homo sapiens + Leishmania donovani", ["Homo sapiens", "Leishmania donovani"], []),
            ("Human (Homo sapiens), Mouse (Mus musculus)", ["Human (Homo sapiens)", "Mouse (Mus musculus)"], []),
            ("Homo sapiens, others", ["Homo sapiens"], []),
            ("BALB/C nude mice", ["BALB/C nude mice"], ["BALB/C nude mice"]),
            ("Bacteroides (B.fragilis and B.ovatus)",) + (["Bacteroides (B.fragilis and B.ovatus)"],) * 2,
            ("Mixed", [], []), ("Chemical Standards", [], []), ("", [], []),
        ):
            unit = read([("a", {"Tissue": "liver"})], summary=[{"species": text}])
            self.assertEqual((names, given), (values(unit, "species"), values(unit.samples[0], "species")), text)


class TaxonomyIdTest(unittest.TestCase):
    def ids(self, repository: str, field: str, names: list[str], **metadata: object) -> list[str]:
        unit = read([(name, {field: name}) for name in names], repository, **metadata)
        return [item.ontology_id for sample in unit.samples for item in sample.contexts]

    def test_metabolights(self) -> None:
        obo, bioportal = "http://purl.obolibrary.org/obo/NCBITaxon_", "http://purl.bioontology.org/ontology/NCBITAXON/"
        rows = [
            ("Homo sapiens", obo + "9606"), ("Homo sapiens", bioportal + "9606"),
            ("Mus musculus", obo + "10090"), ("Mus musculus", obo + "10091"), ("sea water", obo[:-10] + "ENVO_00002149"),
        ]
        table = "Source Name\tCharacteristics[Organism]\tTerm Source REF\tTerm Accession Number\n" + "".join(
            f'"s"\t"{name}"\t"NCBITAXON"\t"{accession}"\n' for name, accession in rows
        )
        self.assertEqual(["NCBITaxon:9606", "", ""], self.ids(
            "metabolights", "Characteristics[Organism]", ["Homo sapiens", "Mus musculus", "sea water"], study_table=table
        ))

    def test_an_id_is_one_id_for_one_name_and_not_another_species(self) -> None:
        obo, bioportal = "http://purl.obolibrary.org/obo/NCBITaxon_", "http://purl.bioontology.org/ontology/NCBITAXON/"
        for name, accession, expected in (
            ("Pseudomonas aeruginosa;Staphylococcus aureus", f"{bioportal}287;{bioportal}1280", ""),  # MTBLS2105
            ("Lactococcus lactisAcetobacter fabarum", f"{bioportal}1358{obo}483199", ""),  # MTBLS1823
            ("Pseudomonas syringae; Dioszegia hungarica", obo + "317", ""),  # MTBLS12281
            ("Homo sapiens", obo + "10090", ""), ("Homo sapiens", obo + "9615", ""),  # MTBLS1259, MTBLS1755
            ("Staphylococcus aureus", bioportal + "1280", "NCBITaxon:1280"), ("Solanum lycopersicum", "4081", "NCBITaxon:4081"),
        ):
            table = f"Characteristics[Organism]\tTerm Source REF\tTerm Accession Number\n{name}\tNCBITAXON\t{accession}\n"
            self.assertEqual(
                [expected], self.ids("metabolights", "Characteristics[Organism]", [name], study_table=table), accession
            )

    def test_metabobank(self) -> None:
        row = {"Characteristics[organism]": "Oryza sativa", "Characteristics[taxonomy_id]": "4530"}
        self.assertEqual(["NCBITaxon:4530"], self.ids(
            "metabobank", "Characteristics[organism]", ["Oryza sativa"], sdrf_rows=[row]
        ))

    def test_mb_post(self) -> None:
        species = {"key": "species", "value": "Homo sapiens (Human)", "ontologyValue": "NCBITaxon:9606"}
        self.assertEqual(["NCBITaxon:9606"], self.ids(
            "mb_post", "sample / Species", ["Homo sapiens (Human)"],
            raw_file_details={"a.raw": {"presets": [{"category": "sample", "presets": [species]}]}},
        ))


if __name__ == "__main__":
    unittest.main()
