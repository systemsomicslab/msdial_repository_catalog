import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from msdial_repository_catalog.classification.engine import classify
from msdial_repository_catalog.classification.evidence import Evidence, resolve
from msdial_repository_catalog.classification.report import new_pool
from msdial_repository_catalog.raw_headers import HeaderStore, collect_headers, header_fields, observation_evidence


def fact(value, confidence=1, source='SpectrumHeader'):
    return {'value': value, 'confidence': confidence, 'source': source}


def record(path, method='DDA', confidence=.8):
    return {'source': {'filePath': str(path), 'readerVersion': 'fixture-1'},
            'acquisition': {'method': fact(method, confidence), 'polarity': fact('Positive'),
                'separation': fact('LiquidChromatography', .8, 'Derived'),
                'hasIonMobility': fact(False), 'hasMs1': fact(True), 'hasMs2': fact(method != 'FullScan'),
                'msLevels': [1, 2] if method != 'FullScan' else [1]},
            'instrument': {'model': fact('Q Exactive Orbitrap'), 'serialNumber': fact('instrument-1')}}


class RawHeaderTests(unittest.TestCase):
    def test_weak_header_cannot_decide_and_conflict_is_review(self):
        weak = Evidence('acquisition_mode', 'raw_header', 'file', 'method', 'DDA', 'DDA', 'test',
                        confidence=.75, decisive=False)
        self.assertEqual(resolve('acquisition_mode', [weak]).state, 'unknown')
        other = Evidence('acquisition_mode', 'unit_structured', 'assay', 'mode', 'DIA', 'DIA', 'test')
        self.assertEqual(resolve('acquisition_mode', [weak, other]).state, 'contested')
        same = Evidence('acquisition_mode', 'unit_structured', 'assay', 'mode', 'DDA', 'DDA', 'test')
        self.assertEqual(resolve('acquisition_mode', [weak, same]).level, 'unit_structured')
        for confidence in (.65, .75, .3):
            row = {'observation_id': 'x', 'fields_json': json.dumps(header_fields(record('x', 'PRM', confidence)))}
            self.assertFalse(next(e for e in observation_evidence(row) if e.field == 'acquisition_mode').decisive)

    def test_observed_switching_is_not_excluded_and_derived_lc_does_not_override_ce(self):
        raw = record('x')
        raw['acquisition']['polarity'] = fact('PolaritySwitching')
        evidence = observation_evidence({'observation_id': 'x', 'fields_json': json.dumps(header_fields(raw))})
        evidence.append(Evidence('separation', 'unit_structured', 'assay', 'separation', 'CE-MS', 'CE-MS', 'test'))
        result = classify(evidence)
        self.assertEqual(result['ion_mode'].value, 'Switching')
        # The default LC guess is low-confidence and raises review instead of replacing CE evidence.
        self.assertNotEqual(result['separation'].value, 'LC-MS')
        result = classify([e for e in evidence if e.field != 'separation'] + [
            Evidence('separation', 'unit_structured', 'assay', 'separation', 'LC-MS', 'LC-MS', 'test')])
        self.assertEqual(new_pool(result)[0], 'declared')
        result = classify([e for e in evidence if e.field != 'separation'] + [
            Evidence('separation', 'unit_structured', 'assay', 'separation', 'LC-MS', 'LC-MS', 'test'),
            Evidence('ion_mode','raw_header','second-file','polarity','Positive','Positive','test')])
        self.assertEqual(result['ion_mode'].value,'Switching')
        self.assertEqual(new_pool(result)[0],'declared')

    def test_study_only_targeted_hr_goes_to_low_priority_but_unit_targeted_does_not(self):
        base = [Evidence(field, 'unit_structured', 'assay', field, value, value, 'test') for field,value in
                [('separation','LC-MS'),('instrument_class','FT'),('ion_mode','Positive')]]
        study = Evidence('untargeted','study_text','study','text','targeted','false','test')
        self.assertEqual(new_pool(classify(base+[study]))[0], 'header_pending_low_priority')
        unit = Evidence('untargeted','unit_text','assay','text','targeted','false','test')
        self.assertIsNone(new_pool(classify(base+[unit]))[0])
        dda=Evidence('acquisition_mode','raw_header','file','method','DDA','DDA','test')
        self.assertEqual(classify(base+[unit,dda])['untargeted'].value,'false')
        self.assertIsNone(new_pool(classify(base+[unit,dda]))[0])
        fullscan=Evidence('acquisition_mode','raw_header','file','method','FullScan','FullScan','test')
        self.assertEqual(classify(base+[fullscan])['untargeted'].state,'unknown')

    def fixture(self, root):
        workspace = root/'analysis'/'metabolomics_workbench'/'ST000001'/'unit'
        provenance = workspace/'provenance'
        provenance.mkdir(parents=True)
        files = [workspace/'raw'/'data'/name for name in ('a.raw','foreign.raw')]
        preflight = provenance/'raw-metadata-preflight.json'
        preflight.write_text(json.dumps([record(files[0]),record(files[1], 'FullScan')]), encoding='utf-8')
        manifest = {'project': {'analysis_unit_id':'old', 'repository':'metabolomics_workbench', 'accession':'ST000001'},
            'input_lineage': {'rows': [{'path':str(path), 'source': {'archive': {'url':'https://example.org/raw.zip', 'sha256':'a'*64},
                                                    'member': path.name}} for path in files]}}
        (provenance/'run-manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        return workspace, preflight

    def test_member_matching_prevents_wrong_workspace_attribution_and_counts_partial_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, preflight = self.fixture(root)
            before = preflight.read_bytes()
            output = root/'headers.sqlite'
            stats = collect_headers(output, analysis_roots=[root/'analysis'])
            self.assertEqual(stats['records'],2)
            store = HeaderStore(output)
            try:
                evidence, info = store.project('metabolomics_workbench','ST000001',
                    {'sample_metadata':[{'raw_file':'a.raw'},{'raw_file':'missing.raw'}]},unit_ids=['old'])
                self.assertTrue(info['partial'])
                self.assertEqual(info['observations'],1)
                self.assertEqual(classify(evidence)['acquisition_mode'].value,'DDA')
                evidence, info = store.project('metabolomics_workbench','ST000001',
                    {'sample_metadata':[{'raw_file':'foreign.raw'},{'raw_file':'missing.raw'}]},unit_ids=['old'])
                self.assertEqual(classify(evidence)['acquisition_mode'].state,'unknown')
                self.assertNotIn('fullscan_only',[d['code'] for d in info['dispositions']])
                _, info = store.project('metabolomics_workbench','ST000001',{'sample_metadata':[{'raw_file':'foreign.raw'}]})
                self.assertIn('fullscan_only',[d['code'] for d in info['dispositions']])
            finally:
                store.close()
            self.assertEqual(preflight.read_bytes(),before)
            with self.assertRaises(FileExistsError):
                collect_headers(output,analysis_roots=[])

    def test_workspace_index_normalizes_path_separators_before_counting(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            workspace,_=self.fixture(root)
            stats=collect_headers(root/'headers.sqlite',analysis_roots=[root/'analysis'],
                                  workspaces=[str(workspace),workspace.as_posix(),str(workspace/ 'not-present'/ '..')])
            self.assertEqual(stats['workspaces'],1)
            self.assertEqual(stats['records'],2)

    def test_live_wal_event_snapshot_is_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, _ = self.fixture(root)
            ledger = root/'ledger.sqlite'
            writer = sqlite3.connect(ledger)
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('CREATE TABLE unit(unit_key TEXT,catalog_unit_id TEXT,workspace TEXT,repository TEXT,accession TEXT,state TEXT)')
            writer.execute('CREATE TABLE campaign_event(seq INTEGER,unit_key TEXT,kind TEXT,detail_json TEXT)')
            writer.execute('INSERT INTO unit VALUES(?,?,?,?,?,?)',('key','old',str(workspace),'metabolomics_workbench','ST000001','done'))
            writer.execute('INSERT INTO campaign_event VALUES(?,?,?,?)',(1,'key','header_reconciliation',json.dumps({'files':[{'member_path':'a.raw','outcome':'ok'}]})))
            writer.commit()
            before = hashlib.sha256(ledger.read_bytes()).hexdigest()
            stats = collect_headers(root/'headers.sqlite',analysis_roots=[root/'analysis'],ledgers=[ledger])
            self.assertEqual(stats['curated_records'],1)
            self.assertEqual(hashlib.sha256(ledger.read_bytes()).hexdigest(),before)
            self.assertEqual(writer.execute('SELECT COUNT(*) FROM campaign_event').fetchone()[0],1)
            store=HeaderStore(root/'headers.sqlite')
            try:
                _,info=store.project('metabolomics_workbench','ST000001',{'sample_metadata':[{'raw_file':'a.raw'}]},unit_ids=['old'])
                self.assertIn('campaign_done',[d['code'] for d in info['dispositions']])
                evidence,info=store.project('metabolomics_workbench','ST000001',{
                    'source_subrecord_id':'AN1','parent_source_subrecord_id':'AN1',
                    'sample_metadata':[{'raw_file':'repository-alias.mzXML'}]},unit_ids=['old'])
                self.assertEqual(info['curated_observations'],1)
                self.assertEqual(classify(evidence)['acquisition_mode'].value,'DDA')
                self.assertTrue(info['class_decision_required'])
                _,info=store.project('metabolomics_workbench','ST000001',{
                    'source_subrecord_id':'AN1','parent_source_subrecord_id':'AN1',
                    'sample_metadata':[{'raw_file':'a.raw'},{'raw_file':'foreign.raw'}]},unit_ids=['old'])
                self.assertEqual(info['observations'],1)
                self.assertEqual(info['matched_members'],1)
                self.assertTrue(info['partial'])
            finally:
                store.close()
                writer.close()

    def test_same_basename_in_different_objects_is_not_a_match(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, _ = self.fixture(root)
            manifest_path=workspace/'provenance'/'run-manifest.json'
            manifest=json.loads(manifest_path.read_text())
            second=workspace/'second'/'a.raw'
            manifest['input_lineage']['rows'].append({'path':str(second),'source':{
                'archive':{'url':'https://example.org/other.zip','sha256':'b'*64},'member':'a.raw'}})
            manifest_path.write_text(json.dumps(manifest),encoding='utf-8')
            path=workspace/'provenance'/'raw-metadata-preflight.json'
            raw=json.loads(path.read_text())+[record(second)]
            path.write_text(json.dumps(raw),encoding='utf-8')
            collect_headers(root/'headers.sqlite',analysis_roots=[root/'analysis'])
            store=HeaderStore(root/'headers.sqlite')
            try:
                _,info=store.project('metabolomics_workbench','ST000001',{'sample_metadata':[{'raw_file':'a.raw'}]})
                self.assertEqual(info['observations'],0)
                _,info=store.project('metabolomics_workbench','ST000001',{
                    'sample_metadata':[{'raw_file':'a.raw'}],'files':[{'url':'https://example.org/raw.zip'}]})
                self.assertEqual(info['observations'],1)
            finally:
                store.close()

    def test_headers_are_embedded_in_new_schema4_not_written_to_input(self):
        from test_schema4_build import Schema4BuildTests
        from msdial_repository_catalog.schema4_build import build_schema4, read_projected_unit
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source,sources,old=Schema4BuildTests().fixture(root,[('a.raw','')])
            workspace,_=self.fixture(root)
            manifest_path=workspace/'provenance'/'run-manifest.json'
            manifest=json.loads(manifest_path.read_text())
            manifest['project']['analysis_unit_id']=old
            manifest_path.write_text(json.dumps(manifest),encoding='utf-8')
            collect_headers(root/'headers.sqlite',analysis_roots=[root/'analysis'])
            before=source.read_bytes()
            result=build_schema4(source,sources,root/'new.sqlite',root/'report',header_store=root/'headers.sqlite')
            self.assertEqual(result['headers']['file_observation'],2)
            self.assertTrue(result['published'])
            con=sqlite3.connect(root/'new.sqlite')
            con.row_factory=sqlite3.Row
            try:
                unit=read_projected_unit(con,old)
                self.assertEqual(unit['classification']['acquisition_mode']['value'],'DDA')
                self.assertEqual(unit['classification']['acquisition_mode']['level'],'raw_header')
            finally:
                con.close()
            self.assertEqual(source.read_bytes(),before)

    def test_exclusive_object_routes_members_but_does_not_authorize_sample_aliases(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            self.fixture(root)
            collect_headers(root/'headers.sqlite',analysis_roots=[root/'analysis'])
            store=HeaderStore(root/'headers.sqlite')
            try:
                unit={'source_subrecord_id':'AN1','parent_source_subrecord_id':'AN1',
                      'sample_metadata':[{'raw_file':'unmapped-name'}],
                      'files':[{'url':'https://example.org/raw.zip'}],'ion_mode':'Positive'}
                evidence,info=store.project('metabolomics_workbench','ST000001',unit,unit_ids=['old'],all_units=[unit])
                self.assertEqual(info['observations'],2)
                self.assertEqual(info['technical_member_routes'],2)
                self.assertTrue(info['partial'])
                self.assertEqual(classify(evidence)['acquisition_mode'].value,'Mixed')
                self.assertIn('mixed_acquisition_requires_subunits',[d['code'] for d in info['dispositions']])
                # Without exclusive repository-object ownership, a workspace label cannot supply this mapping.
                evidence,info=store.project('metabolomics_workbench','ST000001',unit,unit_ids=['old'])
                self.assertEqual(info['observations'],0)
            finally:
                store.close()

    def test_extensionless_name_matches_one_physical_member(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            self.fixture(root)
            collect_headers(root/'headers.sqlite',analysis_roots=[root/'analysis'])
            store=HeaderStore(root/'headers.sqlite')
            try:
                evidence,info=store.project('metabolomics_workbench','ST000001',{'sample_metadata':[{'raw_file':'a'}]})
                self.assertEqual(info['matched_members'],1)
                self.assertEqual(classify(evidence)['acquisition_mode'].value,'DDA')
            finally:
                store.close()

