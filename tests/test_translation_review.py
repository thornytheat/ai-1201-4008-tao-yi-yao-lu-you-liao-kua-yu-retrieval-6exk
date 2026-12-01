"""M7 跨语改译批次审核：放行裁定、撞名拦截、晚到停用召回拦截、单号幂等。"""

import json
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

from glazebench.api import REVIEW_ENDPOINT, credentials, server
from glazebench.cli import execute, options
from glazebench.domain import RevisionConflict, canonical
from glazebench.engine import FiringDesk, fixture_at, sample_actor


SAMPLE_PATH = Path(__file__).resolve().parents[1] / 'sample_data' / 'translation_reviews.json'


class TranslationReviewCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sample = fixture_at(SAMPLE_PATH)
        cls.review_doc = cls.sample['review']

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / 'translation.sqlite'
        self.desk = FiringDesk(self.path, lambda: self.sample['clock'])
        self.desk.seed(self.sample)
        self.deactivation = self.desk.publish(self.sample['late_deactivation'])
        self.actor = sample_actor(self.sample)
        self.assertEqual(self.desk.store.status()['cursor'], 2)

    def run_review(self, doc=None):
        return self.desk.review_translations(dict(doc or self.review_doc), self.actor)

    def decision(self, result, order_id):
        return next(d for d in result['decisions'] if d['order_id'] == order_id)

    def test_batch_adjudicates_partial_release(self):
        result = self.run_review()
        expected = self.sample['expected']
        self.assertEqual(result['status'], 'adjudicated')
        self.assertFalse(result['idempotent_replay'])
        self.assertEqual(result['cursor'], expected['review_cursor'])
        self.assertEqual(result['released'], expected['released_ids'])
        self.assertEqual(result['rejected'], expected['rejected'])
        self.assertEqual(result['summary'],
                         {'orders': 4, 'released': 2, 'rejected': 2, 'replayed': 0})
        # 放行的译名合并为唯一一个新生效版本，拒绝单的规则没有写入档案。
        timeline = self.desk.store.timeline()
        self.assertEqual([item['operation'] for item in timeline],
                         ['translation-review', 'publish', 'publish'])
        frame, _ = self.desk.store.frame(self.sample['clock'])
        published_sources = [rule['from'] for rule in frame.data['rules']]
        self.assertIn('青磁釉', published_sources)
        self.assertIn('铁红釉', published_sources)
        self.assertNotIn('雨过天青', [r['from'] for r in frame.data['rules']
                                      if r.get('to') == 'sky blue satin'])

    def test_safe_fill_keeps_booked_tile_first(self):
        result = self.run_review()
        for order_id in ('rev-east-ja-celadon', 'rev-west-iron-red'):
            decision = self.decision(result, order_id)
            self.assertEqual(decision['verdict'], 'release', decision.get('message'))
            evidence = decision['evidence']
            self.assertTrue(evidence['booked']['claimable'])
            self.assertTrue(evidence['invariant_holds'])
            first = evidence['first_claimable_after_release']
            booked = decision['guard']['booked']
            self.assertEqual(first['record_id'], booked['record_id'])
            self.assertEqual(first['tile_ref'], booked['tile_ref'])
            # 新译名补上了原先缺失的词汇渠道：基线只有区域邻近，候选多出名称/属性命中。
            self.assertNotIn('name-match', evidence['baseline']['ranked'][0]['routes']
                             if evidence['baseline']['ranked'] else [])
            candidate_routes = evidence['candidate']['ranked'][0]['routes']
            self.assertIn('name-match', candidate_routes)

    def test_collision_revision_is_blocked_with_other_tile_evidence(self):
        result = self.run_review()
        decision = self.decision(result, 'rev-north-sky-revision')
        self.assertEqual(decision['verdict'], 'reject')
        self.assertEqual(decision['reason_code'], 'booked-route-collision')
        evidence = decision['evidence']
        self.assertTrue(evidence['booked']['claimable'])
        self.assertFalse(evidence['invariant_holds'])
        # 旧译名下原词榜首是已约的 T-NORTH-SKY；改译后榜首被 T-NORTH-BLUE 取代。
        self.assertEqual(evidence['baseline']['ranked'][0]['record_id'], 'gz-north-sky')
        self.assertEqual(evidence['candidate']['ranked'][0]['record_id'], 'gz-north-blue')
        self.assertEqual(evidence['actual_first']['record_id'], 'gz-north-blue')
        self.assertEqual(evidence['actual_first']['tile_ref'], 'T-NORTH-BLUE')
        self.assertEqual(evidence['expected_first']['tile_ref'], 'T-NORTH-SKY')

    def test_late_deactivation_only_recalling_dead_tile_is_blocked(self):
        result = self.run_review()
        decision = self.decision(result, 'rev-south-moon-recall')
        self.assertEqual(decision['verdict'], 'reject')
        self.assertEqual(decision['reason_code'], 'recalls-only-deactivated')
        booked = decision['evidence']['booked']
        self.assertFalse(booked['claimable'])
        self.assertEqual(booked['status'], 'deactivated')
        self.assertEqual(booked['reason'], 'removed-by-late-deactivation')
        self.assertEqual(booked['resolved']['last_seen_generation'], 1)
        self.assertEqual(decision['evidence']['claimable_recall_after_release'], 0)
        targets = decision['evidence']['deactivated_targets']
        self.assertEqual([t['record_id'] for t in targets], ['gz-south-moon'])
        self.assertIn('moon', targets[0]['matched_terms'])

    def test_batch_retry_returns_original_result_without_new_version(self):
        first = self.run_review()
        timeline_after_first = self.desk.store.timeline()
        second = self.run_review()
        self.assertEqual(second['status'], 'replayed')
        self.assertTrue(second['idempotent_replay'])
        self.assertEqual(second['cursor'], first['cursor'])
        self.assertEqual([d['verdict'] for d in second['decisions']],
                         [d['verdict'] for d in first['decisions']])
        # 存储的裁定文档与首次返回逐字一致（重放仅追加 replay 标记）。
        for original, replay in zip(first['decisions'], second['decisions']):
            stored = dict(replay)
            stored.pop('idempotent_replay')
            self.assertEqual(stored, original)
        self.assertEqual(self.desk.store.timeline(), timeline_after_first)
        self.assertEqual(len(self.desk.store.timeline()), 3)
        # 再次重试仍然稳定。
        third = self.run_review()
        self.assertTrue(third['idempotent_replay'])
        self.assertEqual(len(self.desk.store.timeline()), 3)
        self.assertEqual(canonical(third['decisions']), canonical(second['decisions']))

    def test_single_order_retry_replays_its_original_release(self):
        first = self.run_review()
        released_id = self.sample['expected']['released_ids'][0]
        original = self.decision(first, released_id)
        single = self.desk.review_translations(
            {'orders': [self._order(released_id)]}, self.actor)
        self.assertEqual(single['status'], 'replayed')
        self.assertTrue(single['idempotent_replay'])
        self.assertEqual(single['cursor'], first['cursor'])
        self.assertEqual(len(single['decisions']), 1)
        self.assertEqual(single['decisions'][0]['order_id'], released_id)
        self.assertEqual(single['decisions'][0]['verdict'], 'release')
        self.assertEqual(single['decisions'][0]['cursor'], original['cursor'])
        self.assertEqual(len(self.desk.store.timeline()), 3)

    def test_retry_survives_service_restart(self):
        first = self.run_review()
        restarted = FiringDesk(self.path, lambda: self.sample['clock'])
        again = restarted.review_translations(self.review_doc, sample_actor(self.sample))
        self.assertTrue(again['idempotent_replay'])
        self.assertEqual(again['cursor'], first['cursor'])
        self.assertEqual([d['reason_code'] for d in again['decisions']],
                         [d['reason_code'] for d in first['decisions']])
        self.assertEqual(len(restarted.store.timeline()), 3)

    def test_same_order_id_with_different_payload_conflicts(self):
        self.run_review()
        altered = json.loads(json.dumps(self.review_doc))
        altered['orders'][0]['rule']['to'] = 'celadon gloss'
        with self.assertRaises(RevisionConflict):
            self.desk.review_translations(altered, self.actor)
        # 原单重试仍拿回原结果，且没有新增版本。
        replay = self.run_review()
        self.assertTrue(replay['idempotent_replay'])
        self.assertEqual(len(self.desk.store.timeline()), 3)

    def test_invalid_rule_in_one_order_is_rejected_not_fatal(self):
        doc = {'batch_id': 'batch-invalid-rule', 'effective': 12000, 'orders': [
            {
                'id': 'rev-bad-rule',
                'rule': {'from': '', 'to': 'celadon'},
                'original_query': {'text': '青磁釉', 'limit': 5, 'context': {
                    'fit': 'oxidation', 'range': [1180, 1240],
                    'clay': 'smooth-stoneware', 'finish': 'satin', 'zone': 'east-kiln'}},
                'booked': {'record_id': 'gz-east-celadon', 'tile_ref': 'T-EAST-CS'},
                'roles': ['workshop'],
            }]}
        result = self.desk.review_translations(doc, self.actor)
        decision = result['decisions'][0]
        self.assertEqual(decision['verdict'], 'reject')
        self.assertEqual(decision['reason_code'], 'invalid-translation')
        self.assertEqual(result['released'], [])
        self.assertEqual(self.desk.store.status()['cursor'], 2)  # 没有产生空版本
        # 该单重试仍返回同一拒绝结果，且不新增版本。
        replay = self.desk.review_translations(doc, self.actor)
        self.assertTrue(replay['idempotent_replay'])
        self.assertEqual(replay['decisions'][0]['reason_code'], 'invalid-translation')
        self.assertEqual(self.desk.store.status()['cursor'], 2)

    def test_approved_translation_then_online_search_uses_safe_index(self):
        self.run_review()
        # 放行单的原词在线决策仍指向已约片；被拒改译的规则未上线，撞名不会发生。
        for order in self.review_doc['orders'][:2] + self.review_doc['orders'][2:3]:
            request = {'text': order['original_query']['text'],
                       'context': order['original_query']['context'], 'limit': 5,
                       'at': 12000}
            receipt = self.desk.decide(request, self.actor)
            booked = order['booked']
            self.assertEqual(receipt['status'], 'substitute-tested-glaze', order['id'])
            self.assertEqual(receipt['items'][0]['id'], booked['record_id'], order['id'])
            self.assertEqual(receipt['items'][0]['tile'], booked['tile_ref'], order['id'])


    def _order(self, order_id, rule=None, booked=None, query_text=None):
        source = next(o for o in self.review_doc['orders'] if o['id'] == order_id)
        order = json.loads(json.dumps(source))
        if rule is not None:
            order['rule'] = rule
        if booked is not None:
            order['booked'] = booked
        if query_text is not None:
            order['original_query']['text'] = query_text
        return order


class TestReviewHttpAndCli(TranslationReviewCase):
    def start_server(self):
        instance = server(self.desk, credentials({}, self.sample), '127.0.0.1', 0)
        worker = Thread(target=instance.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        worker.start()
        self.addCleanup(instance.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(instance.shutdown)
        return instance

    def http_post(self, service, suffix, body, key='field-demo-local'):
        content = json.dumps(body).encode()
        target = Request(f'http://127.0.0.1:{service.server_port}{suffix}', data=content,
                         headers={'Content-Type': 'application/json',
                                  'Authorization': f'Bearer {key}'})
        opener = build_opener(ProxyHandler({}))
        try:
            response = opener.open(target, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def test_route_listed_and_operator_only(self):
        service = self.start_server()
        routes = self.http_get(service, '/routes')
        self.assertEqual(routes[0], 200)
        self.assertIn(REVIEW_ENDPOINT, routes[1]['POST'])
        status, body = self.http_post(service, REVIEW_ENDPOINT, self.review_doc,
                                      key='field-reader-local')
        self.assertEqual(status, 403)
        status, body = self.http_post(service, REVIEW_ENDPOINT, self.review_doc, key='bad-token')
        self.assertEqual(status, 401)

    def test_http_review_partial_release_and_retry(self):
        service = self.start_server()
        status, first = self.http_post(service, REVIEW_ENDPOINT, self.review_doc)
        self.assertEqual(status, 200, first)
        self.assertEqual(first['cursor'], 3)
        self.assertEqual(first['released'], self.sample['expected']['released_ids'])
        self.assertEqual(first['rejected'], self.sample['expected']['rejected'])
        # 重试：同一批单不再新增版本，拿回原裁定。
        status, retry = self.http_post(service, REVIEW_ENDPOINT, self.review_doc)
        self.assertEqual(status, 200, retry)
        self.assertTrue(retry['idempotent_replay'])
        self.assertEqual(retry['cursor'], 3)
        self.assertEqual(self.desk.store.status()['cursor'], 3)
        # 不同内容复用单号 -> 409。
        altered = json.loads(json.dumps(self.review_doc))
        altered['orders'][1]['rule']['to'] = 'sky gloss'
        status, conflict = self.http_post(service, REVIEW_ENDPOINT, altered)
        self.assertEqual(status, 409)
        self.assertIn('不同内容', conflict['error'])

    def http_get(self, service, suffix, key='field-demo-local'):
        target = Request(f'http://127.0.0.1:{service.server_port}{suffix}',
                         headers={'Authorization': f'Bearer {key}'})
        opener = build_opener(ProxyHandler({}))
        try:
            response = opener.open(target, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def test_cli_review_translations_command(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as handle:
            json.dump(self.review_doc, handle, ensure_ascii=False)
            input_path = handle.name
        try:
            result = execute(options().parse_args(
                ['--db', str(self.path), 'review-translations', input_path]))
        finally:
            Path(input_path).unlink(missing_ok=True)
        self.assertEqual(result['cursor'], 3)
        self.assertEqual(result['released'], self.sample['expected']['released_ids'])
        self.assertEqual(result['rejected'], self.sample['expected']['rejected'])
        # CLI 重试走同一数据库，命中幂等登记。
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as handle:
            json.dump(self.review_doc, handle, ensure_ascii=False)
            retry_path = handle.name
        try:
            retry = execute(options().parse_args(
                ['--db', str(self.path), 'review-translations', retry_path]))
        finally:
            Path(retry_path).unlink(missing_ok=True)
        self.assertTrue(retry['idempotent_replay'])
        self.assertEqual(self.desk.store.status()['cursor'], 3)

    def test_cli_review_demo_runs_full_scenario(self):
        result = execute(options().parse_args(
            ['review-demo', '--sample', str(SAMPLE_PATH)]))
        first = result['first_review']
        self.assertEqual(first['released'], self.sample['expected']['released_ids'])
        self.assertEqual(first['rejected'], self.sample['expected']['rejected'])
        self.assertTrue(result['retry_review']['idempotent_replay'])
        self.assertEqual(len(result['timeline']), 3)


if __name__ == '__main__':
    unittest.main()
