import copy
import gzip
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from msdial_repository_catalog.manual_decisions import ManualDecisions
from msdial_repository_catalog.schema4_build import build_schema4
import test_schema4_build


class ManualDecisionTests(unittest.TestCase):
    def fixture(self, root):
        payload = test_schema4_build.workbench_payload(column_name='Synthetic HSS T3 column')
        with patch('test_schema4_build.workbench_payload', return_value=payload):
            source, store, legacy = test_schema4_build.Schema4BuildTests().fixture(root, [
                ('a.raw', 'ms_level:1'), ('b.raw', 'Sample source:dda'), ('c.raw', 'Sample source:dia')])
        baseline = root / 'baseline.sqlite'
        build_schema4(source, store, baseline, root / 'baseline-report')
        with sqlite3.connect(baseline) as c:
            targets = [r[0] for r in c.execute('SELECT unit_id FROM unit_projection ORDER BY unit_id')]
            parent = c.execute('SELECT canonical_unit_id FROM unit_alias WHERE old_unit_id=?', (legacy,)).fetchone()[0]
        c.close()
        document = b'Synthetic protocol: amide column for HILIC; T3 for reversed phase.'
        (root / 'protocol.txt').write_bytes(document)
        record = {
            'decision_id': 'synthetic-column-review', 'unit_ids': targets,
            'field': 'chromatography', 'value': 'HILIC', 'column': 'Synthetic amide column',
            'approval': {'author': 'Test reviewer', 'date': '2026-01-01'},
            'reason': 'Protocol separates the HILIC method from the RP template.',
            'source': {'document': 'protocol.txt', 'path': 'protocol.txt',
                       'sha256': hashlib.sha256(document).hexdigest(), 'locator': 'HILIC method',
                       'excerpt': document.decode() + ' Full provenance survives evidence text limits.' * 20}}
        path = root / 'decisions.json'
        path.write_text(json.dumps({'schema_version': 1, 'decisions': [record]}), encoding='utf-8')
        return source, store, parent, targets, record, path

    def write_record(self, path, record):
        path.write_text(json.dumps({'schema_version': 1, 'decisions': [record]}), encoding='utf-8')

    def test_all_explicit_split_units_decided_and_provenance_embedded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, store, parent, targets, record, path = self.fixture(root)
            before = source.read_bytes()
            self.assertEqual(sqlite_count(root/'baseline.sqlite',
                "SELECT COUNT(*) FROM unit_classification WHERE field='chromatography' AND state='contested'"), 3)
            result = build_schema4(source, store, root/'new.sqlite', root/'report', manual_decisions=path)
            self.assertEqual(result['manual_decisions']['unit_applications'], 3)
            self.assertEqual(result['manual_decisions']['input_sha256'], hashlib.sha256(path.read_bytes()).hexdigest())
            with sqlite3.connect(root/'new.sqlite') as c:
                rows = list(c.execute("SELECT value,level,state FROM unit_classification WHERE field='chromatography'"))
                self.assertEqual(rows, [('HILIC', 'manual', 'decided')] * 3)
                conflicts = [json.loads(r[0]) for r in c.execute(
                    "SELECT conflicts_json FROM unit_classification WHERE field='chromatography'")]
                self.assertTrue(all(any(v['value'] == 'Reversed phase' for v in group) for group in conflicts))
                self.assertEqual(c.execute("SELECT COUNT(*) FROM unit_disposition WHERE code='contested'").fetchone()[0], 0)
                self.assertEqual(c.execute('SELECT COUNT(*) FROM manual_decision_unit WHERE unit_id=?', (parent,)).fetchone()[0], 0)
                stored = json.loads(c.execute('SELECT record_json FROM manual_decision').fetchone()[0])
                self.assertNotIn('path', stored['source'])
                self.assertEqual(stored['source']['excerpt'], record['source']['excerpt'])
                self.assertEqual(stored['approval'], record['approval'])
                self.assertEqual(gzip.decompress(c.execute('SELECT payload FROM document_blob WHERE sha256=?',
                    (record['source']['sha256'],)).fetchone()[0]), (root/'protocol.txt').read_bytes())
                self.assertEqual(c.execute("SELECT COUNT(*) FROM unit_field_evidence WHERE field='chromatography' AND level!='manual'").fetchone()[0],
                                 sqlite_count(root/'baseline.sqlite', "SELECT COUNT(*) FROM unit_field_evidence WHERE field='chromatography'"))
                self.assertEqual(list(c.execute('PRAGMA foreign_key_check')), [])
                self.assertEqual(c.execute('SELECT COUNT(*) FROM class_proposal').fetchone()[0], 0)
            c.close()
            self.assertEqual(source.read_bytes(), before)

    def test_decision_does_not_spread_to_siblings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, store, _, targets, record, path = self.fixture(root)
            record['unit_ids'] = targets[:1]
            self.write_record(path, record)
            build_schema4(source, store, root/'new.sqlite', root/'report', manual_decisions=path)
            self.assertEqual(sqlite_count(root/'new.sqlite', "SELECT COUNT(*) FROM unit_classification WHERE level='manual'"), 1)

    def test_existing_conflicting_manual_override_is_not_discarded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, store, legacy = test_schema4_build.Schema4BuildTests().fixture(
                root, [('a.raw', 'Sample source:dda')])
            build_schema4(source, store, root/'baseline.sqlite', root/'base-report')
            with sqlite3.connect(root/'baseline.sqlite') as c:
                target = c.execute('SELECT unit_id FROM unit_projection').fetchone()[0]
            c.close()
            with sqlite3.connect(source) as c:
                c.execute('INSERT INTO manual_override(override_id,entity_type,entity_id,field_name,new_value_json,rationale,created_at) VALUES(?,?,?,?,?,?,?)',
                          ('review', 'analysis_unit', legacy, 'chromatography', '"Reversed phase"', 'Earlier review', 'now'))
            c.close()
            document = root/'protocol.txt'
            document.write_bytes(b'Synthetic amide protocol')
            path = root/'decisions.json'
            self.write_record(path, {'decision_id': 'review2', 'unit_ids': [target], 'field': 'chromatography',
                'value': 'HILIC', 'reason': 'Later source', 'approval': {'author': 'Reviewer', 'date': '2026-01-01'},
                'source': {'document': document.name, 'path': document.name,
                           'sha256': hashlib.sha256(document.read_bytes()).hexdigest(),
                           'locator': 'Method', 'excerpt': 'Amide'}})
            build_schema4(source, store, root/'new.sqlite', root/'report', manual_decisions=path)
            self.assertEqual(sqlite_count(root/'new.sqlite', "SELECT COUNT(*) FROM unit_classification WHERE field='chromatography' AND state='contested'"), 1)
            self.assertEqual(sqlite_count(root/'new.sqlite', "SELECT COUNT(*) FROM unit_field_evidence WHERE field='chromatography' AND level='manual'"), 2)

    def test_existing_output_is_never_replaced_with_decisions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, store, _, _, _, path = self.fixture(root)
            before = (root/'baseline.sqlite').read_bytes()
            with self.assertRaises(FileExistsError):
                build_schema4(source, store, root/'baseline.sqlite', root/'report', manual_decisions=path)
            self.assertEqual((root/'baseline.sqlite').read_bytes(), before)

    def test_parent_and_unknown_targets_refuse_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, store, parent, _, record, path = self.fixture(root)
            for index, target in enumerate((parent, '0'*20)):
                with self.subTest(target=target):
                    record['unit_ids'] = [target]
                    self.write_record(path, record)
                    output = root/f'new{index}.sqlite'
                    with self.assertRaisesRegex(ValueError, 'non-current or unknown'):
                        build_schema4(source, store, output, root/f'report{index}', manual_decisions=path)
                    self.assertFalse(output.exists())
                    self.assertFalse((store/'collection.lock').exists())

    def test_invalid_records_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            *_, record, path = self.fixture(root)
            mutations = [lambda r: r.update(field='Class', value='All'),
                         lambda r: r.update(value='guessed'),
                         lambda r: r.update(unit_ids=[]),
                         lambda r: r.update(unit_ids=['*']),
                         lambda r: r.update(unit_ids=r['unit_ids']*2),
                         lambda r: r.update(reason=''),
                         lambda r: r['approval'].update(author=''),
                         lambda r: r['approval'].update(date='not-a-date'),
                         lambda r: r['source'].update(sha256='a'*64),
                         lambda r: r['source'].update(path='../outside.txt'),
                         lambda r: r['source'].update(excerpt=''),
                         lambda r: r.update(class_approval=True)]
            for index, mutate in enumerate(mutations):
                with self.subTest(index=index):
                    invalid = copy.deepcopy(record)
                    mutate(invalid)
                    self.write_record(path, invalid)
                    with self.assertRaises(ValueError):
                        ManualDecisions(path)

    def test_duplicate_decisions_and_assignments_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            *_, record, path = self.fixture(root)
            for identifier in (record['decision_id'], 'another-review'):
                other = {**record, 'decision_id': identifier}
                path.write_text(json.dumps({'schema_version': 1, 'decisions': [record, other]}), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'Duplicate'):
                    ManualDecisions(path)

    def test_identical_input_rebuild_is_deterministic(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, store, _, _, _, path = self.fixture(root)
            snapshots = []
            for i in range(2):
                output = root/f'new{i}.sqlite'
                build_schema4(source, store, output, root/f'report{i}', manual_decisions=path)
                with sqlite3.connect(output) as c:
                    snapshots.append([list(c.execute(f'SELECT * FROM {t} ORDER BY 1,2')) for t in (
                        'manual_decision', 'manual_decision_unit', 'unit_field_evidence', 'unit_projection', 'unit_disposition')])
                c.close()
            self.assertEqual(*snapshots)

    def test_cli_forwards_decisions(self):
        from msdial_repository_catalog.cli import main
        with patch('msdial_repository_catalog.schema4_build.build_schema4', return_value={}) as build:
            self.assertEqual(main(['--database', 'old.sqlite', 'build-schema4', 'new.sqlite',
                                   '--source-store', 'sources', '--report-directory', 'report',
                                   '--manual-decisions', 'decisions.json']), 0)
        self.assertEqual(build.call_args.kwargs['manual_decisions'], 'decisions.json')

    def test_snapshot_rebuild_changes_only_reviewed_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, _, _, targets, _, path = self.fixture(root)
            source = root/'baseline.sqlite'
            before = source.read_bytes()
            result = build_schema4(source, None, root/'new.sqlite', root/'report',
                                   manual_decisions=path, manual_decisions_only=True)
            self.assertFalse(result['projection']['unrelated_fields_reclassified'])
            self.assertEqual(result['manual_decisions']['unit_applications'], 3)
            a, b = sqlite3.connect(source), sqlite3.connect(root/'new.sqlite')
            self.addCleanup(a.close)
            self.addCleanup(b.close)
            for table in ('unit_alias', 'proposal_alias', 'class_proposal', 'class_assignment',
                          'analysis_run', 'sample', 'manual_override', 'source_document'):
                self.assertEqual(list(a.execute(f'SELECT * FROM {table} ORDER BY 1')),
                                 list(b.execute(f'SELECT * FROM {table} ORDER BY 1')), table)
            for row in a.execute('SELECT * FROM source_blob'):
                self.assertEqual(row, b.execute('SELECT * FROM source_blob WHERE source_hash=?', (row[0],)).fetchone())
            for unit in targets:
                for field in ('instrument', 'acquisition_mode', 'ion_mode', 'untargeted'):
                    args = (unit, field)
                    sql = 'SELECT * FROM unit_classification WHERE unit_id=? AND field=?'
                    self.assertEqual(a.execute(sql, args).fetchone(), b.execute(sql, args).fetchone())
            self.assertEqual(sqlite_count(root/'new.sqlite', "SELECT COUNT(*) FROM unit_classification WHERE field='chromatography' AND state='decided' AND level='manual'"), 3)
            a.close()
            b.close()
            self.assertEqual(before, source.read_bytes())

    def test_snapshot_preserves_other_contested_fields_and_class_gates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, _, _, targets, _, path = self.fixture(root)
            source = root/'baseline.sqlite'
            with sqlite3.connect(source) as c:
                c.execute("UPDATE unit_classification SET state='contested' WHERE unit_id=? AND field='ion_mode'", (targets[0],))
                c.execute('INSERT OR REPLACE INTO unit_disposition VALUES(?,?,?,?)',
                          (targets[0], 'scope_changed_after_member_reconciliation', 'review', '{"class_decision_required":true}'))
            c.close()
            build_schema4(source, None, root/'new.sqlite', root/'report', manual_decisions=path, manual_decisions_only=True)
            with sqlite3.connect(root/'new.sqlite') as c:
                detail = c.execute("SELECT details_json FROM unit_disposition WHERE unit_id=? AND code='contested'", (targets[0],)).fetchone()[0]
                self.assertEqual(json.loads(detail)['fields'], ['ion_mode'])
                self.assertIsNotNone(c.execute("SELECT 1 FROM unit_disposition WHERE unit_id=? AND code='scope_changed_after_member_reconciliation'", (targets[0],)).fetchone())
            c.close()

    def test_snapshot_refuses_schema3_unrelated_fields_and_missing_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, _, parent, _, record, path = self.fixture(root)
            with self.assertRaisesRegex(ValueError, 'requires schema 4'):
                build_schema4(source, None, root/'wrong-schema.sqlite', root/'report1', manual_decisions=path, manual_decisions_only=True)
            record.pop('column')
            record.update(field='ion_mode', value='Positive')
            self.write_record(path, record)
            with self.assertRaisesRegex(ValueError, 'chromatography only'):
                build_schema4(root/'baseline.sqlite', None, root/'wrong-field.sqlite', root/'report2', manual_decisions=path, manual_decisions_only=True)
            record.update(field='chromatography', value='HILIC', unit_ids=[parent])
            self.write_record(path, record)
            with self.assertRaisesRegex(ValueError, 'non-current or unknown'):
                build_schema4(root/'baseline.sqlite', None, root/'wrong-target.sqlite', root/'report3', manual_decisions=path, manual_decisions_only=True)
            self.assertTrue(all(not (root/name).exists() for name in ('wrong-schema.sqlite', 'wrong-field.sqlite', 'wrong-target.sqlite')))

    def test_snapshot_mode_cli_needs_no_external_store(self):
        from msdial_repository_catalog.cli import main
        with patch('msdial_repository_catalog.schema4_build.build_schema4', return_value={}) as build:
            self.assertEqual(main(['--database', 'frozen.sqlite', 'build-schema4', 'new.sqlite',
                                   '--report-directory', 'report', '--manual-decisions', 'decisions.json',
                                   '--manual-decisions-only']), 0)
        self.assertIsNone(build.call_args.args[1])
        self.assertTrue(build.call_args.kwargs['manual_decisions_only'])


def sqlite_count(path, sql):
    with sqlite3.connect(path) as c:
        result = c.execute(sql).fetchone()[0]
    c.close()
    return result
