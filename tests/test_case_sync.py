"""Exercise the same sync contract in both independently installable skills."""

import copy
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
BUNDLES = [ROOT / 'skills' / name for name in ('case-lite', 'case-lite-lark')]
MARKDOWN = '# 完整用例\n\n## 场景1：登录\n\n### 测试点1.1：成功\n\n**执行步骤**\n1. 输入凭证\n\n**预期结果**\n1. 登录成功\n'
NEW_POINT = '\n### 测试点1.2：失败\n\n**执行步骤**\n1. 输入无效凭证\n\n**预期结果**\n1. 提示错误\n'


def load_script(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def response(data, code=200):
    return {'result': {'content': [{'type': 'text', 'text': json.dumps({'code': code, 'data': data})}]}}


class Session:
    def __init__(self, sync, directory):
        self.sync = sync
        self.full = Path(directory) / 'full.md'
        self.full.write_text(MARKDOWN, encoding='utf-8')
        self.baseline = self.full.parent / 'writeback' / 'sync-state.json'
        tree = sync.writeback.strip_internal_keys(sync.writeback.parse_full_md(MARKDOWN))
        for index, (node, _) in enumerate(sync.writeback.iter_nodes(tree)):
            node['data']['id'] = f'node-{index}'
        self.remote = tree
        self.calls = []
        self.fail_write = False
        self.bad_readback = False

    def rpc(self, method, arguments, *, endpoint):
        self.calls.append((method, arguments, endpoint))
        if method == 'testCaseDetail':
            return response({'caseId': 123, 'caseContent': json.dumps({'root': {'children': self.remote}})})
        if method != 'batchAddNode':
            raise AssertionError(method)
        if self.fail_write:
            return response({}, code=500)
        nodes = copy.deepcopy(arguments['nodeTreeList'])
        for index, (node, _) in enumerate(self.sync.writeback.iter_nodes(nodes)):
            node['data']['id'] = f'new-{len(self.calls)}-{index}'
        parent = arguments.get('parentNodeId')
        if not self.bad_readback:
            target = self.remote
            if parent:
                target = next(node['children'] for node, _ in self.sync.writeback.iter_nodes(self.remote)
                              if node['data']['id'] == parent)
            target.extend(nodes)
        return response({})

    def invoke(self, action, *options, endpoint='https://sync.example.test/mcp'):
        args = [action, str(self.full), '--case-id', '123', '--endpoint', endpoint, *options]
        output = io.StringIO()
        with patch.object(self.sync.writeback, 'mcp_call', side_effect=self.rpc), redirect_stdout(output):
            result = self.sync.main(args)
        summary = json.loads(output.getvalue())
        assert '输入凭证' not in output.getvalue()
        return result, summary

    def bind(self):
        result, summary = self.invoke('bind')
        assert result == 0, summary


class SyncContractTest(unittest.TestCase):
    def exercise(self, scenario):
        for bundle in BUNDLES:
            with self.subTest(bundle=bundle.name), tempfile.TemporaryDirectory() as temp:
                writeback = load_script(bundle / 'scripts/writeback.py')
                with patch.dict(sys.modules, {'writeback': writeback}):
                    sync = load_script(bundle / 'scripts/case_sync.py')
                scenario(Session(sync, temp))

    def test_pull_uses_verified_plan_and_preserves_backup(self):
        def scenario(s):
            s.bind()
            s.remote[0]['children'][0]['data']['text'] = '正常登录'
            s.remote[0]['children'][0]['children'][0]['data']['text'] = '输入更新后的凭证'
            code, plan = s.invoke('pull')
            self.assertEqual(0, code)
            self.assertEqual('remote_changed', plan['state'])
            self.assertTrue(plan['outline_changed'])
            self.assertEqual(MARKDOWN, s.full.read_text(encoding='utf-8'))
            code, result = s.invoke('pull', '--apply', plan['plan'])
            self.assertEqual(0, code, result)
            self.assertIn('正常登录', s.full.read_text(encoding='utf-8'))
            self.assertIn('- 输入更新后的凭证', s.full.read_text(encoding='utf-8'))
            self.assertEqual(MARKDOWN, Path(result['backup']).read_text(encoding='utf-8'))
            self.assertEqual('in_sync', s.invoke('check')[1]['state'])
            self.assertEqual({'testCaseDetail'}, {call[0] for call in s.calls})
        self.exercise(scenario)

    def test_unbound_drift_and_two_sided_conflict(self):
        def scenario(s):
            s.full.write_text(MARKDOWN + NEW_POINT, encoding='utf-8')
            self.assertEqual('unbound', s.invoke('check')[1]['state'])
            self.assertNotEqual(0, s.invoke('push', '--modifier', 'tester')[0])
            self.assertFalse(s.baseline.exists())
            s.full.write_text(MARKDOWN, encoding='utf-8')
            s.bind()
            s.full.write_text(MARKDOWN + NEW_POINT, encoding='utf-8')
            s.remote[0]['children'][0]['data']['text'] = '人工改名'
            self.assertEqual('both_changed', s.invoke('check')[1]['state'])
            self.assertNotEqual(0, s.invoke('push', '--modifier', 'tester')[0])
            self.assertNotIn('batchAddNode', {call[0] for call in s.calls})
        self.exercise(scenario)

    def test_push_only_appends_to_existing_parent_and_verifies_readback(self):
        def scenario(s):
            s.bind()
            base = s.baseline.read_bytes()
            s.remote[0]['children'][0]['data'].update(priority=1, note='人工维护')
            s.full.write_text(MARKDOWN + NEW_POINT, encoding='utf-8')
            code, plan = s.invoke('push', '--modifier', 'tester')
            self.assertEqual(0, code, plan)
            self.assertEqual(3, plan['added_nodes'])
            self.assertEqual(base, s.baseline.read_bytes())
            code, result = s.invoke('push', '--modifier', 'tester', '--apply', plan['plan'])
            self.assertEqual(0, code, result)
            writes = [arguments for method, arguments, _ in s.calls if method == 'batchAddNode']
            self.assertEqual(1, len(writes))
            self.assertEqual('node-0', writes[0]['parentNodeId'])
            self.assertEqual('失败', writes[0]['nodeTreeList'][0]['data']['text'])
            self.assertEqual('人工维护', s.remote[0]['children'][0]['data']['note'])
            self.assertEqual('in_sync', s.invoke('check')[1]['state'])
        self.exercise(scenario)

    def test_stale_preview_and_local_edit_are_blocked(self):
        def scenario(s):
            s.bind()
            s.remote[0]['children'][0]['data']['text'] = '搬山改名'
            _, plan = s.invoke('pull')
            s.remote[0]['children'][0]['data']['text'] = '再次改名'
            self.assertNotEqual(0, s.invoke('pull', '--apply', plan['plan'])[0])
            self.assertEqual(MARKDOWN, s.full.read_text(encoding='utf-8'))
            s.remote[0]['children'][0]['data']['text'] = '成功'
            s.full.write_text(MARKDOWN.replace('1. 登录成功', '1. 保持已登录'), encoding='utf-8')
            self.assertNotEqual(0, s.invoke('push', '--modifier', 'tester')[0])
            self.assertNotIn('batchAddNode', {call[0] for call in s.calls})
        self.exercise(scenario)

    def test_unknown_write_blocks_replay_and_keeps_baseline(self):
        def scenario(s):
            s.bind()
            before = s.baseline.read_bytes()
            s.full.write_text(MARKDOWN + NEW_POINT, encoding='utf-8')
            _, plan = s.invoke('push', '--modifier', 'tester')
            s.fail_write = True
            self.assertNotEqual(0, s.invoke('push', '--modifier', 'tester', '--apply', plan['plan'])[0])
            self.assertTrue(s.invoke('check')[1]['pending_push'])
            self.assertNotEqual(0, s.invoke('push', '--modifier', 'tester', '--apply', plan['plan'])[0])
            self.assertEqual(before, s.baseline.read_bytes())
            self.assertEqual(1, sum(method == 'batchAddNode' for method, _, _ in s.calls))
        self.exercise(scenario)

    def test_unmatched_readback_keeps_baseline(self):
        def scenario(s):
            s.bind()
            before = s.baseline.read_bytes()
            s.full.write_text(MARKDOWN + NEW_POINT, encoding='utf-8')
            _, plan = s.invoke('push', '--modifier', 'tester')
            s.bad_readback = True
            code, result = s.invoke('push', '--modifier', 'tester', '--apply', plan['plan'])
            self.assertNotEqual(0, code)
            self.assertTrue(result['pending_push'])
            self.assertEqual(before, s.baseline.read_bytes())
        self.exercise(scenario)

    def test_partial_push_reports_verified_batch_and_requires_reconciliation(self):
        def scenario(s):
            second_scene = MARKDOWN[MARKDOWN.index('## 场景1'):].replace('场景1', '场景2').replace('测试点1.1', '测试点2.1')
            second_tree = s.sync.parse_local(MARKDOWN + '\n' + second_scene)[1]
            second_tree['data']['id'] = 'second-scene'
            s.remote.append(second_tree)
            s.full.write_text(MARKDOWN + '\n' + second_scene, encoding='utf-8')
            s.bind()
            baseline = s.baseline.read_bytes()
            s.full.write_text(MARKDOWN + NEW_POINT + '\n' + second_scene
                              + NEW_POINT.replace('测试点1.2', '测试点2.2'), encoding='utf-8')
            _, plan = s.invoke('push', '--modifier', 'tester')
            self.assertEqual(['1', '2'], plan['parent_paths'])
            rpc = s.rpc

            def reject_second(method, arguments, *, endpoint):
                s.fail_write = method == 'batchAddNode' and arguments.get('parentNodeId') == 'second-scene'
                return rpc(method, arguments, endpoint=endpoint)

            s.rpc = reject_second
            code, result = s.invoke('push', '--modifier', 'tester', '--apply', plan['plan'])
            self.assertNotEqual(0, code)
            self.assertEqual(1, result['verified_batches'])
            self.assertEqual(baseline, s.baseline.read_bytes())
            self.assertEqual('both_changed', s.invoke('check')[1]['state'])
        self.exercise(scenario)

    def test_pull_preserves_empty_scenes_and_infers_standard_unlabeled_points(self):
        def scenario(s):
            s.remote.append({'data': {'text': '待补充'}, 'children': []})
            for node, _ in s.sync.writeback.iter_nodes(s.remote):
                node['data'].pop('resource', None)
            _, plan = s.invoke('pull')
            self.assertEqual('preview', plan['result'])
            code, result = s.invoke('pull', '--apply', plan['plan'])
            self.assertEqual(0, code, result)
            self.assertIn('## 场景2：待补充', s.full.read_text(encoding='utf-8'))
        self.exercise(scenario)

    def test_ambiguous_tree_empty_tree_and_wrong_endpoint_preserve_local(self):
        def scenario(s):
            s.bind()
            self.assertNotEqual(0, s.invoke('check', endpoint='https://different.test/mcp')[0])
            s.remote[0]['children'].append({'data': {'text': '任意节点', 'resource': []}, 'children': []})
            self.assertNotEqual(0, s.invoke('pull')[0])
            s.remote.clear()
            self.assertNotEqual(0, s.invoke('pull')[0])
            self.assertEqual(MARKDOWN, s.full.read_text(encoding='utf-8'))
        self.exercise(scenario)

    def test_standalone_bundles_ship_identical_sync_script(self):
        self.assertEqual(*[bundle.joinpath('scripts/case_sync.py').read_bytes() for bundle in BUNDLES])
