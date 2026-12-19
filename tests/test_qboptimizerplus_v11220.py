"""v1.12.20 半成品清理。真实临时文件、虚拟时钟和离线 qB / MoviePilot 回放。"""

import json
import logging
import math
import os
import sys
import threading
from copy import copy, deepcopy
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import GIB, MediaType, Meta, Obj, OptimizerCase


HOUR = 3600
MIB = 1024 ** 2


class ZombieCase(OptimizerCase):
    def setUp(self):
        super().setUp()
        self.p = self.plugin
        self.p._enable_zombie_partial_clean = True
        self.p._enable_download_threshold = True
        self.p._zombie_clean_stall_hours = 6
        self.p._min_disk_space_threshold = 50
        self.p._search_sites = [1]
        self.system = self.modules['app.core.config'].global_vars = Obj(is_system_stopped=False)
        self.module.StringUtils.is_chinese = lambda value: any('\u4e00' <= c <= '\u9fff' for c in value)
        self.sites = self.modules['app.helper.sites'].SitesHelper.return_value
        self.site = dict(id=1, name='离线站', domain='https://one.example/', language='zh',
                         enabled=True, authenticated=True)
        self.sites.get_indexers.return_value = [self.site]
        self.sites.check.return_value = (False, None)
        self.p._snapshot_site_stats = Mock(side_effect=self.stats)
        self.log_channel = logging.getLogger('moviepilot')
        self.old_level = self.log_channel.level
        self.log_channel.setLevel(logging.INFO)
        self.addCleanup(self.log_channel.setLevel, self.old_level)
        self.log_channel.addHandler(logging.NullHandler())
        self.addCleanup(self.log_channel.removeHandler, self.log_channel.handlers[-1])
        self.history_by_key = {}
        self.downloads.get_by_hash.side_effect = self.history_by_key.get

    def stats(self, domains):
        return {domain: (self.p._snapshot_site_stats.call_count, 0, 0) for domain in domains}

    def history_for(self, task):
        record = self.history_by_key[task.hash] = Obj(
            id=1, download_hash=task.hash.upper(), downloader='qb', tmdbid=42, doubanid=None,
            title='Knot', year=2021, date=task.added_on, type=self.media.type.value)
        return record

    def partial(self, key='old', *, count=1, size=100 * GIB, completed=512 * MIB, suffix='.!qB'):
        progress = completed / size
        files = [self.file(f'{key}/Knot.2021.{i}.mkv', size=size // count, progress=progress)
                 for i in range(count)]
        self.old = task = self.torrent(key, files=files, state='stoppedDL', added_on=self.clock.now - 100 * HOUR,
                                       size=size, downloaded=completed, completed=completed, dlspeed=0, num_seeds=0,
                                       progress=progress, time_active=6 * HOUR, amount_left=size - completed,
                                       last_activity=self.clock.now - 36 * HOUR)
        self.record = self.history_for(task)
        self.paths = []
        for file in files:
            path = self.root / (file.name + suffix)
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b'partial media')
            os.utime(path, (task.last_activity, task.last_activity))
            self.paths.append(path)
        self.p.data.setdefault('threshold_paused', []).append(key)
        self.p.data.setdefault('threshold_paused_owners', {'qb': {}})['qb'][key] = task.added_on
        for table, values in (('slow_backlog_state', dict(confirmed_slow=True)),
                              ('speed_ema_meta', dict(active_ema=.05, ts=self.clock.now))):
            self.p.data.setdefault(table, {'qb': {}})['qb'][key] = dict(added_on=task.added_on, **values)
        self.p._ownership_torrents = list(self.torrents.values())
        self.observe()
        return task

    def observe(self, elapsed=0):
        self.clock.sleep(elapsed)
        self.p._get_torrent_files(self.downloader, self.old.hash, force_refresh=True)
        self.p._upload_blocked(self.downloader, self.old, refresh=True)
        self.p._update_zombie_stall_state(self.downloader, list(self.torrents.values()))

    @property
    def baseline(self):
        return self.p.data['zombie_stall_state']['qb'][self.old.hash]

    @property
    def ready_files(self):
        return self.p._files_cache[self.old.hash][1]

    def mature(self, **kwargs):
        self.partial(**kwargs)
        self.observe(3 * HOUR)
        self.observe(3 * HOUR)
        self.assertEqual(self.baseline['observations'], 3)
        self.assertTrue(self.p._zombie_ready(self.old, self.baseline, self.ready_files))

    def evidence(self):
        return dict(source='zombie', evidence_version=2, downloader='qb', added_on=self.old.added_on,
                    ts=self.clock.now, identity_verified=True, search_succeeded=True, search_verified_for_zombie=True,
                    reason='NO_CANDIDATE', media_id=self.p._media_fingerprint(self.media),
                    file_identity=self.baseline['file_identity'], stall_sig=self.p._zombie_stall_sig(self.baseline),
                    history_stamp=list(self.p._zombie_history_stamp(self.record)), zombie_baseline=deepcopy(self.baseline))

    def authorize(self, evidence, **kwargs):
        return self.p._zombie_empty_drop_authorized(
            self.old, evidence, files=self.ready_files, media=self.media,
            history_stamp=self.p._zombie_history_stamp(self.record),
            stall_sig=self.p._zombie_stall_sig(self.baseline), **kwargs)

    def drop(self, **kwargs):
        args = dict(zombie_drop=True, drop_evidence=self.evidence(), zombie_baseline=deepcopy(self.baseline))
        return self.p._delete_torrent(self.downloader, self.old, [], '测试', **(args | kwargs))

    def new_task(self, *, count=1, **kwargs):
        names = [self.file(f'new/Knot.2021.{i}.mkv', 8 * GIB // count) for i in range(count)]
        self.new = self.torrent('new', 'Knot.2021.2160p', files=names, size=8 * GIB, added_on=self.clock.now,
                                amount_left=8 * GIB, **kwargs)
        self.entry = dict(source='zombie', downloader='qb', old_added_on=self.old.added_on,
                          old_save_path=self.old.save_path, old_tops=[self.old.hash], new_hash='new',
                          new_added_on=self.new.added_on, candidate_size=8 * GIB, candidate_tmdbid=42,
                          candidate_hashes=['new'], submitted_at=self.clock.now, attempt_v2=True, attempt_recorded=True,
                          media_id=self.p._media_fingerprint(self.media), history_stamp=list(self.p._zombie_history_stamp(self.record)),
                          zombie_baseline=deepcopy(self.baseline))
        self.p.save_data('replacement_pending', {self.old.hash: self.entry})
        return self.new

    def replace_old(self):
        return self.p._delete_torrent(self.downloader, self.old, [], '测试', replacement=self.entry)

    def preflight(self):
        known, files = self.p._files_ready_known(self.downloader, 'new', force_refresh=True, bypass_gone=True)
        self.assertTrue(known)
        return self.p._zombie_new_startable_preflight(
            self.downloader, self.old, self.new, files, list(self.torrents.values()), self.entry, math.inf)

    def partial_queue(self):
        return self.p._clean_zombie_torrents(self.downloader, [self.old], 'qb', collect=True)

    def search_old(self):
        return self.p._replace_torrent(self.downloader, self.old, list(self.torrents.values()), '停滞', '测试',
                                      drop_if_missing=True, source='zombie')

    def receipt_page(self, rows, name='离线站'):
        if rows:
            self.log_channel.info(f'indexer - {name} 搜索完成，耗时 0.1 秒，返回数据：{len(rows)}')
        else:
            self.log_channel.warning(f'log.py - {name} 未搜索到数据，耗时 1 秒')
        return rows

    def pages(self, *pages):
        data = iter(pages)
        self.search.search_torrents.side_effect = lambda **kw: self.receipt_page(next(data), kw['site']['name'])

    def persisted_intent(self):
        return self.p.data.get('zombie_delete_intent', {}).get('qb', {}).get(self.old.hash)

    def reconcile_intents(self, elapsed=0):
        self.advance(elapsed)
        self.p._load_zombie_intent_protection('qb')
        self.p._reconcile_zombie_delete_intents(self.downloader, 'qb', list(self.torrents.values()))


class ConfigurationTests(ZombieCase):
    def test_manifest_and_warning_form_use_defaults(self):
        form, defaults = self.p.get_form()
        rendered = json.dumps(form, ensure_ascii=False)
        for key, value in self.p.ZOMBIE_DEFAULTS.items():
            self.assertEqual(defaults[key], value)
            self.assertIn(key, rendered)
        self.assertFalse(defaults['enable_zombie_partial_clean'])
        self.assertIn('永久删除已下载的半成品数据', rendered)
        self.assertIn('启用自动重新下载', rendered)
        self.assertIn('warning', rendered)
        self.assertGreaterEqual(tuple(int(x) for x in self.p.plugin_version.split('.')), (1, 12, 20))

    def test_strict_boolean_inputs(self):
        for value in ('TRUE', ' Yes ', 'on', '1', 1, True):
            self.assertIs(self.p._parse_bool_config(value, False), True)
        for value in (' false ', '0', 'OFF', 'No', '', 0, False):
            self.assertIs(self.p._parse_bool_config(value, True), False)
        for value in ('nil', 2, -1, 1., object(), None):
            self.assertIs(self.p._parse_bool_config(value, False), False)
            self.assertIs(self.p._parse_bool_config(value, True), True)

    def test_invalid_numbers_default_and_clamp(self):
        for raw in (False, True, 'NaN', 'Inf', '-Infinity', None, [], 'abc', '5__0', '1_2', math.nan, math.inf):
            self.assertEqual(self.p._parse_float_config(raw, 72., 24., 720.), 72.)
            self.assertEqual(self.p._parse_int_config(raw, 50, 5, 80), 50)
        self.p.init_plugin(dict(enable_zombie_partial_clean='false', zombie_clean_age_hours=-1,
                                zombie_clean_stall_hours=999, zombie_clean_max_progress=0,
                                zombie_clean_max_ema_mbps='0.55', zombie_clean_max_per_round=100,
                                zombie_clean_min_active_minutes=0))
        self.assertFalse(self.p._zombie_clean_active())
        self.assertEqual([getattr(self.p, '_' + k) for k in self.p.ZOMBIE_DEFAULTS],
                         [False, 24, 720, 5, .50, 15, 10])

    def test_onlyonce_preserves_percent_on_reinitialization(self):
        cfg = dict(onlyonce=True, downloaders=['qb'], enable_zombie_partial_clean='yes', zombie_clean_max_progress='55')
        self.p.init_plugin(cfg)
        saved = self.p.update_config.call_args.args[0]
        self.assertEqual(saved['zombie_clean_max_progress'], 55)
        self.p.init_plugin(saved)
        self.assertTrue(self.p._zombie_clean_active())
        self.assertEqual(self.p._zombie_clean_max_progress, 55)
        self.assertEqual(self.p._zombie_clean_max_progress_ratio, .55)

    def test_either_switch_false_disables_delete(self):
        self.mature()
        for flag in ('enable_auto_redownload', 'enable_zombie_partial_clean'):
            for raw in (False, 'false', 'off', 0):
                cfg = dict(enable_zombie_partial_clean=True, enable_auto_redownload=True)
                cfg[flag] = raw
                self.p.init_plugin(cfg)
                self.p._current_downloader = 'qb'
                self.assertFalse(self.p._zombie_clean_active())
                self.assertEqual(self.drop(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()

    def test_disabled_snapshot_cost_and_cursor(self):
        self.p._enable_zombie_partial_clean = False
        self.p._enable_timeout_clean = True
        with patch.object(self.p, 'get_data', wraps=self.p.get_data) as reads:
            self.p._update_zombie_stall_state(self.downloader, [])
            self.p._run_replacement_queues(self.downloader, [], [], [])
            reads.assert_not_called()
            self.p._build_scan_snapshot(math.inf)
            self.assertEqual([call.args[0] for call in reads.call_args_list],
                             [*self.p.SCAN_TABLES, 'sunk_resident_cache'])
        self.p.data['replacement_queue_turn'] = {'qb': 'zombie'}
        self.p._scan_replacements(self.downloader, [], 'qb')
        self.assertEqual(self.p._queue_first, 'zero')
        self.assertEqual(self.p.data['replacement_queue_turn']['qb'], 'timeout')


class AuthorizationTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature()

    def test_512_mib_of_100_gib_zombie_miss_never_authorizes_zero(self):
        miss = self.evidence()
        self.assertLess(self.old.progress, self.p.DEAD_DROP_MAX_PROGRESS)
        self.assertEqual(self.p.DEAD_DROP_MAX_PROGRESS, .01)
        self.assertTrue(self.authorize(miss))
        self.assertTrue(self.p._droppable_dead(self.old, strict_live=True))
        self.p._record_miss('old', 'NO_CANDIDATE', True, True, self.old.added_on, evidence=miss)
        for enabled in (True, False):
            self.p._enable_zombie_partial_clean = enabled
            self.assertFalse(self.p._verified_empty_search(self.old))
            self.assertFalse(self.p._drop_prechecked(self.old, miss))
            self.assertFalse(self.p._verified_empty_drop_authorized(self.old, miss, files=self.ready_files, media=self.media))
            self.assertFalse(self.replace(self.old)[0])
        self.qbc.torrents_delete.assert_not_called()

    def test_zero_and_legacy_misses_never_authorize_partial(self):
        for attrs in (dict(source='zero'), dict(source=None), dict(evidence_version=1), dict(evidence_version=True),
                      dict(evidence_version=2.), dict(reason='SEARCH_ERROR'), dict(cleared=True),
                      dict(search_verified_for_zombie=1), dict(identity_verified=1), dict(search_succeeded=1)):
            self.assertFalse(self.authorize(self.evidence() | attrs))
        with patch.object(self.p, '_verified_empty_search', return_value=True):
            self.assertFalse(self.p._drop_prechecked(self.old, self.evidence()))
            self.assertFalse(self.p._verified_empty_drop_authorized(
                self.old, self.evidence(), files=self.ready_files, media=self.media))

    def test_full_binding_and_expiry(self):
        miss = self.evidence()
        for field in ('file_identity', 'stall_sig', 'downloader', 'added_on', 'media_id', 'history_stamp'):
            self.assertFalse(self.authorize(miss | {field: 'changed'}), field)
        for ts in (self.clock.now + 1, self.old.added_on - 1, self.clock.now - self.p.REPLACEMENT_RETRY_SECONDS):
            self.assertFalse(self.authorize(miss | dict(ts=ts)))

    def test_episode_pairs_must_be_nonempty_exact_and_typed(self):
        self.media.type = MediaType.TV
        miss = self.evidence() | dict(episode_pairs=[[1, 2]])
        self.assertTrue(self.authorize(miss, remaining_pairs={(1, 2)}))
        for pairs in ([], [[1, 3]], [[True, 2]], [[1, 2], [2, 3]]):
            self.assertFalse(self.authorize(miss | dict(episode_pairs=pairs), remaining_pairs={(1, 2)}))
        self.assertFalse(self.authorize(miss, remaining_pairs=set()))

    def test_history_clock_300_seconds_and_readd(self):
        for delta in (-301, -300, 0, 300, 301):
            self.record.date = self.old.added_on + delta
            self.assertEqual(bool(self.p._zombie_original_identity(self.old)), abs(delta) <= 300)
        self.record.date = 'malformed'
        self.assertIsNone(self.p._zombie_original_identity(self.old))

    def test_both_history_ids_and_hash_downloader_bound(self):
        self.record.doubanid = 'db1'
        self.assertIsNone(self.p._zombie_original_identity(self.old))
        self.media.douban_id = 'db1'
        self.assertTrue(self.p._zombie_original_identity(self.old))
        for field, value in (('downloader', 'other'), ('download_hash', 'other'), ('tmdbid', 99)):
            with patch.object(self.record, field, value):
                self.assertIsNone(self.p._zombie_original_identity(self.old))
        self.record.tmdbid = self.record.doubanid = None
        self.assertIsNone(self.p._zombie_original_identity(self.old))

    def test_real_and_persisted_guard_independently_required(self):
        evidence = self.p._evidence_cache['old']
        for field in ('blocked', 'side_blocked', 'backlog', 'media', 'moved'):
            with patch.dict(evidence, {field: False if field == 'media' else True}):
                self.assertFalse(self.p._zombie_guard_clean(self.old))
        self.p._evidence_cache.clear()
        self.assertFalse(self.p._zombie_guard_clean(self.old))
        self.p._evidence_cache['old'] = evidence
        guard = self.p.data['file_upload_guard']['qb']['old']
        for key in ('skipped', 'unresolved', 'receipt_errors', 'guard_paused', 'guard_pause_pending', 'added_on'):
            with patch.dict(guard, {key: True}):
                self.assertFalse(self.p._zombie_guard_clean(self.old))
        self.assertTrue(self.p._zombie_guard_clean(self.old))

    def test_read_only_upload_evidence_never_stops_sends_or_writes(self):
        self.old.state = 'downloading'
        self.paths[0].rename(self.root / 'gone')
        with patch.object(self.p, 'save_data', side_effect=AssertionError('unexpected write')):
            self.assertTrue(self.p._upload_blocked(self.downloader, self.old, files=self.ready_files, read_only=True))
        self.downloader.stop_torrents.assert_not_called()
        self.p._send.assert_not_called()


class SearchReceiptTests(ZombieCase):
    def query_site(self, keyword='Knot', deadline=math.inf):
        return self.p._zombie_query_site_page(self.search, self.site, keyword, self.media.type, 0, deadline)

    def search_pages(self, audit):
        return self.p._zombie_search_candidates(Meta('Knot'), self.media, 'Knot', math.inf, audit)

    def test_effective_sites_use_system_default_and_enabled_intersection(self):
        config = ModuleType('app.db.systemconfig_oper')
        config.SystemConfigOper = Mock()
        config.SystemConfigOper.return_value.get.return_value = [1, 2, 3]
        self.modules['app.schemas.types'].SystemConfigKey = Obj(IndexerSites='indexers')
        self.sites.get_indexers.return_value = [
            self.site, dict(self.site, id=2, enabled=False), dict(self.site, id=3, authenticated=False),
            dict(self.site, id=4, domain='two.example')]
        with patch.dict(sys.modules, {config.__name__: config}):
            self.p._search_sites = []
            self.assertEqual(self.p._zombie_effective_search_sites(), [self.site])
            self.p._search_sites = ['4']
            self.assertEqual(self.p._zombie_effective_search_sites()[0]['id'], 4)
            config.SystemConfigOper.return_value.get.assert_called_once_with('indexers')

    def test_malformed_domain_or_no_sites_denies_search(self):
        for domain in (None, 'bad', '//', 'ftp://one.test', 'https://bad host', 'x.test:70000', 'x..test',
                       'broken-.test', 'test.-broken', 'x.test:'):
            self.sites.get_indexers.return_value = [self.site, dict(self.site, domain=domain)]
            self.assertEqual(self.p._zombie_effective_search_sites(), [])
        self.sites.get_indexers.return_value = []
        audit = {}
        self.assertEqual(self.search_pages(audit), 'SEARCH_ERROR')
        self.assertTrue(audit['incomplete'])
        self.search.search_torrents.assert_not_called()

    def test_stats_absent_record_and_database_failure(self):
        model = ModuleType('app.db.models.sitestatistic')
        model.SiteStatistic = Mock()
        with patch.dict(sys.modules, {model.__name__: model}):
            snapshot = type(self.p)._snapshot_site_stats
            self.assertEqual(snapshot(['one.example']), {'one.example': (0, 0, None)})
            self.rows.append(Obj(domain='one.example', success=5, fail=2, lst_state=0))
            self.assertEqual(snapshot(['one.example'])['one.example'], (5, 2, 0))
            self.query.all.side_effect = RuntimeError
            self.assertIsNone(snapshot(['one.example']))

    def test_language_route_and_empty_page_termination(self):
        self.media.title = '中文名'
        self.media.en_title = 'Knot'
        self.p._search_sites.append(2)
        self.sites.get_indexers.return_value.append(dict(self.site, language='en', id=2, name='EN', domain='en.test'))
        raw = self.candidate().torrent_info
        self.pages([raw], [], [raw], [raw], [])
        audit = {}
        results = self.search_pages(audit)
        self.assertEqual([x.torrent_info for x in results], [raw] * 3)
        calls = [(call.kwargs['keyword'], call.kwargs['page']) for call in self.search.search_torrents.call_args_list]
        self.assertEqual(calls, [('中文名', 0), ('中文名', 1), ('Knot', 0), ('Knot', 1), ('Knot', 2)])
        self.assertEqual(audit['finished_sites'], 2)
        self.assertEqual(audit['raw_candidates'], 3)
        self.assertFalse(audit['incomplete'] or audit['truncated'])

    def test_english_site_requires_non_chinese_alias(self):
        self.site['language'] = 'en'
        self.media.original_title = '中文'
        audit = {}
        self.assertEqual(self.search_pages(audit), 'SEARCH_ERROR')
        self.assertTrue(audit['incomplete'])
        self.assertEqual(self.query_site('中文')['status'], 'ERROR')
        self.search.search_torrents.assert_not_called()
        self.media.imdb_id = 'tt123'
        self.pages([])
        self.assertEqual(self.search_pages({}), [])
        self.assertEqual(self.search.search_torrents.call_args.kwargs['keyword'], self.media.imdb_id)

    def test_no_receipt_or_wrong_site_or_wrong_count(self):
        for fn in (lambda **kw: [], lambda **kw: self.receipt_page([], '另一个离线站'),
                   lambda **kw: self.receipt_page([1, 2])[:1],
                   lambda **kw: self.log_channel.warning('离线站 未搜索到数据') or [],
                   lambda **kw: self.log_channel.info('indexer - 离线站 搜索完成，返回数据：0') or []):
            self.search.search_torrents.side_effect = fn
            self.assertIn(self.query_site()['status'], ('UNVERIFIED', 'ERROR'))

    def test_other_thread_cannot_supply_receipt_or_poison_success(self):
        def emit_elsewhere(good):
            callback = self.receipt_page if good else self.log_channel.error
            worker = threading.Thread(target=callback, args=([] if good else '搜索出错',))
            worker.start()
            worker.join()
            return [] if good else self.receipt_page([])
        self.search.search_torrents.side_effect = lambda **kw: emit_elsewhere(True)
        self.assertEqual(self.query_site()['status'], 'UNVERIFIED')
        self.search.search_torrents.side_effect = lambda **kw: emit_elsewhere(False)
        self.assertEqual(self.query_site()['status'], 'OK')
        self.assertFalse(self.log_channel.filters)

    def test_error_or_rate_limit_even_with_valid_receipt(self):
        for level, message in ((logging.ERROR, 'exception'), (logging.WARNING, '站点流控'),
                               (logging.WARNING, '离线站 不支持中文搜索'), (logging.WARNING, '搜索出错')):
            def query(**kwargs):
                self.log_channel.log(level, message)
                return self.receipt_page([])
            self.search.search_torrents.side_effect = query
            self.assertEqual(self.query_site()['status'], 'ERROR')

    def test_single_page_failure_permanently_blocks_audit(self):
        def query(page, **kwargs):
            if page == 1:
                raise RuntimeError('page failed')
            return self.receipt_page([self.candidate(seeders=0).torrent_info])
        self.search.search_torrents.side_effect = query
        audit = {}
        self.assertEqual(self.search_pages(audit), 'SEARCH_ERROR')
        self.assertEqual(self.search.search_torrents.call_count, 2)
        self.assertEqual(audit['raw_candidates'], 1)
        self.assertTrue(audit['incomplete'])
        self.assertEqual(self.p._zombie_search_verdict({'known': True}, self.media, audit, 'NO_CANDIDATE'), 'SEARCH_ERROR')
        self.assertFalse(self.log_channel.filters)

    def test_before_after_stats_must_show_unambiguous_success(self):
        self.search.search_torrents.side_effect = lambda **kw: self.receipt_page([])
        for after in ((4, 0, 0), (6, 1, 0), (5, 0, 1), None):
            self.p._snapshot_site_stats.side_effect = [
                {'one.example': (4, 0, 0)}, {'one.example': after} if after else None]
            self.assertEqual(self.query_site()['status'], 'UNVERIFIED')

    def test_stop_lock_deadline_stats_and_flow_control_prevent_request(self):
        self.system.is_system_stopped = True
        self.assertEqual(self.query_site()['status'], 'ERROR')
        self.system.is_system_stopped = False
        with self.module._SEARCH_LOCK:
            self.assertTrue(self.query_site()['busy'])
        self.assertEqual(self.query_site(deadline=self.clock.now)['status'], 'TIMEOUT')
        self.sites.check.return_value = (True, '限流')
        self.assertEqual(self.query_site()['status'], 'ERROR')
        self.sites.check.return_value = (False, None)
        self.p._snapshot_site_stats.side_effect = [None]
        self.assertEqual(self.query_site()['status'], 'UNVERIFIED')
        self.search.search_torrents.assert_not_called()

    def test_truncated_result_is_not_empty_verification(self):
        self.pages(*[[self.candidate(seeders=0).torrent_info]] * 3)
        audit = {}
        self.search_pages(audit)
        self.assertTrue(audit['truncated'])
        self.assertEqual(audit['finished_sites'], 0)
        self.assertEqual(self.p._zombie_search_verdict({'known': True}, self.media, audit, 'NO_CANDIDATE'), 'SEARCH_TIMEOUT')

    def test_all_sites_return_zero_rows_keeps_partial(self):
        self.mature()
        self.pages([])
        ok, failure = self.search_old()
        self.assertFalse(ok)
        self.assertEqual(failure['reason'], 'SEARCH_EMPTY_UNVERIFIED')
        self.assertFalse(self.p._get_replacement_miss('old').get('search_verified_for_zombie'))
        self.qbc.torrents_delete.assert_not_called()


class SelectionAuditTests(ZombieCase):
    def select(self, *rows, **updates):
        self.audit = dict.fromkeys(self.p.ZOMBIE_SEARCH_BLOCKERS, False)
        self.audit.update(raw_candidates=len(rows), system_stopped=False, incomplete=False, truncated=False,
                          site_count=1, finished_sites=1)
        self.original = dict(hash='old', known=True, name='Knot.2021.1080p', size=1000, original_media=self.media)
        self.original.update(updates)
        return self.p._select_best_torrent(list(rows), self.original, Meta(self.original['name']), zombie_audit=self.audit)

    def verdict(self, reason='NO_CANDIDATE'):
        return self.p._zombie_search_verdict(self.original, self.media, self.audit, reason)

    def test_numeric_strictness(self):
        for value in (False, True, -.2, -1, 1.2, math.nan, math.inf, '1.1', '-2', ' 10', '１２', '2e2', None):
            self.assertIsNone(self.p._strict_nonneg_int(value))
            for key in ('size', 'seeders'):
                self.assertEqual(self.select(self.candidate(**{key: value})), (None, 'SEARCH_ERROR'))
                self.assertTrue(self.audit['had_malformed'])
        self.assertEqual(self.p._strict_nonneg_int('42'), 42)
        self.assertEqual(self.p._strict_nonneg_int(0), 0)

    def test_multiple_sources_conflicting_hashes_are_malformed(self):
        for updates in (dict(hash='old', infohash='other'), dict(info_hash='old', enclosure='magnet:?xt=urn:btih:NEW')):
            self.assertEqual(self.select(self.candidate(**updates)), (None, 'SEARCH_ERROR'))
            self.assertTrue(self.audit['had_malformed'])
        self.assertEqual(self.select(self.candidate(hash='OLD', info_hash='old')), (None, 'NO_CANDIDATE'))
        self.assertEqual(self.verdict(), 'NO_CANDIDATE')
        self.assertIs(self.original['search_verified_for_zombie'], True)

    def test_ambiguous_same_title_and_historical_title(self):
        for title in ('Knot.2021.1080p', 'old release'):
            for h in ('', 'new'):
                self.select(self.candidate(title, hash=h), previous_replacements=['Old Release'])
                self.assertTrue(self.audit['had_ambiguous_same'])
                self.assertEqual(self.verdict(), 'CANDIDATE_UNVERIFIED')

    def test_size_filter_accumulates_even_with_other_deterministic_exclusions(self):
        self.select(self.candidate('Knot.2021.720p', size=50), self.candidate(seeders=0),
                    self.candidate('Knot.BDMV'), self.candidate(hash='OLD'))
        self.assertTrue(self.audit['had_size_filtered'])
        self.assertEqual(self.verdict(), 'SIZE_FILTERED')

    def test_budget_conflict_and_error_precedence_both_orders(self):
        self.p._ownership_torrents = [self.torrent('exists')]
        budget = self.candidate(size=5000)
        conflict = self.candidate(hash='exists')
        bad = self.candidate(seeders=False)
        for candidates in ((bad, conflict, budget), (budget, conflict, bad)):
            self.assertEqual(self.select(*candidates, available_bytes=2000), (None, 'SEARCH_ERROR'))
            self.assertTrue(all(self.audit[k] for k in ('had_malformed', 'had_conflict', 'had_budget_filtered')))
        self.assertEqual(self.select(conflict, budget, available_bytes=2000), (None, 'CONFLICT_EXISTING'))
        self.assertEqual(self.select(budget, available_bytes=2000), (None, '下载预算不足'))

    def test_top_five_identity_failures_never_authorize_drop(self):
        self.recognize.return_value = None
        candidates = [self.candidate(seeders=n) for n in range(4, 11)]
        _, reason = self.select(*candidates)
        self.assertEqual(self.recognize.call_count, 5)
        self.assertTrue(self.audit['had_identity_unconfirmed'])
        self.assertEqual(self.verdict(reason), 'CANDIDATE_UNVERIFIED')

    def test_partial_season_or_episode_and_multi_season_superset_are_ambiguous(self):
        self.media.type = MediaType.TV
        for candidate, season in (('S01', 1), ('E03', 1), ('S01.S02', 2), ('S01.S02.Complete', 2), ('1080p', 1)):
            with self.subTest(candidate=candidate):
                self.select(self.candidate('Knot.' + candidate), name=f'Knot.S0{season}.E03', episode_pairs=[[season, 3]])
                self.assertTrue(self.audit['had_unparsed_season'])
                self.assertEqual(self.verdict(), 'CANDIDATE_UNVERIFIED')

    def test_multiseason_flattening_is_ambiguous(self):
        self.media.type = MediaType.TV
        self.select(self.candidate('Knot.S01.S02.E01.E02'), name='Knot.S01.S02', episode_pairs=[[1, 1], [2, 2]])
        self.assertTrue(self.audit['had_unparsed_season'])

    def test_explicitly_missing_season_or_episode_is_deterministic(self):
        self.media.type = MediaType.TV
        for candidate in ('Knot.S02.E01', 'Knot.S01.E02'):
            self.assertEqual(self.select(self.candidate(candidate), name='Knot.S01.E01', episode_pairs=[[1, 1]]),
                             (None, 'NO_CANDIDATE'))
            self.assertFalse(self.audit['had_unparsed_season'])
            self.assertEqual(self.verdict(), 'NO_CANDIDATE')

    def test_all_seven_flags_and_unknown_files_block_authorization(self):
        self.select(self.candidate(seeders=0))
        self.assertEqual(len(self.p.ZOMBIE_SEARCH_BLOCKERS), 7)
        for field in (*self.p.ZOMBIE_SEARCH_BLOCKERS, 'system_stopped', 'incomplete', 'truncated'):
            with patch.dict(self.audit, {field: True}):
                self.assertNotEqual(self.verdict(), 'NO_CANDIDATE')
        self.original['known'] = False
        self.assertEqual(self.verdict(), 'CANDIDATE_UNVERIFIED')
        self.original['known'] = True
        self.media.type = MediaType.TV
        self.assertEqual(self.verdict(), 'CANDIDATE_UNVERIFIED')
        self.assertNotIn('search_verified_for_zombie', self.original)


class StallObservationTests(ZombieCase):
    def test_minimum_three_distinct_observations_and_six_hours(self):
        self.partial()
        self.assertEqual(self.partial_queue(), [])
        with patch.object(self.p, 'save_data', wraps=self.p.save_data) as writes:
            self.p._update_zombie_stall_state(self.downloader, [self.old])
            writes.assert_not_called()
        self.observe(3 * HOUR)
        self.assertEqual(self.partial_queue(), [])
        self.observe(3 * HOUR - 1)
        self.assertEqual(self.partial_queue(), [])
        self.observe(1)
        self.assertEqual(self.partial_queue()[0][0], self.old)
        self.assertEqual(self.p._zombie_metrics['candidate_resident_bytes'], self.paths[0].stat().st_size)
        self.baseline['observations'] = 2
        self.assertEqual(self.partial_queue(), [])

    def test_eight_hour_max_gap_prevents_offline_time_from_counting(self):
        self.p._zombie_clean_stall_hours = 24
        self.partial()
        for _ in range(3):
            self.observe(8 * HOUR)
        self.assertTrue(self.partial_queue())
        self.p._record_zombie_plugin_resume(self.old)
        self.observe(30 * HOUR)
        self.assert_reset()
        self.assertFalse(self.partial_queue())

    def assert_reset(self):
        self.assertEqual(self.baseline['stall_since'], self.clock.now)
        self.assertEqual(self.baseline['observations'], 1)
        self.assertIsNone(self.baseline['plugin_rotation'])

    def test_clock_rollback_missing_last_or_gap_over_half_stall_resets(self):
        self.partial()
        self.observe(60)
        self.observe(-1)
        self.assert_reset()
        self.observe(3 * HOUR + 1)
        self.assert_reset()
        for last in (None, 0, math.inf, 'bad'):
            self.baseline['last_observed_ts'] = last
            self.observe(60)
            self.assert_reset()

    def test_resume_rotation_preserves_stall_then_closes_without_switch_format_change(self):
        self.partial()
        start = self.baseline['stall_since']
        self.assertTrue(self.p._try_start(self.downloader, self.old, 100 * GIB, False, 130 * GIB, None,
                                          {'old'}, False, math.inf))
        rotation = dict(active=True, started_at=start, added_on=self.old.added_on, ended_at=None)
        self.assertEqual(self.baseline['plugin_rotation'], rotation)
        self.old.state = 'stalledDL'
        self.old.time_active += 60
        self.observe(60)
        self.assertEqual(self.baseline['stall_since'], start)
        self.assertFalse(self.baseline['managed_paused'])
        self.old.state = 'stoppedDL'
        self.observe(60)
        self.assertEqual(self.baseline['stall_since'], start)
        self.assertEqual(self.baseline['plugin_rotation'], dict(rotation, active=False, ended_at=self.clock.now))
        self.assertTrue(self.p._promote_probe(self.downloader, self.old, 100 * GIB, {'old'}))
        self.assertEqual(self.p.data['threshold_switch']['old'], dict(ts=self.clock.now, action='resume'))

    def test_manual_resume_after_rotation_recheck_and_forced_download_reset(self):
        self.partial()
        for state in ('downloading', 'checkingDL', 'forcedDL', 'checkingResumeData'):
            self.old.state = 'stoppedDL'
            self.observe(60)
            if state != 'downloading':
                self.p._record_zombie_plugin_resume(self.old)
            self.old.state = state
            self.observe(60)
            self.assert_reset()

    def test_lost_ownership_then_pending_does_not_erase_baseline(self):
        self.mature()
        self.new_task()
        self.observe(60)
        self.assertEqual(self.baseline['observations'], 4)
        self.p.data['threshold_paused_owners']['qb'].pop('old')
        self.observe(60)
        self.assert_reset()
        self.assertFalse(self.baseline['managed_paused'])

    def test_single_byte_counter_or_activity_progress_change_resets(self):
        self.partial()
        for field, delta in (('downloaded', 1), ('completed', 1), ('amount_left', -1), ('size', 1),
                             ('progress', .0000001), ('last_activity', 1), ('time_active', 1)):
            self.observe(60)
            setattr(self.old, field, getattr(self.old, field) + delta)
            self.observe(60)
            self.assert_reset()

    def test_file_progress_refresh_and_local_mtime_inode_change(self):
        self.partial()
        self.files['old'][0].progress += 1e-7
        self.clock.sleep(60)
        self.p._update_zombie_stall_state(self.downloader, [self.old])
        self.assert_reset()
        path = self.paths[0]
        self.observe(60)
        stamp = path.stat().st_mtime_ns + 1
        os.utime(path, ns=(stamp, stamp))
        self.observe(60)
        self.assert_reset()
        self.observe(60)
        path.rename(path.with_suffix('.backup'))
        path.write_bytes(b'partial media')
        os.utime(path, ns=(stamp, stamp))
        self.observe(60)
        self.assert_reset()

    def test_probe_guard_spool_and_rebuild_interrupt_rotations(self):
        self.partial()
        for table, entry in (('probe_speed_meta', {}), ('probe_paused', {}), ('probe_pause_pending', {}),
                             ('spool_paused', {}), ('file_upload_guard', dict(guard_paused=True)),
                             ('file_upload_guard', dict(guard_pause_pending=True)), ('partfile_pending', {})):
            with self.subTest(table=table):
                self.observe(60)
                self.p._record_zombie_plugin_resume(self.old)
                record = {'old': dict(entry, added_on=self.old.added_on, ts=self.clock.now, downloader='qb')}
                data = record if table == 'partfile_pending' else {'qb': record}
                with patch.dict(self.p.data, {table: data}):
                    self.clock.sleep(10)
                    self.p._update_zombie_stall_state(self.downloader, [self.old])
                    self.assert_reset()

    def test_future_or_recent_activity_and_missing_ema_block_scan(self):
        self.mature()
        for stamp in (0, None, self.clock.now - 60, self.clock.now + 1):
            with patch.object(self.old, 'last_activity', stamp), patch.dict(self.baseline, last_activity=stamp):
                self.assertFalse(self.partial_queue())
        for speed in (None, .101, -1, math.inf):
            with patch.dict(self.p.data['speed_ema_meta']['qb']['old'], active_ema=speed):
                self.assertFalse(self.partial_queue())
        self.p.data['slow_backlog_state']['qb']['old']['confirmed_slow'] = False
        self.assertFalse(self.partial_queue())

    def test_ready_cached_miss_needs_identical_persisted_stall_baseline(self):
        self.mature()
        miss = self.evidence()
        self.p._record_miss('old', 'NO_CANDIDATE', True, True, self.old.added_on, evidence=miss, source='zombie')
        self.assertTrue(self.partial_queue())
        self.baseline['stall_since'] -= 1
        self.assertFalse(self.partial_queue())
        self.assertFalse(self.search_old()[0])
        self.qbc.torrents_delete.assert_not_called()

    def test_distinct_downloaders_with_same_hash_are_independent(self):
        self.partial()
        before = deepcopy(self.baseline)
        self.p._current_downloader = 'second'
        self.p._update_zombie_stall_state(self.downloader, [self.old])
        self.assertEqual(self.baseline, before)
        self.assertFalse(self.p.data['zombie_stall_state']['second']['old']['managed_paused'])
        self.p._prune_downloader_state('second', [])
        self.assertEqual(self.p.data['zombie_stall_state']['second'], {})
        self.assertEqual(self.baseline, before)


class LocalPayloadTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature()
        self.path = self.paths[0]

    def local(self, **kwargs):
        return self.p._zombie_local_files_check(self.old, self.ready_files, **kwargs)

    def test_dual_payload_names_and_allocated_blocks(self):
        local = self.local()
        status = self.path.stat()
        self.assertEqual(local['payload_files'], [(str(self.path.with_suffix('')), str(self.path))])
        self.assertEqual(local['allocated_bytes'], status.st_blocks * 512 or status.st_size)
        self.assertEqual(local['resident_bytes'], status.st_size)
        self.assertEqual(local['local_files_sig'], self.baseline['local_files_sig'])

    def test_symlink_in_any_root_or_payload_is_rejected(self):
        link = self.root / 'alias'
        link.symlink_to(self.root, target_is_directory=True)
        for owner, field in ((self.old, 'save_path'), (self.old, 'download_path'), (self.old, 'temp_path'),
                             (self.p, '_temp_path')):
            with patch.object(owner, field, str(link), create=True), self.assertRaisesRegex(ValueError, 'symlink'):
                self.local()
        moved = self.path.rename(self.root / 'moved')
        self.path.symlink_to(moved)
        with self.assertRaises((ValueError, OSError)):
            self.local()
        self.assertEqual(self.drop(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()

    def test_hardlink_to_outside_torrent_is_rejected(self):
        os.link(self.path, self.root / 'linked')
        with self.assertRaisesRegex(ValueError, 'zombie_hardlink'):
            self.local()
        self.assertEqual(self.drop(), 'ABORTED')
        self.assertEqual(self.p._zombie_deletes_this_run, 0)
        self.qbc.torrents_delete.assert_not_called()

    def test_duplicate_normalized_names_traversal_and_absolute_paths(self):
        first = self.ready_files[0]
        for name in (first.name, first.name + '.!qB', first.name.replace('/', '/./'), first.name.replace('/', '//'),
                     'a/../b.mkv', '/root.mkv', 'a\x00b.mkv', './a.mkv', '.'):
            other = Obj(**(vars(first) | dict(index=1, name=name)))
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.p._zombie_local_files_check(self.old, [first, other])

    def test_future_or_too_recent_mtime_and_signature_mismatch(self):
        for offset in (1, -1):
            stamp = self.clock.now + offset
            os.utime(self.path, (stamp, stamp))
            with self.assertRaises(ValueError):
                self.local(require_stall_seconds=6 * HOUR)
        with self.assertRaises(ValueError):
            self.local(expected_sig=self.baseline['local_files_sig'])

    def test_nonregular_empty_missing_and_oversize_payload(self):
        with patch.object(self.ready_files[0], 'size', 1), self.assertRaises((OSError, ValueError)):
            self.local()
        self.path.write_bytes(b'')
        with self.assertRaises(ValueError):
            self.local()
        self.path.rename(self.root / 'empty')
        with self.assertRaises(ValueError):
            self.local()
        self.path.mkdir()
        with self.assertRaises((OSError, ValueError)):
            self.local()

    def test_unknown_progress_completed_media_or_unselected_old_denies_both_modes(self):
        for field, val in (('priority', 0), ('progress', 1), ('progress', '0.005')):
            with patch.object(self.files['old'][0], field, val):
                self.assertEqual(self.drop(), 'ABORTED')
        self.new_task()
        with patch.object(self.files['old'][0], 'priority', 0):
            self.assertEqual(self.replace_old(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()


class NewTaskPreflightTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature()

    def test_same_round_readded_third_task_conflict_even_if_cached_gone(self):
        self.new_task()
        third = self.torrent('other', files=[self.file('new/other.mkv')])
        self.p._removed_hashes.add(third.hash)
        self.p._external_gone_hashes.add(third.hash)
        self.p._occupied_cache[third.hash] = {'stale'}
        self.assertIsNone(self.preflight())
        self.assertEqual(self.replace_old(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()

    def test_strict_occupancy_has_no_cache_or_store_side_effects(self):
        self.new_task()
        third = self.torrent('third', files=[self.file('different/movie.mkv')])
        self.p._external_gone_hashes.add('third')
        self.p._started_paths.update([str(self.root / 'started')])
        before = deepcopy(self.p._files_cache)
        with patch.object(self.p, 'get_data', side_effect=AssertionError('DB read')), \
                patch.object(self.p, 'save_data', side_effect=AssertionError('DB write')):
            occupied = self.p._zombie_strict_occupied_paths(self.downloader, list(self.torrents.values()),
                                                            exclude_old_session=('old', self.old.added_on))
        self.assertIn(str(self.root / 'different'), occupied)
        self.assertIn(str(self.root / 'started'), occupied)
        self.assertNotIn(str(self.root / 'old'), occupied)
        self.assertIn(third.hash, self.p._external_gone_hashes)
        self.assertEqual(self.p._files_cache, before)
        self.assertFalse(self.p._occupied_cache)

    def test_anonymous_started_paths_and_unknown_neighbors_fail_closed(self):
        self.new_task()
        self.assertTrue(self.preflight())
        self.torrent('other', files=[], state='metaDL')
        self.assertIsNone(self.preflight())
        self.files['other'] = [self.file('separate/file.mkv')]
        self.p._started_paths.update([str(self.root / 'new')])
        self.assertIsNone(self.preflight())

    def test_paused_new_requires_fresh_takeover_proof(self):
        self.new_task(state='stoppedDL')
        self.p._qb_add_stopped = True
        self.p._mp_sources['new'] = True
        self.assertIsNone(self.preflight())
        self.assertEqual(self.replace_old(), 'ABORTED')
        self.new.tags = 'MoviePilot'
        self.assertEqual(self.preflight()['mp_proof'], 'tag')
        self.new.tags = ''
        history = self.history_for(self.new)
        self.assertEqual(self.preflight()['mp_proof'], 'history')
        history.date -= 301
        self.assertIsNone(self.preflight())
        self.p.data['threshold_paused'].append('new')
        self.p.data['threshold_paused_owners']['qb']['new'] = self.new.added_on
        self.assertEqual(self.preflight()['mp_proof'], 'threshold')
        self.p._enable_download_threshold = False
        self.assertIsNone(self.preflight())

    def test_preflight_readonly_guard_and_completed_new(self):
        self.new_task()
        self.p._receipts_cache = {'stale': True}
        with patch.object(self.p, 'save_data', side_effect=AssertionError('DB write')):
            proof = self.preflight()
            self.assertEqual(proof['actual_remaining'], 8 * GIB)
            self.assertEqual(proof['selected_indexes'], {0})
            self.assertIsNone(self.p._receipts_cache)
            self.files['new'][0].progress = 1
            self.assertIsNone(self.preflight())
            self.files['new'][0].progress = 0
            for field in ('guard_paused', 'guard_pause_pending', 'receipt_errors', 'unresolved', 'skipped'):
                self.p.data['file_upload_guard']['qb']['new'] = dict(added_on=self.new.added_on, **{field: [1]})
                self.assertIsNone(self.preflight())
        self.downloader.stop_torrents.assert_not_called()
        self.p._send.assert_not_called()

    def prepare_budget(self, headroom=12):
        self.new_task()
        self.p._enable_spool_guard = True
        margin = self.p._spool_max_write_mbps * self.p._spool_schedule_seconds / 1024
        self.sample(1000 * self.p._spool_stop_ratio - headroom - margin)
        self.p._spool_reserved = 8 * GIB
        self.p._pending_spool_reserved[('old', 'new')] = 8 * GIB
        self.p._start_reservations['new'] = (self.new.added_on, 8 * GIB)

    def test_preclamp_spool_12_gib_excludes_only_own_8_gib_reservation(self):
        self.prepare_budget()
        with patch.object(self.p, 'save_data', side_effect=AssertionError('unexpected backpressure write')):
            self.assertEqual(self.preflight()['actual_remaining'], 8 * GIB)
            self.p._spool_reserved += 5 * GIB
            self.assertIsNone(self.preflight())
        self.assertNotIn('spool_backpressure_state', self.p.data)

    def test_preclamp_spool_shortfall_not_restored_by_reservation(self):
        self.prepare_budget(3)
        self.assertIsNone(self.preflight())
        self.assertEqual(self.replace_old(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()

    def test_preclamp_disk_3_gib_cannot_fund_8_gib_no_credit_for_old(self):
        self.prepare_budget()
        self.p._get_free_space_gb.return_value = 53
        self.assertIsNone(self.preflight())
        self.assertEqual(self.replace_old(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()
        self.p._get_free_space_gb.return_value = 58
        self.assertTrue(self.preflight())
        self.p._start_reservations['different'] = (self.clock.now, GIB)
        self.assertIsNone(self.preflight())

    def test_preflight_denies_stale_session_and_protected_new(self):
        self.new_task()
        self.p._protected_hashes.add('new')
        self.assertIsNone(self.preflight())
        self.p._protected_hashes.clear()
        self.entry['new_added_on'] -= 1
        self.assertIsNone(self.preflight())

    def test_only_exact_current_pending_can_be_exempt(self):
        self.new_task()
        self.assertTrue(self.p._zombie_pending_clear(self.old, self.entry))
        self.assertFalse(self.p._zombie_pending_clear(self.old, None))
        for field in ('old_added_on', 'new_added_on', 'submitted_at', 'new_hash', 'downloader'):
            self.assertFalse(self.p._zombie_pending_clear(self.old, dict(self.entry, **{field: 'wrong'})))
        for table, data in (('partfile_pending', {'old': dict(downloader='qb')}),
                            ('replacement_blocked', {'qb': {'NEW': dict(added_on=self.new.added_on)}}),
                            ('replacement_pending', {'old': self.entry, 'third': dict(self.entry)})):
            with patch.dict(self.p.data, {table: data}):
                self.assertFalse(self.p._zombie_pending_clear(self.old, self.entry))
                self.assertEqual(self.replace_old(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()

    def test_normal_submission_and_binding_through_replacement_entrypoint(self):
        self.pages([self.candidate(hash='new', size=8 * GIB).torrent_info], [])

        def submit(**kwargs):
            self.torrent('new', 'Knot.2021.2160p', files=[self.file('new/Knot.2021.mkv', 8 * GIB)],
                         size=8 * GIB, added_on=self.clock.now, amount_left=8 * GIB)
            return 'new'

        self.submit.side_effect = submit
        self.assertEqual(self.search_old(), (True, None))
        self.assertEqual(self.p._pending_spool_reserved, {('old', 'new'): 8 * GIB})
        self.assertFalse(self.p.data['replacement_pending'])
        self.assertIn('new', self.torrents)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')


class DeleteSequenceTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature(count=2)

    def after_prepared(self, callback):
        save = self.p.save_data

        def wrapped(table, data):
            save(table, data)
            if table == 'zombie_delete_intent' and (self.persisted_intent() or {}).get('state') == 'prepared':
                callback()

        self.p.save_data = Mock(side_effect=wrapped)

    def assert_revoked(self, result):
        self.assertEqual(result, 'ABORTED')
        self.assertIsNone(self.persisted_intent())
        self.assertEqual(self.p._zombie_deletes_this_run, 0)
        self.qbc.torrents_delete.assert_not_called()

    def test_incompatible_delete_modes(self):
        for options in (dict(verified_drop=True), dict(replacement={'source': 'zero'}), dict(record_only=True),
                        dict(duplicate_of=self.old), dict(require_unstarted_moved=True)):
            self.assert_revoked(self.drop(**options))

    def test_any_failed_files_check_aborts_never_downgrades(self):
        self.new_task()
        for checks in ([False], [True, False]):
            with patch.object(self.p, '_can_delete_files', side_effect=checks):
                self.assert_revoked(self.replace_old())
        self.p.data['replacement_pending'] = {}
        for checks in ([False], [True, False]):
            with patch.object(self.p, '_can_delete_files', side_effect=checks):
                self.assert_revoked(self.drop())

    def test_intent_save_failure_or_readback_mismatch_aborts(self):
        for failure in (Mock(return_value=False), Mock(side_effect=RuntimeError), Mock(return_value=None)):
            with patch.object(self.p, 'save_data', failure):
                self.assert_revoked(self.drop())
                self.assertEqual(failure.call_args.args[0], 'zombie_delete_intent')
            self.p._protected_hashes.clear()

    def test_equal_size_new_priority_swap_after_prepare(self):
        self.new_task(count=2)
        a, b = self.files['new']
        a.priority = 0
        changed = []

        def swap():
            changed.append(True)
            a.priority, b.priority = b.priority, a.priority

        self.after_prepared(swap)
        self.assert_revoked(self.replace_old())
        self.assertTrue(changed)
        self.assertEqual((a.priority, b.priority), (1, 0))

    def test_equal_size_old_selection_changed_after_prepare(self):
        a, b = self.files['old']

        def deselect():
            a.priority, b.priority = 0, 1

        self.after_prepared(deselect)
        self.assert_revoked(self.drop())
        self.assertEqual(a.priority, 0)

    def test_file_progress_changed_after_prepare(self):
        self.after_prepared(lambda: setattr(self.files['old'][0], 'progress', .2))
        self.assert_revoked(self.drop())
        self.assertEqual(self.files['old'][0].progress, .2)

    def test_payload_changed_during_intent_save(self):
        self.after_prepared(lambda: self.paths[0].write_bytes(b'changed'))
        self.assert_revoked(self.drop())
        self.assertEqual(self.paths[0].read_bytes(), b'changed')

    def test_history_changed_after_prepared(self):
        self.after_prepared(lambda: setattr(self.record, 'id', 123))
        self.assert_revoked(self.drop())
        self.assertEqual(self.record.id, 123)

    def test_new_history_proof_changed_after_prepared(self):
        self.p._qb_add_stopped = True
        record = self.history_for(self.new_task(state='pausedDL'))
        self.after_prepared(lambda: setattr(record, 'id', 55))
        self.assert_revoked(self.replace_old())
        self.assertEqual(record.id, 55)

    def test_deadline_after_prepared_revokes_intent(self):
        self.after_prepared(lambda: self.clock.sleep(5))
        self.assert_revoked(self.drop(deadline=self.clock.now + 4))

    def test_no_external_calls_between_final_snapshot_and_delete(self):
        self.new_task()
        calls = []

        def track(name, fn):
            def logged(*args, **kwargs):
                calls.append(name)
                return fn(*args, **kwargs)
            return logged

        self.qbc.torrents_info.side_effect = track('info', self.info)
        self.qbc.torrents_delete.side_effect = track('delete', self.delete_session)
        self.qbc.torrents_files.side_effect = track('files', self.qbc.torrents_files.side_effect)
        self.downloads.get_by_hash.side_effect = track('history', self.history_by_key.get)
        self.p.get_data = track('read', self.p.get_data)
        self.p.save_data = track('write', self.p.save_data)
        self.p._get_free_space_gb = track('free', self.p._get_free_space_gb)
        for level in ('debug', 'info', 'warning', 'error'):
            getattr(self.log, level).side_effect = track('log', lambda *args, **kwargs: None)
        with patch('os.stat', track('stat', os.stat)), patch('os.lstat', track('lstat', os.lstat)), \
                patch('os.path.realpath', track('realpath', os.path.realpath)), \
                patch('builtins.open', track('open', open)):
            result = self.replace_old()
        self.assertEqual(result, 'REMOVED')
        self.assertEqual(calls[calls.index('delete') - 1], 'info')
        self.assertEqual(calls[calls.index('delete') + 1], 'info')
        self.assertEqual(calls.count('delete'), 1)
        self.assertEqual(self.p._zombie_deletes_this_run, 1)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')

    def test_final_snapshot_rejects_new_disappeared_moved_or_readded_neighbor(self):
        other = self.torrent('other', files=[self.file('third/other.mkv')])
        original = deepcopy(other)
        for mutate in (lambda: self.torrent('extra'), lambda: self.torrents.pop('other'),
                       lambda: setattr(other, 'save_path', str(self.root / 'changed')),
                       lambda: setattr(other, 'added_on', other.added_on - 1),
                       lambda: setattr(other, 'state', 'checkingDL')):
            self.torrents.pop('extra', None)
            self.torrents['other'] = other
            vars(other).update(vars(original))
            self.after_prepared(mutate)
            self.assert_revoked(self.drop())
            del self.p.save_data

    def test_final_snapshot_quota_or_config_change_blocks_delete(self):
        self.after_prepared(lambda: setattr(self.p, '_enable_zombie_partial_clean', False))
        self.assert_revoked(self.drop())
        self.assertFalse(self.p._enable_zombie_partial_clean)

    def test_active_neighbor_progress_restarts_full_preparation(self):
        other = self.torrent('other', files=[self.file('third/other.mkv')])
        seen = []

        def advance_once():
            if not seen:
                other.downloaded += 1
            seen.append(True)

        self.after_prepared(advance_once)
        with patch.object(self.p, '_can_delete_files', wraps=self.p._can_delete_files) as verify:
            self.assertEqual(self.drop(), 'REMOVED')
            self.assertEqual(verify.call_count, 4)
        self.assertEqual(len(seen), 2)
        self.assertEqual(self.p._zombie_deletes_this_run, 1)

    def test_active_new_progress_may_retry_then_delete(self):
        self.new_task()
        attempts = []

        def advance_once():
            if not attempts:
                payload = self.root / (self.files['new'][0].name + '.!qB')
                payload.parent.mkdir()
                payload.write_bytes(b'x')
                self.new.completed = self.new.downloaded = 1
                self.new.amount_left -= 1
                self.files['new'][0].progress = self.new.progress = 1 / self.new.size
            attempts.append(True)

        self.after_prepared(advance_once)
        self.assertEqual(self.replace_old(), 'REMOVED')
        self.assertEqual(len(attempts), 2)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')

    def test_continuous_progress_retries_at_most_twice(self):
        others = [self.torrent(f'other{i}', files=[self.file(f'third{i}/movie.mkv')]) for i in range(3)]
        step = [0]

        def advance_new():
            idx = min(step[0], len(others) - 1)
            others[idx].downloaded += 1
            step[0] += 1

        self.after_prepared(advance_new)
        self.assert_revoked(self.drop())
        self.assertEqual([t.downloaded for t in others], [1, 1, 1])

    def test_more_than_thirty_moving_neighbors_rejected(self):
        third = [self.torrent(str(i), files=[self.file(f'neighbor{i}/movie.mkv')]) for i in range(31)]

        def update():
            for task in third:
                task.downloaded += 1

        self.after_prepared(update)
        self.assert_revoked(self.drop())


class IntentRecoveryTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature()

    def save_authorization(self):
        self.assertTrue(self.p._record_miss('old', 'NO_CANDIDATE', True, True, self.old.added_on,
                                           source='zombie', evidence=self.evidence()))

    def delete_with_payload(self, **kwargs):
        self.delete_session(**kwargs)
        self.paths[0].unlink()

    def test_fresh_search_drops_before_writing_miss(self):
        self.pages([self.candidate(seeders=0).torrent_info], [])
        self.qbc.torrents_delete.side_effect = self.delete_with_payload
        with patch.object(self.p, '_record_miss', wraps=self.p._record_miss) as miss:
            self.assertEqual(self.search_old(), (True, None))
            miss.assert_not_called()
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 1)
        self.assertEqual(self.p._zombie_metrics['reclaimed_confirmed'], 1)
        self.assertGreater(self.p._zombie_metrics['reclaimed_bytes_confirmed'], 0)
        self.assertIsNone(self.persisted_intent())
        self.assertIn('old', self.p._removed_hashes)

    def test_aborted_direct_drop_reuses_only_matching_cached_authorization(self):
        self.pages([self.candidate(seeders=0).torrent_info], [])
        with patch.object(self.p, '_can_delete_files', return_value=False):
            self.assertFalse(self.search_old()[0])
        miss = self.p._get_replacement_miss('old')
        self.assertEqual(miss['zombie_baseline'], self.baseline)
        self.assertTrue(self.authorize(miss))
        self.assertEqual(self.p._replacement_cooling_hashes([self.old]), {'old'})
        self.assertEqual(len(self.partial_queue()), 1)
        self.assertEqual(self.search_old(), (True, None))
        self.assertEqual(self.search.search_torrents.call_count, 2)
        self.assertFalse(self.p._get_replacement_miss('old'))

    def test_ambiguous_post_delete_added_on_never_counts_as_removal(self):
        original = self.old.added_on
        self.p._zombie_clean_max_per_round = 10
        for invalid in (0, -1, None, self.clock.now + 3600, original, False, str(original), math.nan, math.inf):
            with self.subTest(invalid=invalid):
                self.p.data['zombie_delete_intent'] = {}
                self.p._zombie_intents.clear()
                self.p._protected_hashes.clear()
                self.old.added_on = original
                self.qbc.torrents_delete.side_effect = lambda **kwargs: setattr(self.old, 'added_on', invalid)
                self.assertEqual(self.drop(), 'DELETE_UNCERTAIN')
                self.assertEqual(self.persisted_intent()['state'], 'uncertain')
                self.assertEqual(self.persisted_intent()['added_on'], original)
                self.assertIn('old', self.p._protected_hashes)
                self.assertIn('old', self.p._pending_hashes())
        self.assertEqual(self.qbc.torrents_delete.call_count, 9)
        self.assertEqual(self.p._zombie_deletes_this_run, 9)
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 0)
        self.assertNotIn('old', self.p._removed_hashes)

    def test_missing_post_stamp_is_uncertain(self):
        self.qbc.torrents_delete.side_effect = lambda **kw: delattr(self.old, 'added_on')
        self.assertEqual(self.drop(), 'DELETE_UNCERTAIN')
        self.assertEqual(self.persisted_intent()['state'], 'uncertain')

    def test_delete_and_post_read_exception_spends_one_shared_slot(self):
        self.p._zombie_clean_max_per_round = 1
        observed = []

        def fail(**kwargs):
            observed.append(self.p._zombie_deletes_this_run)
            self.qbc.torrents_info.side_effect = OSError
            raise TimeoutError

        self.save_authorization()
        self.qbc.torrents_delete.side_effect = fail
        self.assertEqual(self.drop(), 'DELETE_UNCERTAIN')
        self.assertEqual(observed, [1])
        self.assertFalse(self.p._get_replacement_miss('old'))
        self.assertEqual(self.persisted_intent()['state'], 'uncertain')
        self.qbc.torrents_info.side_effect = self.info
        self.p._current_downloader = 'qb2'
        self.p._reset_run_state()
        self.p._load_zombie_intent_protection('qb2')
        self.assertNotIn('old', self.p._protected_hashes)
        with patch.object(self.p, '_deletion_snapshot') as snapshot:
            self.assertEqual(self.drop(), 'ABORTED')
            snapshot.assert_not_called()
        self.assertEqual(self.qbc.torrents_delete.call_count, 1)

    def test_uncertain_search_keeps_intent_and_writes_no_retryable_miss(self):
        self.qbc.torrents_delete.side_effect = TimeoutError
        self.pages([self.candidate(seeders=0).torrent_info], [])
        with patch.object(self.p, '_record_miss', wraps=self.p._record_miss) as miss:
            ok, failure = self.search_old()
            self.assertFalse(ok)
            self.assertEqual(failure['reason'], 'DELETE_UNCERTAIN')
            miss.assert_not_called()
        self.assertFalse(self.p._get_replacement_miss('old'))
        self.assertIn('old', self.p._pending_hashes())
        self.assertEqual(self.search_old(), (False, None))
        self.assertEqual(self.qbc.torrents_delete.call_count, 1)

    def test_uncertain_replacement_keeps_pending_and_old_authorization_revoked(self):
        self.new_task()
        self.save_authorization()
        self.qbc.torrents_delete.side_effect = lambda **kw: None
        result = self.p._reconcile_replacement_pending(self.downloader, 'qb', only_zombie=True)
        self.assertEqual(result['old']['reason'], 'DELETE_UNCERTAIN')
        self.assertFalse(self.p._get_replacement_miss('old'))
        self.reconcile_intents(899)
        result = self.p._reconcile_replacement_pending(self.downloader, 'qb', only_zombie=True)
        self.assertEqual(result['old']['reason'], 'DELETE_UNCERTAIN')
        self.assertIn('old', self.p.data['replacement_pending'])
        self.assertEqual(self.qbc.torrents_delete.call_count, 1)

    def test_prepared_crash_recovery_keeps_manifest_899s_and_closes_at_900s(self):
        self.qbc.torrents_delete.side_effect = SystemExit
        self.save_authorization()
        with self.assertRaises(SystemExit):
            self.drop()
        prepared = self.persisted_intent()
        self.assertEqual(prepared['state'], 'prepared')
        self.assertEqual(prepared['miss_ts'], self.clock.now)
        self.assertEqual(prepared['file_identity'], self.baseline['file_identity'])
        self.assertEqual(prepared['local_files_sig'], self.baseline['local_files_sig'])
        self.assertGreater(prepared['allocated_bytes'], 0)
        self.assertEqual(prepared['resident_bytes'], self.paths[0].stat().st_size)
        self.p._enable_zombie_partial_clean = False
        self.reconcile_intents(60)
        self.assertFalse(self.p._get_replacement_miss('old'))
        self.assertEqual(self.persisted_intent(), dict(prepared, state='uncertain'))
        self.reconcile_intents(839)
        self.assertEqual(self.persisted_intent()['payload_files'], prepared['payload_files'])
        self.reconcile_intents(1)
        self.assertIsNone(self.persisted_intent())
        self.assertIn('old', self.p._protected_hashes)
        self.assertNotIn('old', self.p._removed_hashes)
        self.assertEqual(self.qbc.torrents_delete.call_count, 1)

    def test_delayed_async_removal_keeps_dual_payload_paths_until_reclaimed(self):
        self.qbc.torrents_delete.side_effect = lambda **kw: None
        self.assertEqual(self.drop(), 'DELETE_UNCERTAIN')
        intent = self.persisted_intent()
        final, temporary = map(Path, intent['payload_files'][0])
        self.assertEqual(temporary, self.paths[0])
        self.assertEqual(str(temporary), str(final) + '.!qB')
        self.reconcile_intents(899)
        self.torrents.pop('old')
        self.reconcile_intents(30)
        self.assertEqual(self.persisted_intent()['state'], 'reclaim_pending')
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 1)
        self.assertEqual(self.p._zombie_metrics['reclaim_pending_bytes'], intent['allocated_bytes'])
        self.assertTrue(temporary.exists())
        temporary.rename(final)
        self.reconcile_intents(1000)
        self.assertEqual(self.persisted_intent()['state'], 'reclaim_pending')
        self.assertTrue(final.exists())
        self.assertEqual(self.p._zombie_metrics['reclaimed_confirmed'], 0)
        final.unlink()
        self.reconcile_intents(30)
        self.assertIsNone(self.persisted_intent())
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 1)
        self.assertEqual(self.p._zombie_metrics['reclaimed_confirmed'], 1)
        self.assertEqual(self.p._zombie_metrics['reclaimed_bytes_confirmed'], intent['allocated_bytes'])
        self.assertEqual(self.qbc.torrents_delete.call_count, 1)

    def test_readded_valid_session_preserves_owners_and_misses_avoids_reused_path(self):
        def readd(**kw):
            self.old.added_on = self.clock.now
            self.p.data['threshold_paused_owners']['qb']['old'] = self.old.added_on
            self.p.data['slow_backlog_state']['qb']['old'] = dict(added_on=self.old.added_on)
            self.p._record_miss('old', 'SEARCH_TIMEOUT', added_on=self.old.added_on)

        self.qbc.torrents_delete.side_effect = readd
        self.assertEqual(self.drop(), 'REMOVED')
        self.assertNotIn('old', self.p._removed_hashes)
        self.assertIn('old', self.p._protected_hashes)
        self.assertEqual(self.p._get_replacement_miss('old')['added_on'], self.clock.now)
        self.assertEqual(self.p._threshold_owners()['old'], self.clock.now)
        self.assertEqual(self.p.data['slow_backlog_state']['qb']['old']['added_on'], self.clock.now)
        self.assertEqual(self.persisted_intent()['state'], 'reclaim_pending')
        self.assertTrue(self.paths[0].exists())

    def test_reclaim_pending_survives_later_qb_failure_without_double_counting(self):
        self.assertEqual(self.drop(), 'REMOVED')
        saved = deepcopy(self.persisted_intent())
        self.qbc.torrents_info.side_effect = OSError
        self.reconcile_intents(905)
        self.assertEqual(self.persisted_intent(), saved)
        self.assertIn('old', self.p._protected_hashes)
        self.qbc.torrents_info.side_effect = self.info
        self.paths[0].unlink()
        self.reconcile_intents(30)
        self.assertIsNone(self.persisted_intent())
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 1)
        self.assertEqual(self.p._zombie_metrics['reclaimed_confirmed'], 1)

    def test_persistent_residue_does_not_starve_later_reconciliation(self):
        self.assertEqual(self.drop(), 'REMOVED')
        rows = self.p.data['zombie_delete_intent']['qb']
        for i in range(6):
            key = f'residue{i}'
            rows[key] = dict(rows['old'], hash=key)
        final_path = str(self.root / 'gone.mkv')
        rows['gone'] = dict(rows['old'], hash='gone', payload_files=[[final_path, final_path + '.!qB']])
        rows['pending'] = dict(rows['old'], hash='pending', state='uncertain', issued_at=self.clock.now - 901)
        self.torrent('pending', added_on=self.old.added_on)
        self.reconcile_intents(1)
        self.assertEqual(len(self.p.data['zombie_delete_intent']['qb']), 7)
        self.assertNotIn('gone', self.p.data['zombie_delete_intent']['qb'])
        self.assertNotIn('pending', self.p.data['zombie_delete_intent']['qb'])
        self.assertIn('pending', self.p._protected_hashes)
        self.assertEqual(self.p._zombie_metrics['reclaimed_confirmed'], 1)

    def test_cleanup_scoped_to_old_session_in_storage_and_both_caches(self):
        self.save_authorization()
        data = self.p.data
        data['threshold_paused_owners']['other'] = {'old': self.old.added_on}
        for key in ('zombie_stall_state', 'slow_backlog_state', 'replacement_miss_scoped', 'speed_ema_meta'):
            data[key]['other'] = deepcopy(data[key]['qb'])
        data['replacement_miss']['old'] = dict(self.evidence(), downloader='other')
        data['metadata_wait'] = {'qb': {'old': dict(added_on=self.clock.now)}}
        self.p._schedule_tables = deepcopy(data)
        self.p._scan_snapshot = deepcopy(data)
        self.p._scan_snapshot['_zombie_stall_state'] = deepcopy(data['zombie_stall_state'])
        self.p._scan_snapshot['_slow_backlog_state'] = deepcopy(data['slow_backlog_state'])
        self.assertTrue(self.p._cleanup_removed_session_state(self.old))
        for tables in (data, self.p._schedule_tables, self.p._scan_snapshot):
            for key in ('zombie_stall_state', 'slow_backlog_state', 'replacement_miss_scoped',
                        'speed_ema_meta', 'threshold_paused_owners'):
                self.assertNotIn('old', tables[key]['qb'])
                self.assertIn('old', tables[key]['other'])
            self.assertIn('old', tables['threshold_paused'])
            self.assertEqual(tables['replacement_miss']['old']['downloader'], 'other')
            self.assertEqual(tables['metadata_wait']['qb']['old']['added_on'], self.clock.now)
        self.assertFalse(self.p._scan_snapshot['_zombie_stall_state']['qb'])
        self.assertFalse(self.p._scan_snapshot['_slow_backlog_state']['qb'])

    def test_single_table_save_failure_is_repaired_next_round(self):
        save = self.p.save_data

        def fail_one(table, value):
            if table == 'slow_backlog_state':
                raise OSError('store unavailable')
            return save(table, value)

        self.qbc.torrents_delete.side_effect = self.delete_with_payload
        with patch.object(self.p, 'save_data', side_effect=fail_one):
            self.assertEqual(self.drop(), 'REMOVED')
        self.assertIn('old', self.p.data['slow_backlog_state']['qb'])
        self.assertNotIn('old', self.p.data['speed_ema_meta']['qb'])
        self.assertNotIn('old', self.p.data['zombie_stall_state']['qb'])
        self.assertTrue(self.persisted_intent()['reclaimed'])
        self.reconcile_intents(60)
        self.assertNotIn('old', self.p.data['slow_backlog_state']['qb'])
        self.assertIsNone(self.persisted_intent())
        self.assertEqual(self.p._zombie_metrics['reclaimed_confirmed'], 1)

    def test_quick_refill_loads_protection_even_when_feature_off(self):
        self.p._enabled = True
        self.p._enable_zombie_partial_clean = False
        self.p.data['backlog_drain_state'] = {'qb': True}
        states = ('prepared', 'deleting', 'uncertain', 'reclaim_pending')
        self.p.data['zombie_delete_intent'] = {'qb': {state: dict(state=state) for state in states}}
        seen = []

        def check(*args):
            seen.append((self.p._protected_hashes.copy(), self.p._pending_hashes()))
            return 'none'

        with patch.object(self.p, '_quick_refill_locked', side_effect=check):
            self.assertEqual(self.p.quick_refill(), 0)
        self.assertEqual(seen, [(set(states), set(states[:-1]))])

    def test_main_round_reconciles_before_pruning_while_feature_off(self):
        self.qbc.torrents_delete.side_effect = lambda **kw: None
        self.assertEqual(self.drop(), 'DELETE_UNCERTAIN')
        self.p._enable_zombie_partial_clean = False
        self.torrents.pop('old')
        self.paths[0].unlink()
        calls = []
        prune = self.p._prune_downloader_state

        def check(*args):
            calls.append(('old' in self.p._protected_hashes, self.persisted_intent()))
            return prune(*args)

        with patch.object(self.p, '_prune_downloader_state', side_effect=check):
            self.p._run_optimization()
        self.assertEqual(calls, [(True, None)])
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 1)
        self.assertEqual(self.p._zombie_metrics['reclaimed_confirmed'], 1)


class PendingReconciliationTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature()
        self.new_task()

    def reconcile(self):
        return self.p._reconcile_replacement_pending(self.downloader, 'qb', only_zombie=True)['old']

    def test_early_pass_skips_zombie_late_pass_independently_refreshes_guard(self):
        self.advance(60)
        self.p._receipts_cache = {'stale': True}
        self.p._evidence_cache['old'] = dict(blocked=True)
        self.p._files_cache['old'] = ('UNKNOWN', [])
        self.qbc.torrents_files.reset_mock()
        self.qbc.torrents_info.reset_mock()
        self.assertFalse(self.p._reconcile_replacement_pending(self.downloader, 'qb', skip_zombie=True))
        self.assertTrue(self.p._has_pending_zombie)
        self.qbc.torrents_info.assert_not_called()
        upload = self.p._upload_blocked
        seen = []

        def check(downloader, task, **kwargs):
            seen.append((task.hash, self.p._receipts_cache, kwargs))
            return upload(downloader, task, **kwargs)

        with patch.object(self.p, '_upload_blocked', side_effect=check):
            self.assertEqual(self.reconcile()['status'], 'replaced')
        self.assertEqual(seen[0][:2], ('old', None))
        self.assertTrue(seen[0][2]['files'])
        self.assertIs(seen[0][2]['refresh'], True)
        self.assertIs(seen[0][2]['read_only'], True)
        self.assertEqual(self.qbc.torrents_info.call_args_list[0].kwargs, {'torrent_hashes': 'old'})
        self.assertEqual(self.qbc.torrents_files.call_args_list[0].kwargs, {'torrent_hash': 'old'})
        self.assertNotIn('old', self.p.data['replacement_pending'])

    def test_cross_round_guard_rechecks_persisted_and_live_sources(self):
        self.advance(20)
        guard = self.p.data['file_upload_guard']['qb']['old']
        guard['receipt_errors'] = ['old']
        self.assertEqual(self.reconcile()['reason'], 'guard_blocked')
        self.assertIn('old', self.p._protected_hashes)
        guard['receipt_errors'] = []
        self.advance(20)
        self.paths[0].unlink()
        self.assertEqual(self.reconcile()['reason'], 'guard_blocked')
        self.assertIn('old', self.p.data['replacement_pending'])
        self.assertIn('old', self.p._protected_hashes)
        self.qbc.torrents_delete.assert_not_called()

    def test_main_late_deadline_recomputed_and_reconciled_without_schedulable_tasks(self):
        self.advance(20)
        original = self.p._update_zombie_stall_state
        reconcile = self.p._reconcile_replacement_pending
        seen = []

        def delay(*args):
            self.clock.sleep(25)
            original(*args)
            seen.append('observed')

        def trace(*args, **kwargs):
            stage = 'early' if kwargs.get('skip_zombie') else 'late'
            seen.append((stage, kwargs['deadline'] - self.clock.now))
            return reconcile(*args, **kwargs)

        with patch.object(self.p, '_alive', return_value=[]), \
                patch.object(self.p, '_update_zombie_stall_state', side_effect=delay), \
                patch.object(self.p, '_reconcile_replacement_pending', side_effect=trace):
            self.p._run_optimization()
        self.assertEqual(seen, [('early', 20), 'observed', ('late', 15)])
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 1)

    def test_disabled_pending_protects_old_and_clears_submission(self):
        self.p._enable_auto_redownload = False
        self.assertEqual(self.reconcile()['reason'], 'zombie_disabled')
        self.assertIn('old', self.p._protected_hashes)
        self.assertNotIn('old', self.p.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_ready_quota_waits_more_than_metadata_grace_then_recovers(self):
        self.p._zombie_deletes_this_run = 2
        self.assertEqual(self.reconcile()['reason'], 'zombie_quota')
        since = self.p.data['replacement_pending']['old']['quota_wait_since']
        self.advance(901)
        self.assertEqual(self.reconcile()['reason'], 'zombie_quota')
        self.assertEqual(self.p.data['replacement_pending']['old']['quota_wait_since'], since)
        self.advance(2698)
        self.p._zombie_deletes_this_run = 0
        self.assertEqual(self.reconcile()['status'], 'replaced')
        self.assertEqual(self.p._zombie_deletes_this_run, 1)

    def test_ready_quota_expires_at_one_hour(self):
        self.p._zombie_deletes_this_run = 2
        self.assertEqual(self.reconcile()['reason'], 'zombie_quota')
        self.advance(HOUR)
        self.p._zombie_deletes_this_run = 0
        self.assertEqual(self.reconcile()['status'], 'failed')
        self.assertIn('old', self.p._protected_hashes)
        self.assertFalse(self.p.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_unready_metadata_cannot_claim_quota_grace(self):
        self.p._zombie_deletes_this_run = 2
        self.files['new'] = []
        self.advance(899)
        self.assertEqual(self.reconcile()['status'], 'pending')
        self.assertNotIn('quota_wait_since', self.p.data['replacement_pending']['old'])
        self.advance(1)
        self.assertEqual(self.reconcile()['status'], 'failed')
        self.qbc.torrents_delete.assert_not_called()

    def test_quota_wait_does_not_extend_lost_metadata(self):
        self.p._zombie_deletes_this_run = 2
        self.assertEqual(self.reconcile()['reason'], 'zombie_quota')
        self.advance(901)
        self.files['new'] = []
        self.assertEqual(self.reconcile()['status'], 'failed')
        self.assertFalse(self.p.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_unconfirmed_submission_expires_at_900_seconds(self):
        self.p.data['replacement_pending']['old'].update(uncertain_submit=True, new_hash=None, new_added_on=None)
        self.advance(899)
        self.assertEqual(self.reconcile()['reason'], 'uncertain_submit')
        self.advance(1)
        self.assertEqual(self.reconcile()['status'], 'failed')
        self.assertFalse(self.p.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_stall_change_survives_new_metadata_and_blocks_replacement(self):
        self.advance(120)
        self.old.downloaded += 1
        self.observe()
        self.assertEqual(self.baseline['observations'], 1)
        self.assertEqual(self.reconcile()['reason'], 'delete_deferred')
        self.qbc.torrents_delete.assert_not_called()

    def test_after_early_pass_no_pending_zombie_skips_second_call(self):
        self.p.data['replacement_pending'] = {}
        with patch.object(self.p, '_alive', return_value=[]), \
                patch.object(self.p, '_reconcile_replacement_pending', wraps=self.p._reconcile_replacement_pending) as reconcile:
            self.p._run_optimization()
        self.assertEqual(reconcile.call_count, 1)
        self.assertTrue(reconcile.call_args.kwargs['skip_zombie'])


class ZombieQueueTests(ZombieCase):
    def test_two_downloaders_share_one_request_even_when_first_is_uncertain(self):
        self.mature()
        self.p._downloaders = ['qb', 'qb2']
        self.p._enable_zero_seed_clean = self.p._enable_timeout_clean = False
        self.p._zombie_clean_max_per_round = 1
        self.helper.get_configs.return_value['qb2'] = Obj(name='qb2', enabled=True)
        self.helper.get_services.return_value['qb2'] = Obj(name='qb2', type='qbittorrent', instance=self.downloader)
        for key in ('speed_ema_meta', 'slow_backlog_state', 'zombie_stall_state',
                    'threshold_paused_owners', 'file_upload_guard'):
            self.p.data[key]['qb2'] = deepcopy(self.p.data[key]['qb'])
        self.record.downloader = ''
        self.qbc.torrents_delete.side_effect = TimeoutError
        self.pages([self.candidate(seeders=0).torrent_info], [])
        self.p._run_optimization()
        self.assertEqual(self.p._zombie_metrics['candidate_resident_bytes'], self.paths[0].stat().st_size * 2)
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 0)
        self.assertEqual(self.p._zombie_deletes_this_run, 1)
        self.assertEqual(self.qbc.torrents_delete.call_count, 1)
        self.assertEqual(self.search.search_torrents.call_count, 2)
        self.assertEqual(set(self.p.data['zombie_delete_intent']), {'qb'})

    def test_unique_membership_zero_drop_then_zombie_then_zero_then_timeout(self):
        a, b, c, d = (self.torrent(key) for key in 'abcd')
        dead = [(a, '', '', True), (b, '', '', False), (c, '', '', False)]
        slow = [(task, '', '', False) for task in (a, b, c, d)]
        partial = [(task, '', '', True) for task in (a, b)]
        self.p._queue_first = 'timeout'
        self.p._search_limit = self.p.MAX_REPLACEMENT_SEARCHES_PER_ROUND = 4
        dispatched = []

        def dispatch(_, task, *args, **kwargs):
            dispatched.append((kwargs['source'], task.hash))
            self.p._replacement_searches += 1
            return True, None

        with patch.object(self.p, '_replace_torrent', side_effect=dispatch):
            totals = self.p._run_replacement_queues(self.downloader, list(self.torrents.values()), dead, slow, partial)
        self.assertEqual(dispatched, [('timeout', 'd'), ('zombie', 'b'), ('zero', 'a'), ('zero', 'c')])
        self.assertEqual(totals, {'zero': [2, []], 'timeout': [1, []], 'zombie': [1, []]})

    def test_three_queue_cursor_rotation_and_deadlines(self):
        self.p._enable_zero_seed_clean = self.p._enable_timeout_clean = True
        self.p._cleanup_deadline = self.clock.now + 112
        calls = []

        def collect(source):
            def scan(*args, **kwargs):
                calls.append((source, kwargs['deadline'] - self.clock.now))
                return []
            return scan

        with patch.object(self.p, '_clean_zero_seed_torrents', side_effect=collect('zero')), \
                patch.object(self.p, '_clean_timeout_torrents', side_effect=collect('timeout')), \
                patch.object(self.p, '_clean_zombie_torrents', side_effect=collect('zombie')):
            for _ in range(3):
                self.p._scan_replacements(self.downloader, [], 'qb')
        self.assertEqual(calls, [('zero', 30), ('timeout', 60), ('zombie', 90),
                                 ('timeout', 30), ('zombie', 60), ('zero', 90),
                                 ('zombie', 30), ('zero', 60), ('timeout', 90)])
        self.assertEqual(self.p.data['replacement_queue_turn']['qb'], 'zero')

    def test_conflict_ttl_900_seconds_shared_cooldown(self):
        self.mature()
        self.torrent('conflict', files=[self.file('unrelated/name.mkv')])
        self.p._ownership_torrents = list(self.torrents.values())
        self.pages([self.candidate(hash='conflict').torrent_info], [])
        self.assertFalse(self.search_old()[0])
        miss = self.p._get_replacement_miss('old')
        self.assertEqual(miss['source'], 'zombie')
        self.assertEqual(miss['reason'], 'CONFLICT_EXISTING')
        self.assertEqual(miss['retry_after'] - miss['ts'], 900)
        self.clock.sleep(899)
        self.assertIn('old', self.p._replacement_cooling_hashes([self.old]))
        self.clock.sleep(1)
        self.assertNotIn('old', self.p._replacement_cooling_hashes([self.old]))
        self.qbc.torrents_delete.assert_not_called()

    def test_dispatch_never_resurrects_removed_session(self):
        a, b = self.torrent('a'), self.torrent('b')
        partial = [(task, '', '', True) for task in (a, b)]

        def dispatch(_, task, *args, **kwargs):
            if task.hash == 'b':
                self.p._removed_hashes.add('a')
            return False, dict(reason='SEARCH_ERROR')

        with patch.object(self.p, '_replace_torrent', side_effect=dispatch):
            self.p._run_replacement_queues(self.downloader, [a, b], [], [], partial)
        self.assertEqual(set(self.p.data['replacement_dispatch_ts']['qb']), {'b'})

    def test_priority_unseen_first_then_descending_resident_bytes(self):
        a, b, c = (self.torrent(key, completed=size) for key, size in zip('abc', (30, 10, 20)))
        self.p.data['replacement_dispatch_ts'] = {'qb': {'a': dict(ts=self.clock.now, added_on=a.added_on)}}
        queued = [(task, '', '', True) for task in (a, b, c)]
        ordered = self.p._prioritize_replacement(queued, len(queued))
        self.assertEqual([item[0].hash for item in ordered], ['c', 'b', 'a'])

    def test_enabled_scan_snapshot_adds_only_three_tables(self):
        self.mature()
        with patch.object(self.p, 'get_data', wraps=self.p.get_data) as reads:
            snapshot = self.p._build_scan_snapshot(math.inf)
        self.assertEqual(len(self.p.SCAN_TABLES), 20)
        for key in ('slow_backlog_state', 'zombie_stall_state', 'spool_paused'):
            self.assertIn('_' + key, snapshot)
            self.assertEqual(sum(call.args == (key,) for call in reads.call_args_list), 1)

    def test_full_round_real_scan_search_deletion_and_structured_summary(self):
        self.mature()
        self.p._enable_zero_seed_clean = self.p._enable_timeout_clean = False
        self.p._zombie_deletes_this_run = 5
        self.pages([self.candidate(seeders=0).torrent_info], [])
        self.p._run_optimization()
        self.assertEqual(self.p._zombie_deletes_this_run, 1)
        self.assertEqual(self.p._zombie_metrics['candidate_resident_bytes'], self.paths[0].stat().st_size)
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 1)
        self.assertEqual(self.p._zombie_metrics['reclaim_pending'], 1)
        self.assertGreater(self.p._zombie_metrics['reclaim_pending_bytes'], 0)
        self.assertEqual(self.p._zombie_metrics['reclaimed_bytes_confirmed'], 0)
        self.assertEqual(self.qbc.torrents_delete.call_count, 1)
        self.assertEqual(self.search.search_torrents.call_count, 2)
        self.assertNotIn('old', self.p.data.get('replacement_dispatch_ts', {}).get('qb', {}))
        summary = [c.args[0] for c in self.log.info.call_args_list if '清理僵尸半成品' in c.args[0]]
        self.assertEqual(len(summary), 1)
        self.assertEqual(json.loads(summary[0][summary[0].index('{'):]), self.p._zombie_metrics)


class LiveSessionRaceTests(ZombieCase):
    def setUp(self):
        super().setUp()
        self.mature()

    def test_same_hash_different_session_never_deducts_old_spool_reservation(self):
        self.new_task()
        self.p._enable_spool_guard = True
        self.sample(880 - 12 - 125 * 300 / 1024)
        self.p._pending_spool_reserved['old', 'new'] = self.p._spool_reserved = 8 * GIB
        self.p._start_reservations['new'] = (self.new.added_on - 1, 8 * GIB)
        self.assertIsNone(self.preflight())
        self.assertEqual(self.replace_old(), 'ABORTED')
        self.qbc.torrents_delete.assert_not_called()

    def test_missing_or_readded_new_in_supplied_snapshot_cannot_use_prior_proof(self):
        self.new_task()
        ready, files = self.p._files_ready_known(self.downloader, 'new', force_refresh=True, bypass_gone=True)
        self.assertTrue(ready)
        other = copy(self.new)
        other.added_on -= 1
        for snapshot in ([self.old], [self.old, other], [self.old, self.new, other]):
            proof = self.p._zombie_new_startable_preflight(
                self.downloader, self.old, self.new, files, snapshot, self.entry, math.inf)
            self.assertIsNone(proof)

    def test_change_new_path_between_neighbor_check_and_preflight_is_blocked(self):
        self.new_task()
        check = self.p._can_delete_files

        def verify(*args, **kwargs):
            result = check(*args, **kwargs)
            if kwargs.get('force_refresh_neighbors'):
                self.files['new'][0].name = 'old/Knot.2021.1.mkv'
            return result

        with patch.object(self.p, '_can_delete_files', side_effect=verify):
            self.assertEqual(self.replace_old(), 'ABORTED')
        self.assertIsNone(self.persisted_intent())
        self.qbc.torrents_delete.assert_not_called()

    def test_live_neighbor_progress_with_file_rename_cannot_pass_retry(self):
        other = self.torrent('third', files=[self.file('third/first.mkv')])
        save = self.p.save_data

        def advance_and_rename(table, data):
            save(table, data)
            if table == 'zombie_delete_intent' and self.persisted_intent():
                other.downloaded = 1
                self.files['third'][0].name = 'third/renamed.mkv'

        with patch.object(self.p, 'save_data', side_effect=advance_and_rename):
            self.assertEqual(self.drop(), 'ABORTED')
        self.assertEqual(other.downloaded, 1)
        self.assertIsNone(self.persisted_intent())
        self.assertEqual(self.p._zombie_deletes_this_run, 0)
        self.qbc.torrents_delete.assert_not_called()

    def test_final_budget_change_revokes_before_spending_a_slot(self):
        save = self.p.save_data

        def reached_cap(table, data):
            save(table, data)
            if table == 'zombie_delete_intent' and self.persisted_intent():
                self.p._zombie_deletes_this_run = self.p._zombie_clean_max_per_round

        with patch.object(self.p, 'save_data', side_effect=reached_cap):
            self.assertEqual(self.drop(), 'ABORTED')
        self.assertEqual(self.p._zombie_deletes_this_run, self.p._zombie_clean_max_per_round)
        self.assertIsNone(self.persisted_intent())
        self.qbc.torrents_delete.assert_not_called()

    def test_readded_disjoint_path_in_same_root_confirms_original_reclaimed(self):
        def readd(**kw):
            self.paths[0].unlink()
            self.torrent('old', files=[self.file('fresh/Knot.2021.mkv')], added_on=self.clock.now)

        self.qbc.torrents_delete.side_effect = readd
        self.assertEqual(self.drop(), 'REMOVED')
        self.assertIsNone(self.persisted_intent())
        self.assertIn('old', self.p._protected_hashes)
        self.assertNotIn('old', self.p._removed_hashes)
        self.assertEqual(self.p._zombie_metrics['reclaimed_confirmed'], 1)

    def test_readded_reused_path_does_not_probe_new_payload(self):
        self.qbc.torrents_delete.side_effect = lambda **kw: setattr(self.old, 'added_on', self.clock.now)
        probe = os.lstat
        inspected = []

        def observe(path, *args, **kwargs):
            if self.qbc.torrents_delete.called and Path(path) in (self.paths[0], self.paths[0].with_suffix('')):
                inspected.append(path)
            return probe(path, *args, **kwargs)

        with patch('os.lstat', side_effect=observe):
            self.assertEqual(self.drop(), 'REMOVED')
        self.assertEqual(inspected, [])
        self.assertEqual(self.persisted_intent()['state'], 'reclaim_pending')

    def test_final_failure_verifies_live_session_again_at_grace_boundary(self):
        self.qbc.torrents_delete.side_effect = TimeoutError
        self.assertEqual(self.drop(), 'DELETE_UNCERTAIN')
        self.advance(900)
        self.p._load_zombie_intent_protection('qb')
        self.torrents.pop('old')
        self.p._reconcile_zombie_delete_intents(self.downloader, 'qb', [self.old])
        self.assertEqual(self.persisted_intent()['state'], 'reclaim_pending')
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 1)
        self.assertIn('old', self.p._protected_hashes)

    def test_single_stall_write_only_for_changes(self):
        with patch.object(self.p, 'save_data', wraps=self.p.save_data) as save:
            self.p._update_zombie_stall_state(self.downloader, [self.old])
            save.assert_not_called()
            self.clock.sleep(30)
            self.p._update_zombie_stall_state(self.downloader, [self.old])
            self.assertEqual(save.call_count, 1)
            self.assertEqual(save.call_args.args[0], 'zombie_stall_state')

    def test_different_root_active_progress_revalidated_and_allowed(self):
        root = self.root / 'unrelated'
        root.mkdir()
        other = self.torrent('other', save_path=str(root), files=[self.file('third/other.mkv')])
        save = self.p.save_data

        def progress(table, data):
            save(table, data)
            if table == 'zombie_delete_intent' and self.persisted_intent():
                other.downloaded = 1

        with patch.object(self.p, 'save_data', side_effect=progress):
            self.assertEqual(self.drop(), 'REMOVED')
        self.assertEqual(other.downloaded, 1)
        self.assertGreaterEqual(sum(call.kwargs.get('torrent_hash') == 'other'
                                    for call in self.qbc.torrents_files.call_args_list), 2)

    def test_clean_old_flat_authorization_while_preserving_newer_scoped_row(self):
        self.p.data['replacement_miss'] = {'old': self.evidence()}
        fresh = dict(added_on=self.clock.now, downloader='qb', reason='SEARCH_TIMEOUT')
        self.p.data['replacement_miss_scoped'] = {'qb': {'old': fresh}}
        self.assertTrue(self.p._cleanup_removed_session_state(self.old))
        self.assertEqual(self.p._get_replacement_miss('old'), fresh)
        self.assertNotIn('old', self.p.data['replacement_miss'])

    def test_zombie_ready_blocks_upspeed_small_resident_finisher_and_near_complete_media(self):
        self.old.upspeed = 1024
        self.assertFalse(self.p._zombie_drop_still_safe_memory(self.old, self.baseline))
        self.old.upspeed = 0
        self.assertTrue(self.p._zombie_ready(self.old, self.baseline, self.ready_files))

        tiny = self.partial('tiny', size=10 * GIB, completed=100 * MIB)
        for _ in range(2):
            self.clock.sleep(3 * HOUR)
            self.p._get_torrent_files(self.downloader, tiny.hash, force_refresh=True)
            self.p._upload_blocked(self.downloader, tiny, refresh=True)
            self.p._update_zombie_stall_state(self.downloader, list(self.torrents.values()))
        tiny_base = self.p.data['zombie_stall_state']['qb'][tiny.hash]
        self.assertIsNone(self.p._zombie_ready(tiny, tiny_base, self.p._files_cache[tiny.hash][1]))

        fin = self.partial('fin', size=6 * GIB, completed=2 * GIB)
        for _ in range(2):
            self.clock.sleep(3 * HOUR)
            self.p._get_torrent_files(self.downloader, fin.hash, force_refresh=True)
            self.p._upload_blocked(self.downloader, fin, refresh=True)
            self.p._update_zombie_stall_state(self.downloader, list(self.torrents.values()))
        fin_base = self.p.data['zombie_stall_state']['qb'][fin.hash]
        self.assertIsNone(self.p._zombie_ready(fin, fin_base, self.p._files_cache[fin.hash][1]))

        pack = self.partial('pack', count=2, size=20 * GIB, completed=9 * GIB)
        self.files[pack.hash][0].progress = 0.90
        self.files[pack.hash][1].progress = 0.0
        for _ in range(3):
            self.clock.sleep(3 * HOUR)
            self.p._get_torrent_files(self.downloader, pack.hash, force_refresh=True)
            self.p._upload_blocked(self.downloader, pack, refresh=True)
            self.p._update_zombie_stall_state(self.downloader, list(self.torrents.values()))
        pack_base = self.p.data['zombie_stall_state']['qb'][pack.hash]
        self.assertIsNone(self.p._zombie_ready(pack, pack_base, self.p._files_cache[pack.hash][1]))

    def test_zombie_identity_unconfirmed_records_zombie_miss_cooldown(self):
        self.history_by_key[self.old.hash].tmdbid = 999
        ok, failure = self.search_old()
        self.assertFalse(ok)
        self.assertEqual(failure['reason'], self.p.IDENTITY_UNCONFIRMED)
        miss = self.p._get_replacement_miss(self.old.hash)
        self.assertEqual(miss.get('reason'), self.p.IDENTITY_UNCONFIRMED)
        self.assertEqual(miss.get('source'), 'zombie')
        self.assertIn(self.old.hash, self.p._replacement_cooling_hashes([self.old]))

    def test_zombie_query_hooks_logger_manager_managed_loggers_and_indexer_py_prefix(self):
        custom_channel = logging.getLogger('custom_plugin_channel_v11220')
        custom_channel.setLevel(logging.INFO)
        custom_channel.propagate = False
        custom_channel.addHandler(logging.NullHandler())
        self.addCleanup(custom_channel.removeHandler, custom_channel.handlers[-1])

        def emit_custom(**kw):
            custom_channel.warning(f"indexer.py - {kw['site']['name']} 未搜索到数据，耗时 0 秒")
            return []

        self.search.search_torrents.side_effect = emit_custom
        fake_mgr = Obj(_loggers={'plugins/custom.log': custom_channel})
        with patch.object(self.module, 'logger', fake_mgr):
            res = self.p._zombie_query_site_page(self.search, self.site, 'Knot', MediaType.MOVIE, 0, math.inf)
        self.assertEqual(res['status'], 'OK')
        self.assertEqual(res['raw_count'], 0)
