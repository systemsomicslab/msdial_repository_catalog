import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from msdial_repository_catalog.schema4_build import EmbeddedSourceStore, build_schema4, read_projected_unit, validate_references
from msdial_repository_catalog.stored_sources import SourceStore, source_url
from msdial_repository_catalog.unit_identity import resolve_unit_id
from test_classification import workbench_payload
from test_stored_sources import Response


class Schema4BuildTests(unittest.TestCase):
    def fixture(self, root, factors):
        from msdial_repository_catalog.normalize import project_to_study
        from msdial_repository_catalog.storage import Catalog

        source = root/'old.sqlite'
        payload = workbench_payload()
        payload['analysis_units'][0].update({'label': 'MS', 'separation': 'LC-MS', 'ion_mode': 'Positive',
            'acquisition_mode': 'Unknown', 'instrument': 'Orbitrap',
            'sample_metadata': [{'sample_id': name, 'raw_file': name, 'values': {'Group': 'A'}} for name, _ in factors]})
        study = project_to_study(payload, 'test')
        with Catalog(source) as catalog:
            catalog.ingest_study(study)
        text = '#METABOLOMICS WORKBENCH STUDY_ID:ST000001 ANALYSIS_ID:AN007548\n'
        text += '\n'.join(f'SUBJECT_SAMPLE_FACTORS\tsubject\t{name}\t{value}\t' for name,value in factors)
        store = root/'sources'
        s = SourceStore(store)
        with s.collection_lock(), patch('msdial_repository_catalog.stored_sources._open_metadata', return_value=Response(source_url('mwtab', 'AN007548'), text)):
            s.fetch('mwtab', 'AN007548')
        return source, store, study.analysis_units[0].unit_id

    def test_new_file_split_classification_and_alias_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, store, legacy = self.fixture(root, [('a.raw', 'ms_level:1'), ('b.raw', 'Sample source:dda'),
                                                       ('c.raw', 'Sample source:dia')])
            before = source.read_bytes()
            refs = root/'dependent.json'
            refs.write_text(json.dumps([legacy]), encoding='utf-8')
            ledger = root/'ledger.sqlite'
            with sqlite3.connect(ledger) as connection:
                connection.execute('CREATE TABLE unit(catalog_unit_id TEXT)')
                connection.execute('INSERT INTO unit VALUES(?)', (legacy,))
            connection.close()
            result = build_schema4(source, store, root/'schema4.sqlite', root/'report', dependent_lists=[refs], ledgers=[ledger])
            self.assertTrue(result['published'])
            self.assertFalse(result['cutover_performed'])
            self.assertEqual(result['references']['unresolved'], [])
            self.assertEqual(result['sources']['documents'], 1)
            c = sqlite3.connect(root/'schema4.sqlite')
            c.row_factory = sqlite3.Row
            self.assertEqual(c.execute('SELECT MAX(version) FROM schema_info').fetchone()[0], 4)
            parent = resolve_unit_id(c, legacy)
            children = [r[0] for r in c.execute('SELECT child_unit_id FROM unit_lineage WHERE parent_unit_id=?', (parent,))]
            self.assertEqual(len(children), 3)
            values = {read_projected_unit(c, child)['classification']['acquisition_mode']['value'] for child in children}
            self.assertEqual(values, {'FullScan', 'DDA', 'DIA'})
            self.assertEqual(c.execute('SELECT COUNT(*) FROM unit_classification').fetchone()[0], 30)
            embedded = EmbeddedSourceStore(c).read('mwtab', 'AN007548')
            self.assertIn('ms_level:1', embedded['text'])
            self.assertEqual(embedded['sha256'], SourceStore(store).read('mwtab', 'AN007548')['sha256'])
            self.assertEqual(list(c.execute('PRAGMA foreign_key_check')), [])
            self.assertTrue(c.execute('SELECT 1 FROM unit_disposition WHERE unit_id=? AND code=?', (parent,'superseded_by_subunits')).fetchone())
            c.close()
            self.assertEqual(before, source.read_bytes())

    def test_existing_output_and_source_path_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, store, _ = self.fixture(root, [('a.raw', 'Sample source:dda')])
            before = source.read_bytes()
            with self.assertRaises(FileExistsError):
                build_schema4(source, store, source, root/'report')
            self.assertEqual(before, source.read_bytes())

    def test_unresolved_dependent_refuses_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, store, _ = self.fixture(root, [('a.raw', 'Sample source:dda')])
            refs = root/'refs.json'
            refs.write_text(json.dumps(['0'*20]), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'validation failed'):
                build_schema4(source, store, root/'new.sqlite', root/'report', dependent_lists=[refs])
            self.assertFalse((root/'new.sqlite').exists())
            self.assertFalse((store/'collection.lock').exists())
            validation = json.loads((root/'report/validation.json').read_text())
            self.assertEqual(validation['references']['unresolved'], ['0'*20])

    def test_manual_override_is_evidence_and_changes_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, store, legacy = self.fixture(root, [('a.raw', 'Sample source:dda')])
            with sqlite3.connect(source) as c:
                c.execute("INSERT INTO manual_override(override_id,entity_type,entity_id,field_name,new_value_json,rationale,created_at) VALUES(?,?,?,?,?,?,?)",
                    ('review1','analysis_unit',legacy,'untargeted','true','Author reviewed','now'))
            c.close()
            build_schema4(source, store, root/'new.sqlite', root/'report')
            c = sqlite3.connect(root/'new.sqlite')
            c.row_factory = sqlite3.Row
            projected = read_projected_unit(c, legacy)
            self.assertTrue(projected['untargeted'])
            self.assertEqual(projected['classification']['untargeted']['level'], 'manual')
            c.close()


if __name__ == '__main__':
    unittest.main()
