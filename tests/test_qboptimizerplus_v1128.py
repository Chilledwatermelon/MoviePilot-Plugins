import json
import os
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import GIB, MediaType, Meta, Obj, OptimizerCase
from test_qboptimizerplus_v1127 import SchedulingReplay


class ReplacementSafety(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.old = self.torrent()
        self.plugin._ownership_torrents = [self.old]
        self.search.process.return_value = [self.candidate()]
        self.submit.return_value = 'new'

    def test_existing_hash_before_and_after_submit(self):
        self.plugin._ownership_torrents.append(self.torrent('new'))
        self.search.process.return_value = [self.candidate(infohash='NEW')]
        self.assertEqual(self.replace(self.old)[1]['reason'], 'CONFLICT_EXISTING')
        self.submit.assert_not_called()
        self.plugin._clear_replacement_miss('old')
        self.search.process.return_value = [self.candidate(infohash='OLD')]
        self.assertEqual(self.replace(self.old, False)[1]['reason'], 'NO_CANDIDATE')
        self.plugin._clear_replacement_miss('old')
        self.plugin._replacement_searches = 0
        self.search.process.return_value = [self.candidate()]
        self.assertEqual(self.replace(self.old)[1]['reason'], 'CONFLICT_EXISTING')
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.assertFalse(list(self.root.glob('.qbp-inflight/replacement_*.json')))
        self.assertFalse(self.plugin._spool_reserved)
        self.assertFalse(self.plugin._start_reservations)
        self.assertFalse(self.plugin.data.get('redownload_history'))
        self.qbc.torrents_delete.assert_not_called()

    def test_next_candidate_and_fresh_stopped_session(self):
        self.search.process.return_value = [self.candidate(hash='OLD'), self.candidate()]
        self.replace(self.old)
        pending = self.plugin.data['replacement_pending']['old']
        self.assertEqual(pending['pre_existing_count'], 1)
        self.assertTrue(pending['require_fresh_session'])
        self.torrent('new', 'Knot.2021.2160p', state='stoppedDL', added_on=pending['submitted_at'])
        self.reconcile()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')

    def test_delayed_preexisting_session(self):
        self.replace(self.old)
        self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time() - 200)
        self.reconcile()
        self.assertEqual(self.plugin.data['replacement_miss']['old']['reason'], 'CONFLICT_EXISTING')
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_guard_blocks_replacement(self):
        self.replace(self.old)
        entry = self.plugin.data['replacement_pending']['old']
        new = self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time())
        for field in ('guard_paused', 'guard_pause_pending'):
            self.plugin._schedule_entries('file_upload_guard')['new'] = {field: True}
            self.assertFalse(self.plugin._replacement_ready(self.downloader, self.old, new, self.files['new'], entry))
        self.plugin._schedule_entries('file_upload_guard').clear()
        self.plugin._defer_new(new, 'guard')
        self.reconcile()
        self.qbc.torrents_delete.assert_not_called()

    def test_limits_do_not_record_miss(self):
        self.plugin._replacement_searches = 2
        self.assertEqual(self.replace(self.old), (False, None))
        self.plugin._replacement_searches = 0
        self.plugin._cleanup_deadline = self.clock.time()
        self.assertEqual(self.replace(self.old), (False, None))
        self.assertNotIn('replacement_miss', self.plugin.data)
        self.search.process.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_timeout_after_empty_search_never_deletes(self):
        self.plugin._cleanup_deadline = self.clock.time() + 1
        self.search.process.side_effect = lambda **kwargs: self.clock.sleep(2) or []
        self.assertEqual(self.replace(self.old)[1]['reason'], 'SEARCH_TIMEOUT')
        self.search.search_by_title.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_paging_and_ai_stop_at_deadline(self):
        self.search.process.return_value = []
        self.search.search_by_title.side_effect = lambda **kwargs: self.clock.sleep(3) or [self.candidate()]
        self.plugin._ai_guess = Mock()
        self.plugin._cleanup_deadline = self.clock.time() + 2
        self.assertEqual(self.replace(self.old)[1]['reason'], 'SEARCH_TIMEOUT')
        self.search.search_by_title.assert_called_once()
        self.plugin._ai_guess.assert_not_called()
        self.submit.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_timeout_in_recognition_does_not_submit(self):
        self.plugin._cleanup_deadline = self.clock.time() + 1
        self.plugin._original_identity = Mock(return_value=self.media)
        self.recognize.side_effect = lambda **kwargs: self.clock.sleep(2) or self.media
        self.assertEqual(self.replace(self.old)[1]['reason'], 'SEARCH_TIMEOUT')
        self.submit.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_only_verified_empty_search_can_drop_during_cooldown(self):
        miss = dict(ts=self.clock.time(), identity_verified=True, search_succeeded=True, reason='NO_CANDIDATE')
        self.plugin.data['replacement_miss'] = {'old': miss}
        # 旧版缺少 added_on / downloader 的记录不得授权删除
        self.assertFalse(self.replace(self.old)[0])
        miss['added_on'] = self.old.added_on
        self.assertFalse(self.replace(self.old)[0])
        miss['downloader'] = 'qb'
        for reason in ('CONFLICT_EXISTING', 'IDENTITY_UNCONFIRMED', 'SEARCH_ERROR', 'SEARCH_TIMEOUT'):
            miss['reason'] = reason
            self.assertFalse(self.replace(self.old)[0])
        miss.update(reason='NO_CANDIDATE', added_on=self.old.added_on - 1)
        self.assertFalse(self.replace(self.old)[0])
        miss['added_on'] = self.old.added_on
        self.assertFalse(self.replace(self.old, False)[0])
        self.qbc.torrents_delete.assert_not_called()
        self.assertTrue(self.replace(self.old)[0])
        self.search.process.assert_not_called()

    def test_p0_guards_recovered_or_backlog_or_special_cannot_delete(self):
        # P0-1: 冷却直删前原种恢复完成/有速度时不得删除
        miss = dict(ts=self.clock.time(), identity_verified=True, search_succeeded=True,
                    reason='NO_CANDIDATE', added_on=self.old.added_on, downloader='qb')
        self.plugin.data['replacement_miss'] = {'old': miss}
        self.old.dlspeed = 500000
        self.assertFalse(self.replace(self.old)[0])
        self.old.dlspeed = 0
        self.old.progress = 1.0
        self.assertFalse(self.replace(self.old)[0])
        self.qbc.torrents_delete.assert_not_called()
        # P0-4: 特别篇不得替换非特别篇整季
        self.old.progress = 0.0
        tv_media = Obj(title='Knot', title_year='Knot (2021)', tmdb_id=42, year=2021, type=MediaType.TV)
        self.recognize.return_value = tv_media
        self.old.name = 'Knot.S01.2021.1080p'
        self.files['old'] = [self.file('01.mkv'), self.file('02.mkv')]
        new_sp = self.torrent('newsp', 'Knot.S01.Special.2023.2160p', added_on=self.clock.time(),
                              files=[self.file('Knot.S01.Special.2023.mkv')])
        entry = dict(downloader='qb', old_added_on=self.old.added_on, old_save_path=self.old.save_path,
                     old_tops=['01.mkv', '02.mkv'], candidate_tmdbid=42, episodes=[], seasons=[1],
                     submitted_at=self.clock.time(), new_hash='newsp')
        self.assertFalse(self.plugin._replacement_ready(self.downloader, self.old, new_sp, self.files['newsp'], entry))
        # P1-7: 同标题但含其他已有哈希时应报 CONFLICT_EXISTING 而非 NO_CANDIDATE
        self.plugin._ownership_torrents.append(self.torrent('other_existing'))
        self.plugin.data.pop('replacement_miss', None)
        self.search.process.return_value = [self.candidate(self.old.name, infohash='other_existing')]
        self.assertEqual(self.replace(self.old, False)[1]['reason'], 'CONFLICT_EXISTING')

    def test_gone_threshold_only_for_low_progress(self):
        self.old.time_active = 1799
        self.assertFalse(self.plugin._droppable_dead(self.old, True))
        self.old.time_active += 1
        self.assertTrue(self.plugin._droppable_dead(self.old, True))
        self.assertFalse(self.plugin._droppable_dead(self.old))
        self.old.progress = .2
        self.assertFalse(self.plugin._droppable_dead(self.old, True))

    def test_read_only_audit_and_cached_failure(self):
        self.plugin._enable_unrecognized_clean = True
        self.recognize.return_value = None
        for _ in range(2):
            self.assertEqual(self.plugin._clean_unrecognized_torrents(self.downloader, [self.old], 'qb'), 0)
            self.advance(300)
        self.assertIn('仅记录识别异常，不自动删除', str(self.log.info.call_args_list))
        self.recognize.assert_called_once()
        self.assertNotIn('replacement_miss', self.plugin.data)
        self.downloads.get_by_hash.return_value = Obj(id=1, tmdbid=42)
        self.plugin._original_identity(self.old)
        self.old.added_on += 1
        self.plugin._original_identity(self.old)
        self.advance(21601)
        self.plugin._original_identity(self.old)
        self.assertEqual(self.recognize.call_count, 4)
        self.qbc.torrents_delete.assert_not_called()

    def test_special_requires_s01_tv_title_year_and_id(self):
        media = Obj(title='Knot', tmdb_id=42, year=2021, type=MediaType.TV)
        for title, expected in [('Knot.S01.Special.2023', True), ('Knot.S01.番外.2021', True),
                                ('Knot.S01.2023', False), ('Other.S01.OVA.2023', False),
                                ('Knot.S01.SP.2020', False), ('Knot.Special.2023', False)]:
            self.assertEqual(self.plugin._same_media(media, media, Meta(title), title), expected)
        title = 'Knot.S01.特别篇.2023'
        self.assertFalse(self.plugin._same_media(self.media, self.media, Meta(title), title))
        wrong = Obj(title='Knot', tmdb_id=43, year=2021, type=MediaType.TV)
        self.assertFalse(self.plugin._same_media(media, wrong, Meta(title), title))


class GuardSafety(SchedulingReplay):
    def test_absent_owner_only_releases_stopped_complete(self):
        torrent = self.new('done', progress=1, state='stoppedUP')
        self.plugin._quick_mode = True
        paths = lambda: self.plugin._owner_paths(self.downloader, torrent)
        self.assertTrue(paths())
        (self.root / 'mounted').touch()
        self.assertFalse(paths())
        for state in ('uploading', 'stalledUP', 'queuedUP', 'forcedUP', 'checkingUP', 'downloading'):
            torrent.state = state
            self.assertTrue(paths())
        torrent.state = 'pausedUP'
        self.plugin.data['partfile_pending'] = {'done': dict(downloader='qb')}
        self.assertTrue(paths())
        self.plugin.data.clear()
        with patch.object(os, 'lstat', side_effect=PermissionError()):
            self.assertTrue(paths())
        (self.root / 'done.mkv.!qB').touch()
        self.assertTrue(paths())
        self.qbc.torrents_files.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_broken_symlink_keeps_ownership(self):
        torrent = self.new('done', progress=1, state='stoppedUP')
        self.plugin._quick_mode = True
        (self.root / 'done.mkv').symlink_to(self.root / 'gone')
        self.assertTrue(self.plugin._owner_paths(self.downloader, torrent))

    def test_receipt_complete_and_explicit_failure(self):
        row = self.row('done.mkv')
        self.write_receipts(self.receipt(row))
        data = json.loads(self.receipts.read_text())
        data.pop('complete')
        self.receipts.write_text(json.dumps(data))
        self.assertEqual(self.plugin._receipt_state(row, 1000), 'UNKNOWN')
        for fields in (dict(status='ERROR'), dict(task_status='FAILED'), dict(status='CANCELLED'), dict(size=9)):
            self.write_receipts(self.receipt(row, **fields))
            self.assertEqual(self.plugin._receipt_state(row, 1000), 'UNKNOWN')

    def test_confirmed_evidence_session_size_and_new_failures(self):
        self.plugin._enable_spool_guard = True
        torrent = self.new('done', state='stoppedUP', progress=1)
        self.rows = [self.row('done.mkv')]
        self.write_receipts(self.receipt(self.rows[0]))
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        saved = self.guard('done')['confirmed_files']['0']
        self.assertTrue({'src', 'dest', 'target_path', 'account_id', 'size', 'uploaded_at'} <= set(saved))
        self.advance(60)
        self.write_receipts()
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        self.rows.clear()
        self.advance(60)
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertEqual(self.plugin._evidence_cache['done']['moved'], {0})
        # 历史消失但回执转为 FAILED 时必须撤销确认
        self.advance(60)
        self.write_receipts(self.receipt(self.row('done.mkv'), task_status='FAILED'))
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertFalse(self.guard('done')['confirmed_files'])
        # 恢复后再验证大小与会话变更失效
        self.next_round(60)
        self.rows = [self.row('done.mkv')]
        self.write_receipts(self.receipt(self.rows[0]))
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        self.rows.clear()
        self.files['done'][0].size += 1
        self.advance(60)
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
        self.files['done'][0].size -= 1
        torrent.added_on += 1
        self.advance(60)
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertFalse(self.guard('done')['confirmed_files'])

    def test_missing_history_backoff_and_receipt_invalidation(self):
        torrent = self.new('done', state='stoppedUP', progress=1, tags='已整理')
        for delay in (900, 3600, 21600):
            self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
            self.assertEqual(self.guard('done')['recheck_backoff_until'], self.clock.time() + delay)
            # 模拟 KSA 每 15 秒重写回执文件及其他任务改动共享根目录，不应打断缺历史退避
            self.advance(300)
            self.write_receipts()
            (self.root / f'unrelated_{delay}.tmp').touch()
            self.query.all.reset_mock()
            metrics = self.metrics()
            self.plugin._prefetch_transfer_records(self.downloader, [torrent])
            self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
            self.query.all.assert_not_called()
            self.assertEqual(metrics['rejected']['missing_transfer_history'], 1)
            self.assertEqual(metrics['rejected']['completed_guard_blocked'], 1)
            self.advance(delay - 300)
        # 本地文件重新出现时立刻打破退避并解除阻塞
        (self.root / 'done.mkv').touch()
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        self.qbc.torrents_delete.assert_not_called()

    def test_new_failure_revokes_confirmation(self):
        self.plugin._enable_spool_guard = True
        torrent = self.new('done', state='stoppedUP', progress=1)
        row = self.row('done.mkv')
        self.rows = [row]
        self.write_receipts(self.receipt(row))
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        self.advance(60)
        self.write_receipts(self.receipt(row, task_status='FAILED'))
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertFalse(self.guard('done')['confirmed_files'])
        self.assertEqual(self.guard('done')['states']['0'], 'UNKNOWN')
        self.assertNotIn('pending_since', self.guard('done'))
        self.qbc.torrents_delete.assert_not_called()

    def test_lost_skip_write_is_detected(self):
        torrent = self.new('pack')
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        with patch.object(self.plugin, 'save_data', return_value=None):
            with self.assertRaisesRegex(RuntimeError, '上传保护归属未保存'):
                self.plugin._remember_skipped('pack', [0])
        self.plugin._flush_guards()
        self.assertEqual(self.guard()['skipped'], [0])
        self.downloader.start_torrents.assert_not_called()

    def test_grace_and_escalation_without_restarting(self):
        self.pending_pack()
        self.assertIn('上传确认中', str(self.log.info.call_args_list))
        self.assertNotIn('上传证据未闭合', str(self.plugin._send.call_args_list))
        self.clock.sleep(841)
        self.sample(100)
        self.write_receipts()
        self.run_round()
        self.assertIn('保持暂停并禁止重下', str(self.log.warning.call_args_list))
        self.assertIn('上传证据未闭合', str(self.plugin._send.call_args_list))
        self.downloader.start_torrents.assert_not_called()

    def test_quick_guard_recovery_only_after_confirmation(self):
        self.pending_pack()
        self.plugin._enabled = True
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.write_receipts()
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.assertTrue(self.guard()['guard_paused'])
        self.assertNotIn('pack', self.plugin._backoff_entries())
        self.clock.sleep(60)
        self.sample(100)
        self.write_receipts(self.receipt(self.rows[0]))
        self.assertEqual(self.plugin.quick_refill(), 1)
        self.assertEqual(self.files['pack'][0].priority, 0)
        self.assertNotIn('guard_paused', self.guard())
        self.assertEqual(self.plugin._spool_reserved, 1000)
        # recovering 不消耗新种滚动启动额度
        self.assertFalse((self.plugin.data.get('admission_times') or {}).get('qb'))

    def test_quick_recovery_seq_pack_discount_and_rotation(self):
        self.plugin._enabled = self.plugin._enable_spool_guard = True
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.sample(100)
        self.budget(10)
        # 构造 4 个 guard_paused 顺序季包：前 3 个仍在等待回执，第 4 个已出回执且总剩余 20G（单集 2G -> 折算 6G <= 10G）
        entries = {}
        for idx in range(4):
            files = [self.file(f's{idx}/E{ep}.mkv', size=2 * GIB, progress=1 if ep == 0 else 0) for ep in range(11)]
            t = self.new(f'seq{idx}', progress=0.09, seq_dl=True, files=files)
            self.rows.append(self.row(f's{idx}/E0.mkv', size=2 * GIB))
            entries[t.hash] = self.entry(t, guard_paused=True, guard_pause_added_on=t.added_on,
                                         unresolved=[0], states={'0': 'UPLOAD_PENDING'})
        self.plugin.data['file_upload_guard'] = {'qb': entries}
        self.write_receipts(self.receipt(self.rows[3]))
        # 第一轮检查前 3 个（未出回执）-> 0；第二轮游标轮转到第 4 个 -> 按 largest*3=6G 恢复成功
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.clock.sleep(60)
        self.sample(100)
        self.write_receipts(self.receipt(self.rows[3]))
        self.assertEqual(self.plugin.quick_refill(), 1)
        self.assertEqual(self.torrents['seq3'].state, 'downloading')

    def test_physical_delete_blocked_when_local_file_has_receipt_error(self):
        self.plugin._enable_spool_guard = True
        torrent = self.new('errpack', state='stalledDL', progress=0.5,
                           files=[self.file('err/E1.mkv', progress=1), self.file('err/E2.mkv', progress=0)])
        (self.root / 'err').mkdir(exist_ok=True)
        (self.root / 'err' / 'E1.mkv').write_bytes(b'x' * 1000)
        row = self.row('err/E1.mkv')
        self.rows = [row]
        self.write_receipts(self.receipt(row, task_status='FAILED'))
        self.plugin._original_identity = Mock(return_value=Obj(tmdb_id=42))
        self.assertFalse(self.plugin._delete_torrent(self.downloader, torrent, self.snapshot(), '【测试】'))
        self.qbc.torrents_delete.assert_not_called()

    def test_quick_caps_pending_reviews_at_three_and_respects_disk(self):
        self.plugin._enabled = self.plugin._enable_spool_guard = True
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.sample(100)
        self.write_receipts()
        entries = {}
        for index in range(6):
            torrent = self.new(str(index), progress=.5)
            self.rows.append(self.row(torrent.name + '.mkv'))
            entries[torrent.hash] = self.entry(torrent, guard_paused=True, guard_pause_added_on=torrent.added_on,
                                                unresolved=[0], states={'0': 'UPLOAD_PENDING'})
        self.plugin.data['file_upload_guard'] = {'qb': entries}
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.assertEqual(self.qbc.torrents_files.call_count, 3)
        self.clock.sleep(60)
        self.plugin._get_free_space_gb.return_value = 0
        self.write_receipts(*(self.receipt(row) for row in self.rows))
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.assertEqual(self.qbc.torrents_files.call_count, 3)
        self.downloader.start_torrents.assert_not_called()

    def test_batch_guard_write_and_orm_query(self):
        self.plugin.save_data = Mock(wraps=self.plugin.save_data)
        for index in range(20):
            self.new(str(index), state='downloading')
        self.run_round()
        calls = [item for item in self.plugin.save_data.call_args_list if item.args[0] == 'file_upload_guard']
        self.assertEqual(len(calls), 1)
        model = self.modules['app.db.models.transferhistory'].TransferHistory
        model.__table__ = object()
        self.history.reset_mock()
        self.query.all.reset_mock()
        self.plugin._query_transfer_records(self.torrents['0'], [self.file('pack/video.mkv')])
        self.query.all.assert_called_once()
        self.history.get_by_src.assert_not_called()
        self.history.list_success_by_src.assert_not_called()
        self.history.list_by_hash.assert_not_called()


class SchedulingSafety(SchedulingReplay):
    def test_only_automatic_unstarted_duplicate_removed(self):
        self.new('keeper', name='Same', progress=1, state='stoppedUP')
        self.plugin._protected_hashes.add('keeper')
        self.new('auto', name='Same')
        self.new('manual', name='Same')
        self.new('partial', name='Same', downloaded=100)
        self.new('other', name='Same', files=[self.file('different.mkv')])
        self.new('active', name='Same', state='uploading', progress=1)
        self.new('pending', name='Same')
        self.plugin.data['partfile_pending'] = {'pending': dict(downloader='qb')}
        self.downloads.get_by_hash.side_effect = lambda key: Obj(
            download_hash=key, username='manual' if key == 'manual' else 'RSS')
        self.plugin._dedupe_torrents(self.downloader, self.snapshot())
        self.qbc.torrents_delete.assert_called_once_with(torrent_hashes='auto', delete_files=False)
        self.assertEqual(set(self.torrents), {'keeper', 'manual', 'partial', 'other', 'active', 'pending'})

    def test_no_bulk_file_reads_or_tag_only_deletion(self):
        for index in range(457):
            self.new(f'unique{index}')
        for index in range(14):
            for suffix in ('one', 'two'):
                self.new(f'{index}{suffix}', name=f'Group{index}')
        self.plugin._dedupe_torrents(self.downloader, self.snapshot())
        self.assertEqual(self.qbc.torrents_files.call_count, 20)
        self.qbc.torrents_delete.assert_not_called()
        self.plugin._dedupe_groups = 0
        self.downloads.get_by_hash.side_effect = lambda key: Obj(download_hash=key, username='RSS')
        self.plugin._dedupe_torrents(self.downloader, self.snapshot())
        self.assertGreater(self.qbc.torrents_delete.call_count, 0)

    def test_duplicate_with_private_temp_data_is_preserved(self):
        temporary = self.root / 'private'
        temporary.mkdir()
        (temporary / 'Same.mkv.!qB').touch()
        self.new('keeper', name='Same', progress=.5, state='downloading')
        self.new('auto', name='Same', temp_path=str(temporary))
        self.downloads.get_by_hash.return_value = Obj(download_hash='auto', username='RSS')
        self.plugin._dedupe_torrents(self.downloader, self.snapshot())
        self.qbc.torrents_delete.assert_not_called()

    def test_keeper_readded_between_group_and_delete(self):
        keeper = self.new('keeper', name='Same', progress=.5, state='downloading')
        self.new('auto', name='Same')
        self.downloads.get_by_hash.return_value = Obj(download_hash='auto', username='RSS')
        snapshot = self.snapshot()
        keeper.added_on += 1
        self.plugin._dedupe_torrents(self.downloader, snapshot)
        self.qbc.torrents_delete.assert_not_called()

    def test_deadline_preserves_running_unless_emergency(self):
        # 性能换位（运行中未超预算）：剩余不足 10 秒时跳过暂停和恢复
        self.sized('running', 2, state='downloading', dlspeed=1024 * 1024)
        self.sized('fast', 2, state='stoppedDL', dlspeed=0)
        self.plugin.data['threshold_paused'] = ['fast']
        self.plugin.data['threshold_paused_owners'] = {'qb': {'fast': self.torrents['fast'].added_on}}
        self.plugin.data['speed_ema'] = {'running': 1.0, 'fast': 20.0}
        self.budget(2)
        self.plugin._round_deadline = self.clock.time() + 9
        self.schedule()
        self.downloader.stop_torrents.assert_not_called()
        self.downloader.start_torrents.assert_not_called()
        # 容量保护（运行中超过预算）：即使非紧急低盘且不足 10 秒也必须暂停
        self.next_round()
        self.torrents['running'].amount_left = 4 * GIB
        self.torrents['running'].size = 4 * GIB
        self.files['running'][0].size = 4 * GIB
        self.plugin._round_deadline = self.clock.time() + 9
        self.schedule()
        self.downloader.stop_torrents.assert_called_once_with(ids=['running'])

    def test_protected_shell_keeper_never_deletes_downloading_duplicate(self):
        self.new('keeper', name='Same', progress=1, state='stoppedUP')
        self.plugin._protected_hashes.add('keeper')
        self.new('active', name='Same', progress=0.4, state='downloading', downloaded=400)
        self.plugin._dedupe_torrents(self.downloader, self.snapshot())
        self.qbc.torrents_delete.assert_not_called()
        self.assertIn('active', self.torrents)

    def test_verified_stalled_yields_during_cooling(self):
        stalled = self.sized('dead', 5, state='stalledDL', num_complete=0, num_seeds=0, time_active=600)
        for index in range(50):
            self.sized(str(index), 5)
        self.budget(5)
        self.plugin._confirmed_dead.add('dead')
        self.plugin.data['replacement_miss'] = {'dead': dict(ts=self.clock.time(), reason='SEARCH_ERROR')}
        self.plugin.data['threshold_switch'] = {'dead': dict(action='resume', ts=self.clock.time())}
        self.schedule()
        self.assertEqual(stalled.state, 'stoppedDL')
        self.qbc.torrents_delete.assert_not_called()

    def test_all_moved_backoff_flushed_on_exception(self):
        torrent = self.new('shell')
        def cleanup(downloader):
            self.plugin._defer_new(torrent, 'all_moved')
            raise RuntimeError('cleanup')
        self.plugin._clean_moved_shells = cleanup
        self.plugin._manage_download_threshold_core = Mock(return_value=False)
        with self.assertRaisesRegex(RuntimeError, 'cleanup'):
            self.schedule()
        self.next_round()
        self.assertTrue(self.plugin._deferred(torrent))
        torrent.added_on += 1
        self.assertFalse(self.plugin._deferred(torrent))

    def test_quick_all_moved_defers_and_partial_deadline_reported(self):
        self.plugin._enabled = self.plugin._enable_spool_guard = True
        self.plugin.data['backlog_drain_state'] = {'qb': True}
        self.sample(100)
        shell = self.new('shell')
        self.rows = [self.row('shell.mkv')]
        self.write_receipts(self.receipt(self.rows[0]))
        self.assertEqual(self.plugin.quick_refill(), 0)
        self.assertTrue(self.plugin._deferred(shell))
        self.assertEqual(self.plugin._backoff_entries()['shell']['reason'], 'all_moved')
        self.clock.sleep(60)
        self.new('other')
        self.downloader.start_torrents.side_effect = lambda ids: self.clock.sleep(9) or self.downloader.start(ids)
        self.assertEqual(self.plugin.quick_refill(), 1)
        self.assertIn('partial_deadline', str(self.log.info.call_args_list))

    def test_full_sample_after_slow_start_and_force(self):
        self.new('probe')
        self.mock_tracker(0)
        self.downloader.start_torrents.side_effect = lambda ids: self.clock.sleep(4) or self.downloader.start(ids)
        self.plugin._set_force_start = Mock(side_effect=lambda obj, hashes, enable: (
            self.clock.sleep(2) if enable else None) or True)
        begin = self.clock.time()
        self.light(deadline=begin + 45)
        self.assertEqual(self.clock.time() - begin, 18)
        self.assertEqual(self.plugin._poll_tracker_seeders.call_args.kwargs['deadline'], begin + 18)

    def test_insufficient_sample_budget_never_starts(self):
        self.new('probe')
        self.light(deadline=self.clock.time() + 11)
        self.downloader.start_torrents.assert_not_called()
        self.assertFalse(self.plugin._spool_reserved)
        self.assertFalse(self.plugin.data.get('probe_unknown_streaks'))

    def test_unknown_reason_and_session_backoff(self):
        torrent = self.new('probe', state='downloading', num_seeds=0)
        for elapsed, seeds, fallback, reason in ((1, 0, False, 'elapsed_short'), (12, None, False, 'tracker_none'),
                                                  (12, 0, True, 'fallback'), (12, 2, False, 'connected_zero_speed')):
            torrent.num_seeds = int(reason == 'connected_zero_speed')
            self.assertEqual(self.plugin._classify_probe_result(torrent, elapsed, seeds, fallback=fallback), 'unknown')
            self.assertEqual(self.plugin._probe_unknown_reason, reason)
        for delay in (600, 1800, 7200, 21600, 21600):
            self.plugin._probe_backoff(torrent, 'tracker_none')
            self.assertEqual(self.plugin._backoff_entries()['probe']['until'], self.clock.time() + delay)
            self.plugin._flush_backoff()
            self.plugin._save_schedule_entries('probe_unknown_streaks')
            self.next_round(delay)
        torrent.added_on += 1
        self.plugin._probe_backoff(torrent, 'fallback')
        self.assertEqual(self.plugin._schedule_entries('probe_unknown_streaks')['probe']['count'], 1)

    def test_sprint_does_not_inflate_soft_quota(self):
        self.plugin._fair_round = 1
        items = [('sprint', 10 * GIB, 1), ('fast', 6 * GIB, 5), ('slow', 4 * GIB, 2), ('large', 12 * GIB, 1)]
        plan = self.plugin._drain_select(items, 20 * GIB, {'sprint'}, {'slow'}, set(), {}, {}, [], set(),
                                         set(), sprint_weight=10 * GIB)
        self.assertEqual(plan['chosen'], {'sprint', 'fast'})

    def test_recent_pause_not_immediately_refilled(self):
        self.plugin._fair_round = 1
        items = [('hot', GIB, 20), ('other', GIB, 1)]
        switch = {'hot': dict(action='pause', ts=self.clock.time() - 152)}
        plan = self.plugin._drain_select(items, 2 * GIB, set(), set(), {'hot'}, {}, switch, [], set(), set(),
                                         hot={'hot'})
        self.assertEqual(plan['chosen'], {'other'})
        plan = self.plugin._drain_select(items[:1], 2 * GIB, set(), set(), {'hot'}, {}, switch, [], set(), set())
        self.assertEqual(plan['chosen'], {'hot'})

    def test_real_age_fairness_under_budget(self):
        for index in range(60):
            self.sized(str(index), 1, num_complete=60)
        self.sized('old', 1, added_on=self.clock.time() - 90000)
        self.sized('older', 1, added_on=self.clock.time() - 180000)
        self.sized('huge', 100, added_on=self.clock.time() - 250000)
        self.budget(2)
        self.schedule()
        self.assertEqual({key for key, item in self.torrents.items() if item.state == 'downloading'}, {'old', 'older'})
        self.assertEqual(self.plugin._spool_reserved, 2 * GIB)

    def test_exhausted_magnet_and_metadata_arrival(self):
        torrent = self.new('magnet', state='metaDL', files=[], size=0)
        self.plugin.data['metadata_wait'] = {'qb': {'magnet': dict(first=self.clock.time() - 86400,
            attempts=5, since=self.clock.time() - 1000, added_on=torrent.added_on)}}
        self.plugin._schedule_metadata(self.downloader, self.snapshot())
        entry = self.plugin.data['metadata_wait']['qb']['magnet']
        self.assertTrue(entry['exhausted'] and entry['paused'])
        self.assertEqual(entry['until'], self.clock.time() + 86400)
        self.next_round(3600)
        self.plugin._schedule_metadata(self.downloader, self.snapshot())
        self.downloader.start_torrents.assert_not_called()
        torrent.size = 1000
        self.files['magnet'] = [self.file('magnet.mkv')]
        self.next_round()
        self.plugin._schedule_metadata(self.downloader, self.snapshot())
        self.assertFalse(self.plugin.data['metadata_wait']['qb'])

    def test_prune_only_after_all_configured_snapshots(self):
        self.plugin._downloaders = ['qb', 'second']
        self.plugin._round_snapshots = {}
        self.plugin.data['speed_ema'] = {'first': 2, 'other': 3, 'orphan': 4}
        self.plugin.data['oversize_notified'] = ['other', 'orphan']
        self.plugin._prune_downloader_state('qb', [self.new('first')])
        self.assertIn('orphan', self.plugin.data['speed_ema'])
        self.plugin._prune_downloader_state('second', [self.new('other')])
        self.assertEqual(self.plugin.data['speed_ema'], {'first': 2, 'other': 3})
        self.assertEqual(self.plugin.data['oversize_notified'], ['other'])

    def test_finalize_phase_and_legacy_hint(self):
        self.sized('new', 1)
        self.assertIn('finalize', self.report()['phase_ms'])
        self.assertIn('动态预算和高积压额度', str(self.plugin.get_form()[0]))
