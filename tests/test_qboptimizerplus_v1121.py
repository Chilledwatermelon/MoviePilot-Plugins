import hashlib
import importlib.util
import json
import re
import sys
import tempfile
import unittest
from collections import UserList
from copy import deepcopy
from enum import Enum
from pathlib import Path
from types import ModuleType, SimpleNamespace as Obj
from unittest.mock import MagicMock, Mock, patch


ROOT = Path(__file__).resolve().parents[1]
GIB = 1024 ** 3


class Clock:
    def __init__(self):
        self.now = 1800000000

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds


class Plugin:
    def __init__(self):
        self.data = {}
        self.update_config = Mock()
        self.post_message = Mock()

    def get_data(self, key):
        return deepcopy(self.data.get(key))

    def save_data(self, key, value):
        self.data[key] = json.loads(json.dumps(value))

    def del_data(self, key):
        self.data.pop(key, None)


class MediaType(Enum):
    MOVIE = '电影'
    TV = '电视剧'
    UNKNOWN = '未知'


class Meta:
    def __init__(self, name, description=''):
        self.org_string = name
        self.name = self.title = re.split(r'(?i)[. _-]+(?:19\d\d|20\d\d|S\d+|E\d+|\d+p|WEB|BLURAY)', name)[0].replace('.', ' ')
        year = re.search(r'\b(19\d{2}|20\d{2})\b', name)
        self.year = year[1] if year else ''
        self.season_list = [int(value) for value in re.findall(r'(?i)S(\d+)', name)]
        self.episode_list = [int(value) for value in re.findall(r'(?i)E(\d+)', name)]
        self.begin_season = next(iter(self.season_list), None)
        self.begin_episode = next(iter(self.episode_list), None)
        self.season_episode = str(self.season_list + self.episode_list)


class TorrentFilesList(UserList):
    pass


class NotFound404Error(Exception):
    pass


def install_stubs():
    modules = {}

    def register(name, **values):
        module = modules.setdefault(name, ModuleType(name))
        vars(module).update(values)
        if '.' in name:
            parent, child = name.rsplit('.', 1)
            setattr(register(parent), child, module)
        return module

    register('pytz', timezone=lambda zone: None)
    register('fastapi', Depends=lambda value: value)
    register('apscheduler.schedulers.background', BackgroundScheduler=MagicMock())
    register('apscheduler.triggers.cron', CronTrigger=MagicMock())
    register('app.plugins', _PluginBase=Plugin)
    register('app.core.config', settings=Obj(TZ='UTC'))
    register('app.core.event', Event=Obj, eventmanager=Obj(register=lambda event: lambda func: func))
    register('app.core.security', verify_apikey=Mock())
    register('app.core.context', MediaInfo=Obj, TorrentInfo=Obj, Context=Obj)
    register('app.core.metainfo', MetaInfo=Meta)
    register('app.schemas', NotificationType=Obj(Manual=1, Plugin=2), ServiceInfo=Obj)
    register('app.schemas.types', MediaType=MediaType, EventType=Obj(PluginAction=1))
    register('app.schemas.message', Notification=Obj)
    register('app.log', logger=MagicMock())
    register('app.chain.media', MediaChain=MagicMock())
    register('app.chain.search', SearchChain=MagicMock())
    register('app.chain.download', DownloadChain=MagicMock())
    register('app.helper.downloader', DownloaderHelper=MagicMock())
    register('app.helper.directory', DirectoryHelper=MagicMock())
    register('app.helper.sites', SitesHelper=MagicMock())
    register('app.db', ScopedSession=MagicMock())
    register('app.db.models.transferhistory', TransferHistory=MagicMock())
    register('app.db.site_oper', SiteOper=MagicMock())
    register('app.db.downloadhistory_oper', DownloadHistoryOper=MagicMock())
    register('app.db.transferhistory_oper', TransferHistoryOper=MagicMock())
    register('app.utils.string', StringUtils=Obj(str_filesize=str))
    return modules


class OfflineCase(unittest.TestCase):
    plugin_name = 'qboptimizerplus'

    def setUp(self):
        self.modules = install_stubs()
        modules = patch.dict(sys.modules, self.modules)
        modules.start()
        self.addCleanup(modules.stop)
        spec = importlib.util.spec_from_file_location(self.plugin_name, ROOT / 'plugins.v2' / self.plugin_name / '__init__.py')
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.clock = Clock()
        self.module.time = self.clock
        self.log = self.module.logger
        temporary = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.downloads = self.modules['app.db.downloadhistory_oper'].DownloadHistoryOper.return_value
        self.downloads.get_by_hash.return_value = None
        self.history = self.modules['app.db.transferhistory_oper'].TransferHistoryOper.return_value
        self.history.list_by_hash.return_value = []
        self.history.get_by_src.return_value = None
        self.history.list_success_by_src.return_value = []
        self.query = self.modules['app.db'].ScopedSession.return_value.__enter__.return_value.query.return_value.filter.return_value
        self.query.all.side_effect = lambda: list(self.rows)
        self.rows = []
        self.helper = self.module.DownloaderHelper.return_value
        self.helper.get_configs.return_value = {'qb': Obj(name='qb', enabled=True)}
        self.downloader = MagicMock()
        self.downloader.is_inactive.return_value = False
        self.downloader.get_speed_limit.return_value = (0, 0)
        self.downloader.start_torrents.return_value = True
        self.downloader.stop_torrents.return_value = True
        self.helper.get_services.return_value = {'qb': Obj(name='qb', type='qbittorrent', instance=self.downloader)}
        self.qbc = self.downloader.qbc
        self.qbc.app_preferences.return_value = {}
        self.qbc.log_main.return_value = []
        self.torrents = {}
        self.files = {}
        self.qbc.torrents_files.side_effect = lambda torrent_hash: TorrentFilesList(self.files[torrent_hash])
        self.qbc.torrents_info.side_effect = self.info
        self.qbc.torrents_delete.side_effect = self.delete_session
        self.downloader.get_torrents.side_effect = lambda: (list(self.torrents.values()), None)
        self.receipts = self.root / 'yiyi-upload-receipts.json'
        self.status = self.root / 'yiyi-spool-status.json'

    def delete_session(self, *, torrent_hashes, delete_files):
        self.torrents.pop(torrent_hashes, None)

    def info(self, torrent_hashes=None, **kwargs):
        if torrent_hashes is None:
            return list(self.torrents.values())
        return [self.torrents[torrent_hashes]] if torrent_hashes in self.torrents else []

    def torrent(self, key='old', name='Knot.2021.1080p', files=None, **fields):
        data = dict(hash=key, name=name, save_path=str(self.root), content_path='', downloaded=0, completed=0,
                    added_on=self.clock.time() - 3600, state='downloading', progress=0, completion_on=0,
                    size=1000, seq_dl=False, time_active=0, dlspeed=0, num_complete=3, tags='',
                    state_enum=Obj(is_downloading=True, is_uploading=False))
        data.update(fields)
        torrent = self.torrents[key] = Obj(**data)
        self.files[key] = [self.file(name + '.mkv')] if files is None else files
        return torrent

    @staticmethod
    def file(name, size=1000, progress=0, priority=1, **other):
        return Obj(name=name, size=size, priority=priority, progress=progress, **other)

    def row(self, name, **fields):
        data = dict(id=1, src=str(self.root / name), dest='/cloud/' + name, account_id='drive',
                    status=True, mode='move', size=1000, ts=self.clock.time() - 150)
        data.update(fields)
        return Obj(**data)

    def receipt(self, row, **fields):
        item = dict(status='DONE', task_status='SUCCEEDED', phase='COMPLETED', uploaded_at=self.clock.time() - 10,
                    bytes_uploaded=row.size, size=row.size, target_path=row.dest, account_id=row.account_id)
        item.update(fields)
        return item

    def write_receipts(self, *receipts, age=0, complete=True):
        self.receipts.write_text(json.dumps(dict(sampled_at=self.clock.time() - age, complete=complete, receipts=receipts)))


class OptimizerCase(OfflineCase):
    def apply_priority(self, torrent_hash, file_ids, priority):
        for index in file_ids:
            self.files[torrent_hash][index].priority = priority
        return True

    def setUp(self):
        super().setUp()
        self.plugin = self.module.QbOptimizerPlus()
        self.plugin.init_plugin({'downloaders': ['qb'], 'spool_status_file': str(self.status),
                                 'spool_receipts_file': str(self.receipts)})
        self.plugin._current_downloader = 'qb'
        self.plugin.PARTFILE_BACKUP_DIR = self.root / 'backup'
        self.plugin._get_free_space_gb = Mock(return_value=200)
        self.plugin._sites_search_ready = Mock(return_value=[1])
        self.plugin._send = Mock()
        self.media = Obj(title='Knot', tmdb_id=42, type=MediaType.MOVIE, year=2021, title_year='Knot (2021)')
        self.recognize = self.module.MediaChain.return_value.recognize_by_meta
        self.recognize.return_value = self.media
        self.submit = self.module.DownloadChain.return_value.download_single
        self.search = self.module.SearchChain.return_value
        self.search.process.return_value = []
        self.search.search_by_title.return_value = []
        self.log.reset_mock()

    def advance(self, seconds):
        self.clock.sleep(seconds)
        self.plugin._reset_run_state()
        self.plugin._recovery_count = 0

    def sample(self, used, **updates):
        sample = dict(used_bytes=used * GIB, max_bytes=1000 * GIB, admission_rejected=False, sampled_at=self.clock.time())
        sample.update(updates)
        self.status.write_text(json.dumps(sample))

    def candidate(self, title='Knot.2021.2160p', **updates):
        info = dict(title=title, seeders=8, size=1000, site_name='offline', description='')
        info.update(updates)
        return Obj(torrent_info=Obj(**info), media_info=Obj(tmdb_id=999), meta_info=Meta('Wrong'))

    def replace(self, torrent, drop=True):
        return self.plugin._replace_torrent(self.downloader, torrent, list(self.torrents.values()), '死种', '测试', drop)

    def reconcile(self):
        self.plugin._reconcile_replacement_pending(self.downloader, 'qb')


class LogRecoveryTests(OptimizerCase):
    def test_qb_480_chinese_and_english_nested_quotes(self):
        parse = self.plugin._parse_qb_file_error
        message = '发生文件错误。Torrent：“[组] 小镇“夏天” 第1季”。文件：“/downloads/a (1).mkv”。原因：“partfile_read (/downloads/.parts) error: Bad file descriptor”'
        result = parse(message)
        self.assertEqual((result['name'], result['file'], result['category'], result['op']),
                         ('[组] 小镇“夏天” 第1季', '/downloads/a (1).mkv', 'io', 'partfile_read'))
        english = 'File error. Torrent: \"My \"Movie\" No space left\". File: \"/a\". Reason: \"file_read (/a) error: Input/output error\"'
        self.assertEqual(parse(english)['category'], 'io')
        self.assertEqual(parse(english)['name'], 'My \"Movie\" No space left')
        self.assertIsNone(parse('Torrent: \"bad 文件：xxx 原因：yyy\". Reason: error'))
        self.assertIsNone(parse('Torrent: "X". Reason: '))
        for error, expected in [('No space left on device', 'nospace'), ('file too short', 'missing'),
                                ('No such file or directory', 'missing'), ('Bad file descriptor', 'io'),
                                ('Input/output error', 'io'), ('unknown', 'other')]:
            with self.subTest(error=error):
                self.assertEqual(parse(f'Torrent: \"X\"; Reason: file_read (/x) error: {error}')['category'], expected)

    def test_log_restart_timestamp_warning_rate(self):
        line = 'Torrent：“X”。原因：“partfile_write (/a) error: Bad file descriptor”'
        read = self.plugin._refresh_qb_error_reasons
        self.qbc.log_main.side_effect = [[dict(id=480, message=line, timestamp=self.clock.time() * 1000)],
                                         [], [dict(id=1, message=line)]]
        self.assertTrue(self.plugin._recent_partfile_error(read(self.downloader, 'qb')['X']))
        self.assertFalse(self.plugin._recent_partfile_error(read(self.downloader, 'qb')['X']))
        self.assertEqual(self.plugin._qb_log_last_id['qb'], 1)
        self.qbc.log_main.side_effect = TimeoutError
        for _ in range(3):
            read(self.downloader, 'qb')
        self.log.warning.assert_called_once()
        self.clock.sleep(901)
        read(self.downloader, 'qb')
        self.assertEqual(self.log.warning.call_count, 2)

    def test_invalid_time_nospace_permission_mount_do_not_rebuild(self):
        for value in (None, 'nan', 'garbage', -1, self.clock.time() + 1, self.clock.time() - 3601):
            self.assertFalse(self.plugin._recent_partfile_error(dict(op='partfile_read', ts=self.plugin._timestamp(value))))
        for error in ('No space left on device', 'Permission denied', 'No such file or directory', 'Read-only file system'):
            reason = self.plugin._parse_qb_file_error(f'Torrent: \"X\". Reason: partfile_write (/a) error: {error}')
            self.assertFalse(self.plugin._recent_partfile_error(dict(reason, ts=self.clock.time())))

    def test_same_name_disambiguated_by_absolute_path_and_files(self):
        first = self.torrent(files=[self.file('one/a.mkv')])
        second = self.torrent('second', files=[self.file('two/a.mkv')])
        self.plugin._ownership_torrents = [first, second]
        reasons = {first.name: {'file': str(self.root / 'one/a.mkv')}}
        self.assertTrue(self.plugin._error_for_torrent(self.downloader, first, reasons))
        self.assertFalse(self.plugin._error_for_torrent(self.downloader, second, reasons))
        reasons[first.name]['file'] = 'one/a.mkv'
        self.assertFalse(self.plugin._error_for_torrent(self.downloader, first, reasons))

    def test_exact_bencoded_info_dictionary_hashes(self):
        valid = self.plugin._valid_torrent_hash
        for info, digest in ((b'd4:name1:ae', hashlib.sha1), (b'd12:meta versioni2e4:name1:ae', hashlib.sha256)):
            payload = b'd7:comment6:4:info4:info' + info + b'e'
            self.assertTrue(valid(payload, digest(info).hexdigest()))
            for invalid in (payload + b'junk', payload[:-1], b'd4:infoi0ee', b'd4:info' + info + b'4:info' + info + b'e'):
                self.assertFalse(valid(invalid, digest(info).hexdigest()))
            self.assertFalse(valid(payload, '0' * 40))

    def test_b87b6f25_legacy_215_first_partfile_and_recovery(self):
        info = b'd4:name1:ae'
        key = hashlib.sha1(info).hexdigest()
        torrent = self.torrent(key, 'b87b6f25', state='error')
        self.plugin.data.update(error_torrents={key: dict(first=self.clock.time() - 100000, retries=215)},
                                moved_files_handled={key: dict(recheck_ts=self.clock.time() - 1)})
        self.qbc.log_main.return_value = [dict(id=480, timestamp=self.clock.time(),
            message='Torrent：“b87b6f25”。文件：“/data/a”。原因：“partfile_read (/data/.parts) error: Bad file descriptor”')]
        self.qbc.torrents_export.return_value = b'd4:info' + info + b'e'
        self.qbc.torrents_delete.side_effect = lambda **kwargs: self.torrents.pop(key)
        self.qbc.torrents_add.side_effect = lambda **kwargs: self.torrents.update({key: torrent})
        self.plugin._handle_error_torrents(self.downloader, [torrent], 'qb')
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes=key)
        self.qbc.torrents_recheck.assert_called_once()
        self.assertEqual(self.plugin.data['recovery_state_v2']['qb'][key]['attempts'], 1)
        self.assertEqual(self.plugin._rechecked_this_run, {key})
        self.assertFalse(self.plugin.data['partfile_pending'])
        self.assertFalse(list((self.root / '.qbp-inflight').glob('*.json')))

    def test_invalid_export_does_not_remove_session(self):
        torrent = self.torrent('b87b6f25' + '0' * 32, state='error')
        files = self.plugin._get_torrent_files(self.downloader, torrent.hash)
        self.qbc.torrents_export.return_value = b'd4:infod4:name1:aee'
        self.assertFalse(self.plugin._rebuild_corrupt_partfile_torrent(self.downloader, torrent, files, [], ''))
        self.qbc.torrents_delete.assert_not_called()

    def test_moved_error_backoff_and_shared_run_cap(self):
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        torrents = []
        for index in range(3):
            path = f'Pack{index}/e01.mkv'
            self.rows.append(self.row(path))
            torrents.append(self.torrent(str(index), state='error',
                            files=[self.file(path, progress=1), self.file(f'Pack{index}/e02.mkv')]))
        self.plugin._sync_moved_files(self.downloader, torrents)
        self.plugin._handle_error_torrents(self.downloader, torrents, 'qb')
        self.assertEqual(self.qbc.torrents_recheck.call_count, 2)
        self.assertEqual(self.qbc.torrents_file_priority.call_count, 3)
        for count, minutes in enumerate((60, 120, 240, 360, 360), 1):
            self.advance(minutes * 60 - 1)
            self.plugin._sync_moved_files(self.downloader, torrents[:1])
            self.assertEqual(self.qbc.torrents_recheck.call_count, count + 1)
            self.advance(1)
            self.plugin._sync_moved_files(self.downloader, torrents[:1])
            self.assertEqual(self.qbc.torrents_recheck.call_count, count + 2)

    def test_pending_recovery_consumes_slot_and_renews_lease(self):
        info = b'd4:name1:ae'
        key = hashlib.sha1(info).hexdigest()
        torrent = self.torrent(key, state='stoppedDL')
        backup = self.plugin.PARTFILE_BACKUP_DIR / f'rebuild_{key}.torrent'
        backup.parent.mkdir()
        backup.write_bytes(b'd4:info' + info + b'e')
        self.plugin.data['partfile_pending'] = {key: dict(downloader='qb', save_path=torrent.save_path,
            tops=['Pack'], phase='add_new', skip_indexes=[], orig_added_on=torrent.added_on,
            file_renames={'0': self.files[key][0].name})}
        self.plugin._recovery_count = 2
        self.plugin._recover_partfile_pending(self.downloader, 'qb')
        lease = self.root / '.qbp-inflight' / f'{key}.json'
        self.assertTrue(lease.exists())
        self.assertFalse(self.plugin._alive([torrent]))
        self.qbc.torrents_recheck.assert_not_called()
        self.advance(60)
        self.plugin._recover_partfile_pending(self.downloader, 'qb')
        others = [self.torrent(str(index), state='error') for index in range(2)]
        self.plugin._handle_error_torrents(self.downloader, others, 'qb')
        self.assertEqual(self.qbc.torrents_recheck.call_count, 2)
        self.assertFalse(lease.exists())

    def test_rebuild_requires_confirmed_priorities_before_recheck(self):
        info = b'd4:name1:ae'
        key = hashlib.sha1(info).hexdigest()
        torrent = self.torrent(key, state='stoppedDL', files=[self.file('Pack/one.mkv'), self.file('Pack/two.mkv')])
        backup = self.plugin.PARTFILE_BACKUP_DIR / f'rebuild_{key}.torrent'
        backup.parent.mkdir()
        backup.write_bytes(b'd4:info' + info + b'e')
        self.plugin.data['partfile_pending'] = {key: dict(downloader='qb', save_path=torrent.save_path,
            tops=['Pack'], phase='add_new', skip_indexes=[0], orig_added_on=torrent.added_on,
            file_renames={'0': 'Pack/one.mkv', '1': 'Pack/two.mkv'})}
        for accepted in (False, True):
            self.qbc.torrents_file_priority.return_value = accepted
            self.plugin._recover_partfile_pending(self.downloader, 'qb')
            self.assertIn(key, self.plugin.data['partfile_pending'])
            self.assertTrue(backup.exists())
            self.qbc.torrents_recheck.assert_not_called()
            self.advance(60)
        self.files[key][0].priority = 0
        self.plugin._recover_partfile_pending(self.downloader, 'qb')
        self.assertFalse(self.plugin.data['partfile_pending'])
        self.qbc.torrents_recheck.assert_called_once()

    def test_checking_states_keep_history_and_failed_recheck_not_counted(self):
        torrent = self.torrent(state='checkingResumeData')
        self.plugin.data['error_torrents'] = {'old': {'first': self.clock.time() - 30}}
        for state in ('checkingResumeData', 'checkingDL'):
            torrent.state = state
            self.plugin._handle_error_torrents(self.downloader, [torrent], 'qb')
            self.assertIn('old', self.plugin.data['error_torrents'])
        torrent.state = 'error'
        self.qbc.torrents_recheck.side_effect = TimeoutError
        self.plugin._handle_error_torrents(self.downloader, [torrent], 'qb')
        self.assertEqual(self.plugin._recovery_entry('old')['attempts'], 0)
        self.assertFalse(self.plugin._rechecked_this_run)

    def test_regular_recheck_cooldown_legacy_rebuild_timestamp(self):
        torrent = self.torrent(state='error')
        self.plugin.data['partfile_rebuilt'] = {'old': {'ts': self.clock.time() - 10}}
        self.plugin._handle_error_torrents(self.downloader, [torrent], 'qb')
        self.qbc.torrents_recheck.assert_not_called()
        self.assertEqual(self.plugin._recovery_entry('old')['attempts'], 0)
        self.advance(3590)
        self.plugin._handle_error_torrents(self.downloader, [torrent], 'qb')
        self.qbc.torrents_recheck.assert_called_once()
        self.assertEqual(self.plugin._recovery_entry('old')['attempts'], 1)

    def test_new_move_priority_changes_while_recheck_cools(self):
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        path = 'Pack/E02.mkv'
        torrent = self.torrent(state='error', files=[self.file(path, progress=1), self.file('Pack/E03.mkv')])
        self.rows = [self.row(path)]
        self.plugin.data['moved_files_handled'] = {'old': {'recheck_ts': self.clock.time() - 30}}
        self.plugin._sync_moved_files(self.downloader, [torrent])
        self.qbc.torrents_file_priority.assert_called_once_with(torrent_hash='old', file_ids=[0], priority=0)
        self.qbc.torrents_recheck.assert_not_called()
        self.assertEqual(self.plugin.data['file_upload_guard']['qb']['old']['skipped'], [0])

    def test_io_queue_observe_once_preserves_strikes_and_cache_overload_limits(self):
        self.plugin._enable_disk_monitor = True
        self.plugin._rechecked_this_run.add('old')
        data = dict(avg_cache_overload=10, avg_io_jobs=9000, avg_dl_speed=100 * 1024 ** 2)
        self.plugin._continuous_monitor_system = Mock(return_value=(True, data, None))
        self.plugin.data.update(io_meta={'qb': {'strikes': 1}}, io_limit={'qb': 10000})
        self.downloader.get_speed_limit.return_value = (10000, 0)
        self.plugin._monitor_disk_and_io(self.downloader, 'qb')
        self.assertEqual(self.plugin.data['io_meta']['qb']['strikes'], 1)
        self.downloader.set_speed_limit.assert_not_called()
        self.downloader.get_speed_limit.return_value = (0, 0)
        self.plugin.data.update(io_meta={}, io_limit={})
        data['avg_cache_overload'] = 90
        self.plugin._monitor_disk_and_io(self.downloader, 'qb')
        self.plugin._monitor_disk_and_io(self.downloader, 'qb')
        self.downloader.set_speed_limit.assert_called_once()


class OwnershipTests(OptimizerCase):
    def test_files_userlist_mappings_attributes_and_no_metadata(self):
        self.torrent(files=[{'name': 'one.mkv', 'id': 8, 'size': 1200}, self.file('two.mkv', index=10)])
        status, files = self.plugin._get_torrent_files_state(self.downloader, 'old')
        self.assertEqual(status, 'READY')
        self.assertEqual([file.index for file in files], [8, 10])
        self.files['old'] = []
        self.assertEqual(self.plugin._get_torrent_files_state(self.downloader, 'old'), ('NO_METADATA', []))
        self.downloader.get_files.assert_not_called()

    def test_confirm_404_once_and_fail_closed_for_500_timeout(self):
        self.torrent()
        for error in (NotFound404Error(), RuntimeError('500'), TimeoutError()):
            self.qbc.torrents_files.side_effect = error
            self.assertEqual(self.plugin._get_torrent_files_state(self.downloader, 'old'), ('UNKNOWN', []))
        self.qbc.torrents_files.side_effect = NotFound404Error()
        self.qbc.torrents_info.side_effect = TimeoutError()
        self.assertEqual(self.plugin._get_torrent_files_state(self.downloader, 'old')[0], 'UNKNOWN')
        self.qbc.torrents_info.side_effect = self.info
        self.torrents.clear()
        self.log.reset_mock()
        for _ in range(2):
            self.assertEqual(self.plugin._get_torrent_files_state(self.downloader, 'old'), ('GONE', []))
        self.assertIn('old', self.plugin._external_gone_hashes)
        self.log.warning.assert_not_called()
        self.log.debug.assert_called_once()

    def test_strict_no_payload(self):
        neighbor = self.torrent('meta', state='metaDL', files=[])
        ownership = self.plugin._ownership
        self.assertEqual(ownership(neighbor, 'NO_METADATA', [], set())[0], 'NO_PAYLOAD')
        for field, value in [('state', 'queuedDL'), ('completed', None), ('completed', '0'), ('downloaded', False),
                             ('downloaded', 1), ('content_path', str(self.root / 'data'))]:
            other = deepcopy(neighbor)
            setattr(other, field, value)
            self.assertEqual(ownership(other, 'NO_METADATA', [], set())[0], 'INITIALIZING')
        del neighbor.downloaded
        self.assertNotEqual(ownership(neighbor, 'NO_METADATA', [], set())[0], 'NO_PAYLOAD')
        neighbor.downloaded = 0
        self.assertEqual(ownership(neighbor, 'UNKNOWN', [], set())[0], 'UNKNOWN')
        self.assertNotEqual(ownership(neighbor, 'NO_METADATA', [], {'meta'})[0], 'NO_PAYLOAD')

    def test_no_payload_allowed_but_pending_unactionable_owner_blocks(self):
        neighbor = self.torrent('meta', state='metaDL', files=[])
        for key in ('replacement_pending', 'partfile_pending', None):
            self.advance(1)
            torrent = self.torrent()
            self.plugin.data.pop('replacement_pending', None)
            self.plugin.data.pop('partfile_pending', None)
            if key:
                self.plugin.data[key] = {'meta': {'downloader': 'qb'}}
            self.assertNotIn(neighbor, self.plugin._alive([neighbor]))
            self.assertTrue(self.plugin._delete_torrent(self.downloader, torrent, [torrent], ''))
            self.assertEqual(self.qbc.torrents_delete.call_args.kwargs['delete_files'], key is None)

    def test_delete_no_own_tops_priority_zero_overlap_alias_parent_and_temp(self):
        torrent = self.torrent(files=[])
        self.assertFalse(self.plugin._delete_torrent(self.downloader, torrent, [], ''))
        self.qbc.torrents_delete.assert_not_called()
        for own, peer, roots in [('Pack', 'Pack/movie.mkv', {}), ('a.mkv.!qB', 'a.mkv', {}),
                                 ('a.mkv', 'a.mkv.!qB', {}), ('Pack/foo', 'video', {'save_path': str(self.root / 'Pack')}),
                                 ('a.mkv', 'a.mkv', {'save_path': '/different', 'temp_path': str(self.root)})]:
            with self.subTest(own=own, peer=peer):
                self.advance(1)
                torrent = self.torrent(files=[self.file(own)])
                self.torrent('peer', files=[self.file(peer, priority=0)], **roots)
                self.assertTrue(self.plugin._delete_torrent(self.downloader, torrent, [], ''))
                self.assertFalse(self.qbc.torrents_delete.call_args.kwargs['delete_files'])
        self.advance(1)
        self.torrents.pop('peer')
        torrent = self.torrent(files=[*self.files['old'], self.file('extra', priority=0)])
        self.assertTrue(self.plugin._delete_torrent(self.downloader, torrent, [], ''))
        self.assertFalse(self.qbc.torrents_delete.call_args.kwargs['delete_files'])

    def test_snapshot_failure_record_only_and_delete_timeout_no_retry(self):
        torrent = self.torrent()
        self.qbc.torrents_info.side_effect = [TimeoutError(), [torrent], [torrent]]
        self.qbc.torrents_delete.side_effect = TimeoutError
        self.assertFalse(self.plugin._delete_torrent(self.downloader, torrent, [], ''))
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='old')
        self.downloader.delete_torrents.assert_not_called()
        self.qbc.torrents_info.side_effect = [[torrent], []]
        self.assertTrue(self.plugin._delete_torrent(self.downloader, torrent, [], ''))


class ReplacementTests(OptimizerCase):
    def submit_pending(self):
        torrent = self.torrent()
        self.search.process.return_value = [self.candidate()]
        def submit(**kwargs):
            entry = self.plugin.data['replacement_pending']['old']
            self.assertIsNone(entry['new_hash'])
            self.assertEqual(entry['candidate_tmdbid'], 42)
            self.assertIs(kwargs['context'].media_info, self.media)
            return 'new'
        self.submit.side_effect = submit
        self.assertFalse(self.replace(torrent)[0])
        self.assertEqual(self.clock.time(), 1800000005)
        self.assertEqual(self.plugin.data['replacement_pending']['old']['new_hash'], 'new')
        return torrent

    def test_pending_short_poll_no_resubmit_and_ready(self):
        torrent = self.submit_pending()
        self.replace(torrent)
        self.submit.assert_called_once()
        self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time())
        self.reconcile()
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.assertFalse(list((self.root / '.qbp-inflight').glob('replacement_*.json')))
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')

    def test_ready_shared_data_preserved(self):
        self.submit_pending()
        self.torrent('new', 'Knot.2021.2160p', files=self.files['old'], added_on=self.clock.time())
        self.reconcile()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='old')

    def test_pending_second_new_file_read_failure_aborts_delete(self):
        self.submit_pending()
        self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time())
        original = self.qbc.torrents_files.side_effect
        reads = []
        def fail_at_deletion(torrent_hash):
            if torrent_hash == 'new':
                reads.append(torrent_hash)
                if len(reads) == 2:
                    raise TimeoutError()
            return original(torrent_hash)
        self.qbc.torrents_files.side_effect = fail_at_deletion
        self.reconcile()
        self.assertEqual(len(reads), 2)
        self.assertIn('old', self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()
        self.advance(30)
        self.reconcile()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='old')

    def test_unaffordable_or_invalid_candidate_is_not_an_empty_search(self):
        torrent = self.torrent()
        for results in ([self.candidate(size=500 * GIB)], [self.candidate(size=0)],
                        [self.candidate(seeders='unknown')], [Obj()], {}, 'failure'):
            self.search.process.return_value = results
            self.assertFalse(self.replace(torrent)[0])
            self.assertNotEqual(self.plugin.data['replacement_miss']['old']['reason'], 'NO_CANDIDATE')
            self.advance(21601)
        self.submit.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_pending_expiry_and_api_exceptions(self):
        self.submit_pending()
        self.advance(895)
        self.qbc.torrents_info.side_effect = TimeoutError()
        self.reconcile()
        self.assertIn('old', self.plugin.data['replacement_pending'])
        self.qbc.torrents_info.side_effect = self.info
        self.reconcile()
        self.assertIn('old', self.plugin.data['replacement_miss'])
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_pending_file_api_failure_then_mismatched_file_identity(self):
        self.submit_pending()
        self.torrent('new', 'Knot.2021.2160p', files=[self.file('Ready.OR.Knot.2021.mkv')], added_on=self.clock.time())
        original = self.qbc.torrents_files.side_effect
        self.qbc.torrents_files.side_effect = TimeoutError()
        self.reconcile()
        self.assertIn('old', self.plugin.data['replacement_pending'])
        self.qbc.torrents_files.side_effect = original
        self.reconcile()
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.assertEqual(self.plugin.data['replacement_miss']['old']['reason'], 'IDENTITY_UNCONFIRMED')
        self.qbc.torrents_delete.assert_not_called()

    def test_mismatched_movie_filename_without_year_does_not_pass(self):
        self.submit_pending()
        self.torrent('new', 'Knot.2021.2160p', files=[self.file('Ready.OR.Knot.mkv')], added_on=self.clock.time())
        self.reconcile()
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_pending_lease_and_late_ready_not_deleted(self):
        self.submit_pending()
        lease = next((self.root / '.qbp-inflight').glob('replacement_*.json'))
        data = json.loads(lease.read_text())
        self.assertEqual(data['new_hash'], 'new')
        self.assertEqual(data['tops'], ['Knot.2021.1080p.mkv'])
        self.advance(900)
        self.torrent('new', 'Knot.2021.2160p', added_on=self.clock.time())
        self.reconcile()
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_pending_ready_disc_and_no_hash_crash_recovery(self):
        self.submit_pending()
        self.torrent('new', 'Knot.2021.2160p', files=[self.file('pack/BDMV/STREAM/01.m2ts')], added_on=self.clock.time())
        pending = deepcopy(self.plugin.data['replacement_pending'])
        self.reconcile()
        self.assertFalse(self.plugin.data['replacement_pending'])
        pending['old']['new_hash'] = None
        self.plugin.data['replacement_pending'] = pending
        self.advance(30)
        self.reconcile()
        self.assertTrue(self.plugin.data['replacement_pending'])
        self.advance(900)
        self.reconcile()
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_candidate_recognition_api_failure_and_unknown_media_do_not_drop(self):
        torrent = self.torrent()
        self.search.process.return_value = [self.candidate()]
        self.recognize.side_effect = [self.media, TimeoutError()]
        self.assertFalse(self.replace(torrent)[0])
        self.advance(21601)
        self.recognize.side_effect = [self.media, Obj(type=MediaType.UNKNOWN, title='Knot', year=2021, tmdb_id=42)]
        self.assertFalse(self.replace(torrent)[0])
        self.submit.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_old_readded_or_gone_with_no_torrents(self):
        torrent = self.submit_pending()
        pending = deepcopy(self.plugin.data['replacement_pending'])
        torrent.added_on += 1
        self.reconcile()
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.torrents.clear()
        self.plugin.data['replacement_pending'] = pending
        self.plugin._optimize_torrents_locked()
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_new_disappears_after_metadata_wait(self):
        self.submit_pending()
        self.torrent('new', 'Knot.2021.2160p', state='metaDL', files=[], added_on=self.clock.time())
        self.reconcile()
        self.assertIn('old', self.plugin.data['replacement_pending'])
        self.torrents.pop('new')
        self.reconcile()
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_pending_wrong_episode_and_disc_preserve_original(self):
        self.submit_pending()
        self.plugin.data['replacement_pending']['old']['episodes'] = [29]
        self.torrent('new', 'Knot.2021.2160p', files=[self.file('Pack/E15.mkv')], added_on=self.clock.time())
        self.reconcile()
        self.assertFalse(self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()
        for name in ('Film.iso', 'Pack/BDMV/STREAM/01.m2ts', 'Pack/VIDEO_TS/VIDEO_TS.VOB'):
            self.assertTrue(self.plugin._disc_files([{'name': name}]))

    def test_false_tuple_same_hash_and_submission_error_do_not_delete(self):
        torrent = self.torrent()
        self.search.process.return_value = [self.candidate()]
        for result in ((False, None), (True, 'old'), (True, 'OLD')):
            self.advance(21601)
            with patch.object(self.plugin, '_download_torrent', return_value=result) as submit:
                self.assertFalse(self.replace(torrent)[0])
                submit.assert_called_once()
                self.assertFalse(self.plugin.data['replacement_pending'])
        self.qbc.torrents_delete.assert_not_called()

    def test_identity_unconfirmed_cooldown_emergency_disabled_and_old_miss(self):
        torrent = self.torrent()
        self.plugin.data['replacement_miss'] = {'old': {'ts': self.clock.time()}}
        self.assertFalse(self.replace(torrent)[0])
        self.advance(21601)
        self.plugin._emergency_low_disk = True
        self.assertFalse(self.replace(torrent)[0])
        self.plugin._emergency_low_disk = False
        self.plugin._enable_auto_redownload = False
        self.assertFalse(self.replace(torrent)[0])
        self.plugin._enable_auto_redownload = True
        self.recognize.return_value = None
        self.assertEqual(self.replace(torrent)[1]['reason'], 'IDENTITY_UNCONFIRMED')
        self.assertFalse(self.plugin.data['replacement_miss']['old']['identity_verified'])
        self.search.process.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_search_exception_vs_verified_empty_result(self):
        torrent = self.torrent()
        self.search.process.side_effect = TimeoutError
        self.assertFalse(self.replace(torrent)[0])
        self.assertFalse(self.plugin.data['replacement_miss']['old']['search_succeeded'])
        self.qbc.torrents_delete.assert_not_called()
        self.advance(21601)
        self.search.process.side_effect = None
        self.assertTrue(self.replace(torrent)[0])
        self.qbc.torrents_delete.assert_called_once()

    def test_exact_title_not_substring_and_conflicting_history(self):
        torrent = self.torrent()
        self.search.process.return_value = [self.candidate('Ready.OR.Knot.2021.2160p')]
        self.assertEqual(self.replace(torrent)[1]['reason'], 'IDENTITY_UNCONFIRMED')
        self.assertTrue(all('metainfo' in call.kwargs for call in self.recognize.call_args_list))
        self.advance(21601)
        self.downloads.get_by_hash.return_value = Obj(tmdbid=42, type='电影', year=2019, title='Knot')
        self.recognize.return_value = Obj(tmdb_id=19, type=MediaType.TV, title='Knot', year=1967)
        self.assertIsNone(self.plugin._recognize_for_redownload('old', Meta('Knot.1967.S01E01')))
        self.submit.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

    def test_requested_episode_requires_explicit_pack_or_actual_coverage(self):
        self.media.type = MediaType.TV
        info = dict(name='Knot.2021.S01.1080p', episodes=[29], hash='old', available_bytes=5000, original_media=self.media)
        for marker, accept in (('', False), ('E15', False), ('E29', True), ('.Complete', True)):
            result = self.candidate(f'Knot.2021.S01{marker}.2160p')
            best, _ = self.plugin._select_best_torrent([result], info, Meta(info['name']))
            self.assertEqual(best is not None, accept)

    def test_disc_boundaries_and_candidate_files(self):
        for title in ('2160p_BDMV_FULL', 'UHD ISO', 'Film_ISO', 'Film.iso', '[ISO]', 'ＵＨＤ＿ＩＳＯ',
                      'Blu-ray Disc', 'Complete_UHD', 'BD_100', 'DVD9', 'VIDEO_TS', '蓝光原盤'):
            self.assertTrue(self.plugin._full_disc(title), title)
        for title in ('ISO 9001', 'Film ISO 9001', 'ISOlation', 'Film.REMUX', 'Film.BluRay.x265'):
            self.assertFalse(self.plugin._full_disc(title), title)
            self.assertFalse(self.plugin._full_disc('Film', title), title)
        self.assertTrue(self.plugin._full_disc('Film', 'Source UHD ISO'))
        self.assertFalse(self.plugin._full_disc('Film', 'Example ISO standard'))
        info = dict(name='Knot.2021.1080p', available_bytes=5000, original_media=self.media)
        best, _ = self.plugin._select_best_torrent([self.candidate(files=['Pack/BDMV/index.bdmv'])], info, Meta(info['name']))
        self.assertIsNone(best)

    def test_unrecognized_clean_skips_metadata_and_never_deletes(self):
        self.plugin._enable_unrecognized_clean = True
        self.recognize.return_value = None
        torrents = [self.torrent('meta', state='metaDL'), self.torrent('empty', files=[]), self.torrent()]
        self.plugin.data['unrecognized_seen'] = {'old': self.clock.time() - 7200}
        self.plugin._clean_unrecognized_torrents(self.downloader, torrents, 'qb')
        self.recognize.assert_called_once()
        self.qbc.torrents_delete.assert_not_called()


class UploadGuardTests(OptimizerCase):
    def test_e29_and_e15_never_recheck_restart_replace_or_delete(self):
        self.plugin._enable_spool_guard = True
        self.sample(100)
        media = ['Pack/S01E29.mkv', 'Pack/S01E15.mkv']
        torrent = self.torrent(state='error', files=[self.file(name, progress=1) for name in media] + [self.file('S01E30.mkv')],
                               progress=0.7, completion_on=self.clock.time() - 3600)
        self.rows = [self.row(name) for name in media]
        self.write_receipts(self.receipt(self.rows[0], bytes_uploaded=800, size=800),
                            self.receipt(self.rows[1], task_status='RUNNING'))
        self.plugin._sync_moved_files(self.downloader, [torrent])
        self.plugin._handle_error_torrents(self.downloader, [torrent], 'qb')
        self.assertFalse(self.replace(torrent)[0])
        self.assertFalse(self.plugin._start_guarded(self.downloader, torrent))
        guard = self.plugin.data['file_upload_guard']['qb']['old']
        self.assertEqual(guard['states']['0'], 'UPLOAD_PENDING')
        self.assertEqual(guard['states']['1'], 'UPLOAD_PENDING')
        self.assertEqual(guard['initial_selected'], [0, 1, 2])
        self.downloader.stop_torrents.assert_called_once()
        self.qbc.torrents_recheck.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()
        self.qbc.torrents_export.assert_not_called()
        self.downloader.start_torrents.assert_not_called()
        self.submit.assert_not_called()

    def test_latest_failure_wins_across_all_history_sources(self):
        path = 'Pack/E29.mkv'
        torrent = self.torrent(files=[self.file(path, progress=1)])
        success = self.row(path)
        self.history.get_by_src.return_value = success
        self.history.list_by_hash.return_value = [success]
        self.history.list_success_by_src.return_value = [success]
        self.rows = [self.row(path, id=3, status=False), self.row(path, id=4, ts=success.ts - 1)]
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertEqual(self.plugin.data['file_upload_guard']['qb']['old']['states']['0'], 'TRANSFER_FAILED')

    def test_local_file_vanishes_even_if_qb_resets_progress(self):
        path = 'S01E29.mkv'
        torrent = self.torrent(files=[self.file(path)])
        (self.root / path).write_bytes(b'data')
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        (self.root / path).rename(self.root / 'recovery')
        self.advance(30)
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
        self.advance(86400)
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertEqual(self.plugin.data['file_upload_guard']['qb']['old']['unresolved'], [0])
        self.rows = [self.row(path)]
        self.advance(30)
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        self.assertEqual(self.plugin.data['file_upload_guard']['qb']['old']['unresolved'], [])

    def test_failed_other_sidecar_record_blocks_finished_shell(self):
        torrent = self.torrent(progress=1, completion_on=self.clock.time() - 7200, files=[self.file('Pack/video.mkv', progress=1)])
        self.history.list_by_hash.return_value = [self.row('Pack/video.mkv'), self.row('Pack/[欧米伽].ass', status=False)]
        self.assertFalse(self.plugin._clean_moved_torrents(self.downloader, [torrent], 'qb'))
        self.qbc.torrents_delete.assert_not_called()

    def test_directory_query_includes_failed_subtitle_from_another_hash(self):
        torrent = self.torrent(progress=1, completion_on=self.clock.time() - 7200, files=[self.file('Pack/video.mkv', progress=1)])
        self.history.list_by_hash.return_value = [self.row('Pack/video.mkv')]
        self.rows = [self.row('Pack/[欧米伽].ass', status=False, download_hash='another')]
        self.assertFalse(self.plugin._clean_moved_torrents(self.downloader, [torrent], 'qb'))
        source = self.modules['app.db.models.transferhistory'].TransferHistory.src
        source.startswith.assert_called_once_with(str(self.root / 'Pack') + '/', autoescape=True)
        self.qbc.torrents_delete.assert_not_called()

    def test_normal_unstarted_absence_is_not_a_disappeared_episode(self):
        torrent = self.torrent(files=[self.file('Pack/E29.mkv'), self.file('Pack/E30.mkv')])
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        self.downloader.stop_torrents.assert_not_called()

    def test_no_blind_completion_and_unreadable_history(self):
        torrent = self.torrent(progress=1, completion_on=self.clock.time() - 7200)
        self.assertFalse(self.plugin._clean_moved_torrents(self.downloader, [torrent], 'qb'))
        self.qbc.torrents_delete.assert_not_called()
        self.advance(60)
        self.history.list_by_hash.side_effect = RuntimeError('db')
        self.assertTrue(self.plugin._upload_blocked(self.downloader, torrent))

    def test_disappearance_between_initial_scan_and_recheck(self):
        path = 'Pack/E29.mkv'
        torrent = self.torrent(files=[self.file(path, progress=0.5)], state='error')
        (self.root / 'Pack').mkdir()
        video = self.root / path
        video.write_bytes(b'partial')
        self.assertFalse(self.plugin._upload_blocked(self.downloader, torrent))
        video.rename(self.root / 'recovery')
        self.plugin._handle_error_torrents(self.downloader, [torrent], 'qb')
        self.downloader.stop_torrents.assert_called_once_with(ids=['old'])
        self.qbc.torrents_recheck.assert_not_called()
        self.downloader.start_torrents.assert_not_called()

    def test_strong_receipt_fields_missing_stale_incomplete_and_newer_waiting(self):
        self.plugin._enable_spool_guard = True
        torrent = self.torrent()
        file = self.files['old'][0]
        row = self.row(file.name)
        def evidence():
            return self.plugin._classify_transfer_evidence(torrent, file, [row])
        self.assertEqual(evidence(), 'UNKNOWN')
        self.write_receipts(self.receipt(row), age=120)
        self.assertEqual(evidence(), 'UNKNOWN')
        self.write_receipts(self.receipt(row), complete=False)
        self.assertEqual(evidence(), 'UNKNOWN')
        for field, bad in [('size', 0), ('bytes_uploaded', 0), ('status', 'PENDING'), ('phase', 'MOVING'),
                           ('account_id', 'wrong'), ('target_path', '/other'), ('uploaded_at', None),
                           ('task_status', 'WAITING')]:
            self.write_receipts(self.receipt(row, **{field: bad}))
            self.assertNotEqual(evidence(), 'CONFIRMED', field)
        self.write_receipts(self.receipt(row), self.receipt(row, uploaded_at=None, task_status='WAITING',
                                                            updated_at=self.clock.time()))
        self.assertEqual(evidence(), 'UPLOAD_PENDING')
        self.write_receipts(self.receipt(row), self.receipt(row, task_status='FAILED'))
        self.assertEqual(evidence(), 'UPLOAD_PENDING')
        self.write_receipts(self.receipt(row))
        self.assertEqual(evidence(), 'CONFIRMED')

    def test_couture_cross_seed_and_residual_nfo_record_only(self):
        self.plugin._enable_spool_guard = True
        self.sample(20)
        self.media.title, self.media.year = 'Couture', 2025
        path = 'Couture.2025/main.mkv'
        (self.root / 'Couture.2025').mkdir()
        (self.root / 'Couture.2025/info.nfo').write_text('info')
        torrent = self.torrent(name='Couture.2025', state='stoppedUP', progress=1, completion_on=self.clock.time() - 2000,
                               files=[self.file(path, progress=1), self.file('Couture.2025/info.nfo', progress=1)])
        row = self.row(path, download_hash='removed-cross-seed')
        self.rows = [row]
        self.write_receipts(self.receipt(row))
        self.assertEqual(self.plugin._clean_moved_torrents(self.downloader, [torrent], 'qb'), 1)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='old')
        row.size -= 1
        self.assertEqual(self.plugin._classify_transfer_evidence(torrent, self.files['old'][0], [row]), 'UNKNOWN')

    def test_failed_omega_subtitle_keep_tag_and_partial_block_shell_cleanup(self):
        video, subtitle = 'Pack/video.mkv', 'Pack/[欧米伽].ass'
        (self.root / 'Pack').mkdir()
        (self.root / subtitle).write_text('sub')
        torrent = self.torrent(files=[self.file(video, progress=1), self.file(subtitle, progress=1)],
                               state='pausedUP', progress=1, completion_on=self.clock.time() - 7200)
        self.rows = [self.row(video), self.row(subtitle, status=False)]
        self.assertEqual(self.plugin._clean_moved_torrents(self.downloader, [torrent], 'qb'), 0)
        self.rows[1].status = True
        torrent.tags = 'keep'
        self.assertEqual(self.plugin._clean_moved_torrents(self.downloader, [torrent], 'qb'), 0)
        torrent.tags = ''
        (self.root / 'Pack/hidden.nfo.!qB').touch()
        self.assertEqual(self.plugin._clean_moved_torrents(self.downloader, [torrent], 'qb'), 0)
        self.qbc.torrents_delete.assert_not_called()


class SchedulerTests(OptimizerCase):
    def test_form_defaults_and_persistence(self):
        form, defaults = self.plugin.get_form()
        self.assertFalse(defaults['enable_spool_guard'])
        for key in self.plugin.SPOOL_DEFAULTS:
            self.assertIn(key, defaults)
            self.assertIn(key, str(form))
        self.plugin.init_plugin(dict(downloaders=['qb'], onlyonce=True, enable_spool_guard=True,
                                     spool_status_file=str(self.status), custom='keep'))
        config = self.plugin.update_config.call_args.args[0]
        self.assertFalse(config['onlyonce'])
        self.assertEqual(config['custom'], 'keep')
        self.assertTrue(config['enable_spool_guard'])
        self.assertEqual(config['spool_status_file'], str(self.status))

    def test_seq_dl_bingbing_1578_pause_and_two_completed_full(self):
        files = [self.file(f'破冰行动/S01E{index:02}.mkv', size=int(5.26 * GIB), progress=0.2) for index in range(1, 11)]
        (self.root / '破冰行动').mkdir()
        for file in files:
            (self.root / file.name).touch()
        files.append(self.file('破冰行动/cover.jpg', progress=1))
        (self.root / files[-1].name).touch()
        torrent = self.torrent(name='破冰行动', files=files, seq_dl=True)
        def weight():
            info = self.plugin._remaining_download_info(self.downloader, torrent)
            return self.plugin._effective_download_weight(self.downloader, torrent, info, {'old'}) / GIB
        for state in ('downloading', 'stalledDL', 'forcedDL', 'queuedDL', 'stoppedDL', 'pausedDL'):
            torrent.state = state
            self.assertAlmostEqual(weight(), 15.78, places=4)
        files[0].progress = 1
        self.advance(30)
        self.assertAlmostEqual(weight(), 15.78, places=4)
        files[1].progress = 1
        self.advance(30)
        self.assertAlmostEqual(weight(), 5.26 * 0.8 * 8, places=4)

    def test_seq_falls_back_on_unreadable_backlog_or_pressure(self):
        files = [self.file(f'E{index}.mkv', size=GIB) for index in range(6)]
        torrent = self.torrent(files=files, seq_dl=True)
        for condition in ('unreadable', 'backlog', 'pressure'):
            self.advance(1)
            torrent.save_path = str(self.root / 'not-mounted') if condition == 'unreadable' else str(self.root)
            self.plugin._enable_spool_guard = condition == 'pressure'
            self.rows = [self.row('E1.mkv', status=False)] if condition == 'backlog' else []
            info = self.plugin._remaining_download_info(self.downloader, torrent)
            self.assertEqual(self.plugin._effective_download_weight(self.downloader, torrent, info, set()), 6 * GIB)

    def test_manual_paused_never_claimed_or_probed(self):
        torrent = self.torrent(state='pausedDL')
        self.plugin._enable_download_threshold = True
        self.plugin._fetch_qb_server_state = Mock(return_value={'free_space_on_disk': 100 * GIB})
        self.assertFalse(self.plugin._never_started(torrent))
        self.plugin._manage_download_threshold(self.downloader, [torrent], 'qb')
        self.assertNotIn('old', self.plugin.data['threshold_paused'])
        self.plugin._probe_new_torrents(self.downloader, [torrent], {}, set(), '')
        self.downloader.start_torrents.assert_not_called()
        self.qbc.torrents_set_force_start.assert_not_called()
        self.plugin.data['threshold_paused'] = ['old']
        self.assertTrue(self.plugin._never_started(torrent))

    def test_oversize_once_24h_and_clear_after_two_normal_rounds(self):
        torrent = self.torrent()
        notified = set()
        def check(oversize=True):
            return self.plugin._oversize_alerts([(torrent, 1000)] if oversize else [], ['old'], notified, self.clock.time())
        self.assertTrue(check())
        self.clock.sleep(86399)
        self.assertFalse(check())
        self.clock.sleep(1)
        self.assertTrue(check())
        self.assertEqual(self.log.warning.call_count, 2)
        check(False)
        self.assertIn('old', notified)
        check(False)
        self.assertNotIn('old', notified)

    def test_metadata_max_two_excluded_from_ema_and_knapsack(self):
        torrents = [self.torrent(str(index), state='metaDL', files=[]) for index in range(3)]
        self.plugin._schedule_metadata(self.downloader, torrents)
        self.downloader.stop_torrents.assert_called_once_with(ids=['2'])
        self.assertEqual(self.plugin._alive(torrents), [])
        self.plugin._enable_download_threshold = True
        self.plugin._fetch_qb_server_state = Mock(return_value={'free_space_on_disk': 100 * GIB})
        self.plugin._manage_download_threshold(self.downloader, torrents, 'qb')
        self.assertFalse(self.plugin.data['speed_ema'])
        self.assertFalse(self.plugin.data['wait_credit'])
        self.assertFalse(self.plugin.data['oversize_notified'])

    def test_metadata_backoff_and_24h_alert(self):
        torrent = self.torrent(state='metaDL', files=[])
        def schedule():
            self.plugin._schedule_metadata(self.downloader, [torrent])
        schedule()
        for attempt, minutes in enumerate((30, 60, 120, 360), 1):
            self.advance(900)
            schedule()
            entry = self.plugin.data['metadata_wait']['qb']['old']
            self.assertEqual(entry['attempts'], attempt)
            self.assertEqual(entry['until'] - self.clock.time(), minutes * 60)
            torrent.state = 'stoppedDL'
            self.advance(minutes * 60 - 1)
            schedule()
            self.assertEqual(self.downloader.start_torrents.call_count, attempt - 1)
            self.advance(1)
            schedule()
            self.assertEqual(self.downloader.start_torrents.call_count, attempt)
            torrent.state = 'metaDL'
        self.advance(86400)
        schedule()
        self.plugin._send.assert_called_once()

    def test_metadata_unknown_not_resumed(self):
        torrent = self.torrent(state='pausedDL', files=[])
        self.plugin.data['metadata_wait'] = {'qb': {'old': dict(first=self.clock.time(), paused=True)}}
        self.qbc.torrents_files.side_effect = TimeoutError
        self.plugin._schedule_metadata(self.downloader, [torrent])
        self.downloader.start_torrents.assert_not_called()
        self.assertEqual(self.plugin._alive([torrent]), [])

    def test_metadata_ready_respects_pause_origin_and_threshold(self):
        manual = self.torrent('manual', state='pausedDL')
        managed = self.torrent('managed', state='stoppedDL')
        self.plugin._enable_download_threshold = True
        self.plugin.data['metadata_wait'] = {'qb': {
            'manual': dict(first=self.clock.time(), paused=False),
            'managed': dict(first=self.clock.time(), paused=True)}}
        self.plugin._schedule_metadata(self.downloader, [manual, managed])
        self.assertEqual(self.plugin.data['threshold_paused'], ['managed'])
        self.assertEqual(self.plugin._alive([manual, managed]), [managed])
        self.downloader.start_torrents.assert_not_called()

    def test_spool_fail_closed_restart_duplicate_sample_and_two_fresh_lows(self):
        self.plugin._enable_spool_guard = True
        self.assertTrue(self.plugin._spool_blocked())
        self.sample(880)
        self.assertTrue(self.plugin._spool_blocked())
        self.advance(15)
        self.sample(750)
        self.assertTrue(self.plugin._spool_blocked())
        saved = self.plugin.data
        self.plugin = self.module.QbOptimizerPlus()
        self.plugin.init_plugin(dict(downloaders=['qb'], enable_spool_guard=True, spool_status_file=str(self.status)))
        self.plugin._current_downloader = 'qb'
        self.plugin.data = saved
        self.assertTrue(self.plugin._spool_blocked())
        self.advance(15)
        self.sample(730, admission_rejected=True)
        self.assertTrue(self.plugin._spool_blocked())
        self.advance(1201)
        self.assertTrue(self.plugin._spool_blocked())
        self.sample(730, rejected_total=1)
        self.assertTrue(self.plugin._spool_blocked())
        for count in (1, 2):
            self.advance(15)
            self.sample(750, rejected_total=1)
            self.assertEqual(self.plugin._spool_blocked(), count < 2)
        self.assertEqual(self.plugin._spool_thaw_slots, 2)

    def test_spool_predictive_budget_includes_age_and_completion(self):
        self.plugin._enable_spool_guard = True
        self.sample(700, in_flight_completing=5 * GIB, sampled_at=self.clock.time() - 15)
        self.assertFalse(self.plugin._spool_blocked())
        self.assertEqual(self.plugin._spool_admit_bytes, 175 * GIB - 315 * 125 * 1024 ** 2)
        self.sample(850)
        self.assertTrue(self.plugin._spool_blocked())
        self.assertEqual(self.plugin._spool_admit_bytes, 0)

    def test_freeze_all_start_force_probe_and_replacement_paths(self):
        self.plugin._enable_spool_guard = True
        self.sample(900)
        torrent = self.torrent()
        self.plugin._apply_spool_guard(self.downloader, [torrent])
        self.downloader.stop_torrents.assert_called_once()
        self.assertFalse(self.plugin._start_guarded(self.downloader, torrent))
        self.assertFalse(self.plugin._set_force_start(self.downloader, ['old'], True))
        self.assertFalse(self.plugin._probe_new_torrents(self.downloader, [torrent], {}, {'old'}, ''))
        self.assertFalse(self.replace(torrent)[0])
        self.assertFalse(self.plugin._set_download_speed_limit(self.downloader, 0))
        self.downloader.start_torrents.assert_not_called()
        self.downloader.set_speed_limit.assert_not_called()
        self.submit.assert_not_called()
        self.qbc.torrents_set_force_start.assert_not_called()

    def test_spool_thaw_two_tasks_per_round(self):
        self.plugin._enable_spool_guard = True
        self.sample(900)
        torrents = [self.torrent(str(index), name=f'item{index}') for index in range(4)]
        self.plugin._apply_spool_guard(self.downloader, torrents)
        for torrent in torrents:
            torrent.state = 'stoppedDL'
        self.assertEqual(self.downloader.stop_torrents.call_count, 4)
        for expected in (0, 2, 4):
            self.advance(15)
            self.sample(600)
            self.plugin._apply_spool_guard(self.downloader, torrents)
            self.assertEqual(self.downloader.start_torrents.call_count, expected)

    def test_spool_new_rejection_between_low_samples_resets_streak(self):
        self.plugin._enable_spool_guard = True
        self.sample(900, rejected_total=2)
        self.assertTrue(self.plugin._spool_blocked())
        for count, blocked in ((2, True), (3, True), (3, True), (3, False)):
            self.advance(15)
            self.sample(500, rejected_total=count)
            self.assertEqual(self.plugin._spool_blocked(), blocked)

    def test_optimization_executes_full_round_offline(self):
        self.torrent()
        self.plugin._optimize_torrents_locked()
        self.log.error.assert_not_called()
        self.assertIn('old', self.plugin.data['file_upload_guard']['qb'])

    def test_spool_zero_admit_without_hard_freeze_does_not_kill_running_downloads(self):
        self.plugin._enable_spool_guard = True
        self.sample(850, in_flight_completing=5 * GIB)
        torrent = self.torrent()
        self.plugin._apply_spool_guard(self.downloader, [torrent])
        self.assertFalse(self.plugin._spool_frozen)
        self.assertEqual(self.plugin._spool_admit_bytes, 0)
        self.downloader.stop_torrents.assert_not_called()
        self.assertFalse(self.plugin._start_guarded(self.downloader, torrent))

    def test_record_only_shell_delete_ignores_tmdb_failure_and_replacement_cooldown(self):
        self.plugin._enable_spool_guard = True
        self.sample(20)
        self.media = None
        path = 'Couture.2025/main.mkv'
        (self.root / 'Couture.2025').mkdir()
        (self.root / 'Couture.2025/info.nfo').write_text('info')
        torrent = self.torrent(name='Couture.2025', state='stoppedUP', progress=1, completion_on=self.clock.time() - 2000,
                               files=[self.file(path, progress=1), self.file('Couture.2025/info.nfo', progress=1)])
        self.plugin.data['replacement_miss'] = {torrent.hash: {'ts': self.clock.time() - 60, 'reason': 'NO_CANDIDATE'}}
        row = self.row(path, dest='/mnt/media/电影/Couture.2025.mkv', target_path=None, account_id=None)
        self.rows = [row]
        rec = self.receipt(row, target_path='电影/Couture.2025.mkv', account_id='1')
        self.receipts.write_text(json.dumps({'sampled_at': self.clock.time(), 'complete': True,
                                             'account_id': '1', 'receipts': [rec]}), encoding='utf-8')
        self.assertEqual(self.plugin._clean_moved_torrents(self.downloader, [torrent], 'qb'), 1)
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes=torrent.hash)

    def test_orm_model_with_get_classmethod_reads_attributes_and_confirms_receipt(self):
        class FakeOrmRow:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
            @classmethod
            def get(cls, db, rid=None):
                return None

        self.plugin._enable_spool_guard = True
        self.sample(20)
        base = self.row('Show/E01.mkv', dest='/mnt/media/欧美剧/Show/E01.mkv', target_path=None, account_id=None)
        orm_row = FakeOrmRow(**base.__dict__)
        rec = self.receipt(base, target_path='欧美剧/Show/E01.mkv', account_id='1')
        self.receipts.write_text(json.dumps({'sampled_at': self.clock.time(), 'complete': True,
                                             'account_id': '1', 'receipts': [rec]}), encoding='utf-8')
        f = self.file('Show/E01.mkv', progress=1)
        torrent = self.torrent(name='Show', files=[f])
        self.assertEqual(self.plugin._classify_transfer_evidence(torrent, f, [orm_row], False), 'CONFIRMED')

    def test_tv_season_release_year_accepted_while_movie_year_mismatch_rejected(self):
        tv_media = Obj(tmdb_id=94954, title='The Great', year='2020', type=MediaType.TV)
        s02_meta = Meta('The.Great.S02.2021.2160p.WEB-DL')
        self.assertTrue(self.plugin._same_media(tv_media, tv_media, s02_meta))
        s01_bad_meta = Meta('The.Great.S01.2021.2160p.WEB-DL')
        self.assertFalse(self.plugin._same_media(tv_media, tv_media, s01_bad_meta))
        movie_media = Obj(tmdb_id=813208, title='Ready or Knot', year='2021', type=MediaType.MOVIE)
        movie_bad = Meta('Ready.or.Knot.2022.2160p')
        self.assertFalse(self.plugin._same_media(movie_media, movie_media, movie_bad))
