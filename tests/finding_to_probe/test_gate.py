"""Exercise the offline CLI on a tiny independent project with no reviewer."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
CONTROL = 'tests/test_math.py::test_control'
PROBE = 'tests/test_new.py::test_total'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def put(path, data):
    path.write_text(json.dumps(data))
    return {'path': str(path), 'sha256': sha(path.read_bytes())}


class GateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.base = self.root / 'old'
        self.work = self.root / 'work'
        self.green = self.root / 'new'
        self.report = self.root / 'review.md'
        self.report.write_text('### F-01 [P1 / Major] total\n### F-02 [P2 / Minor] later\n')
        self.sentinel = self.root / 'rounds.json'
        self.sentinel.write_text('{"math":{"successes":2,"attempts":2}}')
        self.sentinel.chmod(0)
        (self.base / 'tests').mkdir(parents=True)
        (self.base / 'maths.py').write_text('def total(): return 0\n')
        (self.base / 'tests/test_math.py').write_text('def test_control(): assert True\n')
        for source in self.base.rglob('*.py'):
            source.chmod(0o644)
        shutil.copytree(self.base, self.green)
        (self.green / 'maths.py').write_text('def total(): return 3\n')
        self.test_file = self.root / 'test_new.py'
        self.test_file.write_text("from maths import total\n\ndef test_total():\n    assert total() == 3, 'wrong sum'\n")
        self.spec_path = self.root / 'spec.json'
        self.spec = self.make_spec()

    def make_spec(self):
        from tools.finding_to_probe import core
        from tools.finding_to_probe.pytest_adapter import interpreter
        manifest = core.snapshot(self.base)
        entries = [dict(id='F-01', severity='P1', source_line=1),
                   dict(id='F-02', severity='P2', source_line=2)]
        register = dict(review_sha256=sha(self.report.read_bytes()), artifact_key='math', gate_id='g')
        review = dict(register, review_path=str(self.report), summary=None,
                      register=put(self.root / 'register.json', dict(register, entries=entries)))
        findings = [dict(e, disposition=decision, waiver_owner=None, waiver_reason=None, approval=None)
                    for e, decision in zip(entries, ['required_fix', 'deferred'])]
        expected = dict(when='call', allowed_exc_types=['AssertionError'],
                        message_contains_all=['wrong sum'], test_line=4)
        probe = dict(id='sum', finding_id='F-01', nodeid=PROBE, expected_red=expected)
        return dict(version=1, review=review, findings=findings, timeout_s=45,
                    base=dict(base_snapshot_dir=str(self.base),
                              manifest=put(self.root / 'tree.json', manifest)),
                    base_tree_sha256=core.digest(manifest), runner_sha256=core.runner_hash(),
                    test_files=[dict(source=str(self.test_file), destination='tests/test_new.py',
                                     sha256=sha(self.test_file.read_bytes()), mode=420)],
                    allowed_changes=['maths.py'],
                    adapter=dict(interpreter(sys.executable), kind='pytest', probes=[probe],
                                 pytest_args=['-q', '-p', 'no:cacheprovider', 'tests'],
                                 positive_controls=[CONTROL], regression_nodes=[], extra_commands=[]))

    def cli(self, command, *args, code=0):
        run = subprocess.run([sys.executable, '-B', '-m', 'tools.finding_to_probe', command,
                              '--work-dir', str(self.work), *args], cwd=ROOT,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, code, (run.stdout, run.stderr))
        result = json.loads(run.stdout)
        self.assertEqual(result['status'], ['PASS', 'FAIL', 'BLOCKED'][code])
        return result

    def freeze(self, code=0):
        put(self.spec_path, self.spec)
        out = self.cli('freeze', '--spec', self.spec_path, '--register-sha256',
                       self.spec['review']['register']['sha256'], code=code)
        if not code:
            self.pins = ['--spec-sha256', out['spec_sha256'], '--freeze-sha256', out['freeze_sha256']]
        return out

    def red(self, code=0):
        return self.cli('verify-red', *self.pins, code=code)

    def verify(self, red, code=0):
        return self.cli('verify-green', *self.pins, '--candidate-dir', self.green,
                        '--red-receipt-sha256', red['receipt_sha256'], code=code)

    def test_round_trip_cache_and_tampering(self):
        self.freeze()
        red = self.red()
        self.assertEqual(self.red(), red)
        green = self.verify(red)
        self.assertEqual(self.verify(red), green)
        result = json.loads(Path(green['receipt']).read_bytes())
        self.assertEqual([x['status'] for x in result['findings']], ['VERIFIED', 'OPEN'])
        self.assertEqual(result['red_receipt_sha256'], red['receipt_sha256'])
        self.sentinel.chmod(0o600)
        self.assertEqual(json.loads(self.sentinel.read_bytes())['math']['attempts'], 2)
        self.verify(dict(red, receipt_sha256='0'*64), 2)
        (self.green / 'tests/test_new.py').write_text('def test_total(): pass')
        self.verify(red, 2)
        (self.green / 'tests/test_new.py').unlink()
        Path(red['receipt']).with_name('report.md').write_text('replacement')
        self.verify(red, 2)

    def test_git_base_and_regression(self):
        for args in [['init', '-q'], ['add', '.'], ['-c', 'user.name=Test', '-c',
                     'user.email=test@example.org', 'commit', '-qm', 'fixture']]:
            subprocess.run(['git', *args], cwd=self.base, check=True)
        ref = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=self.base, text=True).strip()
        from tools.finding_to_probe import core
        self.spec.update(base=dict(repo=str(self.base), base_ref=ref),
                         base_tree_sha256=core.digest(core.git_tree(self.base, ref)))
        (self.base / 'maths.py').write_text('raise Exception()')
        self.freeze()
        red = self.red()
        (self.green / 'maths.py').chmod(0o600)
        self.assertIn('candidate_scope', self.verify(red, 2)['reasons'])
        for path in self.green.rglob('*.py'):
            path.chmod(0o644)
        (self.green / 'maths.py').write_text('def total(): return 2\n')
        self.verify(red, 1)
        (self.green / 'maths.py').write_text('def total(): return 3\n')
        self.verify(red)

    def test_invalid_red(self):
        for body in ["raise ImportError('wrong sum')", "raise NameError('wrong sum')",
                     "raise type('AssertionError', (Exception,), {})('wrong sum')",
                     "assert False, 'wrong cause'", "pass", "\n    assert False, 'wrong sum'"]:
            with self.subTest(body=body):
                self.work = self.root / sha(body.encode())
                self.test_file.write_text('import pytest\n\ndef test_total():\n    '+body+'\n')
                self.spec['test_files'][0]['sha256'] = sha(self.test_file.read_bytes())
                self.freeze()
                self.assertIn('invalid_red', self.red(1)['reasons'])

    def test_reject_unbound_inputs(self):
        original = self.spec
        for kind in ['omit', 'downgrade', 'orphan', 'no_waiver', 'stray_owner', 'change_test',
                     'overlap', 'extra', 'symlink', 'unknown_field', 'bad_runner']:
            with self.subTest(kind=kind):
                self.spec = copy.deepcopy(original)
                self.work = self.root / kind
                findings, adapter = self.spec['findings'], self.spec['adapter']
                if kind == 'omit':
                    findings.pop()
                elif kind == 'downgrade':
                    findings[0]['severity'] = 'P3'
                elif kind == 'orphan':
                    adapter['probes'][0]['finding_id'] = 'F-02'
                elif kind == 'no_waiver':
                    findings[1]['disposition'] = 'false_positive'
                elif kind == 'stray_owner':
                    findings[1]['waiver_owner'] = 'nobody'
                elif kind == 'change_test':
                    self.spec['allowed_changes'] = ['tests/test_math.py']
                elif kind == 'overlap':
                    adapter['positive_controls'] = [PROBE]
                elif kind == 'extra':
                    adapter['extra_commands'] = [['echo', 'oops']]
                elif kind == 'symlink':
                    link = self.root / 'symbolic'
                    link.symlink_to(self.test_file)
                    self.spec['test_files'][0]['source'] = str(link)
                elif kind == 'unknown_field':
                    self.spec['other'] = True
                elif kind == 'bad_runner':
                    self.spec['runner_sha256'] = '0'*64
                self.freeze(2)

    def test_conflict_and_recovery_never_launch_a_second_run(self):
        from tools.finding_to_probe import core
        self.freeze()
        with core.locked(self.work):
            self.assertIn('busy', self.red(2)['reasons'])
        self.assertFalse((self.work / 'runs').exists())
        red = self.red()
        folder = Path(red['receipt']).parent
        (folder / 'gate_receipt.json').unlink()
        self.assertIn('unknown_outcome', self.red(2)['reasons'])
        self.assertFalse((folder / 'gate_receipt.json').exists())

    def test_waiver_requires_evidence_and_cannot_close_manual_item(self):
        finding = self.spec['findings'][1]
        finding.update(disposition='false_positive', waiver_owner='reviewer', waiver_reason='proof')
        approval = {k: finding[k] for k in ['id', 'severity', 'disposition', 'waiver_owner', 'waiver_reason']}
        approval['review_sha256'] = self.spec['review']['review_sha256']
        finding['approval'] = put(self.root / 'decision.json', dict(approval, id='F-01'))
        self.freeze(2)
        finding['approval'] = put(self.root / 'decision.json', approval)
        self.freeze()
        result = json.loads(Path(self.red()['receipt']).read_text())
        self.assertEqual(result['findings'][1]['status'], 'WAIVED')
        self.work = self.root / 'manual'
        finding.update(disposition='manual_only', waiver_owner=None, waiver_reason=None, approval=None)
        self.freeze()
        self.assertIn('manual_only', self.red(2)['reasons'])

    def test_header_cannot_be_dropped_from_both_inputs(self):
        self.spec['findings'].pop()
        register = Path(self.spec['review']['register']['path'])
        data = json.loads(register.read_bytes())
        data['entries'].pop()
        self.spec['review']['register'] = put(register, data)
        self.assertIn('report_mismatch', self.freeze(2)['reasons'])

    def test_duplicate_node_or_missing_binding(self):
        self.spec['adapter']['regression_nodes'] = [CONTROL]
        self.assertIn('duplicate_node', self.freeze(2)['reasons'])
        self.spec['adapter']['regression_nodes'] = []
        self.spec['findings'][1]['disposition'] = 'required_fix'
        self.assertIn('unbound_finding', self.freeze(2)['reasons'])

    def test_setup_failure_and_skips_never_count_as_red(self):
        for body in ["def setup_function(): assert False, 'wrong sum'",
                     "import pytest\npytest.skip('skip', allow_module_level=True)",
                     "raise RuntimeError('broken import')"]:
            with self.subTest(body=body):
                self.work = self.root / sha(body.encode())
                self.test_file.write_text(body + "\n\ndef test_total():\n    assert False, 'wrong sum'\n")
                self.spec['test_files'][0]['sha256'] = sha(self.test_file.read_bytes())
                self.freeze()
                self.assertIn('invalid_red', self.red(1)['reasons'])

    def test_runner_hash_covers_init_and_schemas(self):
        from tools.finding_to_probe import files
        from unittest.mock import patch
        package = self.root / 'tools/finding_to_probe'
        docs = self.root / 'docs/plans/finding-to-probe'
        shutil.copytree(files.PACKAGE, package)
        shutil.copytree(files.DOCS, docs)
        with patch.multiple(files, PACKAGE=package, DOCS=docs, REPO=self.root):
            before = files.runner_hash()
            for path in (package / '__init__.py', docs / 'gate_spec.schema.json',
                         docs / 'gate_receipt.schema.json', package.parent / '__init__.py'):
                old = path.read_bytes() if path.exists() else b''
                path.write_bytes(old + b'\n')
                self.assertNotEqual(files.runner_hash(), before)
                if old:
                    path.write_bytes(old)
                else:
                    path.unlink()
                self.assertEqual(files.runner_hash(), before)

    def test_inputs_and_outputs_are_separate(self):
        self.work = self.base / 'output'
        self.freeze(2)
        self.assertFalse(self.work.exists())

    def test_frozen_tests_and_receipts_are_bound(self):
        self.freeze()
        path = self.work / 'frozen/red/tests/test_new.py'
        old = path.read_bytes()
        path.write_bytes(b'assert True')
        self.assertIn('freeze_changed', self.red(2)['reasons'])
        path.write_bytes(old)
        red = self.red()
        before = json.loads(Path(red['receipt']).read_bytes())
        before['observations'][0]['matched'] = False
        put(Path(red['receipt']), before)
        self.verify(red, 2)
        self.red(2)

    def test_prior_attempt_does_not_read_reviewer_or_mutate_state(self):
        from tools.finding_to_probe import core, inputs
        from unittest.mock import patch
        original = os.open
        def guard(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                self.assertNotEqual(Path(path).name, 'rounds.json')
            return original(path, *args, **kwargs)
        put(self.spec_path, self.spec)
        with patch('os.open', side_effect=guard), core.locked(self.work):
            f = inputs.freeze(self.work, self.spec_path, self.spec['review']['register']['sha256'])
            red = core.verify(self.work, f['spec_sha256'], f['freeze_sha256'])
            self.assertEqual(red['status'], 'PASS')
            with patch('tools.finding_to_probe.pytest_adapter.run', side_effect=AssertionError):
                self.assertEqual(core.verify(self.work, f['spec_sha256'], f['freeze_sha256']), red)

    def test_timeout_is_terminal_and_replayed_read_only(self):
        self.test_file.write_text('import time\n\ndef test_total():\n    time.sleep(10)\n')
        self.spec['test_files'][0]['sha256'] = sha(self.test_file.read_bytes())
        self.spec['timeout_s'] = 1
        self.freeze()
        result = self.red(2)
        self.assertIn('timeout', result['reasons'])
        self.assertEqual(self.red(2), result)

    def test_removed_regression_or_forged_junit_is_detected(self):
        from tools.finding_to_probe.pytest_adapter import evaluate
        self.freeze()
        folder = Path(self.red()['receipt']).parent
        evidence = {p.name: json.loads(p.read_bytes()) for p in folder.glob('*.json')}
        for field in ('reports', 'events', 'nodes'):
            fake = copy.deepcopy(evidence)
            fake['observer.json'][field].pop()
            self.assertIn('invalid_red', evaluate(self.spec['adapter'], 'red', fake)[2])
        fake = copy.deepcopy(evidence)
        fake['junit.json']['rows'][0][-1] = 'skipped'
        self.assertIn('junit_mismatch', evaluate(self.spec['adapter'], 'red', fake)[2])
        self.spec['adapter']['positive_controls'] = ['tests/test_math.py::test_other']
        self.work = self.root / 'bad-list'
        self.freeze()
        self.assertIn('node_mismatch', self.red(1)['reasons'])

    def test_changed_copy_cannot_pass(self):
        self.test_file.write_text("from pathlib import Path\n\ndef test_total():\n"
                                  "    Path('maths.py').write_text('pass'); assert False, 'wrong sum'\n")
        self.spec['test_files'][0]['sha256'] = sha(self.test_file.read_bytes())
        self.freeze()
        self.assertIn('copy_changed', self.red(2)['reasons'])
        self.assertEqual((self.base / 'maths.py').read_text(), 'def total(): return 0\n')

    def test_duplicate_spec_keys_and_report_drift_rejected(self):
        put(self.spec_path, self.spec)
        self.spec_path.write_text('{"version":1,' + self.spec_path.read_text()[1:])
        result = self.cli('freeze', '--spec', self.spec_path, '--register-sha256',
                          self.spec['review']['register']['sha256'], code=2)
        self.assertIn('duplicate_key', result['reasons'])
        self.freeze()
        self.report.write_text('withdrawn')
        self.assertIn('asset_changed', self.red(2)['reasons'])
        self.assertFalse((self.work / 'runs').exists())

    def test_untrusted_runner_and_links_rejected(self):
        from tools.finding_to_probe import files
        for variant in ('soft', 'hard', 'case'):
            with self.subTest(variant=variant):
                folder = self.root / variant
                folder.mkdir()
                if variant == 'soft':
                    (folder / 'src.py').symlink_to(self.test_file)
                elif variant == 'hard':
                    os.link(self.test_file, folder / 'src.py')
                else:
                    with self.assertRaises(files.Blocked):
                        files.distinct(['src/A.py', 'src/a.py'])
                    continue
                with self.assertRaises(files.Blocked):
                    files.snapshot(folder)
                (folder / 'src.py').unlink()

    def test_collection_cannot_rewrite_and_restore_production(self):
        self.test_file.write_text(
            "import pathlib\n"
            "p = pathlib.Path('maths.py')\n"
            "p.write_text('pass' if p.read_text() != 'pass' else 'def total(): return 0\\n')\n"
            "def test_total(): assert False, 'wrong sum'\n")
        # Collection and execution are distinct processes. Toggle from the observed source,
        # so a post-test-only check would see the original file.
        self.spec['test_files'][0]['sha256'] = sha(self.test_file.read_bytes())
        self.freeze()
        self.assertIn('copy_changed', self.red(2)['reasons'])

    def test_indented_review_heading_cannot_hide_an_omission(self):
        review = self.spec['review']
        self.report.write_text('### F-01 [P1 / Major] total\n  ### F-02 [P2 / Minor] later\n')
        register = Path(review['register']['path'])
        data = json.loads(register.read_bytes())
        data['review_sha256'] = review['review_sha256'] = sha(self.report.read_bytes())
        data['entries'].pop()
        review['register'] = put(register, data)
        self.spec['findings'].pop()
        self.assertIn('report_mismatch', self.freeze(2)['reasons'])

    def test_summary_must_be_a_consistent_terminal_success(self):
        review = self.spec['review']
        good = dict(status='success', exit_code=0, resumable=False, handoff_path=None,
                    output_path=review['review_path'])
        for key, value in [('resumable', True), ('exit_code', 1), ('exit_code', False),
                           ('handoff_path', 'pending.md'), ('gate_id', 'unrelated')]:
            with self.subTest(key=key, value=value):
                self.work = self.root / f'work-{key}-{value}'
                review['summary'] = put(self.root / 'summary.json', {**good, key: value})
                self.assertIn('summary_identity', self.freeze(2)['reasons'])
        self.work = self.root / 'work-positive'
        review['summary'] = put(self.root / 'summary.json', good)
        self.freeze()

    def test_nested_conftests_share_the_local_tree(self):
        for root in (self.base, self.green):
            for name in ('conftest.py', 'tests/conftest.py'):
                (root / name).write_text('# pytest can load both as conftest\n')
                (root / name).chmod(0o644)
        self.spec = self.make_spec()
        self.freeze()
        self.verify(self.red())

    def test_external_module_collision_is_still_rejected(self):
        # The worker has already imported stdlib json before adding the project.
        path = self.base / 'json.py'
        path.write_text('# a different json module\n')
        path.chmod(0o644)
        self.spec = self.make_spec()
        self.freeze()
        self.assertIn('collection_mismatch', self.red(1)['reasons'])

    def test_summary_accepts_finite_metrics_only(self):
        review = self.spec['review']
        valid = dict(status='success', exit_code=0, resumable=False, output_path=str(self.report))
        for i, data in enumerate([b'[]', b'null', b'{}', json.dumps(dict(valid, output_path='other')).encode(),
                                  json.dumps(dict(valid, status='timeout')).encode(),
                                  *[json.dumps(dict(valid, cost=0)).replace('"cost": 0', '"cost": ' + token).encode()
                                    for token in ['NaN', 'Infinity', '-Infinity', '1e999']]]):
            with self.subTest(i=i):
                path = self.root / 'summary.json'
                path.write_bytes(data)
                review['summary'] = dict(path=str(path), sha256=sha(data))
                reason = 'summary_identity' if i < 5 else 'nonfinite_number'
                self.assertIn(reason, self.freeze(2)['reasons'])
        review['summary'] = put(self.root / 'summary.json', dict(valid, elapsed_seconds=12.34, cost_usd=0.0))
        self.freeze()

    def test_unexpected_pass_is_not_a_match(self):
        self.test_file.write_text('def test_total(): pass\n')
        self.spec['test_files'][0]['sha256'] = sha(self.test_file.read_bytes())
        self.freeze()
        path = Path(self.red(1)['receipt'])
        receipt = json.loads(path.read_bytes())
        call, = [row for row in receipt['observations'] if row['nodeid'] == PROBE and row['when'] == 'call']
        self.assertEqual(call['outcome'], 'passed')
        self.assertIs(call['matched'], False)
        self.assertIn('passed ✗', path.with_name('report.md').read_text())

    def test_private_bundle_under_group_writable_umask(self):
        from tools.finding_to_probe import inputs, core
        old = os.umask(0o002)
        self.addCleanup(os.umask, old)
        put(self.spec_path, self.spec)
        with core.locked(self.work):
            inputs.freeze(self.work, self.spec_path, self.spec['review']['register']['sha256'])
        bundle = self.work / 'frozen'
        for path in [bundle / 'spec.json', *(bundle / 'assets').rglob('*')]:
            if path.is_file():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((bundle / 'red/maths.py').stat().st_mode & 0o777, 0o644)

    def test_schema_requires_authority_even_for_minor_false_positives(self):
        from tools.finding_to_probe import inputs, files
        finding = self.spec['findings'][1]
        for severity in ['P0', 'P1', 'P2', 'P3']:
            with self.subTest(severity=severity):
                finding.update(disposition='false_positive', severity=severity)
                with self.assertRaises(files.Blocked):
                    inputs.schema('spec', self.spec)
        finding.update(disposition='deferred', severity='P2', waiver_owner='stray')
        with self.assertRaises(files.Blocked):
            inputs.schema('spec', self.spec)

    def car_summary(self, **changes):
        info = dict(status='success', exit_code=0, resumable=False, handoff_path=None,
                    output_path=str(self.report), review_sha256=sha(self.report.read_bytes()),
                    probe={'status': 'PENDING'})
        info.update(changes)
        ref = put(self.root / 'summary.json', info)
        self.spec['review']['summary'] = ref
        return ref['path']

    def route(self, path, reason='eligible', code=0):
        run = subprocess.run([sys.executable, '-B', '-m', 'tools.finding_to_probe', 'route',
                              '--work-dir', str(self.work), '--summary', path, '--reason', reason],
                             cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode, code, (run.stdout, run.stderr))
        return json.loads(run.stdout)

    def test_car_round_trip(self):
        path = self.car_summary()
        event = self.route(path)
        self.assertEqual(event['status'], 'SELECTED')
        self.assertEqual(event['review_sha256'], self.spec['review']['review_sha256'])
        self.assertEqual(self.route(path), event)
        self.freeze()
        self.route(path, 'documentation', 2)
        red = self.red()
        green = self.verify(red)
        self.assertEqual(json.loads(Path(green['receipt']).read_bytes())['review_sha256'],
                         event['review_sha256'])
        self.assertEqual(self.verify(red), green)

    def test_car_skip_and_missing_inputs_cannot_turn_green(self):
        path = self.car_summary()
        for reason, status, code in [('documentation', 'SKIPPED', 0), ('missing_inputs', 'BLOCKED', 2)]:
            self.work = self.root / reason
            event = self.route(path, reason, code)
            self.assertEqual(event['status'], status)
            self.assertEqual(event['reason'], reason)
            self.assertFalse((self.work / 'runs').exists())
            self.route(path, 'eligible', 2)
            self.freeze(2)

    def test_car_failed_red_stays_failed(self):
        path = self.car_summary()
        self.route(path)
        (self.base / 'maths.py').write_text('def total(): return 3\n')
        updated = self.make_spec()
        self.spec.update(base=updated['base'], base_tree_sha256=updated['base_tree_sha256'])
        self.freeze()
        failed = self.red(1)
        self.assertEqual(failed, self.red(1))
        self.route(path, 'simple_change', 2)
        self.verify(failed, 2)

    def test_car_report_drift_and_route_loss(self):
        path = self.car_summary()
        self.freeze(2)
        self.route(path)
        self.freeze()
        event = self.work / 'car.json'
        self.assertEqual(event.stat().st_mode & 0o777, 0o600)
        event.unlink()
        self.red(2)
        self.route(path, code=2)
        self.report.write_text('changed')
        self.work = self.root / 'other'
        self.route(path, code=2)

    def test_car_rejects_false_and_changed_handoff(self):
        for changes in [dict(review_sha256='0'*64), dict(exit_code=False), dict(resumable=True),
                        dict(probe={'status': 'SKIPPED'}), dict(status='failure'), dict(fix={})]:
            self.route(self.car_summary(**changes), code=2)
            self.assertFalse((self.work / 'car.json').exists())
        path = self.car_summary()
        self.route(path)
        self.spec['review']['summary'] = None
        self.freeze(2)
        self.car_summary(attempt=2)
        self.freeze(2)
        self.assertFalse((self.work / 'frozen').exists())
