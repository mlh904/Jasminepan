"""纯逻辑回归：只载入无副作用函数/方法，不导入应用运行时，不打开数据库或网络。"""
from __future__ import annotations

import threading
import ast
import importlib.util
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace, ModuleType
import unittest
from unittest.mock import patch
from datetime import datetime, date
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent

def load_functions(relative, names, namespace=None):
    tree = ast.parse((ROOT / relative).read_text())
    nodes = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            nodes.append(node)
    assert {n.name for n in nodes} == set(names)
    ns = dict(namespace or {})
    exec(compile(ast.fix_missing_locations(ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), *nodes], type_ignores=[])), relative, 'exec'), ns)
    return ns

spec = importlib.util.spec_from_file_location('backfill', ROOT / 'backend/app/services/drama_backfill.py')
backfill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backfill)

class MagicRename:
    def __init__(self, **kwargs): pass
    def set_taskname(self, name): pass
    def magic_regex_conv(self, pattern, replace): return pattern, replace
    def sub(self, pattern, replace, name): return name
    def is_exists(self, name, names, ignore_extension):
        return name in names


def guess_numbers(name, **kwargs):
    match = re.search(r'S(\d+)E(\d+)', name, re.I)
    return tuple(map(int, match.groups())) if match else (None, None)

class BackfillTests(unittest.TestCase):
    def test_required_examples(self):
        for snapshot, latest, expected in [
            ((1, 48), (1, 51), [(1, 49), (1, 50), (1, 51)]),
            ((1, 203), (1, 203), []),
            ((7, 2), (7, 5), [(7, 3), (7, 4), (7, 5)]),
        ]:
            with self.subTest(snapshot=snapshot, latest=latest):
                self.assertEqual(backfill.compute_missing_episodes(snapshot, latest), expected)

    def test_tmdb_endpoint_checks_season_details_and_future_dates(self):
        payload = {"last_episode_to_air": {"season_number":7,"episode_number":4,"air_date":"2026-12-05"}, "next_episode_to_air": {"season_number":7,"episode_number":5,"air_date":"2026-12-12"}, "seasons_full":[{"season_number":7,"episodes":[{"episode_number":5,"air_date":"2026-12-08"}]}]}
        self.assertEqual(backfill.latest_aired_episode(payload, "2026-12-08", 7), (7,5))
        payload['seasons_full'] = []
        self.assertEqual(backfill.latest_aired_episode(payload, "2026-12-08", 7), (7,4))
        self.assertIsNone(backfill.latest_aired_episode(payload, "2026-12-08", 6))

    def test_receipts_and_minimum_do_not_change_range(self):
        self.assertEqual(backfill.compute_missing_episodes((1, 48), (1, 51), {(1, 49), (1, 51)}, 999), [(1, 49), (1, 50), (1, 51)])

    def test_empty_snapshot_and_reverse_range(self):
        self.assertEqual(backfill.compute_missing_episodes(None, (1, 51)), [])
        self.assertEqual(backfill.compute_missing_episodes((1, 52), (1, 51)), [])

    def test_cross_season(self):
        self.assertEqual(backfill.compute_missing_episodes((6, 11), (7, 2), season_episode_counts={6: 12}), [(6, 12), (7, 1), (7, 2)])

    def test_start_is_snapshot_not_receipt(self):
        class Field:
            def __eq__(self, value): return self
        model = ModuleType('app.models.task_savepath_snapshot')
        model.TaskSavepathSnapshot = SimpleNamespace(task_uid=Field())
        row = SimpleNamespace(saved_latest_season=1, saved_latest_episode=48, successful_transfers_json='[{"season":1,"episode":51}]')
        db = SimpleNamespace(query=lambda *_: db, filter=lambda *_: db, first=lambda: row)
        task = SimpleNamespace(id=2, task_uid='test', task_type='drama')
        executor = SimpleNamespace(_task_to_dict=lambda _: {'task_type': 'drama', 'task_uid': 'test'}, _tmdb_completion_info=lambda _: ('Returning Series',1,51), _read_with_session=lambda fn: fn(db))
        with patch.dict(sys.modules, {'app.models.task_savepath_snapshot': model}):
            self.assertEqual(backfill.compute_task_backfill(executor, task)['missing'], [(1,49),(1,50),(1,51)])
            row.saved_latest_episode = None
            result = backfill.compute_task_backfill(executor, task)
            self.assertEqual(result['missing'], [])
            self.assertIn('为空', result['reason'])

    def test_transfer_scope_initialized_and_forced_all(self):
        fn = load_functions('backend/app/extensions/runtime/task_executor.py', ['_configure_drama_transfer_scope'])['_configure_drama_transfer_scope']
        lines=[]
        log=SimpleNamespace(line=lines.append)
        task={'extra': {'runweek_mode':'auto','transfer_scope':'today'}, 'startfid':'old', 'skip_transferred_history_enabled':True}
        original=task['extra']
        values=fn(task, [(1,49)], log)
        self.assertFalse(values[-1])
        self.assertEqual(task['extra']['transfer_scope'],'all')
        self.assertTrue(task['extra']['allow_once'])
        self.assertEqual(original['transfer_scope'],'today')
        self.assertEqual(task['startfid'],'')
        self.assertFalse(task['skip_transferred_history_enabled'])
        self.assertTrue(fn({'extra':{'runweek_mode':'auto'}}, None, log)[-1])
        self.assertFalse(fn({}, None, log)[-1])

    def test_backfill_bypasses_weekday(self):
        fn=load_functions('backend/app/extensions/runtime/drama_executor.py', ['evaluate_drama_schedule_skip_reason','_parse_enddate'], {'datetime':datetime,'ZoneInfo':ZoneInfo})['evaluate_drama_schedule_skip_reason']
        self.assertIsNone(fn({'extra':{'runweek_mode':'auto','allow_once':True}}))

    def test_share_missing_middle_continues_and_receipt_not_skipped(self):
        ns=load_functions('backend/app/extensions/runtime/drama_executor.py', ['_plan_transfer'], {'re':re,'os':os,'MagicRename':MagicRename,'DramaPlanItem':lambda **kw:SimpleNamespace(**kw),'_get_fid':lambda f:f['fid'],'_get_name':lambda f:f['file_name'],'_get_fid_token':lambda f:None,'_get_updated_at':lambda f:None,'_is_dir':lambda f:False})
        module=ModuleType('app.extensions.runtime.guessit_fallback');module.guessit_episode_numbers=guess_numbers
        lines=[]
        task={'tmdb_backfill_episodes':[(1,49),(1,50),(1,51)], 'tmdb_successful_transfers':[(1,51)], 'tmdb_media_type':'tv'}
        executor=SimpleNamespace(task_data=task, _selected_resource_season=lambda:None, _min_episode=lambda:999, _successful_episodes=lambda:{(1,51)}, _effective_ignore_extension=lambda:False, _uses_tv_episode_rule=lambda:False, _is_history_transferred=lambda **_:False, _line=lines.append)
        files=[{'fid':str(e),'file_name':f'S01E{e}.mkv'} for e in (48,49,51,52)]
        with patch.dict(sys.modules, {'app.extensions.runtime.guessit_fallback': module}):
            plan=ns['_plan_transfer'](executor,share_files=files,dest_file_list=[])
        self.assertEqual([p.target_name for p in plan],['S01E49.mkv','S01E51.mkv'])
        self.assertEqual(backfill.missing_in_share_from_log(lines),{(1,50)})

    def test_old_receipt_does_not_count_as_current_success(self):
        self.assertEqual(backfill.transferred_from_tree(None),set())
        tree=SimpleNamespace(_transferred_history_entries=[{'target_name':'S01E49.mkv'}])
        actual=backfill.transferred_from_tree(tree)
        result=backfill.classify_backfill_outcome([(1,49),(1,50),(1,51)],actual,{(1,50)})
        self.assertEqual(result,{'transferred':[(1,49)],'missing_in_share':[(1,50)],'failed':[(1,51)]})

    def test_actual_transfer_advances_snapshot_then_sync_cannot_lower_it(self):
        import json
        class Field:
            def __eq__(self, value): return self
        model = SimpleNamespace(task_uid=Field())
        row = SimpleNamespace(saved_latest_season=1, saved_latest_episode=48, saved_latest_name='E48', successful_transfers_json=None)
        db = SimpleNamespace(execute=lambda *_: db, scalar_one_or_none=lambda: row)
        ns = load_functions('backend/app/services/task_savepath_snapshot.py', ['record_successful_transfers','preserve_saved_progress'], {'json':json, 'datetime':datetime, 'BEIJING_TZ':ZoneInfo('Asia/Shanghai'), 'TaskSavepathSnapshot':model, 'select':lambda *_:SimpleNamespace(where=lambda *_:None), '_normalize_successful_transfers':lambda _:[], '_merge_successful_transfers':lambda old,new:new})
        ns['record_successful_transfers'](db,task_uid='test',episodes=[(1,51)],date_str='2026-12-08',saved_at='test',saved_names_by_episode={(1,51):['S01E51.mkv']})
        self.assertEqual((row.saved_latest_season,row.saved_latest_episode),(1,51))
        self.assertEqual(ns['preserve_saved_progress']((row.saved_latest_season,row.saved_latest_episode,row.saved_latest_name),(1,48,'E48')),(1,51,'S01E51.mkv'))

    def test_sync_preserves_highest_progress_without_receipts(self):
        fn=load_functions('backend/app/services/task_savepath_snapshot.py',['preserve_saved_progress'])['preserve_saved_progress']
        self.assertEqual(fn((1,51,'E51'),(1,48,'E48')),(1,51,'E51'))
        self.assertEqual(fn((1,48,'E48'),(1,51,'E51')),(1,51,'E51'))
        self.assertEqual(fn((1,51,'E51'),(None,None,None)),(1,51,'E51'))
        self.assertEqual(fn((None,None,None),(7,2,'E2')),(7,2,'E2'))



class _FakeExecutionLog:
    def __init__(self, *args, **kwargs):
        self.lines = []


def _stub_execution_log():
    import sys, types
    for name in ('app', 'app.extensions', 'app.extensions.runtime'):
        sys.modules.setdefault(name, types.ModuleType(name))
    mod = types.ModuleType('app.extensions.runtime.execution_log')
    mod.ExecutionLog = _FakeExecutionLog
    sys.modules['app.extensions.runtime.execution_log'] = mod


class _FakeBackfillExecutor:
    """只按 plan 行事的假执行器：不碰数据库、不碰网络、不转存。"""

    def __init__(self, plan):
        self.plan = plan  # {task_id: {'snapshot': (s, e), 'tmdb': (s, e), 'transferred': [(s, e), ...]}}
        self.calls = []
        self._current_snapshot = None

    def _task_to_dict(self, task):
        self._current_snapshot = self.plan[task.id]['snapshot']
        return {'task_type': 'drama', 'task_uid': task.task_uid,
                'tmdb_run_detail': {'detail': {'seasons': []}}}

    def _tmdb_completion_info(self, task_data):
        season, ep = self.plan[self._current_id]['tmdb']
        return ('ok', season, ep)

    def _read_with_session(self, fn):
        return self._current_snapshot

    def run_task(self, task, backfill_episodes=None, log=None, **kwargs):
        self.calls.append((task.id, list(backfill_episodes or [])))
        transferred = self.plan[task.id]['transferred']
        task._runtime_tree = SimpleNamespace(_transferred_history_entries=[
            {'target_name': f'S{s:02d}E{e:02d}.mkv'} for s, e in transferred])
        return SimpleNamespace(message='执行完成', run_log=[])


class BackfillStreamTests(unittest.TestCase):
    def setUp(self):
        _stub_execution_log()
        # _tmdb_completion_info 需要知道当前是哪个任务：用 task_uid 映射
        self._by_uid = {}

    def _make_executor(self, plan):
        ex = _FakeBackfillExecutor(plan)
        orig_to_dict = ex._task_to_dict
        def _to_dict(task):
            ex._current_id = task.id
            return orig_to_dict(task)
        ex._task_to_dict = _to_dict
        return ex

    def _task(self, task_id, name):
        return SimpleNamespace(id=task_id, taskname=name, task_uid=f'uid-{task_id}')

    def test_progress_events_and_summary(self):
        plan = {
            1: {'snapshot': (1, 12), 'tmdb': (1, 15), 'transferred': [(1, 13), (1, 14), (1, 15)]},
            2: {'snapshot': (1, 5), 'tmdb': (1, 5), 'transferred': []},
            3: {'snapshot': (1, 20), 'tmdb': (1, 22), 'transferred': [(1, 21), (1, 22)]},
        }
        tasks = [self._task(1, '剧A'), self._task(2, '剧B'), self._task(3, '剧C')]
        events = []
        summary = backfill.run_drama_backfill(
            SimpleNamespace(), tasks, executor=self._make_executor(plan),
            on_progress=events.append)
        self.assertEqual([e['type'] for e in events],
                         ['task_start', 'task_done', 'task_done', 'task_start', 'task_done'])
        self.assertEqual([e['index'] for e in events], [0, 0, 1, 2, 2])
        self.assertTrue(all(e['total'] == 3 for e in events))
        self.assertEqual(summary['total_tasks'], 3)
        self.assertEqual(summary['total_missing'], 5)
        self.assertEqual(summary['total_transferred'], 5)
        self.assertEqual(summary['total_missing_in_share'], 0)
        self.assertEqual(summary['total_failed'], 0)
        lines = {r['task_name']: backfill.backfill_task_summary_line(r) for r in summary['tasks']}
        self.assertIn('已补 3 集', lines['剧A'])
        self.assertEqual(lines['剧B'], '剧B：没有缺集')
        self.assertIn('已补 2 集', lines['剧C'])

    def test_second_concurrent_backfill_is_rejected(self):
        started = threading.Event()
        release = threading.Event()
        plan = {1: {'snapshot': (1, 1), 'tmdb': (1, 2), 'transferred': [(1, 2)]}}
        ex = self._make_executor(plan)
        orig_run = ex.run_task
        def blocking_run_task(task, **kwargs):
            started.set()
            release.wait(timeout=10)
            return orig_run(task, **kwargs)
        ex.run_task = blocking_run_task
        results = {}
        def first():
            results['summary'] = backfill.run_drama_backfill(
                SimpleNamespace(), [self._task(1, '剧A')], executor=ex)
        t = threading.Thread(target=first)
        t.start()
        self.assertTrue(started.wait(timeout=10), '第一次补齐没有开始转存')
        with self.assertRaises(backfill.BackfillAlreadyRunningError):
            backfill.run_drama_backfill(SimpleNamespace(), [self._task(1, '剧A')], executor=ex)
        release.set()
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        self.assertEqual(results['summary']['total_transferred'], 1)
        # 第一次跑完后锁已释放，可以再跑一次
        again = backfill.run_drama_backfill(SimpleNamespace(), [self._task(1, '剧A')], executor=ex)
        self.assertEqual(again['total_transferred'], 1)

if __name__ == '__main__':
    unittest.main(verbosity=2)
