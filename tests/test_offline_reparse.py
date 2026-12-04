import copy
import unittest
from unittest.mock import patch

from msdial_repository_catalog.adapters.mbpost import MbPostAdapter
from msdial_repository_catalog.adapters.metabobank import MetaboBankAdapter
from msdial_repository_catalog.adapters.metabolights import MetaboLightsAdapter
from msdial_repository_catalog.offline_reparse import workbench_units
from test_classification import workbench_payload


def mwtab_payload(samples):
    payload = workbench_payload()
    text = '#METABOLOMICS WORKBENCH STUDY_ID:ST000001 ANALYSIS_ID:AN007548\n'
    text += '\n'.join(f'SUBJECT_SAMPLE_FACTORS\tsubject\t{name}\t{factors}\t' for name, factors in samples)
    payload['repository_metadata']['stored_sources'] = {'mwtab': {'AN007548': {
        'text': text, 'url': 'https://example.test/mwtab', 'sha256': 'a' * 64}}}
    return payload


class OfflineReparseTests(unittest.TestCase):
    def test_three_acquisition_subunits_no_omission(self):
        payload = mwtab_payload([('a.raw', 'ms_level:1 | batch:1'),
                                ('b.raw', 'ms_level:2 | Sample source:dda'),
                                ('c.raw', 'ms_level:2 | Sample source:dia')])
        before = copy.deepcopy(payload)
        units = workbench_units(payload)
        self.assertEqual({u['acquisition_mode'] for u in units}, {'FullScan', 'DDA', 'DIA'})
        self.assertEqual(sum(len(u['sample_metadata']) for u in units), 3)
        self.assertEqual(len({s['raw_file'] for u in units for s in u['sample_metadata']}), 3)
        self.assertEqual(payload, before)
        self.assertEqual({u['parent_source_subrecord_id'] for u in units}, {'AN007548'})

    def test_only_ms2_is_not_automatically_dda(self):
        units = workbench_units(mwtab_payload([('a.raw', 'ms_level:2')]))
        self.assertEqual(units[0]['acquisition_mode'], 'Unknown')

    def test_conflicting_rows_for_same_file_are_not_duplicated_or_settled(self):
        units = workbench_units(mwtab_payload([('a.raw', 'ms_level:1'),
                                              ('a.raw', 'ms_level:2 | Sample source:dda')]))
        self.assertEqual(len(units), 1)
        self.assertEqual(len(units[0]['sample_metadata']), 1)
        self.assertEqual(units[0]['classification']['acquisition_mode']['state'], 'contested')

    def test_subrecord_suffix_depends_on_members_not_mode(self):
        first = workbench_units(mwtab_payload([('a.raw', 'ms_level:1'), ('b.raw', 'Sample source:dda')]))
        second = workbench_units(mwtab_payload([('a.raw', 'ms_level:1'), ('b.raw', 'Sample source:dia')]))
        self.assertEqual({u['source_subrecord_id'] for u in first}, {u['source_subrecord_id'] for u in second})

    def test_metabolights_replay_is_offline(self):
        assay = 'a_LC-MS_positive.txt'
        payload = {'repository': 'metabolights', 'accession': 'MTBLS9999', 'analysis_units': [],
            'repository_metadata': {'study_api': {'isaInvestigation': {'studies': [{'title': 'study'}]}},
                'assay_listing': {'data': {'assays': [{'filename': assay}]}},
                'assays': {assay: {'data': {'rows': [{'Sample Name': 'a', 'Raw Spectral Data File': 'a.raw',
                    'Parameter Value[Scan polarity]': 'positive'}]}}}, 'study_table': ''}}
        with patch('urllib.request.urlopen', side_effect=AssertionError('network')):
            units = MetaboLightsAdapter().reparse_units(payload)
        self.assertEqual(units[0]['sample_metadata'][0]['raw_file'], 'a.raw')
        self.assertEqual(units[0]['ion_mode'], 'Positive')

    def test_metabobank_replay_preserves_files(self):
        payload = {'repository': 'metabobank', 'accession': 'MTBKS9999', 'analysis_units': [],
            'repository_metadata': {'search_entry': {'distribution': [{'encodingFormat': 'DATA',
                'contentUrl': 'https://example.test/data/'}]}, 'data_root': 'https://example.test/data/',
                'sdrf_rows': [{'Sample Name': 'a', 'Raw Data File': 'a.raw',
                    'Parameter Value[Instrument]': 'Q Exactive', 'Parameter Value[Scan polarity]': 'negative'}],
                'filelist': [{'name': 'a.raw', 'size': 20, 'md5': '', 'type': 'file'}]}}
        with patch('urllib.request.urlopen', side_effect=AssertionError('network')):
            units = MetaboBankAdapter().reparse_units(payload)
        self.assertEqual(units[0]['files'][0]['size_bytes'], 20)
        self.assertEqual(units[0]['ion_mode'], 'Negative')

    def test_mbpost_replay_preserves_preset_and_size(self):
        payload = {'repository': 'mb_post', 'accession': 'MPST999999', 'analysis_units': [],
            'repository_metadata': {'project': {'location': 'MPST999999.0'},
                'file_listing': {'list': [{'name': 'a.raw', 'type': 'raw', 'size': 21, 'id': 1}]},
                'raw_file_details': {'a.raw': {'presets': [{'category': 'analyticalCondition', 'presets': [
                    {'key': 'presetName', 'value': 'assay1'}, {'key': 'polarity', 'value': 'positive'},
                    {'key': 'instrumentMode', 'value': 'DDA'}]}]}}}}
        with patch('urllib.request.urlopen', side_effect=AssertionError('network')):
            units = MbPostAdapter().reparse_units(payload)
        self.assertEqual(units[0]['files'][0]['size_bytes'], 21)
        self.assertTrue(units[0]['source_subrecord_id'].startswith('members:'))
        self.assertEqual(units[0]['acquisition_mode'], 'DDA')


if __name__ == '__main__':
    unittest.main()
