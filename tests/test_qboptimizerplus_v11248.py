"""v1.12.48 停着不动的任务、媒体库目录沿用与重复下载的离线回归。"""

import json
import os
import re
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1123 import SchedulingCase
from test_qboptimizerplus_v11210 import DuplicateCase
from test_qboptimizerplus_v11230 import ContentCase
from test_qboptimizerplus_v1127 import MIB, SchedulingReplay
from test_qboptimizerplus_v1121 import GIB, Obj


class ReleaseTests(ContentCase):
    def test_version_matches_manifest(self):
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = package['QbOptimizerPlus']
        self.assertEqual(self.p.plugin_version, '1.12.48')
        self.assertEqual(plugin['version'], '1.12.48')
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.48')


class HolderYieldTests(ContentCase):
    """冷却中的半成品让位：普通任务也有一行上传保护记录，不能把“有记录”当成“保护中”。"""

    def setUp(self):
        super().setUp()
        self.slow = self.auto('slow', progress=.4)
        self.other = self.auto('other')
        self.p.data['slow_hard_cooldown'] = {'qb': {'slow': dict(added_on=self.slow.added_on,
                                                                until=self.clock.now + 3600)}}

    def guard(self, **fields):
        row = dict(added_on=self.slow.added_on, states={'0': 'LOCAL_PRESENT'}, unresolved=[], receipt_errors=[],
                   side_blocked=False, skipped=[])
        self.p.data['file_upload_guard'] = {'qb': {'slow': row | fields}}
        self.prepare()

    def test_ordinary_guard_row_lets_cooling_holder_yield(self):
        self.guard()
        self.assertFalse(self.p._sibling_conflict_for(self.other))
        # 冷却结束后重新占位，不会两个版本同时下。
        self.p.data['slow_hard_cooldown']['qb']['slow']['until'] = self.clock.now - 1
        self.prepare()
        self.assertTrue(self.p._sibling_conflict_for(self.other))

    def test_every_engaged_field_and_pending_upload_still_holds(self):
        for fields in (dict(guard_paused=True), dict(guard_pause_pending=True), dict(unresolved=[0]),
                       dict(side_blocked=True), dict(receipt_errors=[0]), dict(states={'0': 'UPLOAD_PENDING'}),
                       dict(states={'0': 'CONFIRMED', '1': 'TRANSFER_FAILED'})):
            with self.subTest(fields=fields):
                self.guard(**fields)
                self.assertTrue(self.p._sibling_conflict_for(self.other))

    def test_guard_of_previous_session_is_ignored(self):
        self.guard(added_on=self.slow.added_on - 1, guard_paused=True)
        self.assertFalse(self.p._sibling_conflict_for(self.other))

    def test_reservation_of_cooling_holder_is_released(self):
        self.p.data['slow_hard_cooldown'] = {}
        self.guard()
        claim = self.p._content_claim(self.slow)
        self.assertTrue(self.p._save_content_reservation(claim, 'pending'))
        self.assertTrue(self.p._save_content_reservation(claim, 'started'))
        self.prepare()
        self.assertIn('slow', self.p.data['content_in_flight_reservations']['qb'])
        self.p.data['slow_hard_cooldown'] = {'qb': {'slow': dict(added_on=self.slow.added_on,
                                                                until=self.clock.now + 3600)}}
        self.prepare()
        self.assertNotIn('slow', self.p.data['content_in_flight_reservations'].get('qb', {}))
        self.assertFalse(self.p._sibling_conflict_for(self.other))

    def test_zero_byte_stopped_reservation_needs_real_owner(self):
        empty = self.auto('empty', name='Other.2021.2160p', tmdb=43, time_active=600)

        self.prepare()
        claim = self.p._content_claim(empty)
        self.assertTrue(self.p._save_content_reservation(claim, 'pending'))
        self.assertTrue(self.p._save_content_reservation(claim, 'started'))
        entry = self.p.data['content_in_flight_reservations']['qb']['empty']
        row = dict(added_on=empty.added_on, states={'0': 'UNKNOWN'})
        later = self.clock.now + 301
        for owned, table, value in (
                (False, 'file_upload_guard', {'qb': {'empty': row}}),
                (True, 'file_upload_guard', {'qb': {'empty': dict(row, guard_paused=True)}}),
                (True, 'threshold_paused_owners', {'qb': {'empty': empty.added_on}})):
            with self.subTest(table=table, owned=owned), patch.dict(self.p.data, {table: value}):
                self.assertTrue(self.p._reservation_is_active('qb', empty, entry, self.clock.now))
                self.assertIs(self.p._reservation_is_active('qb', empty, entry, later), owned)


class StaleReservationTests(ContentCase):
    """启动过、一直没数据、也没人管的整季包：旧占位过期后直接释放，不能把所有任务都拖成“未知”。"""

    def setUp(self):
        super().setUp()
        self.pack = self.auto('pack', name='Show.S01.2160p', kind='tv', tmdb=43, time_active=600,
                              files=[self.file(f'Show.S01E{n:02d}.2160p.mkv') for n in (1, 2, 3)])
        self.records['pack'].seasons, self.records['pack'].episodes = 'S01', ''
        self.other = self.auto('other')
        self.p.data['file_upload_guard'] = {'qb': {'pack': dict(added_on=self.pack.added_on, states={'0': 'UNKNOWN'})}}
        self.p._get_torrent_files(self.downloader, 'pack')
        self.prepare()
        payload = self.p._reservation_payload(
            self.p._content_reservation_sig(self.pack),
            {('tv', 43, '2160p', 'SDR', '', 1, n) for n in (1, 2, 3)}, ())
        self.assertIsNotNone(payload['sig'][4])
        self.p.data['content_in_flight_reservations'] = {'qb': {'pack': dict(
            payload, gen=1, state='started', ts=self.clock.now - 3600, added_on=self.pack.added_on)}}

    def saved(self):
        return self.p.data['content_in_flight_reservations'].get('qb', {})

    def evaluate(self, **kwargs):
        # 新一轮还没读过文件清单，整季包也没有展开的理由。
        self.p._files_cache.clear()
        self.prepare(**kwargs)

    def test_expired_reservation_is_released_without_reading_files(self):
        for incremental in (False, True):
            with self.subTest(incremental=incremental):
                before = json.loads(json.dumps(self.p.data['content_in_flight_reservations']))
                self.evaluate(incremental=incremental)
                self.assertNotIn('pack', self.saved())
                self.assertNotIn('pack', self.p._content_dup_unknown)
                self.assertFalse(self.p._local_content_unknown)
                self.assertIsNone(self.p._content_unknown_reason(self.other))
                self.assertTrue(self.p._content_start_allowed(self.downloader, self.other, self.clock.monotonic() + 5))
                self.p.data['content_in_flight_reservations'] = before

    def test_reservation_with_owner_or_recent_start_is_kept(self):
        entry = self.saved()['pack']
        for owners, ts in (({'qb': {'pack': self.pack.added_on}}, entry['ts']), ({}, self.clock.now - 60)):
            with self.subTest(owners=owners), patch.dict(self.p.data, threshold_paused_owners=owners), \
                    patch.dict(entry, ts=ts):
                self.evaluate()
                self.assertIn('pack', self.saved())
                self.assertFalse(self.p._local_content_unknown)

    def test_exhausted_pack_quota_does_not_isolate_ready_segmented_pack_in_pass2(self):
        # 当首遍已消耗满 MAX_SEASON_PACK_FILE_FETCHES 时，二遍增量刷新应与 _expand_content_packs 一致，
        # 复用已缓存的 READY 清单而非强刷失败把暂停分段多集包误标成 unknown。
        seg = self.auto(
            'seg', name='Tantara.S01.2026.2160p.NF.WEB-DL.H.265-HHWEB', kind='tv', tmdb=99,
            progress=.72, downloaded=700, completed=700, time_active=1000,
            files=[self.file('Tantara/Tantara.S01E18.2160p.mkv', priority=0, progress=1),
                   self.file('Tantara/Tantara.S01E20.2160p.mkv', progress=.99),
                   self.file('Tantara/Tantara.S01E21.2160p.mkv', progress=.66)])
        self.records['seg'].seasons, self.records['seg'].episodes = 'S01', 'E18-E21'
        self.prepare()
        self.assertNotIn('seg', self.p._content_dup_unknown)
        self.p._season_pack_fetches = self.p.MAX_SEASON_PACK_FILE_FETCHES
        self.prepare(incremental=True)
        self.assertNotIn('seg', self.p._content_dup_unknown)
        self.assertNotIn(99, self.p._unknown_content_tmdbs)


class SharedFolderResumeTests(SchedulingReplay):
    """同一文件夹里两个都下过一部分的任务，清单没有共同文件时不再互相等待。"""

    def setUp(self):
        super().setUp()
        self.folder = self.root / 'Show'
        self.folder.mkdir()
        (self.folder / 'E13.mkv.!qB').write_bytes(bytes(400))
        (self.folder / 'E07.mkv.!qB').write_bytes(bytes(300))
        self.single = self.new('single', name='Show', content_path=str(self.folder / 'E13.mkv'), progress=.4,
                               downloaded=400, completed=400, time_active=900,
                               files=[self.file('Show/E13.mkv', progress=.4)])
        self.pack = self.new('pack', name='Show', content_path=str(self.folder), progress=.3, downloaded=300,
                             completed=300, time_active=800,
                             files=[self.file('Show/E07.mkv', progress=.3), self.file('Show/E08.mkv', priority=0)])
        self.own('single', 'pack')
        self.budget(5)

    def own(self, *keys):
        self.plugin._save_threshold_paused(set(keys), [self.torrents[k] for k in keys])

    def started(self):
        return [c.kwargs['ids'][0] for c in self.downloader.start_torrents.call_args_list]

    def test_two_partials_with_disjoint_files_no_longer_deadlock(self):
        self.schedule()
        self.assertEqual(len(self.started()), 1)
        first = self.started()[0]
        # 另一个仍在等：运行中的任务绝不放行同目录恢复。
        self.torrents[first].state = 'downloading'
        self.next_round()
        self.downloader.start_torrents.reset_mock()
        self.schedule()
        self.downloader.start_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_each_side_can_resume_on_its_own(self):
        for key in ('single', 'pack'):
            with self.subTest(key=key):
                self.next_round()
                self.downloader.start_torrents.reset_mock()
                for name in ('single', 'pack'):
                    self.torrents[name].state = 'stoppedDL'
                self.own(key)
                self.schedule()
                self.downloader.start_torrents.assert_called_once_with(ids=[key])

    def test_common_file_or_nested_path_stays_blocked(self):
        for name in ('Show/E13.mkv', 'show/e13.MKV', 'Show/E13.mkv/part.mkv'):
            with self.subTest(name=name):
                self.next_round()
                self.files['pack'] = [self.file('Show/E07.mkv', progress=.3), self.file(name, priority=0)]
                self.own('single')
                self.schedule()
                self.downloader.start_torrents.assert_not_called()

    def test_unknown_files_links_and_guarded_owner_stay_blocked(self):
        self.own('single')
        with patch.dict(self.files, {'pack': []}):
            self.schedule()
            self.downloader.start_torrents.assert_not_called()
        for table, value in (('file_upload_guard', {'qb': {'pack': self.entry(self.pack, guard_paused=True)}}),
                             ('file_upload_guard', {'qb': {'pack': self.entry(self.pack, unresolved=[0])}}),
                             ('probe_paused', {'qb': {'pack': self.entry(self.pack)}}),
                             ('probe_pause_pending', {'qb': {'pack': self.entry(self.pack)}}),
                             ('partfile_pending', {'pack': dict(downloader='qb')}),
                             ('replacement_pending', {'a': dict(downloader='qb', new_hash='pack')})):
            with self.subTest(table=table, value=value), patch.dict(self.plugin.data, {table: value}):
                self.next_round()
                self.schedule()
                self.downloader.start_torrents.assert_not_called()
        for field in ('_recovering_hashes', '_protected_hashes', '_rebuild_slots', '_rechecked_this_run'):
            with self.subTest(field=field):
                self.next_round()
                getattr(self.plugin, field).add('pack')
                self.schedule()
                self.downloader.start_torrents.assert_not_called()
        self.next_round()
        (self.folder / 'E07.mkv.!qB').unlink()
        (self.folder / 'E07.mkv.!qB').hardlink_to(self.folder / 'E13.mkv.!qB')
        self.schedule()
        self.downloader.start_torrents.assert_not_called()

    def test_owner_activity_between_planning_and_start_blocks(self):
        for field, value in (('state', 'downloading'), ('progress', .35), ('downloaded', 301), ('completed', 301),
                             ('time_active', 801), ('added_on', self.pack.added_on + 1)):
            with self.subTest(field=field):
                self.next_round()
                index = self.plugin._occupied_paths(self.downloader, self.snapshot())
                before = self.pack
                self.torrents['pack'] = type(before)(**dict(vars(before), **{field: value}))
                try:
                    self.assertFalse(self.plugin._start_guarded(self.downloader, self.single, occupied=index,
                                                                paused_by_plugin={'single'}, disk_available=GIB))
                finally:
                    self.torrents['pack'] = before
                self.assertEqual(self.plugin._last_start_reason, 'path_conflict')
        self.downloader.start_torrents.assert_not_called()

    def test_single_episode_can_pass_never_started_pack_in_same_folder(self):
        self.torrents.pop('pack')
        (self.folder / 'E07.mkv.!qB').unlink()
        self.new('fresh', name='Show', content_path=str(self.folder), tags='',
                 files=[self.file('Show/E01.mkv'), self.file('Show/E02.mkv')])
        self.downloads.get_by_hash.side_effect = None
        self.own('single')
        with patch.object(self.plugin, '_is_add_stopped_new', side_effect=lambda task, **_: task.hash == 'fresh'):
            index = self.plugin._occupied_paths(self.downloader, self.snapshot())
            self.plugin._get_torrent_files(self.downloader, 'single')
            paths = self.plugin._episode_paths(self.single)
            self.assertTrue(paths)
            self.assertEqual(index.conflict_owners(paths, 'single'), {'fresh'})
            self.assertTrue(self.plugin._resume_path_clear(self.downloader, self.single, paths, index, {'single'}))
            # 整包里含同一集（大小相同或不同）时都不放行。
            for size in (1000, 999):
                self.files['fresh'][0] = self.file('Show/E13.mkv', size=size)
                self.plugin._files_cache.pop('fresh')
                self.assertFalse(self.plugin._resume_path_clear(self.downloader, self.single, paths, index, {'single'}))

    def test_single_episode_final_check_works_without_cached_conflict_files(self):
        self.torrents.pop('pack')
        (self.folder / 'E07.mkv.!qB').unlink()
        self.new('fresh', name='Show', content_path=str(self.folder), tags='',
                 files=[self.file('Show/E01.mkv'), self.file('Show/E02.mkv')])
        self.downloads.get_by_hash.side_effect = None
        self.own('single')
        with patch.object(self.plugin, '_is_add_stopped_new', side_effect=lambda task, **_: task.hash == 'fresh'):
            index = self.plugin._occupied_paths(self.downloader, self.snapshot())
            self.plugin._get_torrent_files(self.downloader, 'single')
            paths = self.plugin._episode_paths(self.single)
            self.plugin._files_cache.pop('fresh', None)
            self.assertTrue(self.plugin._resume_path_clear(
                self.downloader, self.single, paths, index, {'single'}, final=True))
            # 未缓存且实时清单含同一集时仍必须拦截。
            self.files['fresh'][0] = self.file('Show/E13.mkv', size=1000)
            self.plugin._files_cache.pop('fresh', None)
            self.assertFalse(self.plugin._resume_path_clear(
                self.downloader, self.single, paths, index, {'single'}, final=True))

    def test_partial_pack_not_blocked_by_zero_percent_library_dup_with_disjoint_files(self):
        # 复现实盘同目录不同集分包：高进度多集包与 0% 已入库防重旧分包共用目录，_library_dup_hashes 不得永久阻塞恢复。
        self.torrents.pop('single')
        (self.folder / 'E13.mkv.!qB').unlink()
        self.new('dup0', name='Show', content_path=str(self.folder), tags='MOVIEPILOT, 已入库防重',
                 files=[self.file('Show/E01.mkv'), self.file('Show/E02.mkv')])
        self.own('pack')
        self.plugin._library_dup_hashes.add('dup0')
        index = self.plugin._occupied_paths(self.downloader, self.snapshot())
        paths = self.plugin._session_paths(self.pack)
        self.assertTrue(self.plugin._resume_path_clear(
            self.downloader, self.pack, paths, index, {'pack'}, final=False))
        self.assertTrue(self.plugin._resume_path_clear(
            self.downloader, self.pack, paths, index, {'pack'}, final=True))
        # content_dup_unknown 仍保持 fail-closed 严格阻断。
        self.plugin._library_dup_hashes.clear()
        self.plugin._content_dup_unknown.add('dup0')
        self.assertFalse(self.plugin._resume_path_clear(
            self.downloader, self.pack, paths, index, {'pack'}, final=False))
        # 若 0% 防重壳有独立本地残留文件，也仍必须阻断。
        self.plugin._content_dup_unknown.clear()
        self.plugin._library_dup_hashes.add('dup0')
        (self.folder / 'E01.mkv.!qB').write_bytes(b'x')
        self.assertFalse(self.plugin._resume_path_clear(
            self.downloader, self.pack, paths, index, {'pack'}, final=False))


class SubPieceTests(DuplicateCase):
    """只收到不足一个分块的任务，qB 报的文件进度全是 0，不能因此不认自己的本地碎片。"""

    def setUp(self):
        super().setUp()
        self.pair()
        self.main.state = 'stoppedDL'
        self.main.progress, self.main.downloaded, self.main.completed = 1e-6, 114688, 114688
        for item in self.files['keeper']:
            item.progress = 0
        self.fragment = self.root / 'Series' / 'E02.mkv.!qB'
        self.fragment.write_bytes(bytes(10))
        self.guards['qb']['keeper'] = self.entry(self.main, states={'0': 'UNKNOWN', '1': 'LOCAL_PRESENT'})
        self.dirty.update(states={'0': 'UNKNOWN', '1': 'LOCAL_PRESENT'})

    def test_twin_record_without_activity_is_removed_and_files_kept(self):
        self.dedupe()
        self.assert_removed()
        self.assertTrue(self.fragment.exists())

    def test_partial_task_can_resume_next_to_never_started_twin(self):
        self.dup.tags = ''
        self.plugin._save_threshold_paused({'keeper'}, [self.main])
        self.budget(1)
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['keeper'])
        self.assertIn('dup', self.torrents)

    def test_evidence_must_be_complete(self):
        cases = {
            '收到的数据超过一个分块': lambda: vars(self.main).update(downloaded=33 * MIB, completed=33 * MIB),
            '任务自己没有数据': lambda: vars(self.main).update(downloaded=0, completed=0),
            '总进度对不上': lambda: vars(self.main).update(progress=.4),
            '保护记录没见过这份文件': lambda: self.guards['qb']['keeper'].update(states={'1': 'UNKNOWN'}),
            '保护记录是上一次会话的': lambda: self.guards['qb']['keeper'].update(added_on=self.main.added_on - 1),
            '有别的文件已有真实进度': lambda: vars(self.files['keeper'][0]).update(progress=.1),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.torrents.clear()
                self.setUp()
                change()
                self.assertEqual(self.check(), 'BLOCKED')


class OwnerlessPauseTests(SchedulingReplay):
    """跑过但一个字节没下到的任务，暂停归属丢失后要能接回来；人工停下的任务始终不碰。"""

    def setUp(self):
        super().setUp()
        self.task = self.new('orphan', time_active=600)
        self.paused = dict(action='pause', ts=self.clock.time() - 3600)
        self.plugin.data['threshold_switch'] = {'orphan': dict(self.paused)}
        self.budget(5)

    def test_orphan_is_adopted_persisted_and_scheduled_again(self):
        self.budget(0)
        self.schedule()
        self.assertEqual(self.plugin.data['threshold_paused_owners']['qb'], {'orphan': self.task.added_on})
        self.assertIn('orphan', self.plugin.data['threshold_paused'])
        self.assertTrue(any('接回无人管理的 0 字节暂停任务 1 个：orphan' in c.args[0]
                            for c in self.log.info.call_args_list))
        self.next_round()
        self.budget(5)
        self.schedule()
        self.downloader.start_torrents.assert_called_once_with(ids=['orphan'])

    def test_manual_foreign_and_protected_tasks_are_never_adopted(self):
        now = self.clock.time()
        cases = {
            '最后一次是恢复，说明之后是人停的': dict(switch=dict(action='resume', ts=now - 60)),
            '插件从没动过': dict(switch=None),
            '记录属于上一次添加': dict(switch=dict(action='pause', ts=self.task.added_on - 1)),
            '记录写明是另一次会话': dict(switch=dict(self.paused, added_on=self.task.added_on - 5)),
            '记录属于别的下载器': dict(switch=dict(self.paused, downloader='other')),
            '记录时间在未来': dict(switch=dict(action='pause', ts=now + 60)),
            '不是 MP 添加的': dict(task=dict(tags='')),
            '用户标了 keep': dict(task=dict(tags='MOVIEPILOT,keep')),
            '已入库防重': dict(task=dict(tags='MOVIEPILOT,已入库防重')),
            '已经有数据': dict(task=dict(downloaded=5)),
            '计数未知': dict(task=dict(completed=None)),
            '正在下载': dict(task=dict(state='stalledDL')),
            '上传保护中': dict(data=dict(file_upload_guard={'qb': {'orphan': self.entry(self.task, unresolved=[0])}})),
            '试速暂停': dict(data=dict(probe_paused={'qb': {'orphan': self.entry(self.task)}})),
            '同名冲突已停': dict(data=dict(same_name_dup_paused={'qb': {'orphan': self.entry(self.task, count=2)}})),
            '缓存背压暂停': dict(data=dict(spool_paused={'qb': ['orphan']})),
            '低速冷却中': dict(data=dict(slow_hard_cooldown={'qb': {'orphan': self.entry(self.task, until=now + 600)}})),
        }
        for name, case in cases.items():
            with self.subTest(name), patch.dict(vars(self.task), case.get('task', {})), \
                    patch.dict(self.plugin.data, case.get('data', {})):
                self.plugin._reset_run_state()
                switch = case.get('switch', self.paused)
                self.plugin.data['threshold_switch'] = {'orphan': dict(switch)} if switch else {}
                self.assertEqual(self.plugin._readopt_ownerless_pauses([self.task], set()), set())
        self.plugin._reset_run_state()
        self.plugin.data['threshold_switch'] = {'orphan': dict(self.paused)}
        self.assertEqual(self.plugin._readopt_ownerless_pauses([self.task], {'orphan'}), set())
        self.assertEqual(self.plugin._readopt_ownerless_pauses([self.task], set()), {'orphan'})

    def test_manually_resumed_then_manually_paused_task_is_not_readopted(self):
        self.plugin._save_threshold_paused({'orphan'}, [self.task])
        # 用户手动恢复任务（仍在 0 字节），下一轮观测到其运行后应清除旧 pause 切换记录。
        self.task.state = 'stalledDL'
        self.budget(5)
        self.schedule()
        self.assertNotIn('orphan', self.plugin.data.get('threshold_switch') or {})
        self.assertNotIn('orphan', (self.plugin.data.get('threshold_paused_owners') or {}).get('qb', {}))
        # 用户随后再次手动暂停在 0 字节，插件绝不能接回启动。
        self.next_round()
        self.downloader.start_torrents.reset_mock()
        self.task.state = 'stoppedDL'
        self.schedule()
        self.assertNotIn('orphan', (self.plugin.data.get('threshold_paused_owners') or {}).get('qb', {}))
        self.downloader.start_torrents.assert_not_called()

    def test_orphan_is_adopted_even_after_alive_filters_unmanaged_paused(self):
        # 复现主循环真实调用链：_alive(include_add_stopped=True) 会先滤掉无暂停归属的 stoppedDL，
        # _manage_download_threshold 仍须从 _ownership_torrents 接回并持久化，且有预算时直接纳入本轮调度。
        snap = self.snapshot()
        self.plugin._ownership_torrents = list(snap)
        alive = self.plugin._alive(snap, include_add_stopped=True)
        self.assertEqual(alive, [])
        self.budget(0)
        self.plugin._manage_download_threshold(self.downloader, alive, 'qb')
        self.assertEqual(self.plugin.data['threshold_paused_owners']['qb'], {'orphan': self.task.added_on})
        self.next_round()
        self.plugin._ownership_torrents = list(self.snapshot())
        self.budget(5)
        self.plugin._manage_download_threshold(
            self.downloader, self.plugin._alive(self.snapshot(), include_add_stopped=True), 'qb')
        self.downloader.start_torrents.assert_called_once_with(ids=['orphan'])


class LibraryFolderCase(ContentCase):
    def setUp(self):
        super().setUp()
        self.p._enable_unkeyed_file_rescue = True
        self.p._dedupe_tv_by_resolution = True
        self.p._dedupe_movie_by_resolution = True
        self.show = self.library / '外语剧' / 'Show (2025) [tmdbid-42]'
        self.film = self.library / '外语电影' / 'Film (1991) [tmdbid-43]'

    def put(self, folder, *names):
        for name in names:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(b'x')

    def imported(self, dest, owner='other', *, kind='tv', tmdb=42, **fields):
        row = self.row(os.path.basename(str(dest)), dest=str(dest), type=kind, tmdbid=tmdb, download_hash=owner, **fields)
        self.rows.append(row)
        return row

    def pack(self, key='pack', episodes=(1, 2, 3, 4), res='1080p', **fields):
        task = self.auto(key, name=f'Show.S01.{res}.WEB-DL', kind='tv',
                         files=[self.file(f'Show.S01.{res}.WEB-DL/Show.S01E{n:02d}.{res}.mkv') for n in episodes], **fields)
        self.records[key].seasons, self.records[key].episodes = 'S01', ''
        return task

    def episodes(self, *numbers, res='1080p'):
        return {('tv', 42, res, 'SDR', '', 1, n) for n in numbers}

    def hit(self, task, keys, **kwargs):
        return self.p._content_library_hit(task, self.p._content_targets, self.clock.monotonic() + 30, keys=keys, **kwargs)

    def scans(self, folder):
        """统计目录实际被读取的次数。"""
        seen, original = [], os.scandir

        def counting(path):
            if str(path) == str(folder):
                seen.append(path)
            return original(path)

        patcher = patch('os.scandir', side_effect=counting)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen


class LibraryFolderFallbackTests(LibraryFolderCase):
    """MP 有入库记录但没对上时，也要看一眼库里的实际目录。"""

    def test_episode_missing_from_records_but_present_in_folder(self):
        names = [f'Season 1/Show (2025) - S01E{n:02d} - 1080p.mkv' for n in range(1, 5)]
        self.put(self.show, *names)
        for n in (2, 3, 4):
            self.imported(self.show / names[n - 1], seasons='S01', episodes=f'E{n:02d}')
        self.auto('one', name='Show.S01E01.1080p.WEB-DL', kind='tv')
        self.records['one'].seasons, self.records['one'].episodes = 'S01', 'E01'
        self.assertEqual(self.prepare(), {'one'})
        # 目录里也没有的那一集照常下载。
        (self.show / names[0]).unlink()
        self.advance(self.p.LIBRARY_DIR_SCAN_TTL + 1)
        self.assertFalse(self.prepare())

    def test_folder_renamed_after_import(self):
        self.imported(self.library / '外语电影' / 'Film(1991) [tmdbid-43]' / 'Film - 2160p.mkv', kind='movie', tmdb=43)
        self.put(self.film, 'Film (1991) - 2160p.mkv')
        self.auto('film', name='Film.1991.2160p.BluRay', tmdb=43)
        self.assertEqual(self.prepare(), {'film'})

    def test_other_resolution_lower_effect_and_other_half_do_not_match(self):
        self.put(self.film, 'Film (1991) - 1080p.mkv', 'Film (1991)-part1 - 2160p.mkv')
        self.imported(self.film / 'gone.mkv', kind='movie', tmdb=43)
        task = self.auto('film', name='Film.1991.2160p.BluRay', tmdb=43)
        self.prepare()
        for effect, part, expected in (('SDR', '1', True), ('HDR', '1', False), ('SDR', '2', False), ('SDR', '', False)):
            with self.subTest(effect=effect, part=part):
                self.assertIs(self.hit(task, {('movie', 43, '2160p', effect, part)}), expected)
        self.assertIs(self.hit(task, {('movie', 43, '720p', 'SDR', '')}), False)

    def test_own_imports_never_count_as_already_in_library(self):
        task = self.pack(progress=.6, state='stoppedDL')
        names = [f'Season 1/Show (2025) - S01E{n:02d} - 1080p.mkv' for n in range(1, 5)]
        self.put(self.show, *names)
        self.imported(self.show / names[0], owner='pack', seasons='S01', episodes='E01')
        self.imported(self.show / names[1], owner='pack', seasons='S01', episodes='E02')
        self.prepare()
        # E01、E02 是它自己刚入库的，E03、E04 是目录里已有的。
        self.assertIs(self.hit(task, self.episodes(1)), False)
        self.assertIs(self.hit(task, self.episodes(1, 2, 3, 4), fresh=True), False)
        self.assertIs(self.hit(task, self.episodes(3, 4)), True)
        film = self.auto('film', name='Film.1991.2160p.BluRay', tmdb=43, progress=.9)
        self.put(self.film, 'Film (1991) - 2160p.mkv')
        self.imported(self.film / 'Film (1991) - 2160p.mkv', owner='film', kind='movie', tmdb=43)
        self.prepare()
        self.assertIs(self.hit(film, {('movie', 43, '2160p', 'SDR', '')}), False)

    def test_unreadable_folder_stays_uncertain(self):
        self.put(self.show, 'Season 1/Show (2025) - S01E01 - 1080p.mkv')
        self.imported(self.show / 'Season 1' / 'gone.mkv', seasons='S01', episodes='E02')
        task = self.pack()
        self.prepare()
        with patch.object(self.p, '_read_library_dirs', return_value=None):
            self.p._evict_library_tmdb_dir_scan(None)
            self.assertIsNone(self.hit(task, self.episodes(1)))

    def test_unkeyed_rescue_falls_back_to_folder_when_records_incomplete(self):
        names = [f'Season 1/Show (2025) - S01E{n:02d} - 1080p.mkv' for n in (1, 2)]
        self.put(self.show, *names)
        self.put(self.film, 'Film (1991) - 1080p.mkv')
        self.imported(self.show / names[0], seasons='S01', episodes='E01')
        task = self.auto('nores_tv', name='Show.S01E02.WEB-DL', kind='tv',
                         files=[self.file('Show.S01E02.WEB-DL.mkv')])
        self.records['nores_tv'].seasons, self.records['nores_tv'].episodes = 'S01', 'E02'
        self.prepare()
        self.assertFalse(self.p._unkeyed_rescue_start_allowed(task, self.clock.monotonic() + 30))
        (self.show / names[1]).unlink()
        self.advance(self.p.LIBRARY_DIR_ACTIVE_SCAN_TTL + 1)
        self.prepare()
        self.assertTrue(self.p._unkeyed_rescue_start_allowed(task, self.clock.monotonic() + 30))
        # 电影记录指向已删旧路径但实际目录里已有新版文件时，无分辨率电影兜底也应拦截。
        self.imported(self.film / 'gone.mkv', kind='movie', tmdb=43)
        mv = self.auto('nores_mv', name='Film.1991.BluRay', kind='movie', tmdb=43,
                       files=[self.file('Film.1991.BluRay.mkv')])
        self.prepare()
        self.assertFalse(self.p._unkeyed_rescue_start_allowed(mv, self.clock.monotonic() + 30))

    def test_extract_media_tech_flags_thread_safe(self):
        errors = []

        def worker(idx):
            try:
                for i in range(40):
                    res, dv, hdr, *_ = self.p._extract_media_tech_flags(
                        f'Show.{idx}.{i}.2160p.DV.HDR10.WEB-DL.H265.mkv')
                    if res != {'2160p'} or not dv or not hdr:
                        errors.append((idx, i, res, dv, hdr))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])


class LibraryFolderCacheTests(LibraryFolderCase):
    """目录结果跨轮沿用，只重查入库记录有变化或已过期的片子。"""

    def setUp(self):
        super().setUp()
        self.put(self.show, 'Season 1/Show (2025) - S01E01 - 1080p.mkv')
        self.put(self.film, 'Film (1991) - 1080p.mkv')
        self.task = self.auto('show', name='Show.S01E02.1080p.WEB-DL', kind='tv')
        self.records['show'].seasons, self.records['show'].episodes = 'S01', 'E02'
        self.film_task = self.auto('film', name='Film.1991.2160p.BluRay', tmdb=43)

    def round(self, seconds=180):
        """真实主轮：先清空轮内状态，再重新评估。"""
        self.advance(seconds)
        self.p._reset_run_state()
        return self.prepare()

    def test_main_rounds_reuse_scans_until_records_change_or_expire(self):
        show, film = self.scans(self.show), self.scans(self.film)
        for _ in range(3):
            self.assertFalse(self.round())
        self.assertEqual((len(show), len(film)), (1, 1))
        # 只有入库记录变了的那部重查。
        self.put(self.show, 'Season 1/Show (2025) - S01E02 - 1080p.mkv')
        self.assertFalse(self.round())
        self.imported(self.show / 'Season 1' / 'elsewhere.mkv', seasons='S01', episodes='E07')
        self.assertEqual(self.round(), {'show'})
        self.assertEqual((len(show), len(film)), (2, 1))
        self.assertEqual(self.round(), {'show'})
        self.assertEqual((len(show), len(film)), (2, 1))
        self.round(self.p.LIBRARY_DIR_SCAN_TTL)
        self.assertEqual((len(show), len(film)), (3, 2))
        # 重新加载插件时全部作废。
        self.p.init_plugin(dict(downloaders=['qb']))
        self.assertFalse(self.p._library_tmdb_dir_scan_cache)
        self.assertIsNone(self.p._library_tmdb_dir_index_cache)

    def test_start_requires_recent_folder_result(self):
        def allowed():
            return self.p._content_start_allowed(self.downloader, self.task, self.clock.monotonic() + 30)

        self.round()
        show = self.scans(self.show)
        self.round()
        self.assertTrue(allowed())
        self.assertEqual(len(show), 0)
        # 其他途径刚放进来的文件：主轮沿用旧结果，启动前重查才发现。
        self.put(self.show, 'Season 1/Show (2025) - S01E02 - 1080p.mkv')
        self.assertFalse(self.round())
        self.assertFalse(allowed())
        self.assertEqual(self.p._last_start_reason, 'library_dup')
        self.assertEqual(len(show), 1)
        # 重查过的结果够新，不再重复读取。
        self.assertFalse(allowed())
        self.assertEqual(len(show), 1)

    def test_index_rebuild_only_drops_changed_folders_and_quick_round_keeps_index(self):
        self.round()
        show, film, root = self.scans(self.show), self.scans(self.film), self.scans(self.library)
        (self.library / '动漫' / 'Show (2025) [tmdbid-42]').mkdir(parents=True)
        self.advance(self.p.LIBRARY_DIR_INDEX_TTL + 1)
        self.p._quick_mode = True
        self.assertEqual(len(self.p._get_library_tmdb_dir_index(self.clock.monotonic() + 9)[42]), 1)
        self.assertFalse(root)
        self.round(1)
        self.assertEqual(len(root), 1)
        self.assertEqual((len(show), len(film)), (1, 0))
        self.advance(self.p.LIBRARY_DIR_INDEX_QUICK_TTL + 1)
        self.p._quick_mode = True
        self.p._get_library_tmdb_dir_index(self.clock.monotonic() + 9)
        self.assertEqual(len(root), 2)

    def test_running_task_reuses_recent_miss_but_confirms_hit_live(self):
        self.task.state = 'downloading'
        self.round()
        show = self.scans(self.show)
        self.assertIs(self.hit(self.task, self.episodes(2)), False)
        self.assertEqual(len(show), 0)
        self.advance(self.p.LIBRARY_DIR_ACTIVE_SCAN_TTL + 1)
        self.assertIs(self.hit(self.task, self.episodes(2)), False)
        self.assertEqual(len(show), 1)
        # 缓存里有、实际已被删掉：正在下载的任务不能因此被停。
        self.assertIs(self.hit(self.task, self.episodes(1)), True)
        self.assertEqual(len(show), 2)
        (self.show / 'Season 1' / 'Show (2025) - S01E01 - 1080p.mkv').unlink()
        self.assertIs(self.hit(self.task, self.episodes(1)), False)
        self.assertEqual(len(show), 3)

    def test_parallel_prescan_fills_cache_and_skips_failures(self):
        self.put(self.library / '外语电影' / 'Bad (2000) [tmdbid-44]', 'Bad (2000) - 1080p.mkv')
        bad = self.auto('bad', name='Bad.2000.2160p.BluRay', tmdb=44)
        self.p._force_dest_prewarm = True
        pairs = [(self.task, self.episodes(2)), (self.film_task, {('movie', 43, '2160p', 'SDR', '')}),
                 (bad, {('movie', 44, '2160p', 'SDR', '')})]
        original, threads = self.p._read_library_dirs, set()

        def reading(dirs, *args):
            threads.add(threading.current_thread().name)
            if 'tmdbid-44' in dirs[0]:
                raise OSError(5, 'io')
            return original(dirs, *args)

        def prescan(seconds=30):
            threads.clear()
            with patch.object(self.p, '_read_library_dirs', side_effect=reading):
                self.p._prewarm_library_dir_scans(pairs, {}, self.clock.monotonic() + seconds)
            return {key[1] for key in self.p._library_tmdb_dir_scan_cache}

        self.assertEqual(prescan(), {42, 43})
        self.assertEqual(threads, {'QbOptimizerPlus-dir-prewarm'})
        show = self.scans(self.show)
        self.assertIs(self.hit(self.task, self.episodes(1)), True)
        self.assertFalse(show)
        # 只剩一部没读到，不值得再开线程；截止时间不够时什么都不做。
        self.assertEqual((prescan(), threads), ({42, 43}, set()))
        self.p._evict_library_tmdb_dir_scan(None)
        self.assertEqual((prescan(1), threads), (set(), set()))
        for _ in range(8):
            self.assertTrue(self.module._FUSE_PREWARM_SEM.acquire(blocking=False))
        for _ in range(8):
            self.module._FUSE_PREWARM_SEM.release()


class NoEpisodeReminderTests(ContentCase):
    """认不出集号的剧集：日志列出片名，通知里可以勾选，启动被拒时给出单独的原因。"""

    def setUp(self):
        super().setUp()
        self.p._enable_unkeyed_file_rescue = True
        self.p._send = type(self.p)._send.__get__(self.p)
        self.name = 'Scream.Night.20261205.2160p.WEB-DL.H265'
        self.task = self.auto('night', self.name, kind='tv', tmdb=77, files=[self.file(self.name + '.mkv')])
        self.records['night'].seasons = self.records['night'].episodes = ''

    def reminders(self):
        return [call.args[0] for call in self.log.info.call_args_list if '认不出集号' in str(call.args[0])]

    def test_names_are_logged_once_a_day_and_reminder_can_be_selected(self):
        self.p._notify = False
        self.prepare()
        self.assertEqual(len(self.reminders()), 1)
        self.assertIn(self.name, self.reminders()[0])
        self.p.post_message.assert_not_called()
        self.p._notify = True
        self.advance(3600)
        self.prepare()
        self.p.post_message.assert_not_called()
        self.advance(self.p.UNKEYED_NO_EP_NOTIFY_SECONDS)
        self.prepare()
        self.assertEqual(len(self.reminders()), 2)
        self.p.post_message.assert_called_once()
        self.p._notify_types = ['summary']
        self.advance(self.p.UNKEYED_NO_EP_NOTIFY_SECONDS)
        self.prepare()
        self.p.post_message.assert_called_once()

    def test_every_sent_kind_is_selectable(self):
        source = Path(self.module.__file__).read_text(encoding='utf-8')
        sent = set(re.findall(r"self\._send\(\s*'(\w+)'", source))
        self.assertIn('unkeyed_no_ep', sent)
        self.assertLessEqual(sent, set(self.p.NOTIFY_KINDS))
        self.assertEqual(set(self.p.get_form()[1]['notify_types']), set(self.p.NOTIFY_KINDS))
        self.assertEqual(set(type(self.p)._notify_types), set(self.p.NOTIFY_KINDS))

    def test_start_is_refused_with_its_own_reason_and_no_backoff(self):
        self.prepare()
        with patch.object(self.p, '_try_start') as start:
            self.assertFalse(self.p._start_guarded(self.downloader, self.task))
            start.assert_not_called()
        self.assertEqual(self.p._last_start_reason, 'no_episode')
        self.p._defer_new(self.task, self.p._last_start_reason)
        self.assertNotIn('night', self.p._backoff_entries())


class SameFileAgainTests(SchedulingCase):
    """同路径、同大小的源文件已经入库且目标还在：MP 前后识别成不同片子时也不再重复下载。"""

    def setUp(self):
        super().setUp()
        self.p = self.plugin
        self.downloads.get_by_hash.return_value = Obj(username='RSS订阅', download_hash='pack', tmdbid=42)
        self.p._original_identity = Mock(return_value=None)
        self.dest = self.root / 'library.mkv'
        self.dest.write_bytes(bytes(1000))
        self.old = self.row('pack/E1.mkv', ts=self.clock.time() - 4000, download_hash='previous', dest=str(self.dest),
                            type='电影', tmdbid=43)
        self.rows = [self.old]

    def pack(self, *extra):
        return self.new('pack', name='Knot.2021.1080p', content_path=str(self.root / 'pack'),
                        files=[self.file('pack/E1.mkv'), *extra])

    def reminders(self):
        return [call.args[0] for call in self.log.info.call_args_list if '不再重复下载' in str(call.args[0])]

    def test_not_started_but_record_is_kept(self):
        task = self.pack()
        for _ in range(2):
            self.assertFalse(self.p._start_guarded(self.downloader, task))
            self.assertEqual(self.p._last_start_reason, 'all_moved')
            self.assertEqual(self.p._clean_moved_shells(self.downloader), 0)
            self.next_round(700)
        self.downloader.start_torrents.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(len(self.reminders()), 1)
        self.assertIn(task.name, self.reminders()[0])

    def test_only_missing_episode_is_downloaded(self):
        self.pack(self.file('pack/E2.mkv'))
        self.schedule()
        self.assertEqual([f.priority for f in self.files['pack']], [0, 1])
        self.downloader.start_torrents.assert_called_once_with(ids=['pack'])

    def test_manual_task_changed_size_or_missing_target_still_downloads(self):
        def manual():
            self.downloads.get_by_hash.return_value.username = 'manual'

        def resized():
            self.old.size = 999

        def deleted():
            self.dest.unlink()

        for change in (manual, resized, deleted):
            with self.subTest(change=change.__name__):
                self.setUp()
                change()
                self.assertTrue(self.p._start_guarded(self.downloader, self.pack()))
                self.assertFalse(self.reminders())

    def test_finished_task_keeps_the_strict_rule(self):
        task = self.new('pack', name='Knot.2021.1080p', state='stoppedUP', content_path=str(self.root / 'pack'), progress=1,
                        downloaded=1000, completed=1000, time_active=90, completion_on=self.clock.time() - 7200,
                        files=[self.file('pack/E1.mkv', progress=1)])
        self.p._enable_moved_clean = True
        for identity, removed in ((None, 0), (Obj(type='电影', tmdb_id=42), 1)):
            with self.subTest(identity=identity):
                self.next_round()
                self.p._original_identity.return_value = identity
                self.assertIs(self.p._upload_blocked(self.downloader, task, refresh=True), not removed)
                self.assertEqual(self.p._clean_moved_torrents(self.downloader, self.snapshot(), 'qb'), removed)
        self.assertNotIn('pack', self.torrents)

    def test_deleting_duplicates_still_needs_confirmed_identity(self):
        task = self.pack()
        classify = self.p._classify_prior_library_evidence
        self.assertEqual(classify(task, self.files['pack'][0], self.rows, {}), 'UNKNOWN')
        self.p._original_identity.return_value = Obj(type='电影', tmdb_id=42)
        self.assertEqual(classify(task, self.files['pack'][0], self.rows, {}), 'CONFIRMED')
        self.assertFalse(self.p._start_guarded(self.downloader, task))
        self.assertEqual(self.p._clean_moved_shells(self.downloader), 1)
        self.qbc.torrents_delete.assert_called_once_with(torrent_hashes='pack', delete_files=False)


if __name__ == '__main__':
    unittest.main()
