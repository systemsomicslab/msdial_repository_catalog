import unittest

from msdial_repository_catalog.classification import Evidence, classify


class QqqFallbackTests(unittest.TestCase):
    def evidence(self, separation='LC-MS', acquisition=None):
        rows = [Evidence('separation','unit_structured','test','method',separation,separation,'test'),
                Evidence('instrument_class','unit_structured','test','analyzer','QqQ','QqQ','test')]
        if acquisition:
            rows.append(Evidence('acquisition_mode','unit_structured','test','scan',acquisition,acquisition,'test'))
        return rows

    def test_unknown_lc_qqq_records_targeted_fallback(self):
        result = classify(self.evidence())
        self.assertEqual(result['acquisition_mode'].value, 'Unknown')
        self.assertIn('exact acquisition mode not observed', result['acquisition_mode'].note)
        self.assertEqual(result['untargeted'].value, 'false')

    def test_explicit_modes_gc_and_contested_values_are_not_overridden(self):
        for acquisition in ('DDA', 'DIA', 'FullScan'):
            self.assertEqual(classify(self.evidence(acquisition=acquisition))['acquisition_mode'].value, acquisition)
        self.assertEqual(classify(self.evidence(separation='GC-MS'))['acquisition_mode'].state, 'unknown')
        rows = self.evidence(acquisition='DDA') + self.evidence(acquisition='DIA')
        self.assertEqual(classify(rows)['acquisition_mode'].state, 'contested')
