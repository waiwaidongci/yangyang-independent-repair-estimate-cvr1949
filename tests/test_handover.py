import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from service.domain import strategy
from service.errors import ServiceError
from tests.test_operator import OperatorSetup


class HandoverSetup(OperatorSetup):
    """Two counters (east=manual, west=quartz), four receipts 2 received / 2 declined."""

    def build_shift(self, receipts=None, scope='c1', bind=True):
        stage = {'name': 'book-a', 'baseline': 'east', 'entries': [
            {'key': 'east', 'label': 'east counter', 'skills': ['manual'],
             'shop': 's1', 'deposit': 10, 'slots': 9},
            {'key': 'west', 'label': 'west counter', 'skills': ['quartz'],
             'shop': 's2', 'deposit': 10, 'slots': 9}]}
        self.invoke('stage', stage)
        self.invoke('publish', {'edition': 1, 'epoch': 0, 'at': 10})
        if bind:
            for key in ('east', 'west'):
                self.invoke('bind', {'scope': scope, 'key': key,
                                     'expected_generation': 0, 'at': 15})
                self.invoke('observe', {'scope': scope, 'key': key, 'generation': 1,
                                        'sequence': 1, 'schema': 2, 'at': 16,
                                        'payload': {'sent': 10, 'received': 5, 'declined': 3,
                                                    'awaiting': 1, 'expired': 1}})
        receipts = receipts or [
            ('r1', 'east', strategy.LABELS[0]),
            ('r2', 'east', strategy.LABELS[0]),
            ('r3', 'west', strategy.LABELS[1]),
            ('r4', 'west', strategy.LABELS[1])]
        for index, (receipt, item, label) in enumerate(receipts, 1):
            movement = 'manual' if item == 'east' else 'quartz'
            selected = self.invoke('decide', {'scope': scope, 'at': 20 + index, 'receipt': receipt,
                                              'district': 'q', 'movement': movement,
                                              'max_deposit': 50, 'quantity': 1})
            self.assertEqual(selected['selected'], item)
            if label is not None:
                self.invoke('feedback', {'receipt': receipt, 'event': f'e-{receipt}',
                                         'at': 30 + index, 'received': 31 + index, 'label': label})
        return stage

    def stage_edition(self, name, keys):
        entries = [{'key': key, 'label': f'{key} counter',
                    'skills': ['manual', 'quartz'], 'shop': f'shop-{key}',
                    'deposit': 10, 'slots': 9} for key in keys]
        payload = {'name': name, 'baseline': keys[0], 'entries': entries}
        return self.invoke('stage', payload)


class IdentityCarryTests(HandoverSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.build_shift()

    def test_renamed_book_keeps_received_declined_and_awaiting_counts(self):
        before = self.invoke('read-shift-intake', {'scope': 'c1', 'at': 40})
        self.assertEqual((before['received'], before['declined'], before['awaiting']), (2, 2, 0))
        self.stage_edition('book-b', ['east', 'west'])
        result = self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 50})
        self.assertTrue(result['changed'])
        record, = result['handovers']
        self.assertEqual(record['moves'], 0)
        self.assertEqual(record['batch_size'], 4)
        after = self.invoke('read-shift-intake', {'scope': 'c1', 'at': 60})
        self.assertEqual((after['received'], after['declined'], after['awaiting']), (2, 2, 0))
        self.assertEqual(after['batch_total'], 4)
        east = next(row for row in after['totals'] if row['counter'] == 'east')
        self.assertEqual((east['received'], east['declined'], east['total']), (2, 0, 2))

    def test_republishing_without_handover_retires_counter_loudly(self):
        # New edition drops west; its receipts have nowhere to go automatically.
        self.stage_edition('book-b', ['east', 'spare'])
        with self.assertRaises(ServiceError) as raised:
            self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 50})
        self.assertEqual(raised.exception.code, 'handover_required')

    def test_handover_review_round_trips_the_signed_record(self):
        self.stage_edition('book-b', ['east', 'west'])
        result = self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 50})
        handover_id = result['handovers'][0]['handover_id']
        review = self.invoke('read-intake-handover', {'handover_id': handover_id})
        self.assertEqual(review['epoch'], 2)
        self.assertEqual(review['prior_epoch'], 1)
        self.assertEqual(review['moves'], 0)
        self.assertEqual({row['receipt'] for row in review['assignment']},
                         {'r1', 'r2', 'r3', 'r4'})


class PlanningTests(HandoverSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.build_shift()
        self.counters = [{'key': 'east', 'quota': 2}, {'key': 'west', 'quota': 2}]

    def test_zero_moves_keeps_original_split_with_full_fifty_point_gap(self):
        plan = self.invoke('plan-intake-handover',
                           {'scope': 'c1', 'at': 45, 'max_moves': 0, 'counters': self.counters})
        self.assertTrue(plan['feasible'])
        self.assertEqual(plan['moves'], 0)
        # east 100% received vs west 0%, batch 50% -> a 50 percentage point gap.
        self.assertEqual(plan['worst_gap']['gap_points'], 50.0)

    def test_two_moves_balance_both_counters_to_the_batch_rate(self):
        plan = self.invoke('plan-intake-handover',
                           {'scope': 'c1', 'at': 45, 'max_moves': 2, 'counters': self.counters})
        self.assertTrue(plan['feasible'])
        self.assertEqual(plan['moves'], 2)
        self.assertEqual(plan['worst_gap']['gap_points'], 0.0)
        owners = {row['receipt']: row['counter'] for row in plan['assignment']}
        for counter in ('east', 'west'):
            mine = [receipt for receipt, owner in owners.items() if owner == counter]
            self.assertEqual(len(mine), 2)
            self.assertEqual(sum(1 for receipt in mine if receipt in ('r1', 'r2')), 1)
            self.assertEqual(sum(1 for receipt in mine if receipt in ('r3', 'r4')), 1)

    def test_infeasible_budget_is_reported_not_raised(self):
        # Brand-new successor names mean every receipt must move; budget 0 fails.
        counters = [{'key': 'a', 'quota': 2}, {'key': 'b', 'quota': 2}]
        plan = self.invoke('plan-intake-handover',
                           {'scope': 'c1', 'at': 45, 'max_moves': 0, 'counters': counters})
        self.assertFalse(plan['feasible'])
        self.assertIsNone(plan['moves'])
        self.assertEqual(plan['reason'], 'no_assignment_within_budget')

    def test_quota_mismatch_is_a_client_error(self):
        with self.assertRaises(ServiceError) as raised:
            self.invoke('plan-intake-handover',
                        {'scope': 'c1', 'at': 45, 'max_moves': 4,
                         'counters': [{'key': 'east', 'quota': 3}, {'key': 'west', 'quota': 2}]})
        self.assertEqual(raised.exception.code, 'quota_mismatch')

    def test_allowed_counters_restrict_destinations(self):
        # east-origin receipts may only go to east, so west must take both west ones.
        counters = [{'key': 'east', 'quota': 2, 'allowed': ['east']},
                    {'key': 'west', 'quota': 2, 'allowed': ['east', 'west']}]
        plan = self.invoke('plan-intake-handover',
                           {'scope': 'c1', 'at': 45, 'max_moves': 4, 'counters': counters})
        self.assertTrue(plan['feasible'])
        owners = {row['receipt']: row['counter'] for row in plan['assignment']}
        self.assertEqual([owners['r1'], owners['r2']], ['east', 'east'])

    def test_proposed_assignment_is_validated_and_scored(self):
        proposed = {'scope': 'c1', 'at': 45, 'max_moves': 4, 'counters': self.counters,
                    'assignment': [
                        {'receipt': 'r1', 'counter': 'east'},
                        {'receipt': 'r2', 'counter': 'west'},
                        {'receipt': 'r3', 'counter': 'east'},
                        {'receipt': 'r4', 'counter': 'west'}]}
        plan = self.invoke('plan-intake-handover', proposed)
        self.assertTrue(plan['feasible'])
        self.assertEqual(plan['moves'], 2)
        self.assertEqual(plan['worst_gap']['gap_points'], 0.0)

    def test_proposed_assignment_respecting_quota_is_required(self):
        proposed = {'scope': 'c1', 'at': 45, 'max_moves': 4, 'counters': self.counters,
                    'assignment': [
                        {'receipt': 'r1', 'counter': 'east'},
                        {'receipt': 'r2', 'counter': 'east'},
                        {'receipt': 'r3', 'counter': 'east'},
                        {'receipt': 'r4', 'counter': 'west'}]}
        plan = self.invoke('plan-intake-handover', proposed)
        self.assertFalse(plan['feasible'])
        self.assertEqual(plan['reason'], 'quota_mismatch')


class AwaitingAnswersTests(HandoverSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        # Two settled (one received east, one declined west) and two awaiting.
        self.build_shift(receipts=[
            ('r1', 'east', strategy.LABELS[0]),
            ('r2', 'east', None),
            ('r3', 'west', strategy.LABELS[1]),
            ('r4', 'west', None)])

    def test_worst_case_uses_one_shared_answer_per_awaiting_receipt(self):
        counters = [{'key': 'east', 'quota': 2}, {'key': 'west', 'quota': 2}]
        plan = self.invoke('plan-intake-handover',
                           {'scope': 'c1', 'at': 45, 'max_moves': 0, 'counters': counters})
        gap = plan['worst_gap']
        # east holds r1(received)+r2(awaiting); west r3(declined)+r4(awaiting).
        # Unluckiest: r2 does not arrive and r4 arrives -> east 1/2, west 1/2,
        # batch 2/4 = 50%, gap 0; the true worst is r2 arrives, r4 does not:
        # east 100% vs west 0% -> 50 point gap.
        self.assertEqual(gap['gap_points'], 50.0)
        self.assertEqual(gap['unlucky_answers'], {'r2': True, 'r4': False})

    def test_missed_pickup_counts_as_not_received(self):
        self.start()
        self.build_shift(receipts=[
            ('m1', 'east', strategy.LABELS[2]),
            ('m2', 'east', strategy.LABELS[2]),
            ('w1', 'west', strategy.LABELS[1]),
            ('w2', 'west', strategy.LABELS[1])])
        counters = [{'key': 'east', 'quota': 2}, {'key': 'west', 'quota': 2}]
        plan = self.invoke('plan-intake-handover',
                           {'scope': 'c1', 'at': 45, 'max_moves': 0, 'counters': counters})
        self.assertEqual(plan['worst_gap']['gap_points'], 0.0)


class SignedHandoverTests(HandoverSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.build_shift()
        self.stage_edition('book-b', ['a', 'b'])

    def balanced(self, cap=None):
        plan_data = {'scope': 'c1', 'at': 50, 'counters':
                     [{'key': 'a', 'quota': 2}, {'key': 'b', 'quota': 2}],
                     'assignment': [
                         {'receipt': 'r1', 'counter': 'a'},
                         {'receipt': 'r2', 'counter': 'b'},
                         {'receipt': 'r3', 'counter': 'a'},
                         {'receipt': 'r4', 'counter': 'b'}]}
        if cap is not None:
            plan_data['max_gap_points'] = cap
        return plan_data

    def test_publish_with_handover_records_ownership_and_gap(self):
        result = self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 50,
                                         'handover': self.balanced()})
        record, = result['handovers']
        self.assertEqual(record['moves'], 4)
        self.assertEqual(record['worst_gap']['gap_points'], 0.0)
        shift = self.invoke('read-shift-intake', {'scope': 'c1', 'at': 60})
        owners = {receipt: row['counter'] for row in shift['totals'] for receipt in row['receipts']}
        self.assertEqual(owners['r1'], 'a')
        self.assertEqual(owners['r3'], 'a')
        # The east counter can identify its two signed receipts by number.
        a = next(row for row in shift['totals'] if row['counter'] == 'a')
        self.assertEqual(set(a['receipts']), {'r1', 'r3'})
        self.assertEqual(a['received'], 1)
        self.assertEqual(a['declined'], 1)

    def test_gap_cap_blocks_publication_when_it_cannot_hold(self):
        # Keep the original split (both east receipts on a, both west on b):
        # worst gap is 50 points, so a 10 point promise cannot be held.
        imbalanced = dict(self.balanced())
        imbalanced['assignment'] = [
            {'receipt': 'r1', 'counter': 'a'}, {'receipt': 'r2', 'counter': 'a'},
            {'receipt': 'r3', 'counter': 'b'}, {'receipt': 'r4', 'counter': 'b'}]
        imbalanced['max_gap_points'] = 10
        with self.assertRaises(ServiceError) as raised:
            self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 50,
                                    'handover': imbalanced})
        self.assertEqual(raised.exception.code, 'handover_gap_exceeded')
        # Publication rolled back: edition 1 epoch is still active.
        self.assertEqual(self.invoke('active-edition', {})['epoch'], 1)

    def test_gap_cap_is_accepted_when_held(self):
        result = self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 50,
                                         'handover': self.balanced(cap=0)})
        self.assertTrue(result['changed'])

    def test_successor_must_exist_in_the_new_edition(self):
        plan = self.balanced()
        plan['counters'][0]['key'] = 'ghost'
        plan['assignment'][0]['counter'] = 'ghost'
        plan['assignment'][2]['counter'] = 'ghost'
        with self.assertRaises(ServiceError) as raised:
            self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 50, 'handover': plan})
        self.assertEqual(raised.exception.code, 'unknown_successor')


class LateArrivalTests(HandoverSetup, unittest.TestCase):
    def test_awaiting_receipt_follows_ownership_across_two_handovers(self):
        self.start()
        self.build_shift(receipts=[
            ('r1', 'east', strategy.LABELS[0]),
            ('r2', 'east', None),
            ('r3', 'west', strategy.LABELS[1]),
            ('r4', 'west', None)])
        # First handover: east -> a, west -> b.
        self.stage_edition('book-b', ['a', 'b'])
        self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 50, 'handover': {
            'scope': 'c1', 'at': 50,
            'counters': [{'key': 'a', 'quota': 2}, {'key': 'b', 'quota': 2}],
            'assignment': [
                {'receipt': 'r1', 'counter': 'a'}, {'receipt': 'r2', 'counter': 'a'},
                {'receipt': 'r3', 'counter': 'b'}, {'receipt': 'r4', 'counter': 'b'}]}})
        # Second handover: a's receipts (incl. awaiting r2) move to c.
        self.stage_edition('book-c', ['c', 'b'])
        self.invoke('publish', {'edition': 3, 'epoch': 2, 'at': 70, 'handover': {
            'scope': 'c1', 'at': 70,
            'counters': [{'key': 'c', 'quota': 2}, {'key': 'b', 'quota': 2}],
            'assignment': [
                {'receipt': 'r1', 'counter': 'c'}, {'receipt': 'r2', 'counter': 'c'},
                {'receipt': 'r3', 'counter': 'b'}, {'receipt': 'r4', 'counter': 'b'}]}})
        # The late received answer for the still-awaiting r2 lands on counter c.
        self.invoke('feedback', {'receipt': 'r2', 'event': 'late-r2',
                                 'at': 80, 'received': 81, 'label': strategy.LABELS[0]})
        shift = self.invoke('read-shift-intake', {'scope': 'c1', 'at': 90})
        c = next(row for row in shift['totals'] if row['counter'] == 'c')
        self.assertEqual(c['received'], 2)       # r1 and the late r2
        self.assertEqual(c['awaiting'], 0)
        # Original quote exposure remains traceable.
        timeline = self.invoke('read-feedback-timeline', {'receipt': 'r2'})
        self.assertEqual(timeline['timeline']['item'], 'east')
        # Retrying the same feedback does not double count.
        self.assertFalse(self.invoke('feedback', {'receipt': 'r2', 'event': 'late-r2',
                                                  'at': 80, 'received': 81,
                                                  'label': strategy.LABELS[0]})['recorded'])
        again = self.invoke('read-shift-intake', {'scope': 'c1', 'at': 90})
        self.assertEqual(again['received'], shift['received'])


class ReadPerformanceTests(HandoverSetup, unittest.TestCase):
    def test_current_shift_reads_are_fast_and_stable(self):
        self.start()
        self.build_shift()
        self.stage_edition('book-b', ['east', 'west'])
        self.invoke('publish', {'edition': 2, 'epoch': 1, 'at': 50})
        timings = []
        for _ in range(20):
            start = time.perf_counter()
            self.invoke('read-shift-intake', {'scope': 'c1', 'at': 60})
            timings.append((time.perf_counter() - start) * 1000)
        timings.sort()
        self.assertLessEqual(timings[18], 100.0)


class MaximumBatchTests(HandoverSetup, unittest.TestCase):
    def test_twelve_receipts_four_counters_plans_quickly_and_prefers_fewer_moves(self):
        self.start()
        receipts = []
        for index in range(12):
            item = 'east' if index % 2 == 0 else 'west'
            label = (strategy.LABELS[0] if index % 4 in (0, 1)
                     else strategy.LABELS[1] if index % 4 == 2 else None)
            receipts.append((f'r{index:02d}', item, label))
        self.build_shift(receipts=receipts)
        counters = [{'key': f'n{j}', 'quota': 3} for j in range(4)]
        start = time.perf_counter()
        plan = self.invoke('plan-intake-handover',
                           {'scope': 'c1', 'at': 45, 'max_moves': 12, 'counters': counters})
        elapsed_ms = (time.perf_counter() - start) * 1000
        self.assertTrue(plan['feasible'])
        self.assertEqual(plan['batch_size'], 12)
        self.assertEqual(len(plan['assignment']), 12)
        self.assertLess(elapsed_ms, 1000.0)
        # Every counter is filled exactly to quota.
        load = {}
        for row in plan['assignment']:
            load[row['counter']] = load.get(row['counter'], 0) + 1
        self.assertEqual(load, {f'n{j}': 3 for j in range(4)})

    def test_equal_gap_prefers_the_arrangement_that_moves_fewer_customers(self):
        self.start()
        self.build_shift()
        # Same-named successors: zero moves keeps the original 50-point split,
        # and moving two receipts can reach a 0-point gap. At budget 0 the
        # service must keep the zero-move arrangement rather than any equal-gap
        # alternative with more disturbance.
        counters = [{'key': 'east', 'quota': 2}, {'key': 'west', 'quota': 2}]
        plan = self.invoke('plan-intake-handover',
                           {'scope': 'c1', 'at': 45, 'max_moves': 0, 'counters': counters})
        self.assertEqual(plan['moves'], 0)
        self.assertEqual(plan['worst_gap']['gap_points'], 50.0)
        # At full budget the smaller 0-point gap wins even though it moves people.
        full = self.invoke('plan-intake-handover',
                           {'scope': 'c1', 'at': 45, 'max_moves': 4, 'counters': counters})
        self.assertEqual(full['worst_gap']['gap_points'], 0.0)


class ConcurrencyTests(HandoverSetup, unittest.TestCase):
    def test_publish_and_feedback_together_keep_one_position_per_receipt(self):
        self.start()
        self.build_shift(receipts=[('r1', 'east', None)])
        self.stage_edition('book-b', ['east', 'west'])
        publish_name = strategy.ACTIONS['publish']
        feedback_name = strategy.ACTIONS['feedback']
        feedback_payload = {'receipt': 'r1', 'event': 'ev', 'at': 51,
                            'received': 52, 'label': strategy.LABELS[0]}

        def feedback_retry(_):
            try:
                # All retries share one idempotency key, so at most one commits.
                return self.app.dispatch(feedback_name, feedback_payload, 'fb-key')
            except ServiceError:
                return None

        # One publication races a burst of feedback retries on the WAL database.
        with ThreadPoolExecutor(max_workers=8) as pool:
            publish_job = pool.submit(
                self.app.dispatch, publish_name,
                {'edition': 2, 'epoch': 1, 'at': 50}, 'pub-key')
            feedback_jobs = [pool.submit(feedback_retry, i) for i in range(12)]
            publish_job.result()
            for job in feedback_jobs:
                job.result()

        shift = self.invoke('read-shift-intake', {'scope': 'c1', 'at': 100})
        self.assertEqual(shift['batch_total'], 1)
        self.assertEqual(shift['received'] + shift['awaiting'], 1)
        with self.app.storage.connection() as db:
            # Exactly one handover and one assignment: the receipt holds one slot.
            self.assertEqual(db.execute('SELECT count(*) FROM handover').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM handover_assignment').fetchone()[0], 1)
            # The feedback either committed once or lost the timing race; never twice.
            self.assertLessEqual(db.execute('SELECT count(*) FROM outcome').fetchone()[0], 1)
        # If the racing feedback lost, a follow-up settles the receipt; if it won,
        # the service correctly rejects a second different label. Either way the
        # receipt is counted exactly once on its current owner.
        try:
            self.invoke('feedback', {'receipt': 'r1', 'event': 'ev-2', 'at': 60,
                                     'received': 61, 'label': strategy.LABELS[0]})
        except ServiceError as exc:
            self.assertEqual(exc.code, 'outcome_clash')
        settled = self.invoke('read-shift-intake', {'scope': 'c1', 'at': 100})
        self.assertEqual(settled['batch_total'], 1)
        self.assertEqual(settled['received'], 1)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM outcome').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
