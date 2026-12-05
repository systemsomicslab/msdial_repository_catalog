import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from msdial_repository_catalog.adapters.common import assay_rows
from msdial_repository_catalog.adapters.metabolights import _files, _samples, spectral_files
from msdial_repository_catalog.file_members import MemberStore, collect_members, file_role


class FileMemberTests(unittest.TestCase):
    def test_all_numbered_spectral_columns_and_values_are_retained(self):
        row={'Sample Name':'sample','Raw Spectral Data File':'sample.raw',
             'Raw Spectral Data File.1':['other.raw','sample,comma.raw'],
             'Derived Spectral Data File [2]':'sample.mzML; sample.mzXML',
             'Raw Spectral Data File Format':'vendor','Group':'Control'}
        files=_files('MTBLS1',[row],{},'https://example.org')
        self.assertEqual(len(files),5)
        unsupported=next(f for f in files if f['name']=='sample.mzXML')
        self.assertEqual(unsupported['role'],'converted_unsupported')
        self.assertFalse(unsupported['supported'])
        samples=_samples([row],{})
        self.assertEqual(len(samples),1)
        self.assertEqual(len(samples[0]['spectral_files']),5)
        self.assertEqual(samples[0]['raw_file'],'sample.raw')
        self.assertNotIn('Raw Spectral Data File.1',samples[0]['values'])
        self.assertEqual(samples[0]['values']['Group'],'Control')

    def test_duplicate_tsv_headers_and_explicit_urls(self):
        text='Sample Name\tRaw Spectral Data File\tRaw Spectral Data File\nS\ta.raw\tb.raw\n'
        rows=assay_rows(text)
        self.assertEqual([r['name'] for r in spectral_files(rows[0])],['a.raw','b.raw'])
        url='https://example.org/data/a.mzML?download=1'
        files=_files('MTBLS1',[{'Derived Spectral Data File':url}],{},'https://unused.example.org')
        self.assertEqual(files[0]['url'],url)
        self.assertEqual(files[0]['role'],'converted')

    def test_roles_do_not_advertise_mzxml_or_vendor_components_as_inputs(self):
        for name,role,supported in [('a.raw','raw',True),('a.mzML','converted',True),
             ('a.mzXML','converted_unsupported',False),('p.d/AcqData/MSTS.xml','vendor_internal',False),
             ('a.wiff.scan','auxiliary',False),('Methods.zip','documentation',False),('Results.zip','results',False)]:
            self.assertEqual(file_role(name),(role,supported))

    def fixture(self,root):
        directory=root/'analysis'/'metabolomics_workbench'/'ST000001'/'_dl'/'o'/'object'
        directory.mkdir(parents=True)
        entry={'name':'data.zip','sha256':'a'*64,'size_bytes':1000,
               'urls':[{'url':'https://example.org/data.zip'}]}
        (directory/'entry.json').write_text(json.dumps(entry),encoding='utf-8')
        (directory/'members.tsv').write_text('path\tsize\tcrc\tmtime_ns\n'
            'obj/data.zip\t1000\t\t1\n'
            't/sample.raw\t200\t\t1\n'
            't/sample.mzML\t100\t\t1\n'
            't/sample.mzXML\t80\t\t1\n'
            't/p.d/AcqData/MSTS.xml\t300\t\t1\n'
            't/p.d/AcqData/MSPeak.bin\t400\t\t1\n'
            't/README.txt\t20\t\t1\n',encoding='utf-8')
        return directory

    def test_members_containers_and_candidate_twins_are_metadata_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source=self.fixture(root)
            before={p.name:p.read_bytes() for p in source.iterdir()}
            output=root/'members.sqlite'
            result=collect_members(output,analysis_roots=[root/'analysis'])
            self.assertEqual(result['errors'],[])
            self.assertEqual(result['file_twin'],2)
            store=MemberStore(output)
            try:
                p=store.connection.execute("SELECT size_bytes,virtual,role FROM member WHERE path='p.d'").fetchone()
                self.assertEqual(tuple(p),(700,1,'raw'))
                self.assertEqual(store.connection.execute('SELECT DISTINCT status FROM file_twin').fetchone()[0],'candidate')
                members=store.for_unit('metabolomics_workbench','ST000001',{'sample_metadata':[{'raw_file':'sample.raw'}]})
                self.assertEqual(len(members),1)
                info=store.describe_unit('metabolomics_workbench','ST000001',{
                    'sample_metadata':[{'raw_file':'sample.raw','spectral_files':['sample.raw','sample.mzML']}],
                    'files':[{'name':'sample.raw','url':'https://example.org/data.zip','size_bytes':200},
                             {'name':'sample.mzML','url':'https://example.org/data.zip','size_bytes':100}]})
                # Shared archive bytes cannot be saved by choosing one of its encodings.
                self.assertEqual(info['download']['role_filtered'],info['download']['raw_preferred_declared_pairs'])
                self.assertEqual(len(info['encoding_pairs']),1)
            finally:
                store.close()
            self.assertEqual(before,{p.name:p.read_bytes() for p in source.iterdir()})
            with self.assertRaises(FileExistsError):
                collect_members(output,analysis_roots=[])

    def test_declared_pairs_bytes_are_separate_from_same_stem_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            self.fixture(root)
            collect_members(root/'members.sqlite',analysis_roots=[root/'analysis'])
            store=MemberStore(root/'members.sqlite')
            try:
                unit={'sample_metadata':[{'raw_file':'a.raw','spectral_files':['a.raw','a.mzML']}],
                      'files':[{'name':'a.raw','url':'https://example.org/a.raw','size_bytes':200},
                               {'name':'a.mzML','url':'https://example.org/a.mzML','size_bytes':100},
                               {'name':'a.mzXML','url':'https://example.org/a.mzXML','size_bytes':50},
                               {'name':'Results.zip','url':'https://example.org/results.zip','size_bytes':20}]}
                profile=store.describe_unit('metabolomics_workbench','ST000001',unit)
                self.assertEqual(sum(profile['download']['declared'].values()),370)
                self.assertEqual(sum(profile['download']['role_filtered'].values()),300)
                self.assertEqual(sum(profile['download']['raw_preferred_declared_pairs'].values()),200)
                self.assertEqual(profile['encoding_pairs'][0]['status'],'declared_assay_row')
            finally:
                store.close()

    def test_schema4_members_ms1_role_and_read_only_source(self):
        from test_schema4_build import Schema4BuildTests
        from test_raw_headers import record
        from msdial_repository_catalog.raw_headers import collect_headers
        from msdial_repository_catalog.schema4_build import build_schema4
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source,sources,old=Schema4BuildTests().fixture(root,[('sample.raw','')])
            self.fixture(root)
            workspace=root/'analysis'/'metabolomics_workbench'/'ST000001'/'unit'
            p=workspace/'provenance'
            p.mkdir(parents=True)
            raw_path=workspace/'raw'/'sample.raw'
            (p/'raw-metadata-preflight.json').write_text(json.dumps([record(raw_path,'FullScan',1)]),encoding='utf-8')
            (p/'run-manifest.json').write_text(json.dumps({'project':{'analysis_unit_id':old},
                'input_lineage':{'rows':[{'path':str(raw_path),'source':{'archive':{
                    'url':'https://example.org/data.zip','sha256':'a'*64},'member':'sample.raw'}}]}}),encoding='utf-8')
            collect_headers(root/'headers.sqlite',analysis_roots=[root/'analysis'])
            collect_members(root/'members.sqlite',analysis_roots=[root/'analysis'])
            before=source.read_bytes()
            result=build_schema4(source,sources,root/'new.sqlite',root/'report',header_store=root/'headers.sqlite',
                                 member_store=root/'members.sqlite')
            self.assertTrue(result['published'])
            with sqlite3.connect(root/'new.sqlite') as con:
                self.assertEqual(con.execute('SELECT role FROM unit_member').fetchone()[0],'raw_ms1_only')
                self.assertEqual(list(con.execute('PRAGMA foreign_key_check')),[])
            con.close()
            self.assertEqual(source.read_bytes(),before)

    def test_added_spectral_column_requires_a_new_class_decision(self):
        from test_classification import metabolights_payload,metabolights_row
        from msdial_repository_catalog.normalize import project_to_study
        from msdial_repository_catalog.storage import Catalog
        from msdial_repository_catalog.schema4_build import build_schema4
        row=metabolights_row('a',**{'Raw Spectral Data File.1':'FILES/b.raw'})
        payload=metabolights_payload([row])
        assay=payload['analysis_units'][0]['source_subrecord_id']
        payload['repository_metadata']['assay_listing']={'data':{'assays':[{'filename':assay}]}}
        payload['analysis_units'][0].update(sample_metadata=[{'sample_id':'a','raw_file':'FILES/a.raw','values':{}}],
            files=[{'name':'FILES/a.raw','role':'raw','url':'https://example.org/a.raw','size_bytes':10}])
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with Catalog(root/'old.sqlite') as catalog:
                catalog.ingest_study(project_to_study(payload,'test'))
            collect_members(root/'members.sqlite',analysis_roots=[])
            result=build_schema4(root/'old.sqlite',root/'sources',root/'new.sqlite',root/'report',member_store=root/'members.sqlite')
            self.assertTrue(result['published'])
            with sqlite3.connect(root/'new.sqlite') as con:
                details=con.execute("SELECT details_json FROM unit_disposition WHERE code='scope_changed_after_member_reconciliation'").fetchone()
                self.assertIsNotNone(details)
                self.assertTrue(json.loads(details[0])['class_decision_required'])
                self.assertEqual(con.execute('SELECT COUNT(*) FROM class_proposal').fetchone()[0],0)
            con.close()

    def test_inventory_seed_replay_writes_only_a_new_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            self.fixture(root)
            collect_members(root/'first.sqlite',analysis_roots=[root/'analysis'])
            before=(root/'first.sqlite').read_bytes()
            result=collect_members(root/'second.sqlite',analysis_roots=[],seed_member_store=root/'first.sqlite')
            self.assertEqual(result['file_twin'],2)
            self.assertEqual((root/'first.sqlite').read_bytes(),before)

    def test_explicit_document_and_packed_table_names_are_not_raw(self):
        for name,role in [('Supplemental_Documents.zip','documentation'),('SUPPLEMENTARY.xlsx.zip','results'),
                          ('sample_metadata.zip','documentation'),('sample.mzData','converted_unsupported')]:
            self.assertEqual(file_role(name),(role,False))
        self.assertEqual(file_role('Method_1_Raw.zip')[0],'archive_unknown')
        self.assertEqual(file_role('Supplemental_data.zip')[0],'archive_unknown')

    def test_verified_header_members_do_not_promote_unmapped_declarations(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            self.fixture(root)
            collect_members(root/'members.sqlite',analysis_roots=[root/'analysis'])
            store=MemberStore(root/'members.sqlite')
            try:
                unit={'sample_metadata':[{'raw_file':'repository-alias.mzXML'}],
                      'raw_header':{'class_decision_required':True,'selected_members':[{
                          'url':'https://example.org/data.zip','sha256':'a'*64,'member':'sample.raw'}]}}
                selected=store.for_unit('metabolomics_workbench','ST000001',unit)
                self.assertEqual(len(selected),1)
                self.assertTrue(selected[0]['header_selected'])
                self.assertEqual(selected[0]['path'],'sample.raw')
            finally:
                store.close()
