"""QbOptimizerPlus v1.12.33 防重查询、快补与整轮删除预算回归。"""

import json
import math
import os
import unittest
from copy import copy
from unittest.mock import MagicMock, Mock, call, patch

from test_qboptimizerplus_v1121 import ROOT
from test_qboptimizerplus_v11230 import ContentCase

try:
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Query, Session, declarative_base
except ModuleNotFoundError:
    sa = None


class ContentQueryTests(ContentCase):
    def test_empty_ids_do_not_open_a_session_or_start_an_rpc(self):
        with patch.object(self.p, '_bounded_rpc') as rpc:
            self.assertEqual(self.p._content_transfer_targets([], self.clock.now), ({}, set()))
            rpc.assert_not_called()
        self.modules['app.db'].ScopedSession.assert_not_called()

    def test_orm_uses_one_rpc_with_the_original_deadline(self):
        self.modules['app.db.models.transferhistory'].TransferHistory.__table__ = object()
        deadline = self.clock.now + 2
        with patch.object(self.p, '_bounded_rpc', return_value=[]) as rpc:
            self.assertEqual(self.p._content_transfer_targets(set(range(5001)), deadline), ({}, set()))
            rpc.assert_called_once_with(self.p._query_content_transfers, deadline, list(range(5001)), deadline)

    def test_plugin_and_package_version(self):
        plugin = json.loads((ROOT / 'package.v2.json').read_text())['QbOptimizerPlus']
        self.assertEqual(self.p.plugin_version, plugin['version'])
        self.assertIn('v1.12.33', plugin['history'])
        self.assertTrue(plugin['history']['v1.12.33'])


@unittest.skipUnless(sa, 'ORM 查询测试需要 SQLAlchemy')
class TransferSqlTests(ContentCase):
    def setUp(self):
        super().setUp()

        class Transfer(declarative_base()):
            __tablename__ = 'transferhistory'
            id = sa.Column(sa.Integer, primary_key=True)
            tmdbid = sa.Column(sa.Integer)
            dest = sa.Column(sa.String)
            dest_fileitem = sa.Column(sa.JSON)

        self.model = Transfer
        self.modules['app.db.models.transferhistory'].TransferHistory = Transfer
        self.statements = []

    def sqlite(self, records):
        engine = sa.create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        self.model.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql('INSERT INTO transferhistory VALUES (?, ?, ?, ?)', records)
        self.modules['app.db'].ScopedSession = lambda: Session(engine)

        @sa.event.listens_for(engine, 'before_cursor_execute')
        def capture(connection, cursor, statement, params, context, many):
            self.statements.append(statement)
            if statement.startswith('SELECT'):
                self.clock.sleep(1)

    def test_sqlite_one_statement_includes_anomalies_outside_requested_ids(self):
        duplicate = '{"path":"/other","path":"/same"}'
        self.sqlite([(1, 1, '/normal', None), (2, 999, '/normal', None),
                     (3, 999, '/dir/..', None), (4, 999, '/bad\\path', None),
                     (5, 999, '/bad\x00path', None), (6, 999, '/same', duplicate),
                     (7, 999, '/good', '{"path":"/good"}')])
        rows = self.p._query_content_transfers(list(range(400)))
        self.assertEqual({row['id'] for row in rows}, set(range(1, 7)))
        self.assertEqual(next(row['dest_fileitem'] for row in rows if row['id'] == 6), duplicate)
        self.assertEqual(len(self.statements), 1)
        sql = self.statements[0]
        self.assertIn('instr(transferhistory.dest,', sql)
        self.assertIn("instr(CAST(coalesce(dest, '') AS BLOB), X'00')", sql)
        self.assertIn('json_valid(dest_fileitem)', sql)

    def test_sqlite_duplicate_path_reaches_python_validation(self):
        self.sqlite([(1, 999, '/same', '{"path":"/other","path":"/same"}')])
        self.assertIsNone(self.p._content_transfer_targets({1}, math.inf))
        self.assertIn('ValueError', self.log.warning.call_args.args[0])

    def test_sqlite_batches_share_explicit_transaction_dedupe_and_abort(self):
        self.sqlite([(1, 1, '/shared', None), (2, 400, '/shared', None),
                     (3, 400, '/bad/..', None), (4, 900, '/also/..', None)])
        ids = list(range(401))
        rows = self.p._query_content_transfers(ids)
        self.assertCountEqual([row['id'] for row in rows], [1, 2, 3, 4])
        self.assertEqual([s.split()[0] for s in self.statements], ['BEGIN', 'SELECT', 'SELECT', 'SELECT'])
        self.assertEqual(['json_valid' in s for s in self.statements[1:]], [False, False, True])
        for budget in (1, 2):
            self.statements.clear()
            self.assertIsNone(self.p._query_content_transfers(ids, self.clock.now + budget))
            self.assertEqual(len(self.statements), budget + 1)

    def postgres(self, column_type, rows):
        engine = MagicMock(url='postgresql://localhost/test')
        engine.dialect.name = 'postgresql'
        probe = engine.connect.return_value.__enter__.return_value.execute
        probe.return_value.scalar.return_value = column_type
        self.modules['app.db'].ScopedSession = lambda: Session(bind=engine)

        def execute(query):
            self.statements.append(query.statement.compile(dialect=postgresql.dialect()))
            self.clock.sleep(1)
            return rows

        mock = patch.object(Query, 'all', autospec=True, side_effect=execute)
        mock.start()
        self.addCleanup(mock.stop)
        return engine, probe

    def test_pg_jsonb_real_column_type_cached_one_select_and_no_text_limit(self):
        row = self.model(id=1)
        engine, probe = self.postgres('jsonb', [row])
        for ids in ([1], list(range(5000))):
            self.assertEqual(self.p._query_content_transfers(ids), [row])
        probe.assert_called_once()
        self.assertIn('information_schema.columns', str(probe.call_args.args[0]))
        self.assertEqual(probe.call_args.args[1], {'tbl': 'transferhistory'})
        engine.connect.return_value.execution_options.assert_not_called()
        self.assertEqual(len(self.statements), 2)
        compiled = self.statements[0]
        sql = str(compiled)
        for fragment in ('strpos(transferhistory.dest,', 'jsonb_typeof(', ' ->> ', ' ? ', ' -> ', 'NOT IN'):
            self.assertIn(fragment, sql)
        self.assertIn('\\', compiled.params.values())
        self.assertIn('/..', compiled.params.values())
        self.assertNotIn('length(', sql)
        self.assertNotIn('json_each', sql)

    def test_pg_json_uses_original_text_and_rejects_repeated_path(self):
        raw = '{"path":"/other","path":"/same"}'
        self.postgres('json', [(self.model(id=2, dest='/same', dest_fileitem={'path': '/same'}), raw)])
        self.assertIsNone(self.p._content_transfer_targets({1}, math.inf))
        self.assertIn('ValueError', self.log.warning.call_args.args[0])
        self.assertEqual(len(self.statements), 1)
        sql = str(self.statements[0])
        self.assertNotIn('jsonb', sql.lower())
        for fragment in ('length(dest_fileitem::text) <= 4000', 'count(*) FROM json_each(dest_fileitem)',
                         'json_typeof(value)', 'json_each_text(dest_fileitem)', 'AS VARCHAR'):
            self.assertIn(fragment, sql)

    def test_pg_unknown_column_stops_and_probe_error_uses_model_type(self):
        engine, probe = self.postgres('text', [])
        self.assertIsNone(self.p._query_content_transfers([1]))
        self.assertFalse(self.statements)
        engine.url = 'postgresql://localhost/other'
        probe.side_effect = RuntimeError
        self.assertEqual(self.p._query_content_transfers([1]), [])
        self.assertIn('json_each_text', str(self.statements[0]))
        # 瞬时探测失败不得污染缓存，恢复后应重新探测到真实 jsonb 列类型。
        probe.side_effect = None
        probe.return_value.scalar.return_value = 'jsonb'
        self.assertEqual(self.p._query_content_transfers([1]), [])
        self.assertIn('jsonb_typeof', str(self.statements[1]))

    def test_pg_json_batches_dedupe_by_object_before_copying_raw_json(self):
        raw = '{"path":"/a","path":"/b"}'
        self.postgres('json', [(self.model(id=None), raw), (self.model(id=None), '{}')])
        with patch.object(sa.orm, 'Session', return_value=Session()):
            rows = self.p._query_content_transfers(list(range(5001)))
        self.assertCountEqual([row['dest_fileitem'] for row in rows], [raw, '{}'])
        self.assertEqual(['json_each_text' in str(s) for s in self.statements], [False, False, True])

    def test_pg_repeatable_read_dedupes_and_checks_deadline_before_each_batch(self):
        rows = [self.model(id=1), self.model(id=1), self.model(id=None), self.model(id=None)]
        engine, _ = self.postgres('jsonb', rows)
        ids = list(range(5001))
        with patch.object(sa.orm, 'Session', return_value=Session()) as reader:
            result = self.p._query_content_transfers(ids)
            options = engine.connect.return_value.execution_options
            options.assert_called_once_with(isolation_level='REPEATABLE READ', postgresql_readonly=True)
            reader.assert_called_once_with(bind=options.return_value.__enter__.return_value)
            self.assertEqual([row.id for row in result], [1, None, None])
            self.assertEqual(['strpos' in str(s) for s in self.statements], [False, False, True])
            for budget in (1, 2):
                self.statements.clear()
                self.assertIsNone(self.p._query_content_transfers(ids, self.clock.now + budget))
                self.assertEqual(len(self.statements), budget)


class HistoryAndPackTests(ContentCase):
    def pack(self, key='pack', **fields):
        task = self.auto(key, name='Show.S01.1080p', kind='tv',
                         files=[self.file('Show.S01E01.1080p.mkv')], **fields)
        self.records[key].seasons = 'S01'
        self.records[key].episodes = ''
        return task

    def test_file_warmup_batch_reloads_late_tmdb_and_hdr(self):
        self.auto('late', tmdb=None)
        self.auto('hdr')
        self.records['hdr'].resource_effect = None
        self.library_file()
        self.assertEqual(self.prepare(), {'hdr'})
        for key in ('late', 'hdr'):
            self.records[key] = copy(self.records[key])
            self.p._get_torrent_files(self.downloader, key)
        self.records['late'].tmdbid = 42
        self.records['hdr'].resource_effect = 'HDR'
        self.assertEqual(self.prepare(incremental=True), {'late'})
        self.assertEqual(self.p._content_keys['hdr'], {('movie', 42, '2160p', 'HDR', '')})
        self.assertEqual(self.downloads.get_by_hashes.call_args_list, [call(['late', 'hdr'])] * 2)

    def test_single_refresh_forces_only_current_history_even_for_same_signature(self):
        task = self.auto('late', tmdb=None)
        self.auto('peer')
        self.library_file()
        self.assertEqual(self.prepare(), {'peer'})
        self.records['late'] = copy(self.records['late'])
        self.records['late'].tmdbid = 42
        self.p._refresh_single_content_dup(self.downloader, task, self.clock.now + 5)
        self.assertEqual(self.p._library_dup_confirmed, {'peer', 'late'})
        self.downloads.get_by_hashes.assert_called_with(['late'])
        self.downloads.get_by_hashes.side_effect = TimeoutError
        self.p._refresh_single_content_dup(self.downloader, task, self.clock.now + 5)
        self.assertIn('late', self.p._content_dup_unknown)
        self.assertNotIn('late', self.p._content_history_sessions)

    def test_pack_hit_reused_until_shared_tmdb_refresh(self):
        self.pack()
        self.library_file('Show.S01E01.1080p.mkv', type='tv')
        self.assertEqual(self.prepare(), {'pack'})
        with patch.object(self.p, '_content_library_hit', wraps=self.p._content_library_hit) as hit:
            self.assertEqual(self.prepare(incremental=True), {'pack'})
            hit.assert_not_called()
            self.auto('new', name='Show.S01E02.1080p', kind='tv')
            self.assertEqual(self.prepare(incremental=True), {'pack'})
            self.assertCountEqual([c.args[0].hash for c in hit.call_args_list], ['pack', 'new'])

    def test_pack_requires_same_expansion_state_and_all_versions_for_reuse(self):
        self.pack()
        self.p._get_torrent_files(self.downloader, 'pack')
        self.prepare()
        self.assertTrue(self.p._content_keys['pack'])
        self.p._content_library_hit = Mock(return_value=False)
        self.p._content_unexpanded_seasons['pack'] = {(42, '1080p', 'SDR', 1)}
        self.prepare(incremental=True)
        self.p._content_library_hit.assert_called_once()
        self.p._content_keys['pack'] = {('tv', 42, '1080p', 'SDR', '', 1, 2)}
        self.prepare(incremental=True)
        self.assertEqual(self.p._content_library_hit.call_count, 2)
        self.p._content_keys.pop('pack')
        self.prepare(incremental=True)
        self.assertEqual(self.p._content_library_hit.call_count, 3)
        self.downloads.get_by_hashes.assert_called_once()

    def test_quick_mode_defers_paused_pack_then_blocks_start_on_library_hit(self):
        task = self.pack()
        self.library_file('Show.S01E01.1080p.mkv', type='tv')
        self.p.data['season_pack_fetch_cursor'] = {'qb': 7}
        self.p._quick_mode = True
        self.assertFalse(self.prepare())
        self.assertEqual(self.p._content_unexpanded_seasons['pack'], {(42, '1080p', 'SDR', 1)})
        self.qbc.torrents_files.assert_not_called()
        self.assertEqual(self.p.data['season_pack_fetch_cursor'], {'qb': 7})
        self.assertFalse(self.p._content_start_allowed(self.downloader, task, self.clock.now + 5))
        self.assertEqual(self.p._last_start_reason, 'library_dup')
        self.qbc.torrents_files.assert_called_once()
        self.assertEqual(self.downloads.get_by_hashes.call_count, 2)
        self.assertNotIn('pack', self.p._content_unexpanded_seasons)

    def test_quick_mode_expands_active_persisted_and_already_cached_only(self):
        self.pack('cold')
        self.pack('active', state='downloading')
        saved = self.pack('saved')
        self.pack('cached')
        self.p._get_torrent_files(self.downloader, 'cached')
        self.qbc.torrents_files.reset_mock()
        self.p.data['library_dup_state'] = {'qb': {'saved': {'added_on': saved.added_on}}}
        self.p._quick_mode = True
        self.prepare()
        self.assertEqual(set(self.p._content_unexpanded_seasons), {'cold'})
        self.assertEqual(set(self.p._content_pack_checked), {'cached', 'active', 'saved'})
        self.assertEqual(self.qbc.torrents_files.call_count, 2)
        self.assertNotIn('season_pack_fetch_cursor', self.p.data)

    def test_ready_identity_change_triggers_lazy_check_even_for_matching_signature(self):
        task = self.pack()
        self.p._quick_mode = True
        self.prepare()
        self.p._get_torrent_files(self.downloader, 'pack')
        self.p._content_dup_checked['pack'] = self.p._content_session_sig(task)
        self.p._content_pack_checked['pack'] = {}
        self.library_file('Show.S01E01.1080p.mkv', type='tv')
        self.assertFalse(self.p._content_start_allowed(self.downloader, task, self.clock.now + 5))
        self.assertEqual(self.p._last_start_reason, 'library_dup')


class RootProbeTests(ContentCase):
    def test_one_root_rpc_and_separate_file_rpcs(self):
        dest = self.library_file().dest
        end = self.clock.now + 1
        with patch.object(self.p, '_bounded_rpc', wraps=self.p._bounded_rpc) as rpc:
            self.assertTrue(self.p._content_dest_exists(dest, end))
            self.assertEqual(rpc.call_args_list, [call(self.p._root_dir_ready, end, str(self.library)),
                                                  call(os.path.isfile, end, dest)])
            rpc.reset_mock()
            missing = str(self.library / 'missing')
            self.assertFalse(self.p._content_dest_exists(missing, end))
            # 查不到文件时再看一眼根目录，防止查的过程中媒体库断开。
            self.assertEqual([c.args[0] for c in rpc.call_args_list],
                             [self.p._root_dir_ready, os.path.isfile, os.stat, self.p._root_dir_ready])

    def test_deadline_blocks_each_subsequent_probe(self):
        dest = str(self.library / 'missing')

        def probe(fn, end, path):
            self.clock.sleep(0.5)
            return fn(path)

        for budget, expected in ((0, 0), (0.5, 1), (1, 2)):
            with patch.object(self.p, '_bounded_rpc', side_effect=probe) as rpc:
                self.assertIsNone(self.p._content_dest_exists(dest, self.clock.now + budget))
                self.assertEqual(rpc.call_count, expected)
                self.assertNotIn(dest, self.p._dest_exists_cache)


class LibraryDeleteTests(ContentCase):
    def setUp(self):
        super().setUp()
        self.p._enable_library_dup_auto_delete = True
        self.p._delete_torrent = Mock(return_value=False)

    def process(self, name, keys, *, active=False, deadline=math.inf):
        self.p._current_downloader = name
        tasks = [self.auto(k) for k in keys]
        if active:
            tasks.append(self.auto('active', state='downloading'))
        self.p._library_dup_confirmed = {t.hash for t in tasks}
        self.p._content_keys = {t.hash: {('movie', 42, '2160p', 'SDR', '')} for t in tasks}
        previous = {t.hash: dict(added_on=t.added_on, first_seen=self.clock.now - (self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 60)) for t in tasks}
        self.p._stop_library_duplicates(self.downloader, tasks, deadline, previous=previous)

    def attempts(self):
        calls = self.p._delete_torrent.call_args_list
        for invocation in calls:
            self.assertTrue(invocation.kwargs['library_dup'])
            self.assertTrue(invocation.kwargs['record_only'])
        return [invocation.args[1].hash for invocation in calls]

    def test_failures_and_successes_share_five_attempts_across_downloaders(self):
        self.assertEqual(self.p.MAX_LIBRARY_DUP_DELETE_PER_RUN, 5)
        self.p._delete_torrent.side_effect = [False, RuntimeError, True, False, False]
        self.process('qb', 'cba')
        self.assertEqual(set(self.p.data['library_dup_state']['qb']), {'a', 'b'})
        self.p._reset_run_state()
        self.process('second', 'zyxw', active=True)
        self.assertEqual(self.attempts(), ['a', 'b', 'c', 'w', 'x'])
        self.assertEqual(self.p._library_dup_deletes_this_run, 5)
        self.assertEqual(self.p.data['library_dup_delete_cursor'], {'qb': 0, 'second': 2})
        self.assertEqual(set(self.p.data['library_dup_state']['second']), {'w', 'x', 'y', 'z', 'active'})
        self.downloader.stop_torrents.assert_called_once_with(ids=['active'])
        self.process('third', 'pq')
        self.assertEqual(len(self.attempts()), 5)
        self.assertNotIn('third', self.p.data['library_dup_delete_cursor'])

    def test_next_round_rotates_failed_first_candidates_and_wraps(self):
        self.process('qb', 'gfedcba')
        self.assertEqual(self.attempts(), list('abcde'))
        self.assertEqual(self.p.data['library_dup_delete_cursor'], {'qb': 5})
        self.p._delete_torrent.reset_mock()
        with patch.object(self.p, '_QbOptimizerPlus__get_downloader', return_value=None):
            self.p._run_optimization()
        self.assertEqual(self.p._library_dup_deletes_this_run, 0)
        self.process('qb', 'abcdefg')
        self.assertEqual(self.attempts(), list('fgabc'))
        self.assertEqual(self.p.data['library_dup_delete_cursor'], {'qb': 3})

    def test_pause_precedes_first_attempt_and_deadline_limits_cursor(self):
        before_delete = []

        def expire(*args, **kwargs):
            before_delete.append((self.downloader.stop_torrents.call_count, self.p._library_dup_deletes_this_run))
            self.clock.sleep(1)
            return False

        del self.p._library_dup_deletes_this_run
        self.p._delete_torrent.side_effect = expire
        self.process('qb', 'cba', active=True, deadline=self.clock.now + 1)
        self.assertEqual(before_delete, [(1, 1)])
        self.assertEqual(self.attempts(), ['a'])
        self.assertEqual(self.p.data['library_dup_delete_cursor'], {'qb': 1})
        self.assertIn('active', self.p.data['library_dup_paused']['qb'])
