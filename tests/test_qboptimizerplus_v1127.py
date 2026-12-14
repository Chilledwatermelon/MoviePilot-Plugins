import json
from collections import Counter
from unittest.mock import Mock, call, patch

from test_qboptimizerplus_v1121 import GIB
from test_qboptimizerplus_v1125 import BacklogCase


MIB = 1024 ** 2


class SchedulingReplay(BacklogCase):
    def metrics(self):
        self.plugin._metrics = dict(phase_ms=Counter(), admission=Counter(), rejected=Counter(), probe=Counter())
        self.plugin._phase_start = self.clock.time()
        self.plugin._phase_name = 'init'
        return self.plugin._metrics

    def report(self):
        self.log.reset_mock()
        self.run_round()
        lines = [c.args[0] for c in self.log.info.call_args_list if 'phase_ms=' in c.args[0]]
        self.assertEqual(len(lines), 1)
        rest = lines[0].split('】', 1)[1]
        report = {}
        for key in ('phase_ms', 'admission', 'rejected', 'probe'):
            self.assertTrue(rest.startswith(key + '='))
            report[key], end = json.JSONDecoder().raw_decode(rest[len(key) + 1:])
            rest = rest[len(key) + 1 + end:].strip()
        self.assertFalse(rest)
        return report

    def writes(self):
        return [c for c in self.plugin.save_data.call_args_list if c.args[0] == 'add_stopped_backoff']


class PathWindowTests(SchedulingReplay):
    def window(self, candidates, occupied=(), **kwargs):
        return self.plugin._new_window(self.downloader, candidates, {}, occupied, 50 * GIB, 15, **kwargs)

    def test_boundary_and_shared_descendant_owners(self):
        index = self.module._PathIndex()
        index.update(['/Show/A/x', '/Show/A/y'], 'a')
        self.assertFalse(index.conflicts(['/Show/A'], 'a'))
        self.assertEqual(index.descendants['/Show/A']['a'], 2)
        index.update(['/Show/A/x'], 'b')
        for path in ('/Show', '/Show/A', '/Show/A/x', '/Show/A/x/child'):
            self.assertTrue(index.conflicts([path], 'a'))
        self.assertFalse(index.conflicts(['/Show/ABC', '/Show/A/xyz', '/Show/A/y'], 'a'))

    def test_shared_owner_realpath_alias_and_temp_root(self):
        link = self.root / 'alias'
        link.symlink_to(self.root, target_is_directory=True)
        self.plugin._temp_path = str(self.root / 'temp')
        for key in 'ab':
            self.new(key, state='downloading', save_path=str(link), files=[self.file('Shared.mkv.!qB')])
        index = self.plugin._occupied_paths(self.downloader, self.snapshot())
        for root in (self.root, self.root / 'temp'):
            self.assertTrue(index.conflicts([str(root / 'Shared.mkv')], 'a'))
        self.assertFalse(index.conflicts([str(self.root / 'Shared.mkv2')]))

    def test_550_candidates_338_conflicts_one_write_and_no_pairwise_commonpath(self):
        for i in range(338):
            self.new(f'a{i:03}', content_path=str(self.root / f'Show{i}' / 'file.mkv'))
        for i in range(200):
            self.new(f'b{i:03}', content_path=str(self.root / 'same'))
        for i in range(12):
            self.new(f'c{i:03}')
        occupied = self.module._PathIndex(str(self.root / f'Show{i}') for i in range(338))
        self.plugin.save_data = Mock(wraps=self.plugin.save_data)
        metrics = self.metrics()
        with patch.object(self.module.os.path, 'commonpath', side_effect=AssertionError('pairwise comparison')):
            selected, _, _, checks = self.window(self.snapshot(), occupied)
        self.assertEqual((len(selected), checks, len(self.plugin._checked_new)), (13, 13, 13))
        self.assertEqual(self.qbc.torrents_files.call_count, 13)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(len(self.plugin.data['add_stopped_backoff']['qb']), 338)
        self.assertEqual(metrics['rejected'], {'path_conflict': 338, 'path_group_dup': 199})

    def test_empty_signatures_and_deep_conflict_use_checks(self):
        a = self.new('a', content_path='', files=[self.file('occupied.mkv')])
        b = self.new('b', content_path='')
        selected, _, _, count = self.window([a, b], {str(self.root / 'occupied.mkv')})
        self.assertEqual((selected, count), ([b], 2))
        self.assertEqual(self.plugin._backoff_entries()['a']['reason'], 'path_conflict')

    def test_filter_before_group_and_claimed_parent(self):
        shared = str(self.root / 'Show')
        for key in 'abcdefg':
            self.new(key, content_path=shared)
        self.new('zchild', content_path=shared + '/E1')
        self.plugin._protected_hashes.add('a')
        self.plugin._attempted_starts.add('b')
        self.plugin._defer_new(self.torrents['c'], 'guard')
        self.plugin.data['file_upload_guard'] = {'qb': {'d': self.entry(self.torrents['d'], guard_paused=True)}}
        selected, _, _, count = self.window(self.snapshot(), probe_hashes={'e'})
        self.assertEqual(([t.hash for t in selected], count), (['f'], 1))
        self.assertEqual(set(self.plugin._backoff_entries()), {'c'})

    def test_backoff_flush_on_exception_and_no_transient_persistence(self):
        a = self.new('a')
        b = self.new('b')
        for reason in ('budget', 'quota', 'deadline', 'path_group_dup'):
            self.plugin._defer_new(b, reason)
        self.plugin._remaining_download_bytes = Mock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            self.window([a, b], {a.content_path})
        self.assertEqual(set(self.plugin.data['add_stopped_backoff']['qb']), {'a'})

    def test_failed_representative_releases_group_for_refill(self):
        a = self.new('a')
        self.new('b', content_path=a.content_path)
        self.downloader.refused.add('a')
        self.schedule()
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['a']), call(ids=['b'])])
        self.assertEqual(set(self.plugin.data['add_stopped_backoff']['qb']), {'a'})

    def test_uncertain_representative_keeps_path_and_quota(self):
        a = self.new('a')
        self.new('b', content_path=a.content_path)
        self.downloader.timeout_after_start.add('a')
        self.schedule()
        self.assertTrue(self.plugin._uncertain_start)
        self.assertEqual(len(self.plugin.data['admission_times']['qb']), 1)
        self.assertEqual(self.plugin._spool_reserved, 1000)
        self.assertIn(a.content_path, self.plugin._started_paths)
        self.downloader.start_torrents.assert_called_once_with(ids=['a'])

    def test_full_round_conflicts_then_independent_probe_and_formal_admission(self):
        owner = self.new('owner', state='downloading', dlspeed=5 * MIB)
        for i in range(60):
            self.new(f'blocked{i}', content_path=owner.content_path, tracker='')
        for i in range(30):
            self.sized(f'ok{i:02}', 1)
        self.mock_tracker()
        self.budget(17)
        self.plugin.save_data = Mock(wraps=self.plugin.save_data)
        report = self.report()
        self.assertEqual(report['rejected']['path_conflict'], 60)
        self.assertEqual(report['admission']['new_starts'], 15)
        self.assertEqual(report['probe']['started'], 4)
        self.assertEqual(len(self.writes()), 1)
        self.qbc.torrents_trackers.assert_not_called()


class QuickTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.plugin._enabled = self.plugin._enable_spool_guard = True
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.sample(100)

    def quick(self, expected):
        self.log.reset_mock()
        self.assertEqual(self.plugin.quick_refill(), expected)
        lines = [c.args[0] for c in self.log.info.call_args_list if c.args[0].startswith('【快速补位】')]
        self.assertEqual(len(lines), 1)
        stats = json.loads(lines[0].split('】', 1)[1])
        required = ('downloader elapsed_ms free_gb budget_gb speed_mbps slots candidates eligible_small '
                    'eligible_extended skipped_conflict skipped_group_dup skipped_guard checked started rejected skip_reason')
        self.assertTrue(set(required.split()) <= stats.keys())
        self.assertEqual(stats['started'], expected)
        return stats

    def test_early_exits_and_isolation(self):
        metrics = self.metrics()
        with patch.object(self.plugin, '_enabled', False):
            self.assertEqual(self.quick(0)['skip_reason'], 'disabled')
        with self.plugin._optimization_lock():
            self.assertEqual(self.quick(0)['skip_reason'], 'locked')
        self.assertEqual(self.quick(0)['skip_reason'], 'empty')
        self.assertEqual(self.quick(0)['skip_reason'], 'cooldown')
        self.clock.sleep(45)
        self.new('a')
        self.assertEqual(self.quick(1)['skip_reason'], 'none')
        self.assertFalse(any(metrics.values()))

    def test_exception_flushes_and_redacts(self):
        owner = self.new('owner', state='uploading', progress=1)
        self.new('a', content_path=owner.content_path)
        self.new('b')
        self.plugin._start_guarded = Mock(side_effect=RuntimeError('sensitive-address'))
        self.assertEqual(self.quick(0)['skip_reason'], 'exception')
        self.assertNotIn('sensitive-address', str(self.log.mock_calls))
        self.assertIn('a', self.plugin.data['add_stopped_backoff']['qb'])

    def test_deadline_after_read(self):
        self.new('a')
        def delayed(torrent_hash):
            self.clock.sleep(8)
            return self.files[torrent_hash]
        self.qbc.torrents_files.side_effect = delayed
        stats = self.quick(0)
        self.assertEqual((stats['skip_reason'], stats['checked']), ('deadline', 1))
        self.assertFalse(self.plugin._backoff_entries())

    def test_conservative_completed_owners_and_groups_do_not_consume_checks(self):
        for i in range(200):
            self.new(f'owner{i}', state='uploading', progress=1, content_path=str(self.root / f'S{i}' / 'E1'))
        for i in range(30):
            self.new(f'a{i}', content_path=str(self.root / f'S{i}' / 'E2'))
        for i in range(12):
            self.new(f'b{i}', content_path=str(self.root / 'dup'))
        self.new('c')
        self.new('d')
        self.plugin.save_data = Mock(wraps=self.plugin.save_data)
        stats = self.quick(3)
        self.assertEqual((stats['checked'], stats['skipped_conflict'], stats['skipped_group_dup']), (3, 30, 11))
        self.assertEqual(stats['conservative_owner_conflict'], 30)
        self.assertEqual(self.qbc.torrents_files.call_count, 3)
        self.assertEqual(len(self.writes()), 1)

    def test_hot_small_extended_then_history(self):
        old = self.sized('old', 1, added_on=100)
        self.plugin.data['file_upload_guard'] = {'qb': {'old': self.entry(old, unresolved=[0],
            unresolved_reasons={'0': 'progress'}, states={'0': 'UPLOAD_PENDING'})}}
        self.sized('big', 15, added_on=90)
        self.sized('small', 1, added_on=1)
        self.sized('hot', 7, num_seeds=3, added_on=2)
        stats = self.quick(3)
        self.assertEqual(stats['eligible_extended'], 1)
        self.assertEqual(self.downloader.start_torrents.call_args_list,
                         [call(ids=['hot']), call(ids=['small']), call(ids=['big'])])

    def test_extended_boundaries_and_late_budget_gate(self):
        self.sized('a', 5)
        self.sized('b', 15)
        self.sized('c', 15.01)
        for speed, budget, expected in ((20, 20, []), (19, 9.99, []), (19, 10, ['a']), (0, 15, ['a', 'b'])):
            candidates = self.plugin._build_refill_candidates(self.snapshot(), budget * GIB, speed=speed * MIB)
            self.assertEqual([t.hash for t in candidates], expected)
        self.sized('small', 1)
        self.plugin._get_free_space_gb.return_value = 60
        self.quick(1)
        self.downloader.start_torrents.assert_called_once_with(ids=['small'])

    def test_guard_session_pending_expiry_and_readd(self):
        items = {k: self.new(k) for k in 'abcdefg'}
        self.plugin.data['file_upload_guard'] = {'qb': {
            'a': self.entry(items['a'], guard_paused=True),
            'b': self.entry(items['b'], guard_pause_pending=True, guard_paused_at=self.clock.time()),
            'c': self.entry(items['c'], guard_pause_pending=True, guard_paused_at=self.clock.time() - 1801),
            'd': dict(added_on=1, guard_paused=True)}}
        self.plugin.data['probe_pause_pending'] = {'qb': {'e': self.entry(items['e'])}}
        self.plugin.data['replacement_pending'] = {'f': dict(downloader='qb', new_hash='g')}
        stats = self.quick(2)
        self.assertEqual((stats['skipped_guard'], stats['checked']), (5, 2))
        self.assertEqual(self.downloader.start_torrents.call_args_list, [call(ids=['c']), call(ids=['d'])])

    def test_old_unresolved_receipt_can_close(self):
        t = self.new('a', files=[self.file('first.mkv'), self.file('next.mkv')])
        self.rows = [self.row('first.mkv')]
        self.write_receipts(self.receipt(self.rows[0]))
        self.plugin.data['file_upload_guard'] = {'qb': {'a': self.entry(t, unresolved=[0],
            unresolved_reasons={'0': 'transfer_evidence'}, states={'0': 'UPLOAD_PENDING'})}}
        self.quick(1)
        self.assertEqual(self.files['a'][0].priority, 0)
        self.assertFalse(self.guard('a')['unresolved'])

    def test_history_states_deprioritized(self):
        entries = [{"prior_moved": {'0': {}}}, {"skipped": [0]}, {"states": {'0': 'LOCAL_PRESENT'}},
                   {"states": {'0': 'CONFIRMED'}}, {"unresolved_reasons": {'0': 'progress'}}]
        self.plugin.data['file_upload_guard'] = {'qb': {str(i): self.entry(self.new(str(i)), **entry)
                                                       for i, entry in enumerate(entries)}}
        self.new('last')
        candidates = self.plugin._build_refill_candidates(self.snapshot(), 10 * GIB)
        self.assertEqual(candidates[0].hash, 'last')
        self.assertEqual(len(candidates), 6)

    def test_changed_sessions_do_not_consume_six_checks(self):
        for i in range(9):
            self.new(str(i))
        def changed(torrent_hashes):
            if int(torrent_hashes) < 6:
                self.torrents[torrent_hashes].added_on += 1
            return self.downloader.snapshot(torrent_hashes)
        self.qbc.torrents_info.side_effect = changed
        stats = self.quick(3)
        self.assertEqual((stats['checked'], stats['rejected']['session_changed']), (3, 6))

    def test_owner_and_upload_rejection_details(self):
        self.new('a')
        self.new('b')
        def changed(torrent_hashes):
            if torrent_hashes == 'a':
                self.torrents['a'].name = 'different'
            return self.downloader.snapshot(torrent_hashes)
        self.qbc.torrents_info.side_effect = changed
        self.query.all.side_effect = TimeoutError()
        stats = self.quick(0)
        self.assertEqual(stats['rejected'], {'owner_changed': 1, 'upload_blocked': 1})
        self.assertEqual(stats['checked'], 1)

    def test_zero_metadata_paused_magnet_never_poisons_quick_refill_root(self):
        self.new('magnet0', size=0, state='stoppedDL', content_path='', downloaded=0, completed=0, progress=0,
                 time_active=300, files=[])
        for name in ('a', 'b', 'c'):
            self.sized(name, 1)
        stats = self.quick(3)
        self.assertEqual(stats['started'], 3)
        self.assertEqual(stats['skipped_conflict'], 0)
        self.assertFalse(stats['rejected'])


class ProbeFilterTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.qbc.torrents_trackers.return_value = [dict(url='https://site.test/announce')]

    def test_budget_path_and_group_filter_before_tracker(self):
        for i in range(30):
            self.sized(f'big{i}', 2, tracker='')
            self.new(f'conflict{i}', content_path=str(self.root / 'busy' / str(i)), tracker='')
            self.new(f'dup{i}', content_path=str(self.root / 'shared'), tracker='')
        self.new('ready', tracker='')
        occupied = self.module._PathIndex([str(self.root / 'busy')])
        selected = self.plugin._lightweight_candidates(self.snapshot(), {}, self.downloader, occupied, GIB)
        self.assertEqual([t.hash for t in selected], ['dup0', 'ready'])
        self.assertEqual(self.qbc.torrents_trackers.call_count, 2)
        self.assertFalse(self.plugin._checked_new)
        self.assertFalse(self.plugin._backoff_entries())

    def test_shared_tracker_cap_and_late_owner(self):
        for i in range(80):
            self.new(f'{i:02}', tracker='')
        occupied = self.module._PathIndex()
        candidates = self.plugin._lightweight_candidates(self.snapshot(), {}, self.downloader, occupied, GIB)
        self.assertEqual(self.qbc.torrents_trackers.call_count, 25)
        occupied.update([candidates[0].content_path], 'late')
        self.mock_tracker()
        self.light(occupied=occupied)
        self.assertNotIn(candidates[0].hash, self.plugin._checked_new)
        self.assertEqual(self.qbc.torrents_trackers.call_count, 25)

    def test_guard_ema_and_hot_skipped_before_tracker(self):
        for key in 'abcdefg':
            self.new(key, tracker='')
        self.plugin._defer_new(self.torrents['a'], 'files')
        self.plugin._protected_hashes.add('b')
        self.plugin.data['probed_seeders'] = {'qb': {'c': self.entry(self.torrents['c'], seeders=0)}}
        self.plugin.data['probe_pause_pending'] = {'qb': {'d': self.entry(self.torrents['d'])}}
        self.torrents['e'].num_seeds = 1
        result = self.plugin._lightweight_candidates(self.snapshot(), {'f': 0}, self.downloader)
        self.assertEqual([t.hash for t in result], ['g'])
        self.qbc.torrents_trackers.assert_called_once_with(torrent_hash='g')

    def test_partial_qb_response_falls_back_only_for_missing(self):
        self.new('a')
        self.new('b')
        def partial(torrent_hashes):
            return self.downloader.snapshot('a' if isinstance(torrent_hashes, list) else torrent_hashes)
        self.qbc.torrents_info.side_effect = partial
        sessions = self.plugin._probe_sessions(self.qbc, ['a', 'b'])
        self.assertEqual(sessions['b'].hash, 'b')
        self.assertEqual(self.qbc.torrents_info.call_args_list, [call(torrent_hashes=['a', 'b']), call(torrent_hashes='b')])


class ProbeSessionTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.probe = self.metrics()['probe']
        self.mock_tracker()

    def test_retry_only_pending_at_2_5_seconds_then_promote(self):
        self.new('a', dlspeed=6 * MIB)
        self.new('b', dlspeed=6 * MIB)
        begin = self.clock.time()
        def delayed(torrent_hashes):
            rows = self.downloader.snapshot(torrent_hashes)
            if self.clock.time() - begin < 2.5:
                for t in rows:
                    if t.hash == 'b':
                        t.state = 'pausedDL'
            return rows
        self.qbc.torrents_info.side_effect = delayed
        self.light()
        self.assertEqual(self.clock.time() - begin, 12)
        self.assertEqual(self.qbc.torrents_info.call_args_list[:6],
                         [call(torrent_hashes=['a', 'b'])] + [call(torrent_hashes=['b'])] * 5)
        self.assertEqual(self.plugin._promoted_probes, {'a', 'b'})
        self.assertEqual(self.probe['confirmed_after_retry'], 1)

    def test_mixed_pre_force_failures_and_completed_do_not_abort_good(self):
        for key in ('missing', 'readded', 'paused', 'error', 'done', 'good'):
            self.new(key, dlspeed=6 * MIB)
        def mutate(ids):
            self.downloader.start(ids)
            key = ids[0]
            if key == 'missing':
                self.torrents.pop(key)
            elif key == 'readded':
                self.torrents[key].added_on += 1
            elif key == 'paused':
                self.downloader.stop(ids)
            elif key == 'error':
                self.torrents[key].state = 'error'
            elif key == 'done':
                self.torrents[key].progress = 1
                self.torrents[key].state = 'uploading'
            return True
        self.downloader.start_torrents.side_effect = mutate
        self.light()
        for name in ('pre_force_missing', 'pre_force_readded', 'pre_force_paused', 'pre_force_other_state',
                     'completed', 'partial_batch', 'promoted'):
            self.assertEqual(self.probe[name], 1, name)
        self.assertEqual(self.probe['skip_reason'], 'none')
        self.assertEqual(self.plugin._promoted_probes, {'good'})
        self.assertEqual(set(self.plugin.data['probe_speed_meta']['qb']), {'good'})
        for action in self.qbc.torrents_set_force_start.call_args_list:
            self.assertEqual(action.kwargs['torrent_hashes'], ['good'])
        self.downloader.stop_torrents.assert_not_called()

    def test_post_sample_partial_changes_and_completion(self):
        for key in ('a', 'b', 'c', 'd', 'e'):
            self.new(key, dlspeed=8 * MIB)
        def poll(obj, hashes, deadline):
            self.torrents['a'].added_on += 1
            self.torrents.pop('b')
            self.torrents['c'].state = 'error'
            self.torrents['d'].progress = 1
            return dict.fromkeys(hashes, 3)
        self.plugin._poll_tracker_seeders = poll
        self.light()
        self.assertEqual(self.probe['post_sample_changed'], 3)
        self.assertEqual(self.probe['partial_batch'], 1)
        self.assertEqual(self.probe['completed'], 1)
        self.assertEqual(self.probe['skip_reason'], 'none')
        self.assertEqual(self.plugin._promoted_probes, {'e'})
        self.assertEqual(set(self.plugin.data['probed_seeders']['qb']), {'e'})
        self.assertNotIn('a', self.qbc.torrents_set_force_start.call_args.kwargs['torrent_hashes'])
        self.downloader.stop_torrents.assert_not_called()

    def test_all_missing_redacted_and_deadline_bounded(self):
        key = '1234567890' + 'abcdef' * 5
        self.new(key, tracker='https://user:private@site.test/path')
        self.qbc.torrents_info.side_effect = TimeoutError('https://user:private@site.test/path')
        begin = self.clock.time()
        self.light(deadline=begin + 1.3)
        self.assertLessEqual(self.clock.time() - begin, 1.3)
        self.assertEqual(self.probe['skip_reason'], 'session_changed')
        self.assertEqual(self.probe['pre_force_missing'], 1)
        self.assertNotIn('private', str(self.log.mock_calls))
        lines = [c.args[0] for c in self.log.info.call_args_list if '【试速会话】' in c.args[0]]
        self.assertIn('hash=1234567890 state=missing attempts=4 elapsed_ms=1000', lines[0])
        self.assertNotIn(key, lines[0])

    def test_all_completed_before_force(self):
        t = self.new('done')
        def completed(ids):
            t.progress = 1
            t.state = 'uploading'
            return True
        self.downloader.start_torrents.side_effect = completed
        self.light()
        self.assertEqual(self.probe['completed'], 1)
        self.assertEqual(self.probe['skip_reason'], 'none')
        self.qbc.torrents_set_force_start.assert_not_called()
        self.downloader.stop_torrents.assert_not_called()


class RecheckTests(SchedulingReplay):
    def pack(self, sequential=True):
        self.plugin._enable_moved_clean = True
        self.budget(20)
        files = [self.file('Show/E0.mkv', progress=1)]
        files.extend(self.file(f'Show/E{i}.mkv', size=5 * GIB) for i in range(1, 9))
        self.rows = [self.row('Show/E0.mkv')]
        self.sized('new', 5)
        pack = self.new('pack1234567890', state='downloading', files=files, seq_dl=sequential,
                        content_path=str(self.root / 'Show'), size=40 * GIB, progress=.1)
        def checking(torrent_hashes):
            self.torrents[torrent_hashes].state = 'checkingDL'
            return True
        self.qbc.torrents_recheck.side_effect = checking
        return pack

    def test_verified_season_checkingdl_replay_and_log(self):
        pack = self.pack()
        report = self.report()['admission']
        self.qbc.torrents_recheck.assert_called_once()
        self.assertEqual(self.files[pack.hash][0].priority, 0)
        self.assertEqual(report['owner_bytes'], {'recheck': 15 * GIB})
        self.assertEqual(report['budget_bytes'], 5 * GIB)
        self.assertEqual(report['zero_budget_reason'], 'none')
        self.assertEqual(report['owner_reservations'][0]['hash'], pack.hash[:10])
        self.assertEqual(report['owner_reservations'][0]['state'], 'checkingDL')
        self.downloader.start_torrents.assert_called_once_with(ids=['new'])

    def test_nonsequential_full_reservation_and_zero_reason(self):
        self.pack(False)
        report = self.report()['admission']
        self.assertEqual(report['owner_reserved_bytes'], 40 * GIB)
        self.assertEqual(report['zero_budget_reason'], 'owner_recheck')
        self.downloader.start_torrents.assert_not_called()

    def test_readded_during_recheck_rejects_discount(self):
        pack = self.pack()
        def readded(*args):
            pack.added_on += 1
        self.plugin._monitor_disk_and_io.side_effect = readded
        self.assertEqual(self.report()['admission']['owner_reserved_bytes'], 40 * GIB)
        self.downloader.start_torrents.assert_not_called()

    def test_changed_priority_rejects_discount(self):
        pack = self.pack()
        def change(*args):
            self.files[pack.hash][1].priority = 0
        self.plugin._monitor_disk_and_io.side_effect = change
        self.assertEqual(self.report()['admission']['owner_reserved_bytes'], 35 * GIB)
        self.downloader.start_torrents.assert_not_called()

    def test_unknown_files_reserve_all_available(self):
        pack = self.pack()
        def fail(*args):
            self.files[pack.hash] = []
        self.plugin._monitor_disk_and_io.side_effect = fail
        report = self.report()['admission']
        self.assertEqual(report['zero_budget_reason'], 'unknown_owner')
        self.assertEqual(report['budget_bytes'], 0)
        self.downloader.start_torrents.assert_not_called()

    def test_prior_verified_remaining_survives_temporary_progress_reset(self):
        pack = self.pack()
        for file in self.files[pack.hash][1:]:
            file.progress = .75
            path = self.root / file.name
            path.parent.mkdir(exist_ok=True)
            path.touch()
        def reset(*args):
            for file in self.files[pack.hash][1:]:
                file.progress = 0
        self.plugin._monitor_disk_and_io.side_effect = reset
        self.assertEqual(self.report()['admission']['owner_reserved_bytes'], 10 * GIB)

    def test_resident_pair_prevents_discount(self):
        pack = self.pack()
        for file in self.files[pack.hash][1:3]:
            file.progress = 1
            path = self.root / file.name
            path.parent.mkdir(exist_ok=True)
            path.touch()
        self.assertEqual(self.report()['admission']['owner_reserved_bytes'], 30 * GIB)
        self.assertNotIn(pack.hash, self.plugin._recheck_snapshots)

    def test_backlog_or_side_evidence_never_discount(self):
        pack = self.pack()
        self.rows.append(self.row('Show/trailer.ass', id=2, status=False))
        self.assertEqual(self.report()['admission']['owner_reserved_bytes'], 40 * GIB)
        self.assertNotIn(pack.hash, self.plugin._recheck_snapshots)

    def test_unverified_owners_are_full_weight_and_deduplicated(self):
        for key in ('old', 'new', 'part', 'protected', 'other', 'recheck'):
            self.new(key, state='checkingDL', seq_dl=True,
                     files=[self.file(f'{key}/{i}.mkv', size=GIB) for i in range(6)])
        self.plugin.data['replacement_pending'] = {'old': dict(new_hash='new', downloader='qb')}
        self.plugin.data['partfile_pending'] = {'part': dict(downloader='qb')}
        self.plugin._protected_hashes.update(['protected', 'part'])
        self.plugin._rechecked_this_run.update(['recheck', 'part'])
        self.snapshot()
        self.plugin._ownership_torrents *= 2
        reservations = self.plugin._owner_reservations(self.downloader, set(), 100 * GIB)
        self.assertEqual([r['source'] for r in reservations.values()],
                         ['replacement', 'replacement', 'partfile', 'protected', 'other', 'recheck'])
        self.assertEqual(sum(r['weight'] for r in reservations.values()), 36 * GIB)

    def test_spool_does_not_double_charge_refreshed_running(self):
        self.plugin._enable_spool_guard = True
        self.sample(100)
        active = self.sized('active', 6)
        self.snapshot()
        self.assertTrue(self.plugin._start_guarded(self.downloader, active))
        self.sized('new', 4)
        self.plugin._refresh_spool = Mock()
        self.plugin._spool_admit_bytes = 4 * GIB
        admission = self.metrics()['admission']
        self.schedule()
        self.assertEqual(admission['spool_overlap_bytes'], 6 * GIB)
        self.assertEqual(admission['budget_bytes'], 10 * GIB)
        self.assertEqual(self.plugin._spool_reserved, 10 * GIB)
        self.downloader.stop_torrents.assert_not_called()

    def test_unreflected_start_stays_reserved(self):
        self.budget(10)
        self.plugin._start_reservations['missing'] = (1, 6 * GIB)
        self.plugin._spool_reserved = 6 * GIB
        self.sized('new', 5)
        admission = self.metrics()['admission']
        self.schedule()
        self.assertEqual(admission['unreflected_bytes'], 6 * GIB)
        self.assertEqual(admission['budget_bytes'], 4 * GIB)
        self.downloader.start_torrents.assert_not_called()


class CompletedDiagnosticTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.plugin._enable_moved_clean = True
        self.t = self.new('done', state='uploading', progress=1, completion_on=self.clock.time() - 86400,
                          files=[self.file('done.mkv', progress=1)])

    def test_missing_history_counted_once_without_delete(self):
        rejected = self.report()['rejected']
        self.assertEqual(rejected['completed_guard_blocked'], 1)
        self.assertEqual(rejected['missing_transfer_history'], 1)
        self.qbc.torrents_delete.assert_not_called()

    def test_receipt_pending_does_not_release_guard(self):
        self.plugin._enable_spool_guard = True
        self.sample(100)
        self.rows = [self.row('done.mkv')]
        self.write_receipts()
        rejected = self.report()['rejected']
        self.assertEqual(rejected['receipt_pending'], 1)
        self.assertEqual(rejected['completed_guard_blocked'], 1)
        self.assertEqual(rejected['missing_transfer_history'], 0)
        self.qbc.torrents_delete.assert_not_called()

    def test_unconfirmed_subtitle_blocks_cleanup(self):
        self.rows = [self.row('done.mkv')]
        self.files['done'].append(self.file('done.ass', progress=1))
        self.assertEqual(self.report()['rejected']['sidecar_blocked'], 1)
        self.qbc.torrents_delete.assert_not_called()


class StalledTests(SchedulingReplay):
    def setUp(self):
        super().setUp()
        self.stalled = self.sized('stalled', 5, state='stalledDL', dlspeed=0, num_complete=0,
                                  num_seeds=0, progress=0, time_active=600)
        self.plugin.data['threshold_switch'] = {'stalled': dict(ts=self.clock.time(), action='resume')}
        self.budget(5)

    def compete(self, count=50, size=5):
        for i in range(count):
            self.sized(f'normal{i:02}', size)

    def sample_rounds(self, *delays):
        for seconds in delays:
            self.next_round(seconds)
            self.schedule()

    def streak(self):
        return self.plugin.data.get('slow_backlog_state', {}).get('qb', {}).get('stalled', {}).get('stalled_samples', 0)

    def test_early_yield_at_ten_minutes_even_with_stale_hot_ema(self):
        self.compete()
        self.plugin.data['speed_ema'] = {'stalled': 150}
        self.sample_rounds(0, 300)
        self.assertEqual(self.streak(), 2)
        self.downloader.stop_torrents.assert_not_called()
        self.sample_rounds(300)
        self.assertEqual(self.streak(), 3)
        self.assertEqual(self.stalled.state, 'stoppedDL')
        self.assertIn('stalled', self.plugin.data['threshold_paused'])
        self.assertEqual(self.torrents['normal00'].state, 'downloading')
        self.assertFalse(self.plugin.data['slow_backlog_state']['qb']['stalled']['confirmed_slow'])
        self.assertFalse(self.plugin._droppable_dead(self.stalled))
        self.qbc.torrents_delete.assert_not_called()

    def test_three_rounds_require_full_span(self):
        self.compete()
        self.sample_rounds(0, 300, 299)
        self.assertEqual(self.streak(), 3)
        self.downloader.stop_torrents.assert_not_called()
        self.sample_rounds(1)
        self.assertEqual(self.stalled.state, 'stoppedDL')

    def test_two_samples_over_ten_minutes_not_enough(self):
        self.compete()
        self.sample_rounds(0, 601)
        self.assertEqual(self.streak(), 2)
        self.downloader.stop_torrents.assert_not_called()

    def test_new_resume_restarts_streak(self):
        self.compete()
        self.sample_rounds(0, 300)
        self.plugin.data['threshold_switch']['stalled']['ts'] = self.clock.time()
        self.sample_rounds(300)
        self.assertEqual(self.streak(), 1)
        self.downloader.stop_torrents.assert_not_called()

    def test_no_competitor_preserves_cooldown(self):
        self.compete(size=6)
        self.sample_rounds(0, 300, 300)
        self.assertEqual(self.streak(), 3)
        self.downloader.stop_torrents.assert_not_called()

    def test_non_backlog_preserves_cooldown(self):
        self.compete(10)
        self.sample_rounds(0, 300, 300)
        self.assertEqual(self.streak(), 0)
        self.downloader.stop_torrents.assert_not_called()

    def test_keep_limited_and_recovering_do_not_count(self):
        self.compete()
        self.stalled.tags = 'keep'
        self.sample_rounds(0)
        self.stalled.tags = ''
        self.downloader.get_speed_limit.return_value = (1024, 0)
        self.sample_rounds(300)
        self.downloader.get_speed_limit.return_value = (0, 0)
        self.next_round(300)
        self.plugin._recovering_hashes.add('stalled')
        self.schedule()
        self.assertEqual(self.streak(), 0)
        self.downloader.stop_torrents.assert_not_called()

    def test_seed_or_positive_probe_cache_excludes_until_ttl(self):
        self.compete()
        self.plugin.data['probed_seeders'] = {'qb': {'stalled': self.entry(self.stalled, seeders=3)}}
        self.sample_rounds(0)
        self.plugin.data['probed_seeders']['qb'].clear()
        self.plugin.data['probe_speed_meta'] = {'qb': {'stalled': self.entry(self.stalled, speed=1)}}
        self.sample_rounds(300, 300, 300)
        self.assertEqual(self.streak(), 0)
        self.downloader.stop_torrents.assert_not_called()

    def test_raw_values_invalid_or_positive_reset(self):
        for field, value in [('num_complete', -1), ('num_seeds', None), ('num_seeds', '0'),
                             ('dlspeed', False), ('dlspeed', -1), ('dlspeed', 1), ('num_complete', 3),
                             ('progress', .001), ('availability', 1), ('time_active', 599), ('state', 'queuedDL')]:
            with self.subTest(field=field, value=value):
                original = getattr(self.stalled, field, None)
                now = self.clock.time()
                self.plugin._sample_stalled(self.stalled, True, {}, {}, now)
                setattr(self.stalled, field, value)
                self.assertFalse(self.plugin._sample_stalled(self.stalled, True, {}, {}, now + 300))
                self.assertNotIn('stalled_samples', self.plugin._schedule_entries('slow_backlog_state')['stalled'])
                setattr(self.stalled, field, original)
                if field == 'availability':
                    del self.stalled.availability
                self.clock.sleep(600)

    def test_added_on_and_downloader_isolation(self):
        self.compete()
        self.sample_rounds(0, 300)
        self.stalled.added_on += 1
        self.sample_rounds(300)
        self.assertEqual(self.streak(), 1)
        self.plugin._current_downloader = 'other'
        self.assertFalse(self.plugin._sample_stalled(self.stalled, True, {}, {}, self.clock.time()))
        self.assertEqual(self.plugin._schedule_entries('slow_backlog_state')['stalled']['stalled_samples'], 1)

    def test_early_slow_can_continue_with_room_under_soft_quota(self):
        self.compete(size=11)
        self.budget(16)
        self.plugin._drain_select = Mock(wraps=self.plugin._drain_select)
        self.sample_rounds(0, 300, 300)
        self.assertIn('stalled', self.plugin._drain_select.call_args.args[3])
        self.assertNotIn('stalled', self.plugin._drain_select.call_args.args[2])
        self.assertEqual(self.stalled.state, 'stalledDL')
        self.assertEqual(self.torrents['normal00'].state, 'downloading')


class IntegrationTests(SchedulingReplay):
    def test_small_residual_budget_filters_before_first_site_request(self):
        for i in range(50):
            self.sized(f'big{i:02}', 3, tracker='')
        self.sized('small', 1, tracker='')
        self.qbc.torrents_trackers.return_value = [dict(url='https://site.test/announce')]
        self.mock_tracker()
        self.budget(4)
        self.schedule()
        self.qbc.torrents_trackers.assert_called_once_with(torrent_hash='small')
        self.assertEqual(self.plugin._lightweight_starts, 1)
        self.assertEqual(self.plugin._spool_reserved, 4 * GIB)

    def test_local_duplicate_owners_are_not_bulk_read_or_self_excluded(self):
        path = self.root / 'Shared.mkv'
        (self.root / 'Shared.mkv.!qB').touch()
        for i in range(70):
            self.new(f'a{i:02}', content_path=str(path))
        self.new('last')
        self.schedule()
        self.assertEqual(self.plugin._checked_new, {'last'})
        self.assertEqual({c.kwargs['torrent_hash'] for c in self.qbc.torrents_files.call_args_list}, {'last'})
        self.assertEqual(len(self.plugin._backoff_entries()), 70)

    def test_refill_does_not_defer_a_successful_representatives_duplicate(self):
        shared = self.new('a').content_path
        self.new('b', content_path=shared)
        self.new('c')
        self.downloader.refused.add('c')
        self.schedule()
        self.assertEqual(set(self.plugin._backoff_entries()), {'c'})
        self.assertEqual(self.torrents['b'].state, 'stoppedDL')

    def test_earlier_child_claim_blocks_ancestor_without_backoff(self):
        self.new('a', content_path=str(self.root / 'Show' / 'A'))
        self.new('b', content_path=str(self.root / 'Show'))
        self.schedule()
        self.assertEqual(self.plugin._checked_new, {'a'})
        self.assertFalse(self.plugin._backoff_entries())

    def test_spool_freeze_keeps_owner_full_weight(self):
        self.plugin._enable_moved_clean = True
        files = [self.file('Show/E0.mkv', progress=1)] + [self.file(f'Show/E{i}.mkv', size=GIB) for i in range(1, 8)]
        self.rows = [self.row('Show/E0.mkv')]
        t = self.new('pack', state='downloading', seq_dl=True, files=files)
        self.plugin._sync_moved_files(self.downloader, self.snapshot())
        self.assertIn(t.hash, self.plugin._recheck_snapshots)
        t.state = 'checkingDL'
        self.snapshot()
        self.plugin._spool_frozen = True
        self.assertEqual(self.plugin._owner_reservations(self.downloader, set(), 30 * GIB)['pack']['weight'], 7 * GIB)

    def test_pending_owner_interrupts_stalled_samples(self):
        t = self.sized('stalled', 5, state='stalledDL', num_complete=0, num_seeds=0, time_active=600)
        self.plugin.data['slow_backlog_state'] = {'qb': {'stalled': self.entry(t, stalled_samples=2,
            stalled_since=self.clock.time() - 600, stalled_last=self.clock.time() - 300)}}
        self.plugin.data['partfile_pending'] = {'stalled': {'downloader': 'qb'}}
        for i in range(50):
            self.sized(str(i), 6)
        self.budget(5)
        self.plugin._manage_download_threshold(self.downloader, self.plugin._alive(self.snapshot(), True), 'qb')
        self.log.error.assert_not_called()
        self.assertNotIn('stalled_samples', self.plugin.data['slow_backlog_state']['qb']['stalled'])
        self.downloader.stop_torrents.assert_not_called()
