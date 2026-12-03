"""检索签重放（M7 扩展）：原排名锚定、补位合流、原签单不可覆盖、当前状态放行。"""

import json
import os
import subprocess
import sys
from pathlib import Path

from aircheck.desk import Desk, principal
from aircheck.domain import MARKET, ROUTE, replay as demo_replay
from aircheck.http_api import dispatch
from aircheck.primitives import Problem
from aircheck.replay_receipt.service import stored
from tests import Workspace


class TestTicketReplay(Workspace):
    def owner_of(self, actor=None):
        actor = actor or self.reader
        return f'{actor.market}:{actor.role}:{actor.name}'

    def raw_response(self, owner, request_id):
        with self.desk.store.transaction() as connection:
            row = connection.execute(
                'SELECT response FROM served_requests WHERE owner=? AND request_id=?',
                (owner, request_id)).fetchone()
        return None if row is None else row[0]

    def spool(self, key, label, *, revision=1, ingest_db=-11, audience=('reader', 'reviewer'),
              segments=None, copy_allowed=True, group='north'):
        return {
            'key': key, 'revision': revision, 'label': label,
            'body': '午间公告补录收录台呼、气象插播和节目结尾。复制须使用同一播出时段的整段文件。',
            'market': MARKET, 'group': group, 'opens': self.at - 3600, 'closes': self.at + 28800,
            'audience': list(audience), 'tags': ['午间', '公告'],
            'fields': {'program': 'noon', 'duration': 140, 'copy_allowed': copy_allowed,
                       'ingest_db': ingest_db, 'segments': segments or [0, 30, 30, 73, 74, 140]},
        }

    # ---- 状态未变：重放保持原结果与倒排计数一致 -----------------------------

    def test_unchanged_replay_reproduces_receipt_and_inverted_counts(self):
        self.install_catalog()
        self.install_observations()
        original = self.desk.lookup(self.case['normal'], self.reader)
        owner = self.owner_of()
        raw_before = self.raw_response(owner, self.case['normal']['request'])

        replayed = self.desk.replay(self.case['normal'], self.reader)

        self.assertTrue(replayed['replay']['unchanged'])
        self.assertEqual(replayed['status'], original['status'])
        self.assertEqual(replayed['metrics'], original['metrics'])
        self.assertEqual(replayed['filters'], original['filters'])
        self.assertEqual(replayed['versions'], original['versions'])
        self.assertEqual(replayed['retrieval_paths'], original['retrieval_paths'])
        self.assertEqual([row['key'] for row in replayed['rows']],
                         [row['key'] for row in original['rows']])
        # 行视图保持与普通响应完全相同的公开字段与值（状态未变即原结果）。
        self.assertEqual(replayed['rows'], original['rows'])
        self.assertEqual([(item['key'], item['original_rank'])
                          for item in replayed['replay']['carried']],
                         [(row['key'], row['rank']) for row in original['rows']])
        self.assertEqual(replayed['metrics']['indexed'], 3)
        # 重放只读原签单：响应字节保持签发时原样。
        self.assertEqual(self.raw_response(owner, self.case['normal']['request']), raw_before)
        with self.desk.store.transaction() as connection:
            ticket = stored(connection, owner, self.case['normal']['request'])
        self.assertEqual(ticket['edition'], 1)
        self.assertIsNotNone(ticket['envelope'])

    def test_replay_unknown_ticket_and_cross_owner_are_refused(self):
        self.install_catalog()
        self.desk.lookup(self.case['normal'], self.reader)
        with self.assertRaisesRegex(Problem, 'REPLAY_TICKET_NOT_FOUND'):
            self.desk.replay({'request': 'replay-x', 'ticket': 'never-issued'}, self.reader)
        other = principal('reader', 'another-cataloger')
        with self.assertRaisesRegex(Problem, 'REPLAY_TICKET_NOT_FOUND'):
            self.desk.replay({'request': 'replay-cross', 'ticket': self.case['normal']['request']}, other)

    # ---- 停播 / 撤回 / 收权：重放不放行 ------------------------------------

    def test_stopped_track_is_excluded_with_ledger_reason(self):
        self.install_catalog()
        self.install_observations()
        self.desk.lookup(self.case['normal'], self.reader)
        raw_before = self.raw_response(self.owner_of(), 'replay-normal')
        self.desk.update(self.case['after'][0])  # block desk-a @ at+30

        replay = self.desk.replay({'request': 'replay-block', 'ticket': 'replay-normal',
                                   'at': self.at + 90}, self.reader)
        self.assertEqual(replay['status'], 'insufficient_evidence')
        self.assertEqual(replay['rows'], [])
        dropped = replay['replay']['dropped']
        self.assertEqual([entry['key'] for entry in dropped], ['desk-a'])
        self.assertEqual(dropped[0]['reason'], 'SERVICE_STOPPED')
        self.assertEqual(dropped[0]['original_rank'], 1)
        self.assertEqual(replay['filters']['SERVICE_STOPPED'], 1)
        metrics = replay['metrics']
        self.assertEqual(metrics['considered'], metrics['eligible'] + metrics['withheld'])
        # 同一重放单号重试结果稳定，且原签单不被覆盖。
        again = self.desk.replay({'request': 'replay-block', 'ticket': 'replay-normal',
                                  'at': self.at + 90}, self.reader)
        self.assertEqual(again['replay']['dropped'], dropped)
        self.assertEqual(self.raw_response(self.owner_of(), 'replay-normal'), raw_before)

    def test_withdrawn_track_stays_suppressed_across_rollback(self):
        self.install_catalog()
        self.desk.lookup(self.case['normal'], self.reader)
        raw_before = self.raw_response(self.owner_of(), 'replay-normal')

        self.desk.stage({'batch': 'withdraw-desk-a',
                         'rows': [{'key': 'desk-a', 'revision': 2, 'withdraw': True}]})
        self.desk.release({'expected': 1, 'batch': 'withdraw-desk-a', 'at': self.at + 10})
        replay = self.desk.replay({'request': 'replay-withdraw-1', 'ticket': 'replay-normal',
                                   'at': self.at + 20}, self.reader)
        self.assertEqual(replay['replay']['dropped'][0]['reason'], 'TRACK_WITHDRAWN')
        self.assertEqual(replay['rows'], [])

        recovery = self.desk.restore({'expected': 2, 'target': 1, 'at': self.at + 30})
        self.assertEqual(recovery['edition'], 3)
        self.assertIn('desk-a', recovery['suppressed'])
        replay_after_rollback = self.desk.replay(
            {'request': 'replay-withdraw-2', 'ticket': 'replay-normal', 'at': self.at + 40}, self.reader)
        dropped = replay_after_rollback['replay']['dropped'][0]
        self.assertEqual(dropped['reason'], 'TRACK_WITHDRAWN')
        self.assertIsNone(dropped['current_revision'])

        # 目录切版/回滚后用同一原单号重试，不得覆盖原签单。
        retry = self.desk.replay(self.case['normal'], self.reader)
        self.assertEqual(retry['edition'], 3)
        self.assertEqual(retry['replay']['ticket_edition'], 1)
        self.assertEqual(self.raw_response(self.owner_of(), 'replay-normal'), raw_before)
        with self.desk.store.transaction() as connection:
            ticket = stored(connection, self.owner_of(), 'replay-normal')
        self.assertEqual(ticket['edition'], 1)
        self.assertEqual([row['key'] for row in ticket['result']['rows']], ['desk-a'])

    def test_access_narrowing_and_copy_revocation_block_replay(self):
        self.install_catalog()
        self.install_observations()
        self.desk.lookup(self.case['normal'], self.reader)

        self.desk.update({'event': 'narrow-desk-a', 'kind': 'access', 'target': 'desk-a',
                          'revision': 1, 'at': self.at, 'data': {'roles': ['reviewer']}})
        access = self.desk.replay({'request': 'replay-access', 'ticket': 'replay-normal',
                                   'at': self.at}, self.reader)
        self.assertEqual(access['rows'], [])
        self.assertEqual(access['replay']['dropped'][0]['reason'], 'ACCESS_REVOKED')

        # 收权到 reviewer 后，以同一签单所属的 reviewer 身份重放仍可放行。
        reviewer = principal('reviewer', 'reviewer-owner')
        self.desk.lookup({**self.case['normal'], 'request': 'reviewer-ticket'}, reviewer)
        self.desk.update({'event': 'narrow-reviewer-ticket', 'kind': 'access', 'target': 'desk-a',
                          'revision': 1, 'at': self.at, 'data': {'roles': ['reviewer']}})
        reviewer_replay = self.desk.replay(
            {'request': 'reviewer-replay', 'ticket': 'reviewer-ticket', 'at': self.at}, reviewer)
        self.assertIn('desk-a', [row['key'] for row in reviewer_replay['rows']])

        # 复制授权被新版收紧后，业务裁决不放行该音轨。
        copy_desk = Desk(self.path.parent / 'copy-revoke.sqlite3')
        copy_desk.stage(self.case['feed'])
        copy_desk.release({'batch': self.case['feed']['batch'], 'expected': 0,
                           'aliases': self.case['aliases'], 'at': self.at})
        copy_reader = principal('reader', 'copy-owner')
        copy_desk.lookup(self.case['normal'], copy_reader)
        original = self.case['feed']['rows'][0]
        revoked = {**original, 'revision': 2,
                   'fields': {**original['fields'], 'copy_allowed': False}}
        copy_desk.stage({'batch': 'license-off', 'rows': [revoked]})
        copy_desk.release({'expected': 1, 'batch': 'license-off', 'at': self.at + 5})
        license_replay = copy_desk.replay(
            {'request': 'replay-license', 'ticket': 'replay-normal', 'at': self.at + 6}, copy_reader)
        dropped = license_replay['replay']['dropped'][0]
        self.assertEqual(dropped['reason'], 'COPY_NOT_LICENSED')
        self.assertEqual(dropped['source'], 'business')
        self.assertEqual(license_replay['filters']['COPY_NOT_LICENSED'], 1)

    # ---- 原排名锚定 + 当前目录补位，且新候选不挤掉旧候选 --------------------

    def test_rank_anchor_preserves_old_order_and_fills_only_free_slots(self):
        self.desk.stage({'batch': 'rank-base', 'rows': [
            self.spool('old-a', '午间补录甲'), self.spool('old-b', '午间补录乙'),
            self.spool('old-c', '午间补录丙')]})
        self.desk.release({'batch': 'rank-base', 'expected': 0,
                           'aliases': self.case['aliases'], 'at': self.at})
        ticket = {**self.case['normal'], 'request': 'rank-ticket', 'limit': 3}
        original = self.desk.lookup(ticket, self.reader)
        self.assertEqual([row['key'] for row in original['rows']], ['old-a', 'old-b', 'old-c'])
        raw_before = self.raw_response(self.owner_of(), 'rank-ticket')

        # 切版补入新候选 new-d；新鲜排名下它凭键序优势居首，old-c 被 limit 挤掉。
        self.desk.stage({'batch': 'rank-add', 'rows': [self.spool('new-d', '午间公告特辑')]})
        self.desk.release({'batch': 'rank-add', 'expected': 1,
                           'aliases': self.case['aliases'], 'at': self.at + 1})
        fresh = self.desk.lookup({**ticket, 'request': 'fresh-rank', 'at': self.at}, self.reader)
        self.assertEqual([row['key'] for row in fresh['rows']], ['new-d', 'old-a', 'old-b'])

        # 重放：三名仍可用旧候选全部沿用原排名锚定，新候选没有名额可挤入。
        replay = self.desk.replay({'request': 'rank-replay-1', 'ticket': 'rank-ticket',
                                   'at': self.at}, self.reader)
        self.assertEqual([row['key'] for row in replay['rows']], ['old-a', 'old-b', 'old-c'])
        self.assertEqual([row['rank'] for row in replay['rows']], [1, 2, 3])
        self.assertEqual([item['original_rank'] for item in replay['replay']['carried']],
                         [1, 2, 3])
        self.assertEqual(set(replay['rows'][0].keys()),
                         {'key', 'group', 'revision', 'label', 'details', 'reason', 'until',
                          'rank', 'sources', 'matched', 'score'})
        self.assertEqual(replay['replay']['supplemented'], [])
        self.assertEqual(replay['replay']['counts'],
                         {'ticket_rows': 3, 'carried': 3, 'dropped': 0,
                          'supplemented': 0, 'rendered': 3})

        # 停掉原排名第 2 的 old-b：旧候选相对顺序不变，腾出的唯一名额补入当前头名 new-d。
        self.desk.update({'event': 'stop-old-b', 'target': 'old-b', 'revision': 1,
                          'kind': 'block', 'at': self.at, 'data': {}})
        merged = self.desk.replay({'request': 'rank-replay-2', 'ticket': 'rank-ticket',
                                   'at': self.at}, self.reader)
        self.assertEqual([row['key'] for row in merged['rows']], ['old-a', 'old-c', 'new-d'])
        self.assertEqual([row['rank'] for row in merged['rows']], [1, 2, 3])
        self.assertEqual([(item['key'], item['original_rank'])
                          for item in merged['replay']['carried']], [('old-a', 1), ('old-c', 3)])
        dropped = merged['replay']['dropped'][0]
        self.assertEqual((dropped['key'], dropped['original_rank'], dropped['reason']),
                         ('old-b', 2, 'SERVICE_STOPPED'))
        supplemented = merged['replay']['supplemented']
        self.assertEqual([item['key'] for item in supplemented], ['new-d'])
        self.assertEqual(supplemented[0]['fresh_rank'], 1)
        self.assertEqual(supplemented[0]['replay_rank'], 3)
        metrics = merged['metrics']
        self.assertEqual(metrics['considered'], metrics['eligible'] + metrics['withheld'])
        self.assertEqual(merged['replay']['order'], ['old-a', 'old-c', 'new-d'])

        # 原签单仍停留在签发时的 edition 1 与三名旧候选。
        self.assertEqual(self.raw_response(self.owner_of(), 'rank-ticket'), raw_before)
        with self.desk.store.transaction() as connection:
            kept = stored(connection, self.owner_of(), 'rank-ticket')
        self.assertEqual(kept['edition'], 1)
        self.assertEqual([row['key'] for row in kept['result']['rows']],
                         ['old-a', 'old-b', 'old-c'])

    def test_requery_fills_newly_effective_catalog_track_after_stop(self):
        self.install_catalog()
        self.desk.lookup(self.case['normal'], self.reader)
        self.desk.update(self.case['after'][0])  # desk-a 停播

        # early-proof 在 at+12000 到达 opens（左闭右开）后进入当前目录可用集合。
        replay = self.desk.replay({'request': 'supplement-effective', 'ticket': 'replay-normal',
                                   'at': self.at + 12000}, self.reader)
        self.assertEqual([row['key'] for row in replay['rows']], ['early-proof'])
        self.assertEqual(replay['rows'][0]['rank'], 1)
        self.assertEqual(replay['replay']['dropped'][0]['reason'], 'SERVICE_STOPPED')
        self.assertEqual([item['key'] for item in replay['replay']['supplemented']],
                         ['early-proof'])
        # 倒排池计数与当前索引一致：desk-b、early-proof、work-notice 可见。
        self.assertEqual(replay['metrics']['indexed'], 3)
        self.assertEqual(replay['metrics']['considered'],
                         replay['metrics']['eligible'] + replay['metrics']['withheld'])

    # ---- HTTP 与现有补档接口入口 -------------------------------------------

    def test_http_replay_routes_and_find_route_marker(self):
        self.install_catalog()
        status, issued = dispatch(self.desk, 'POST', ROUTE, self.case['normal'])
        self.assertEqual((status, issued['rows'][0]['key']), (200, 'desk-a'))

        status, replay = dispatch(self.desk, 'POST', '/api/replay',
                                  {'request': 'http-replay', 'ticket': 'replay-normal',
                                   'at': self.at})
        self.assertEqual(status, 200)
        self.assertTrue(replay['replay']['unchanged'])
        self.assertEqual([row['key'] for row in replay['rows']], ['desk-a'])

        status, sub_route = dispatch(self.desk, 'POST', ROUTE + '/replay',
                                     {'request': 'http-sub-route', 'ticket': 'replay-normal'})
        self.assertEqual(status, 200)
        self.assertTrue(sub_route['replay']['unchanged'])
        self.assertEqual(sub_route['replay']['at'], self.at)

        status, marked = dispatch(self.desk, 'POST', ROUTE,
                                  {**self.case['normal'], 'replay': 'replay-normal'})
        self.assertEqual(status, 200)
        self.assertEqual(marked['operation'], 'replay-recording')
        self.assertEqual(marked['replay']['ticket'], 'replay-normal')

        with self.assertRaisesRegex(Problem, 'REPLAY_TICKET_NOT_FOUND') as context:
            dispatch(self.desk, 'POST', '/api/replay',
                     {'request': 'http-missing', 'ticket': 'nope'})
        self.assertEqual(context.exception.status, 404)
        with self.assertRaisesRegex(Problem, 'METHOD_NOT_ALLOWED'):
            dispatch(self.desk, 'GET', '/api/replay')

        status, routes = dispatch(self.desk, 'GET', '/routes')
        self.assertEqual(status, 200)
        self.assertIn('POST /api/replay', routes['reads'])
        self.assertIn(f'POST {ROUTE}/replay', routes['reads'])

    def test_cli_replay_command_replays_against_separate_ledger(self):
        root = Path(self.path).parent
        db = root / 'cli-replay.sqlite3'
        repo = Path(__file__).resolve().parents[1]
        env = {**os.environ, 'PYTHONPATH': 'src', 'PYTHONDONTWRITEBYTECODE': '1'}

        def run(*args, stdin=None):
            return subprocess.run([sys.executable, '-m', 'aircheck', *args], cwd=repo, env=env,
                                 capture_output=True, text=True, check=True, input=stdin)

        run('--db', str(db), 'bootstrap')
        normal_file = root / 'cli-normal.json'
        normal_file.write_text(json.dumps(self.case['normal'], ensure_ascii=False), encoding='utf-8')
        normal_out = run('--db', str(db), 'find-recording', '--input', str(normal_file),
                         '--role', 'reader')
        normal = json.loads(normal_out.stdout)
        self.assertEqual([row['key'] for row in normal['rows']], ['desk-a'])

        replay_file = root / 'cli-replay.json'
        replay_file.write_text(json.dumps(
            {'request': 'cli-replay-1', 'ticket': 'replay-normal', 'at': self.at},
            ensure_ascii=False), encoding='utf-8')
        replay_out = run('--db', str(db), 'replay', '--input', str(replay_file), '--role', 'reader')
        replay = json.loads(replay_out.stdout)
        self.assertTrue(replay['replay']['unchanged'])
        self.assertEqual(replay['metrics'], normal['metrics'])
        self.assertEqual([row['key'] for row in replay['rows']], ['desk-a'])

        # 也接受 --input - 标准输入与“直接重放原查询载荷”的同一单号形式。
        stdin_out = run('--db', str(db), 'replay', '--input', '-', '--role', 'reader',
                        stdin=json.dumps(self.case['normal'], ensure_ascii=False))
        stdin_replay = json.loads(stdin_out.stdout)
        self.assertEqual(stdin_replay['replay']['ticket'], 'replay-normal')
        self.assertEqual([row['key'] for row in stdin_replay['rows']], ['desk-a'])

    # ---- demo 时间线中的重放阶段 -------------------------------------------

    def test_demo_timeline_replays_each_failure_stage(self):
        actual = demo_replay(self.desk)
        unchanged = actual['replay_unchanged']
        self.assertTrue(unchanged['replay']['unchanged'])
        self.assertEqual(unchanged['metrics'], actual['normal']['metrics'])
        degraded = actual['replay_degraded']
        self.assertEqual(degraded['replay']['dropped'][0]['reason'], 'SERVICE_STOPPED')
        restored = actual['replay_restored']
        self.assertEqual([item['key'] for item in restored['replay']['supplemented']],
                         ['early-proof'])
        self.assertEqual(restored['replay']['dropped'][0]['key'], 'desk-a')
        self.assertEqual(actual['original_ticket_after_replays'],
                         {'request': 'replay-normal', 'edition': 1, 'rows': ['desk-a']})
