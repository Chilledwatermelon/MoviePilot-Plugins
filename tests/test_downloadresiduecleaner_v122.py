import json
import os
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import OfflineCase, TorrentFilesList


class CleanerCase(OfflineCase):
    plugin_name = 'downloadresiduecleaner'

    def setUp(self):
        super().setUp()
        self.plugin = self.module.DownloadResidueCleaner()
        self.plugin.init_plugin(dict(download_root=str(self.root), dry_run=False, notify=False, clean_empty=False))
        self.quarantine = self.root / '.drc-quarantine'
        self.plugin._open_handles = Mock(return_value=False)

    def protect(self):
        return self.plugin._protected_downloads(self.root, self.clock.time())

    def create(self, filename='Pack/text.nfo', content=b'info', age=2 * 86400):
        file = self.root / filename
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        modified = self.clock.time() - age
        for item in [file, *file.parents]:
            if item == self.root:
                break
            os.utime(item, (modified, modified))
        return file

    def isolate(self):
        result = self.plugin.clean()
        self.assertEqual(result['quarantined'], 1, result)
        self.assertEqual(result['freed_bytes'], 0)
        self.assertFalse((self.root / 'Pack').exists())
        directories = [item for item in self.quarantine.iterdir() if item.is_dir()]
        self.assertEqual(len(directories), 1)
        return directories[0]


class DownloadProtectionTests(CleanerCase):
    def test_safe_defaults_custom_ignore_and_onlyonce_persistence(self):
        form, defaults = self.plugin.get_form()
        self.assertFalse(defaults['clean_orphan_qb'])
        self.assertTrue(defaults['dry_run'])
        self.assertEqual(defaults['quarantine_hours'], 24)
        self.assertIn('.drc-quarantine*', defaults['ignore_patterns'])
        self.plugin.init_plugin(dict(ignore_patterns='Keep*', onlyonce=True, clean_orphan_qb=True,
                                     spool_receipts_file=str(self.receipts), quarantine_hours=30))
        saved = self.plugin.update_config.call_args.args[0]
        self.assertIn('.drc-quarantine*', saved['ignore_patterns'])
        self.assertTrue(saved['clean_orphan_qb'])
        self.assertEqual(saved['quarantine_hours'], 30)
        self.assertFalse(saved['onlyonce'])
        for key in ('quarantine_hours', 'orphan_qb_age_minutes', 'clean_orphan_qb', 'spool_receipts_file'):
            self.assertIn(key, str(form))
            self.assertIn(key, saved)

    def test_strict_metadl_does_not_degrade_complete(self):
        torrent = self.torrent('meta', 'Magnet', files=[], state='metaDL')
        self.assertTrue(self.protect()[1])
        self.qbc.torrents_files.assert_called_once_with(torrent_hash='meta')
        self.downloader.get_files.assert_not_called()
        for field, value in (('state', 'checkingDL'), ('downloaded', 1), ('completed', False), ('completed', '0'),
                             ('replacement_pending', True), ('content_path', str(self.root / 'Magnet/m.mkv'))):
            original = getattr(torrent, field, None)
            setattr(torrent, field, value)
            self.assertFalse(self.protect()[1], field)
            setattr(torrent, field, original)
        del torrent.downloaded
        self.assertFalse(self.protect()[1])

    def test_empty_config_disconnected_and_file_api_failures(self):
        self.helper.get_configs.return_value = {}
        self.assertFalse(self.protect()[1])
        self.helper.get_configs.return_value = {'qb': {}}
        self.downloader.is_inactive.return_value = True
        self.assertFalse(self.protect()[1])
        self.downloader.is_inactive.return_value = False
        self.torrent()
        self.qbc.torrents_files.side_effect = TimeoutError
        self.create()
        self.assertFalse(self.protect()[1])
        self.assertEqual(self.plugin.clean()['quarantined'], 0)

    def test_lease_invalid_expiry_and_pending(self):
        folder = self.root / '.qbp-inflight'
        folder.mkdir()
        lease = folder / 'meta.json'
        lease.write_text('not-json')
        self.assertFalse(self.protect()[1])
        lease.write_text(json.dumps(dict(tops='Pack', ts=self.clock.time())))
        self.assertFalse(self.protect()[1])
        lease.write_text(json.dumps(dict(tops=['Pack'], ts=self.clock.time())))
        self.assertIn('Pack', self.protect()[0])
        self.torrent('meta', 'Name', files=[], state='metaDL')
        self.assertFalse(self.protect()[1])
        self.clock.sleep(901)
        self.assertTrue(self.protect()[1])
        self.assertNotIn('Pack', self.protect()[0])

    def test_replacement_new_hash_is_not_no_payload(self):
        self.torrent('new', 'New', state='metaDL', files=[])
        self.assertTrue(self.protect()[1])
        folder = self.root / '.qbp-inflight'
        folder.mkdir()
        (folder / 'replacement_old.json').write_text(json.dumps(dict(
            hash='old', new_hash='new', tops=['Pack'], ts=self.clock.time())))
        protected, complete = self.protect()
        self.assertIn('Pack', protected)
        self.assertFalse(complete)
        self.create('Other/file.nfo')
        self.assertFalse(self.plugin.clean()['quarantined'])

    def test_temp_root_priority_zero_alias_and_empty_content(self):
        self.torrent(save_path='/outside', files=[{'name': 'Pack/video.mkv', 'priority': 0}, self.file('X.!qB')])
        self.qbc.app_preferences.return_value = dict(temp_path_enabled=True, temp_path=str(self.root))
        protected, complete = self.protect()
        self.assertTrue(complete)
        self.assertTrue({'Pack', 'Pack.!qB', 'X', 'X.!qB'} <= protected)
        self.create()
        self.assertEqual(self.plugin.clean()['quarantined'], 0)
        self.qbc.app_preferences.return_value['temp_path'] = str(self.root / 'temp')
        self.assertIn('temp', self.protect()[0])

    def test_transmission_hashstring_download_dir_and_nested_save(self):
        service = self.helper.get_services.return_value['qb']
        service.type = 'transmission'
        self.downloader.get_torrents.side_effect = None
        self.downloader.get_torrents.return_value = ([Obj(fields=dict(hashString='tr', downloadDir=str(self.root / 'TV'),
                                                                    name='Season 1'))], None)
        self.downloader.get_files.return_value = TorrentFilesList([{'name': 'Episode/a.mkv'}])
        protected, complete = self.protect()
        self.assertTrue(complete)
        self.assertIn('TV', protected)
        self.downloader.get_files.assert_called_once_with(tid='tr')
        self.qbc.torrents_files.assert_not_called()

    def test_traversal_or_missing_file_name_is_incomplete(self):
        for name in ('', '../escape', '/tmp/outside'):
            self.torrent(files=[self.file(name)])
            self.assertFalse(self.protect()[1])


class SubtitleTests(CleanerCase):
    def test_omega_video_success_does_not_cover_failed_unknown_subtitle(self):
        path = 'Pack/[欧米伽].ass'
        self.create(path)
        self.rows = [self.row('Pack/video.mkv')]
        self.assertEqual(self.plugin.clean()['skipped_protected'], 1)
        self.rows += [self.row(path, size=4, status=False), self.row(path, id=2, size=4, status=True)]
        self.assertEqual(self.plugin.clean()['skipped_protected'], 1)
        self.query.all.side_effect = RuntimeError('db')
        self.assertEqual(self.plugin.clean()['skipped_protected'], 1)
        self.assertTrue((self.root / path).exists())

    def test_subtitle_requires_own_fresh_receipt_and_rechecked_at_purge(self):
        path = 'Pack/Sub/episode.srt'
        self.create(path)
        row = self.row(path, size=4)
        self.rows = [row]
        self.plugin._spool_receipts_file = str(self.receipts)
        self.assertEqual(self.plugin.clean()['skipped_protected'], 1)
        self.write_receipts(self.receipt(row), age=100)
        self.assertEqual(self.plugin.clean()['skipped_protected'], 1)
        self.write_receipts(self.receipt(row, account_id='wrong'))
        self.assertEqual(self.plugin.clean()['skipped_protected'], 1)
        self.write_receipts(self.receipt(row))
        target = self.isolate()
        self.clock.sleep(86400)
        self.assertEqual(self.plugin.clean()['purged'], 0)
        self.assertTrue((target / 'Sub/episode.srt').exists())
        self.write_receipts(self.receipt(row))
        self.assertEqual(self.plugin.clean()['purged'], 1)


class QuarantineTests(CleanerCase):
    def test_preview_no_writes_then_atomic_rename_and_24h_settlement(self):
        file = self.create('Pack/Sub/info.nfo')
        inode = file.stat().st_ino
        preview = self.plugin.clean(dry_run=True)
        self.assertEqual(preview['would_remove'], 1)
        self.assertFalse(self.quarantine.exists())
        self.assertFalse(self.plugin.data)
        with patch.object(os, 'rename', wraps=os.rename) as rename:
            target = self.isolate()
            rename.assert_called_once()
        self.assertEqual((target / 'Sub/info.nfo').stat().st_ino, inode)
        manifest = next(self.quarantine.glob('*.manifest.json'))
        data = json.loads(manifest.read_text())
        self.assertEqual(data['source'], 'Pack')
        self.assertEqual(len(data['fingerprint']), 3)
        self.clock.sleep(86399)
        self.assertEqual(self.plugin.clean()['purged'], 0)
        self.clock.sleep(1)
        self.assertEqual(self.plugin.clean(dry_run=True)['would_purge'], 1)
        self.assertTrue(target.exists())
        result = self.plugin.clean()
        self.assertEqual(result['purged'], 1, result)
        self.assertEqual(result['freed_bytes'], 4)
        self.assertFalse(target.exists())
        self.assertFalse(manifest.exists())

    def test_second_snapshot_new_owner_or_lease_aborts(self):
        file = self.create()
        self.plugin._protected_downloads = Mock(side_effect=[(set(), True), ({'Pack'}, True)])
        self.assertEqual(self.plugin.clean()['skipped_protected'], 1)
        self.assertTrue(file.exists())
        self.plugin._protected_downloads = Mock(side_effect=[(set(), True), (set(), False)])
        self.assertEqual(self.plugin.clean()['quarantined'], 0)
        self.assertTrue(file.exists())

    def test_toctou_inode_replacement_even_with_same_name_and_size(self):
        file = self.create()
        def swap(root, now):
            if self.plugin._protected_downloads.call_count == 2:
                file.parent.rename(root / 'kept')
                self.create()
            return set(), True
        self.plugin._protected_downloads = Mock(side_effect=swap)
        result = self.plugin.clean()
        self.assertEqual(result['quarantined'], 0)
        self.assertTrue(file.exists())
        self.assertTrue((self.root / 'kept/text.nfo').exists())

    def test_toctou_new_file_between_scan_and_rename(self):
        file = self.create()
        def append(root, now):
            if self.plugin._protected_downloads.call_count == 2:
                self.create('Pack/new.txt')
            return set(), True
        self.plugin._protected_downloads = Mock(side_effect=append)
        self.assertEqual(self.plugin.clean()['quarantined'], 0)
        self.assertTrue(file.exists())

    def test_symlink_cross_device_and_target_collision(self):
        file = self.create()
        (file.parent / 'link').symlink_to(file)
        self.assertFalse(self.plugin.clean()['quarantined'])
        self.create('Safe/text.txt')
        self.quarantine.mkdir(mode=0o700)
        target = self.quarantine / f'{int(self.clock.time() * 1000000)}_Safe'
        target.mkdir()
        self.assertFalse(self.plugin.clean()['quarantined'])
        self.assertTrue((self.root / 'Safe/text.txt').exists())
        original = Path.lstat
        def cross_device(path):
            info = original(path)
            if path.name == 'text.txt':
                return Obj(st_dev=info.st_dev + 1)
            return info
        with patch.object(Path, 'lstat', cross_device):
            self.assertIsNone(self.plugin._DownloadResidueCleaner__walk(self.root / 'Safe')[2])

    def test_settlement_original_reused_active_lease_open_handle_and_changed_tree(self):
        self.create()
        target = self.isolate()
        self.clock.sleep(86400)
        (self.root / 'Pack').mkdir()
        self.assertEqual(self.plugin.clean()['purged'], 0)
        (self.root / 'Pack').rename(self.root / 'other')
        self.torrent(files=[self.file('Pack/movie.mkv')])
        self.assertEqual(self.plugin.clean()['purged'], 0)
        self.torrents.clear()
        leases = self.root / '.qbp-inflight'
        leases.mkdir()
        (leases / 'lease.json').write_text(json.dumps({'tops': ['Pack'], 'ts': self.clock.time()}))
        self.assertEqual(self.plugin.clean()['purged'], 0)
        self.clock.sleep(901)
        self.plugin._open_handles.return_value = True
        self.assertEqual(self.plugin.clean()['purged'], 0)
        self.plugin._open_handles.return_value = False
        (target / 'unexpected.txt').write_text('new')
        self.assertEqual(self.plugin.clean()['purged'], 0)
        self.assertTrue((target / 'text.nfo').exists())

    def test_unavailable_handle_inspection_protects(self):
        self.create()
        target = self.isolate()
        self.clock.sleep(86400)
        del self.plugin._open_handles
        with patch.object(Path, 'is_dir', autospec=True, side_effect=lambda path: os.path.isdir(path) if str(path) != '/proc/self/fd' else False), \
                patch.object(self.module.subprocess, 'run', side_effect=FileNotFoundError):
            self.assertEqual(self.plugin.clean()['purged'], 0)
        self.assertTrue(target.exists())

    def test_empty_tree_preserves_protected_and_quarantine(self):
        self.plugin._clean_empty = True
        for top in ('Empty', 'Active', '.drc-quarantine'):
            child = self.root / top / 'Inner'
            child.mkdir(parents=True)
            for path in (child, child.parent):
                os.utime(path, (self.clock.time() - 5000,) * 2)
        self.torrent(files=[self.file('Active/data.mkv')])
        self.assertEqual(self.plugin.clean()['empty_removed'], 2)
        self.assertTrue((self.root / 'Active/Inner').is_dir())
        self.assertTrue((self.quarantine / 'Inner').is_dir())


class OrphanTests(CleanerCase):
    def test_disabled_by_default_then_60_minutes_and_24_hours(self):
        file = self.create('Pack/info.nfo.!qB')
        self.assertFalse(self.plugin.clean()['quarantined'])
        self.plugin._clean_orphan_qb = True
        self.assertFalse(self.plugin.clean()['quarantined'])
        self.clock.sleep(3599)
        self.assertFalse(self.plugin.clean()['quarantined'])
        self.assertTrue(file.exists())
        self.clock.sleep(1)
        self.isolate()
        self.clock.sleep(86400)
        self.assertEqual(self.plugin.clean()['purged'], 1)

    def test_strip_qb_suffix_never_clean_media_archives_unknown_or_subtitle(self):
        self.plugin._clean_orphan_qb = True
        self.plugin._extra_suffixes = ['.r00', '.001', '.rar', '.unknown']
        for index, name in enumerate(('movie.mkv', 'disc.iso', 'part.rar', 'part.r00', 'part.001', 'sub.ass', 'data.unknown')):
            self.create(f'Pack{index}/{name}.!qB')
        for _ in range(3):
            self.assertEqual(self.plugin.clean()['quarantined'], 0)
            self.clock.sleep(86400)
        self.assertFalse(self.plugin.data['orphan_qb_seen'])

    def test_nested_media_subtitle_and_active_markers_remain_protected(self):
        self.plugin._clean_orphan_qb = True
        self.plugin._extra_suffixes = ['.extra']
        for index, name in enumerate(('movie.mkv.part', 'disc.iso.tmp', 'movie.mkv.tmp.!qB', 'subtitle.ass.partial',
                                      'active.!qB.download', 'disk.iso.extra', 'sub.srt.extra')):
            self.create(f'Pack{index}/{name}')
        for _ in range(3):
            self.assertFalse(self.plugin.clean()['quarantined'])
            self.clock.sleep(86400)
        self.assertFalse(self.plugin.data['orphan_qb_seen'])

    def test_orphan_age_recursive_and_fingerprint_reset(self):
        self.plugin._clean_orphan_qb = True
        self.create('Pack/old.nfo.!qB')
        self.create('Pack/Sub/new.txt', age=3600)
        self.plugin.clean()
        self.assertFalse(self.plugin.data['orphan_qb_seen'])
        self.clock.sleep(86400)
        self.plugin.clean()
        self.clock.sleep(3600)
        self.create('Pack/new.txt')
        self.assertEqual(self.plugin.clean()['quarantined'], 0)
        self.clock.sleep(3600)
        self.isolate()

    def test_incomplete_round_clears_confirmation(self):
        self.plugin._clean_orphan_qb = True
        self.create('Pack/old.txt.!qB')
        self.plugin.clean()
        self.downloader.is_inactive.return_value = True
        self.clock.sleep(3600)
        self.plugin.clean()
        self.downloader.is_inactive.return_value = False
        self.assertEqual(self.plugin.clean()['quarantined'], 0)

    def test_subtitle_receipt_matches_mnt_media_prefix_and_top_level_account_id(self):
        sub = self.create('Movie/sub.ass')
        size = sub.stat().st_size
        self.plugin._spool_receipts_file = str(self.receipts)
        self.rows = [Obj(id=1, src=str(sub), dest='/mnt/media/电影/Movie.ass',
                         status=True, mode='move', date=self.clock.time() - 30,
                         src_fileitem={'size': size}, dest_fileitem={'path': '/mnt/media/电影/Movie.ass'})]
        self.receipts.write_text(json.dumps({
            'sampled_at': self.clock.time(),
            'complete': True,
            'account_id': '1',
            'receipts': [{
                'account_id': '1',
                'target_path': '电影/Movie.ass',
                'status': 'DONE',
                'phase': 'COMPLETED',
                'task_status': 'SUCCEEDED',
                'size': size,
                'bytes_uploaded': size,
                'uploaded_at': self.clock.time() - 10,
                'updated_at': self.clock.time() - 10,
            }],
        }), encoding='utf-8')
        self.assertTrue(self.plugin._subtitle_confirmed(sub, size))

    def test_subtitle_confirmed_handles_orm_row_with_get_classmethod(self):
        class FakeOrmRow:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
            @classmethod
            def get(cls, db, rid=None):
                return None

        sub = self.create('Movie2/sub.ass')
        size = sub.stat().st_size
        self.plugin._spool_receipts_file = str(self.receipts)
        self.rows = [FakeOrmRow(id=2, src=str(sub), dest='/mnt/media/电影/Movie2.ass',
                                status=True, mode='move', date=self.clock.time() - 30,
                                src_fileitem={'size': size}, dest_fileitem={'path': '/mnt/media/电影/Movie2.ass'})]
        self.receipts.write_text(json.dumps({
            'sampled_at': self.clock.time(),
            'complete': True,
            'account_id': '1',
            'receipts': [{
                'account_id': '1',
                'target_path': '电影/Movie2.ass',
                'status': 'DONE',
                'phase': 'COMPLETED',
                'task_status': 'SUCCEEDED',
                'size': size,
                'bytes_uploaded': size,
                'uploaded_at': self.clock.time() - 10,
                'updated_at': self.clock.time() - 10,
            }],
        }), encoding='utf-8')
        self.assertTrue(self.plugin._subtitle_confirmed(sub, size))
