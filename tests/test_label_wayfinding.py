from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from largelabel.desk import LabelsDesk
from largelabel.fixtures import load_scenario, load_settings, stage_initial, follow_changes
from largelabel.storage import Problem


class TestReceipt(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/'receipt.sqlite3'
        self.actor = 'reader'
        self.data = load_scenario()
        self.now = self.data['query']['at']
        self.desk = LabelsDesk(self.path, load_settings(), lambda: self.now)
        stage_initial(self.desk, self.data)

    def request(self, **options):
        return self.desk.search(self.data['query'] | options, self.actor)

    def test_exact_retry_returns_stable_existing_receipt(self):
        first = self.request()
        second = self.request()
        self.assertEqual(first, second)
        self.assertTrue(first['binding']['retrieval_key'])
        with self.desk.ledger.transaction() as tx:
            self.assertEqual(tx.sql.execute('SELECT COUNT(*) FROM receipts').fetchone()[0], 1)

    def test_stale_receipt_rejected_even_on_repeat(self):
        self.request()
        editions = follow_changes(self.desk, load_scenario(True))
        self.assertEqual(editions['publication']['edition']['generation'],2)
        self.now = load_scenario(True)['query']['at']
        with self.assertRaises(Problem) as error:
            self.request()
        self.assertEqual(error.exception.code, 'edition_changed')

    def test_receipt_is_durable_and_subject_scoped(self):
        old = self.request()
        resumed = LabelsDesk(self.path, load_settings(), lambda: self.now)
        self.assertEqual(resumed.receipt(self.actor,'first-look'), old)
        with self.assertRaises(Problem) as hidden:
            resumed.receipt('other-reader','first-look')
        self.assertEqual(hidden.exception.code,'receipt_missing')

    def test_duplication_cannot_change_query_or_action(self):
        first = self.request()
        with self.assertRaises(Problem) as replacement:
            self.request(amount=1 if self.data['query']['amount'] != 1 else 2)
        self.assertEqual(replacement.exception.code,'request_conflict')
        target = first['legible_labels'][0]['identifier']
        body = dict(request_id='first-look',action_id='read-it',item_id=target,kind='located')
        accepted = self.desk.feedback(self.actor, body)
        self.assertFalse(accepted['duplicate'])
        self.assertTrue(self.desk.feedback(self.actor, body)['duplicate'])
        with self.assertRaises(Problem) as conflict:
            self.desk.feedback(self.actor, body | {'note':'different note'})
        self.assertEqual(conflict.exception.code,'action_conflict')

    def test_feedback_requires_a_presented_identifier(self):
        self.request()
        body = dict(request_id='first-look',action_id='fake-return',item_id='foreign-result',kind='located')
        with self.assertRaises(Problem) as exception:
            self.desk.feedback(self.actor, body)
        self.assertEqual(exception.exception.code, 'item_not_presented')

    def test_conversation_links_subject_and_time(self):
        self.request()
        context = self.request(request_id='round-two',text='那个',from_request='first-look')
        self.assertEqual(context['referenced_receipt'], 'first-look')
        with self.assertRaises(Problem) as foreign:
            self.request(request_id='round-three', subject='different-subject', text='那个', from_request='first-look')
        self.assertEqual(foreign.exception.code,'invalid_conversation')

    def test_late_feedback_is_recorded_under_the_original_proof(self):
        first = self.request()
        target = first['legible_labels'][0]['identifier']
        proof = first['binding']['query_editions']['catalog']['proof']
        self.desk.feedback(self.actor, dict(request_id='first-look',action_id='blur-early',item_id=target,kind='unreadable'))
        follow_changes(self.desk, load_scenario(True))
        self.now = load_scenario(True)['query']['at']
        late = self.desk.feedback(self.actor, dict(request_id='first-look',action_id='blur-late',item_id=target,kind='unreadable'))
        self.assertFalse(late['duplicate'])
        with self.desk.ledger.transaction() as tx:
            rows = tx.sql.execute('SELECT extra FROM actions ORDER BY action_id').fetchall()
        self.assertEqual(len(rows), 2)
        for row in rows:
            detail = json.loads(row[0])
            self.assertEqual(detail['catalog'], proof)
            self.assertEqual(detail['catalog_generation'], 1)
        current = self.request(request_id='after-feed', at=self.now)
        self.assertEqual(current['binding']['query_editions']['catalog']['generation'], 2)
        self.assertNotEqual(current['binding']['query_editions']['catalog']['proof'], proof)
        self.assertEqual(current['details']['edition_feedback']['unreadable'], 0)

    def test_rollback_reactivates_proof_scoped_unreadable(self):
        first = self.request()
        target = first['legible_labels'][0]['identifier']
        proof = first['binding']['query_editions']['catalog']['proof']
        self.desk.feedback(self.actor, dict(request_id='first-look',action_id='blur-early',item_id=target,kind='unreadable'))
        follow_changes(self.desk, load_scenario(True))
        self.now = load_scenario(True)['query']['at']
        self.desk.manage('restore', {'target_generation':1,'expected_generation':2,'effective_at':self.now + 1})
        self.now += 1
        restored = self.request(request_id='after-restore', at=self.now)
        catalog = restored['binding']['query_editions']['catalog']
        self.assertEqual(catalog['generation'], 3)
        self.assertEqual(catalog['proof'], proof)
        self.assertEqual(restored['details']['edition_feedback']['unreadable'], 1)

    def test_large_print_priority_waits_for_location_confirmation(self):
        miss = self.request(request_id='miss-one', text='青铜爵杯铭文')
        self.assertEqual(miss['legible_labels'], [])
        self.desk.feedback(self.actor, dict(request_id='miss-one',action_id='nothing-found',kind='zero_results'))
        hit = self.request(request_id='hit-one')
        self.assertEqual(hit['legible_labels'][0]['reason'], 'larger_format_priority')
        self.assertEqual(hit['details']['print_priority']['basis'], 'zero_results_unconfirmed')
        follow_changes(self.desk, load_scenario(True))
        self.now = load_scenario(True)['query']['at']
        issued = self.request(request_id='hit-two', at=self.now)
        self.assertEqual(issued['binding']['query_editions']['catalog']['generation'], 2)
        self.assertTrue(issued['details']['print_priority']['active'])
        target = issued['legible_labels'][0]['identifier']
        self.desk.feedback(self.actor, dict(request_id='hit-two',action_id='found-it',item_id=target,kind='located'))
        recovered = self.request(request_id='hit-three', at=self.now)
        state = recovered['details']['print_priority']
        self.assertFalse(state['active'])
        self.assertEqual(state['basis'], 'located_confirmed')
        self.assertEqual(state['confirming_locations'], 1)
        self.assertEqual(recovered['legible_labels'][0]['reason'], 'readable_label')

