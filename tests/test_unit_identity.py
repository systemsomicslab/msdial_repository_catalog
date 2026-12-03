import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from msdial_repository_catalog.unit_identity import canonical_unit_id, identity_input, migrate_identity, resolve_unit_id


class IdentityTests(unittest.TestCase):
    def test_inference_does_not_change_id(self):
        for repo, source in (("metabolomics_workbench", "AN000001"), ("metabolights", "a_assay.txt"),
                             ("metabobank", "old-signature-1"), ("mb_post", "old-preset")):
            unit = {"source_subrecord_id": source, "sample_metadata": [{"raw_file": "a.raw"}]}
            first = canonical_unit_id(repo, "accession", unit)
            unit.update({"acquisition_mode": "DIA", "separation": "CE-MS", "ion_mode": "Negative",
                         "instrument": "another instrument", "target_omics": "Lipidomics"})
            self.assertEqual(first, canonical_unit_id(repo, "accession", unit))

    def test_member_order_and_duplicate_entries_do_not_change_id(self):
        unit = {"source_subrecord_id": "old", "sample_metadata": [{"raw_file": "b.raw"}, {"raw_file": "a.raw"}]}
        first = canonical_unit_id("mb_post", "MPST999999", unit)
        unit["sample_metadata"].reverse()
        unit["sample_metadata"].append({"raw_file": "a.raw"})
        self.assertEqual(first, canonical_unit_id("mb_post", "MPST999999", unit))
        unit["sample_metadata"].append({"raw_file": "c.raw"})
        self.assertNotEqual(first, canonical_unit_id("mb_post", "MPST999999", unit))

    def test_analysis_and_assay_scopes_are_distinct(self):
        unit = {"source_subrecord_id": "AN000001"}
        self.assertNotEqual(canonical_unit_id("metabolomics_workbench", "ST000001", unit),
                            canonical_unit_id("metabolomics_workbench", "ST000002", unit))

    def test_child_id_uses_member_scope_not_acquisition_label(self):
        unit = {"source_subrecord_id": "AN000001#members:any", "parent_source_subrecord_id": "AN000001",
                "sample_metadata": [{"raw_file": "a.raw"}]}
        child = canonical_unit_id("metabolomics_workbench", "ST000001", unit)
        self.assertNotEqual(child, canonical_unit_id("metabolomics_workbench", "ST000001", unit, parent=True))
        self.assertIn("members", identity_input("metabolomics_workbench", "ST000001", unit))

    def test_copy_migration_preserves_assignments_runs_ratifications_and_override(self):
        from msdial_repository_catalog.normalize import project_to_study
        from msdial_repository_catalog.storage import Catalog
        from msdial_repository_catalog.class_proposal import field_based_proposal

        with tempfile.TemporaryDirectory() as directory:
            old_path = Path(directory) / "old.sqlite"
            new_path = Path(directory) / "new.sqlite"
            unit = {"source_subrecord_id": "AN000001", "separation": "LC-MS", "acquisition_mode": "DDA",
                    "ion_mode": "Positive", "instrument": "instrument1",
                    "sample_metadata": [{"sample_id": "S1", "raw_file": "a.raw", "values": {"Group": "A"}}]}
            payload = {"repository": "metabolomics_workbench", "accession": "ST000001",
                       "analysis_units": [unit, {**copy.deepcopy(unit), "instrument": "instrument2"}]}
            study = project_to_study(payload, "test")
            with Catalog(old_path) as catalog:
                catalog.ingest_study(study)
                for n, record in enumerate(study.analysis_units):
                    proposal = field_based_proposal(catalog.get_unit(record.unit_id), f"purpose{n}", ["Group"])
                    catalog.save_class_proposal(proposal)
                    catalog.connection.execute("UPDATE class_proposal SET ratification_json=? WHERE proposal_id=?",
                        (json.dumps({"proposal_id": proposal.proposal_id, "manifest_digest": "sha256:" + "a"*64}), proposal.proposal_id))
                    catalog.connection.execute("INSERT INTO analysis_run(run_id,unit_id,class_proposal_id,msdial_version,catalog_schema_version,parameter_hash) VALUES(?,?,?,?,?,?)",
                        (f"run{n}", record.unit_id, proposal.proposal_id, "test", 3, "hash"))
                catalog.connection.execute("INSERT INTO manual_override(override_id,entity_type,entity_id,field_name,new_value_json,rationale,created_at) VALUES(?,?,?,?,?,?,?)",
                    ("override", "analysis_unit", study.analysis_units[0].unit_id, "untargeted", "true", "review", "now"))
                catalog.connection.commit()
                new = sqlite3.connect(new_path)
                catalog.connection.backup(new)
                new.close()
            before = old_path.read_bytes()
            new = sqlite3.connect(new_path)
            summary = migrate_identity(new)
            self.assertEqual((2, 1, 2), (summary["legacy_units"], summary["canonical_units"], summary["proposals"]))
            canonical = resolve_unit_id(new, study.analysis_units[0].unit_id)
            self.assertEqual(canonical, resolve_unit_id(new, study.analysis_units[1].unit_id))
            self.assertEqual(canonical, resolve_unit_id(new, canonical))
            self.assertEqual(new.execute("SELECT entity_id FROM manual_override").fetchone()[0], canonical)
            self.assertEqual(new.execute("SELECT COUNT(*) FROM analysis_run").fetchone()[0], 2)
            self.assertEqual(new.execute("SELECT COUNT(*) FROM class_assignment").fetchone()[0], 2)
            self.assertEqual(new.execute("SELECT COUNT(*) FROM sample").fetchone()[0], 1)
            for row in new.execute("SELECT * FROM class_proposal"):
                original_id = json.loads(row["ratification_json"])["proposal_id"]
                alias = new.execute("SELECT * FROM proposal_alias WHERE old_proposal_id=?", (original_id,)).fetchone()
                self.assertEqual(alias["canonical_proposal_id"], row["proposal_id"])
                self.assertNotEqual(alias["old_class_digest"], alias["new_class_digest"])
                self.assertEqual(json.loads(alias["original_member_set_json"]), ["a.raw"])
            self.assertEqual(list(new.execute("PRAGMA foreign_key_check")), [])
            new.close()
            self.assertEqual(before, old_path.read_bytes())

    def test_read_only_source_is_refused(self):
        connection = sqlite3.connect(":memory:")
        connection.execute("PRAGMA query_only=ON")
        with self.assertRaisesRegex(ValueError, "NEW copy"):
            migrate_identity(connection)
        connection.close()


if __name__ == "__main__":
    unittest.main()
