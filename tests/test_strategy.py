from copy import deepcopy
import unittest

from service.domain import strategy
from tests.test_operator import OperatorSetup
from tests import FIXTURE_DIRECTORY
import json


class StrategyTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.dataset = self.preview_data()

    def test_preview_has_concrete_live_candidate(self):
        proof = strategy.preview(self.dataset)
        self.assertEqual(proof['results'][0]['key'], self.alternate)
        self.assertEqual(proof['states'][self.alternate], 'fresh')

    def test_dirty_frame_explicitly_degrades_only_the_affected_source(self):
        dirty = deepcopy(self.dataset)
        dirty['entries'][1]['frame']['schema'] = 77
        proof = strategy.preview(dirty)
        self.assertEqual(proof['states'][self.alternate], 'invalid')
        self.assertEqual(proof['results'][0]['key'], self.base)

    def test_preview_rejects_duplicate_candidate(self):
        repeated = [self.dataset['entries'][0]] * 2
        with self.assertRaises(ValueError):
            strategy.preview({**self.dataset, 'entries': repeated})

    def test_release_threshold_rejects_out_of_range_basis_points(self):
        with self.assertRaises(ValueError):
            strategy.preview({**self.dataset, 'holdout_bp': 10_001})

    def test_publication_labels_are_canonical_unicode(self):
        record = {**self.dataset['entries'][0], 'label': '　ＦＯＯ   Bar  '}
        self.assertEqual(strategy.option(record)['label'], 'foo bar')

    def test_live_frame_diagnosis_uses_project_specific_conservation(self):
        values = json.loads((FIXTURE_DIRECTORY / 'operator-inputs.json').read_text())
        self.prepare()
        self.feed()
        frame = self.frames[1]
        changed = {**frame, 'sequence': 2, 'at': 105, 'payload': {**frame['payload'], **values['disagreement']}}
        self.invoke('observe', changed)
        result = self.invoke('diagnose-current-inputs', self.request)
        self.assertEqual(result['violations'], 1)
        source, = result['findings']
        self.assertEqual(source['causes'], [values['expected_cause']])
        self.assertEqual((source['key'], source['observed_at'], source['sequence']), (self.alternate, 105, 2))
        self.invoke('observe', {**frame, 'sequence': 3, 'at': 108})
        restored = self.invoke('diagnose-current-inputs', self.request)
        self.assertEqual(restored['violations'], 0)

    def test_pending_estimates_excluded_from_mature_denominator(self):
        proof = strategy.preview(self.dataset)['results'][0]
        self.assertEqual((proof['matured'], proof['right_censored']), (27, 7))
        self.assertEqual(proof['cvr'], round(((19 / 30) * 27 + 2) / 32, 5))

    def test_legacy_missing_bucket_cannot_go_negative(self):
        self.dataset['entries'][0]['frame']['payload']['received'] = 93
        self.assertEqual([x['key'] for x in strategy.preview(self.dataset)['results']], [self.alternate])

    def test_budget_filter_blocks_high_conversion_shop(self):
        self.dataset['context']['max_deposit'] = 25
        self.assertEqual(strategy.preview(self.dataset)['results'][0]['key'], self.base)
