from __future__ import annotations

import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from msdial_repository_catalog.stored_sources import SourceStore, SourceValidationError, collect_workbench, parse_mwtab, retry_invalid_sources, source_url
from test_classification import run, workbench_payload


MWTAB = """#METABOLOMICS WORKBENCH STUDY_ID:ST000001 ANALYSIS_ID:AN007548
#CHROMATOGRAPHY
CH:CHROMATOGRAPHY_TYPE\tHILIC
MS:INSTRUMENT_TYPE\tOrbitrap
MS:ION_MODE\tPOSITIVE
MS:MS_COMMENTS\tData dependent acquisition
MS:MS_COMMENTS\tusing CID
SUBJECT_SAMPLE_FACTORS\tpatient1\tsample1\tbatch:1 | ms_level:1\traw_file:a.raw
"""


class Response:
    headers = {"Content-Type": "text/plain"}

    def __init__(self, url, text):
        self.url, self.data = url, text.encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def geturl(self):
        return self.url

    def read(self, size):
        return self.data[:size]


class StoredSourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SourceStore(self.temp.name)

    def cache(self, text=MWTAB, kind="mwtab", identifier="AN007548"):
        with self.store.collection_lock(), patch(
            "msdial_repository_catalog.stored_sources._open_metadata", return_value=Response(source_url(kind, identifier), text)
        ):
            self.store.fetch(kind, identifier)

    def test_mwtab_preserves_wrapped_comments_and_factors(self):
        parsed = parse_mwtab(MWTAB.replace("\n", "\r\r\n"))
        self.assertEqual(parsed["identity"]["ANALYSIS_ID"], "AN007548")
        self.assertEqual(parsed["fields"]["MS:MS_COMMENTS"], ["Data dependent acquisition", "using CID"])
        self.assertEqual(parsed["samples"][0]["factors"], "batch:1 | ms_level:1")
        self.assertEqual(parsed["samples"][0]["additional"], "raw_file:a.raw")

    def test_cached_response_never_refetched(self):
        self.cache()
        with patch("msdial_repository_catalog.stored_sources._open_metadata", side_effect=AssertionError("network")):
            self.assertFalse(self.store.fetch("mwtab", "AN007548"))
        record = self.store.read("mwtab", "AN007548")
        self.assertEqual(record["text"], MWTAB)
        self.assertEqual(record["sha256"], hashlib.sha256(MWTAB.encode()).hexdigest())
        self.assertIn("retrieved_at", record)

    def test_retry_only_rejected_response_in_a_new_store(self):
        self.cache()
        with self.assertRaises(SourceValidationError):
            self.cache('', identifier='AN000002')
        before = {p.name:p.read_bytes() for p in (self.store.root/'receipts').glob('*.json')}
        output = self.store.root/'retry'
        fixed = MWTAB.replace('AN007548','AN000002')
        with patch('msdial_repository_catalog.stored_sources._open_metadata',
                   return_value=Response(source_url('mwtab','AN000002'),fixed)) as network:
            result = retry_invalid_sources(self.store.root,output)
        self.assertEqual(result['attempted'],1)
        self.assertEqual(result['recovered'],1)
        self.assertEqual(network.call_count,1)
        self.assertEqual(before,{p.name:p.read_bytes() for p in (self.store.root/'receipts').glob('*.json')})
        self.assertEqual(SourceStore(output).read('mwtab','AN000002')['text'],fixed)
        self.assertEqual(len(list((output/'retry-original-receipts').glob('*.json'))),1)
        with self.assertRaises(FileExistsError):
            retry_invalid_sources(self.store.root,output)

    def test_corruption_fails_without_refetch(self):
        self.cache()
        path = next((Path(self.temp.name) / "objects").glob("*.gz"))
        path.write_bytes(gzip.compress(b"changed"))
        with patch("msdial_repository_catalog.stored_sources._open_metadata", side_effect=AssertionError("network")):
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                self.store.fetch("mwtab", "AN007548")

    def test_lock_excludes_another_collector(self):
        with self.store.collection_lock():
            with self.assertRaisesRegex(RuntimeError, "locked"):
                with self.store.collection_lock():
                    pass
        self.assertFalse((Path(self.temp.name) / "collection.lock").exists())

    def test_invalid_identifiers_and_kinds_are_rejected(self):
        for kind, identifier in (("mwtab", "../../raw"), ("raw", "ST000001"), ("mwtab", "ST000001")):
            with self.assertRaises(ValueError):
                source_url(kind, identifier)

    def test_error_page_cached_for_diagnosis_but_not_classification(self):
        with self.assertRaisesRegex(ValueError, "requested analysis"):
            self.cache("<html>Service unavailable</html>")
        self.assertEqual(self.store.read_raw("mwtab", "AN007548")['text'], '<html>Service unavailable</html>')
        with self.assertRaises(ValueError):
            self.store.read("mwtab", "AN007548")

    def test_other_analysis_not_cached(self):
        with self.assertRaises(ValueError):
            self.cache(MWTAB.replace("AN007548", "AN999999"))

    def test_invalid_cached_response_is_not_refetched_or_used_as_evidence(self):
        with self.assertRaises(ValueError):
            self.cache('<html>Unavailable</html>')
        with patch('msdial_repository_catalog.stored_sources._open_metadata', side_effect=AssertionError('network')):
            with self.assertRaises(ValueError):
                self.store.fetch('mwtab', 'AN007548')
        overlay = self.store.overlay(workbench_payload())
        self.assertEqual(overlay['repository_metadata']['stored_sources']['mwtab'], {})
        self.assertEqual(len(overlay['repository_metadata']['stored_source_errors']), 1)

    def test_spaced_header_id_is_recognized(self):
        self.cache(MWTAB.replace('ANALYSIS_ID:', 'ANALYSIS_ID: '))
        self.assertIsNotNone(self.store.read('mwtab', 'AN007548'))

    def test_legacy_datatrack_document_is_bound_to_requested_url(self):
        legacy = MWTAB.replace('#METABOLOMICS WORKBENCH STUDY_ID:ST000001 ANALYSIS_ID:AN007548',
            '#METABOLOMICS WORKBENCH old_mwtab.txt DATATRACK_ID:123')
        legacy += '\nST:STUDY_TITLE\tA study\n'
        self.cache(legacy)
        record = self.store.read('mwtab', 'AN007548')
        self.assertIn('legacy header', record['identity_binding'])

    def test_legacy_fallback_does_not_accept_explicit_wrong_analysis_id(self):
        legacy = MWTAB.replace('AN007548', 'AN999999') + '\nST:STUDY_TITLE\tA study\n'
        legacy = legacy.replace('WORKBENCH STUDY_ID', 'WORKBENCH DATATRACK_ID:123 STUDY_ID')
        with self.assertRaises(ValueError):
            self.cache(legacy)

    def test_redirects_do_not_bypass_rate_limiter(self):
        from msdial_repository_catalog.stored_sources import _NoRedirect

        self.assertIsNone(_NoRedirect().redirect_request(None, None, 302, '', {}, 'https://example.test'))

    def test_summary_licence_is_observed_not_assumed(self):
        self.cache("study_id\tST000001\nlicense\tCC BY-NC-ND\nlicense_url\thttps://creativecommons.org/licenses/by-nc-nd/4.0/",
                   "summary", "ST000001")
        receipt = self.store.read("summary", "ST000001")
        self.assertEqual(receipt["license"]["license"], "CC BY-NC-ND")

    def test_one_second_spacing_persists_across_fetches(self):
        self.cache()
        with self.store.collection_lock(), patch("time.time", return_value=100.0), \
                patch("time.sleep") as sleep, patch("msdial_repository_catalog.stored_sources._open_metadata", return_value=Response(
                    source_url("summary", "ST000001"), "study_id\tST000001")):
            (Path(self.temp.name) / "last-request.txt").write_text("99.8")
            self.store.fetch("summary", "ST000001")
            self.assertAlmostEqual(sleep.call_args.args[0], 0.8)

    def test_overlay_is_offline_and_does_not_mutate_payload(self):
        self.cache()
        payload = workbench_payload()
        before = json.dumps(payload, sort_keys=True)
        overlaid = self.store.overlay(payload)
        with patch("msdial_repository_catalog.stored_sources._open_metadata", side_effect=AssertionError("network")):
            result, _, _ = run("metabolomics_workbench", overlaid, "AN007548")
        self.assertEqual(result["acquisition_mode"].value, "DDA")
        self.assertEqual(result["acquisition_mode"].level, "unit_text")
        self.assertEqual(json.dumps(payload, sort_keys=True), before)

    def test_cross_study_response_is_not_applied_to_another_study(self):
        self.cache(MWTAB.replace('ST000001', 'ST999999'))
        payload = self.store.overlay(workbench_payload())
        self.assertEqual(payload['repository_metadata']['stored_sources']['mwtab'], {})
        self.assertIn('study ID differs', payload['repository_metadata']['stored_source_errors'][0]['error'])

    def test_conflicting_analysis_headers_fail_closed(self):
        with self.assertRaisesRegex(ValueError, 'conflicting identity'):
            self.cache(MWTAB.replace('ANALYSIS_ID:AN007548', 'ANALYSIS_ID:AN007548 ANALYSIS_ID:AN999999'))

    def test_study_detail_cannot_override_unit_mwtab(self):
        self.cache()
        self.cache("<html>ST000001 uses DIA acquisition</html>", "detail", "ST000001")
        result, _, _ = run("metabolomics_workbench", self.store.overlay(workbench_payload()), "AN007548")
        self.assertEqual(result["acquisition_mode"].value, "DDA")

    def test_acquisition_in_fragmentation_or_cycle_fields(self):
        for field, value in [('FRAGMENTATION_METHOD', 'Auto MS/MS'),
                             ('SCANNING_CYCLE', 'Top 4 ions selected for MS/MS')]:
            with self.subTest(field=field):
                text = MWTAB.replace('Data dependent acquisition', '-') + f'\nMS:{field}\t{value}\n'
                self.cache(text)
                result, _, _ = run('metabolomics_workbench', self.store.overlay(workbench_payload()), 'AN007548')
                self.assertEqual(result['acquisition_mode'].value, 'DDA')
                self.assertTrue(any(e.source_field == 'MS:'+field for e in result['acquisition_mode'].evidence))
                self.store._receipt_path(source_url('mwtab', 'AN007548')).unlink()

    def test_mode_text_in_collision_energy_is_read_without_using_numeric_energy_as_mode(self):
        text = MWTAB.replace('Data dependent acquisition', '-')
        self.cache(text + '\nMS:COLLISION_ENERGY\t20-45 eV collision ramp, MSE acquisition\n')
        result, _, _ = run('metabolomics_workbench', self.store.overlay(workbench_payload()), 'AN007548')
        self.assertEqual(result['acquisition_mode'].value, 'AIF')
        from msdial_repository_catalog.classification.vocabulary import acquisition_in_text
        self.assertEqual(acquisition_in_text('70 eV EI source, Full MS scan, m/z 45-650'), {'FullScan'})
        self.assertEqual(acquisition_in_text('20-45 eV collision ramp'), set())

    def test_ms1_only_statement_and_auto_msms_require_review(self):
        text = MWTAB.replace('Data dependent acquisition', 'Lipidomics runs are MS1 data; identifications from pooled MS/MS runs')
        self.cache(text + '\nMS:FRAGMENTATION_METHOD\tAuto MS/MS\n')
        result, _, _ = run('metabolomics_workbench', self.store.overlay(workbench_payload()), 'AN007548')
        self.assertEqual(result['acquisition_mode'].state, 'contested')

    def test_triple_quadrupole_evidence_is_not_an_invented_mrm_assignment(self):
        self.cache(MWTAB.replace("Orbitrap", "Triple quadrupole").replace("Data dependent acquisition", "Selected transitions"))
        payload = workbench_payload(ms_instrument_type="Triple quadrupole", ms_instrument_name="")
        result, _, _ = run("metabolomics_workbench", self.store.overlay(payload), "AN007548")
        self.assertEqual(result["untargeted"].value, "false")
        self.assertEqual(result["acquisition_mode"].value, "Unknown")

    def test_collector_and_report_leave_database_unchanged_and_resume(self):
        from msdial_repository_catalog.classification.report import build_report
        from msdial_repository_catalog.normalize import project_to_study
        from msdial_repository_catalog.storage import Catalog

        root = Path(self.temp.name)
        database = root / "catalog.sqlite"
        payload = workbench_payload()
        payload["analysis_units"][0].update({"label": "MS", "separation": "LC-MS",
            "chromatography": "HILIC", "ion_mode": "Positive", "acquisition_mode": "Unknown",
            "ion_mobility": "Unknown", "instrument": "Orbitrap", "untargeted": None})
        with Catalog(database) as catalog:
            catalog.ingest_study(project_to_study(payload, "test"))
        before = database.read_bytes()
        store = root / "sources"

        def response(request, **kwargs):
            url = request.full_url
            if "summary/json" in url:
                return Response(url, "study_id\tST000001\nlicense\tCC BY-NC-ND")
            if "DRCCMetadata" in url:
                raise OSError("temporary failure")
            return Response(url, MWTAB)

        with patch("msdial_repository_catalog.stored_sources._open_metadata", side_effect=response), patch("time.sleep"):
            first = collect_workbench(database, store)
        self.assertEqual((2, 1), (first["fetched"], len(first["failures"])))
        with patch("msdial_repository_catalog.stored_sources._open_metadata", return_value=Response(
                source_url("detail", "ST000001"), "<html>ST000001 study</html>")) as fetch, patch("time.sleep"):
            second = collect_workbench(database, store)
        self.assertEqual((1, 2, []), (second["fetched"], second["cached"], second["failures"]))
        self.assertEqual(fetch.call_count, 1)
        with patch("msdial_repository_catalog.stored_sources._open_metadata", side_effect=AssertionError("network")):
            report = build_report(database, root / "report", source_store=store)
        self.assertEqual(report["totals"]["units"], 1)
        self.assertEqual(before, database.read_bytes())
        rows = (root / "report" / "units.jsonl").read_text(encoding="utf-8").splitlines()
        record = json.loads(rows[0])
        self.assertEqual(record["classification"]["acquisition_mode"]["value"], "FullScan")
        self.assertIsNone(record["pool"]["new"])

    def test_failure_releases_lock(self):
        with self.assertRaises(RuntimeError):
            with self.store.collection_lock():
                raise RuntimeError("stopped")
        with self.store.collection_lock():
            pass

    def test_switching_stays_in_new_lc_pool(self):
        from msdial_repository_catalog.classification.report import new_pool

        self.cache(MWTAB.replace("MS:ION_MODE\tPOSITIVE", "MS:ION_MODE\tpolarity switching"))
        payload = workbench_payload(ion_mode="polarity switching", analysis_summary="HILIC")
        result, _, _ = run("metabolomics_workbench", self.store.overlay(payload), "AN007548")
        self.assertEqual(result["ion_mode"].value, "Switching")
        self.assertEqual(new_pool(result), ("declared", []))


if __name__ == "__main__":
    unittest.main()
