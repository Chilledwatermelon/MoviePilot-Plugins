"""v1.12.51 启动不了的不占名额、慢新种有空位接着下、半成品只算真会恢复的、
库里已有的集取消勾选并接回同名停下的包、认得 HDR Vivid 与 E00 特别篇的离线回归。"""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB, Obj
from test_qboptimizerplus_v11217 import MIB
from test_qboptimizerplus_v11220 import HOUR
from test_qboptimizerplus_v11221 import TrialCase
from test_qboptimizerplus_v11230 import ContentCase


class ReleaseTests(ContentCase):
    def test_version_matches_manifest(self):
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = package['QbOptimizerPlus']
        self.assertEqual(self.p.plugin_version, '1.12.51')
        self.assertEqual(plugin['version'], '1.12.51')
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.51')


class HdrVividTests(ContentCase):
    """HDR Vivid 连写成 HDRVivid、HDRVi 时也按 HDR 认，不再因为认不出画质而启动不了。"""

    def setUp(self):
        super().setUp()
        self.p._dedupe_tv_by_resolution = True

    def show(self, marker, key='a', number=11):
        task = self.auto(key, f'Show.2026.S01E{number:02d}.2160p.WEB-DL.{marker}.H265.10bit.DDP5.1-GRP', kind='电视剧')
        self.records[key].seasons, self.records[key].episodes = 'S01', f'E{number:02d}'
        return task

    def test_every_spelling_gives_the_same_version(self):
        for marker in ('HDRVivid', 'HDR.Vivid', 'HDR Vivid', 'HDR-VIVID', 'HDRVi', 'hdrvivid', 'HDR'):
            with self.subTest(marker=marker):
                task = self.show(marker)
                self.assertEqual(self.p._content_version_keys(self.records['a'], task.name),
                                 {('tv', 42, '2160p', 'HDR', '', 1, 11)})
        self.assertEqual(self.p._content_version_keys(self.records['a'], self.show('DV.HDRVivid').name),
                         {('tv', 42, '2160p', 'DV', '', 1, 11)})

    def test_other_words_are_left_alone(self):
        for name in ('ViVid.Show.S01E01.1080p', 'Show.HDRip.1080p', 'Show.HDRVision.1080p', '节目.Vivid.1080p'):
            self.assertEqual(self.p._normalize_pack_name(name), name)
        self.assertEqual(self.p._normalize_pack_name('节目.HDRVivid.2160p'), '节目.HDR.2160p')

    def test_library_copy_named_this_way_is_found(self):
        self.show('HDRVivid')
        self.library_file('Show (2026) - S01E11 - 2160p.mkv', type='电视剧', seasons='S01', episodes='E11')
        self.assertFalse(self.prepare())  # 库里是普通画质，HDR 版照下。
        self.library_file('Show (2026) - S01E11 - 2160p - WEB-DL HDRVivid.mp4', type='电视剧', seasons='S01', episodes='E11')
        self.assertEqual(self.prepare(), {'a'})

    def test_pack_files_named_this_way_are_expanded(self):
        name = 'Show.2026.S01.2160p.WEB-DL.HDRVivid.H265-GRP'
        self.auto('pack', name, kind='电视剧', files=[
            self.file(f'{name}/Show.2026.S01E{i:02d}.2160p.WEB-DL.HDRVivid.H265-GRP.mkv') for i in (1, 2)])
        self.records['pack'].seasons, self.records['pack'].episodes = 'S01', ''
        for number in (1, 2):
            self.library_file(f'Show (2026) - S01E{number:02d} - 2160p - HDR.mkv', type='电视剧', seasons='S01', episodes=f'E{number:02d}')
        self.assertEqual(self.prepare(), {'pack'})


class SpecialEpisodeTests(ContentCase):
    """E00 特别篇没有正式集号：去掉技术参数后文件名相同的入库记录才算同一个。"""

    NAME = 'Show.S24E00.Christmas.Special.2026.1080p.WEB-DL.AAC2.0.H.264-GRP'

    def setUp(self):
        super().setUp()
        self.p._enable_unkeyed_file_rescue = self.p._enable_library_dup_auto_delete = True
        self.p._dedupe_tv_by_resolution = True

    def special(self, key='a', name=NAME, **fields):
        task = self.auto(key, name, kind='电视剧', files=[self.file(name + '.mkv', progress=fields.get('progress', 0))], **fields)
        self.records[key].seasons, self.records[key].episodes = 'S24', 'E00'
        return task

    def imported(self, src=NAME, dest='Show (2004) - S24E00 - 1080p.mkv', **fields):
        return self.library_file(dest, **(dict(type='电视剧', seasons='S24', episodes='E00', src=f'/downloads/{src}.mkv') | fields))

    def allowed(self, task):
        return self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)

    def test_same_special_is_removed_after_a_day(self):
        task = self.special()
        self.assertFalse(self.prepare())
        self.assertTrue(self.allowed(task))
        self.imported()
        self.advance(60)
        self.assertEqual(self.prepare(), {'a'})
        self.assertFalse(self.allowed(task))
        # 占位仍按兜底规则走，不会冒充正式集。
        self.assertEqual(self.p._content_selected_keys['a'], set())
        self.assertEqual(self.p._content_rescued_specs['a'][0], 'tv_special_ep0')
        self.advance(23 * HOUR)
        self.prepare()
        self.qbc.torrents_delete.assert_not_called()
        self.advance(HOUR + 60)
        self.prepare()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='a')

    def test_same_special_from_another_group_counts(self):
        self.special()
        self.imported(self.NAME.replace('AAC2.0', 'DDP5.1').replace('GRP', 'OTHER'))
        self.assertEqual(self.prepare(), {'a'})

    def test_other_special_of_the_season_is_no_copy_but_still_waits(self):
        for name in (self.NAME.replace('Christmas', 'Easter'), self.NAME.replace('2026', '2025'),
                     self.NAME.replace('E00', 'E00b'), self.NAME.replace('Special', 'Special.Part2')):
            with self.subTest(name=name):
                self.rows.clear()
                task = self.special()
                self.imported(name)
                self.assertFalse(self.prepare())
                self.assertFalse(self.allowed(task))
                self.advance(60)

    def test_other_resolution_or_season_is_no_copy(self):
        self.special()
        self.imported(self.NAME.replace('1080p', '2160p'), 'Show (2004) - S24E00 - 2160p.mkv')
        self.assertFalse(self.prepare())
        self.imported(self.NAME.replace('S24', 'S23'), 'Show (2004) - S23E00 - 1080p.mkv', seasons='S23')
        self.assertFalse(self.prepare())

    def test_overwritten_or_missing_copy_does_not_count(self):
        self.special()
        row = self.imported(ts=self.clock.now - 5000)
        self.assertEqual(self.prepare(), {'a'})
        # 同一个目标文件后来被另一个特别篇覆盖了。
        self.imported(self.NAME.replace('Christmas', 'Easter'), id=2, ts=self.clock.now - 100, download_hash='later')
        self.advance(60)
        self.assertFalse(self.prepare())
        self.rows.pop()
        self.advance(60)
        self.assertEqual(self.prepare(), {'a'})
        Path(row.dest).unlink()
        self.advance(self.p.DEST_EXISTS_POSITIVE_TTL + 1)
        self.assertFalse(self.prepare())

    def test_own_import_is_no_copy(self):
        self.special()
        self.imported(download_hash='a')
        self.assertFalse(self.prepare())

    def test_several_videos_or_unreadable_names_stay_as_before(self):
        spec = ('tv_special_ep0', (42, '1080p', 'SDR', frozenset({(24, 0)})))
        task = self.special()
        keys = lambda files: self.p._special_ep0_keys(task, spec, files)
        video = self.file(self.NAME + '.mkv')
        self.assertEqual(keys([video, self.file('info.nfo')]),
                         {('tv', 42, '1080p', 'SDR', 'show s24e00 christmas special 2026', 24, 0)})
        self.assertEqual(keys([]), keys([video]))
        self.assertFalse(keys([video, self.file('Show.S24E00.Extra.1080p.mkv')]))
        self.assertFalse(keys([self.file('Christmas.Special.1080p.mkv')]))
        self.assertFalse(self.p._special_ep0_keys(task, ('no_res_tv', (42, frozenset({(24, 0)}))), [video]))
        self.assertIsNone(self.p._special_ep0_title('Show.S24E01.1080p.mkv'))

    def test_second_check_in_the_same_round_keeps_the_special(self):
        self.special()
        self.imported()
        self.prepare()
        for options in (dict(incremental=True), {}):
            self.p._quick_mode = not options
            self.assertEqual(self.prepare(**options), {'a'})
            self.assertEqual(self.p._content_rescued_specs['a'][0], 'tv_special_ep0')
            self.assertEqual(self.p._content_selected_keys['a'], set())


class RoundCase(TrialCase, ContentCase):
    """调度和查库一起跑；包里的文件按进度真实放在磁盘上。"""

    def setUp(self):
        super().setUp()
        self.p._min_disk_space_threshold = 20
        self.p._enable_unkeyed_file_rescue = True
        self.p._dedupe_tv_by_resolution = self.p._dedupe_movie_by_resolution = True
        self.history.list_by_hash.side_effect = lambda key: [row for row in self.rows if row.download_hash == key]
        self.set_free_gb(120)

    def pack(self, *progress, key='pack', name='Show.S01.1080p.WEB-DL', size=2 * GIB, **fields):
        """依次给出 E01、E02…的进度。"""
        files = [self.file(f'{name}/{name.replace("S01", f"S01E{i:02d}")}.mkv', size=size, index=i - 1, progress=value)
                 for i, value in enumerate(progress, 1)]
        done, total = int(sum(progress) * size), size * len(files)
        task = self.auto(key, name, kind='电视剧', files=files, **(dict(
            size=total, completed=done, downloaded=done, amount_left=total - done, progress=done / total,
            content_path=str(self.root / name), tags='MOVIEPILOT', time_active=3600, num_seeds=5) | fields))
        self.records[key].seasons, self.records[key].episodes = 'S01', ''
        for file in files:
            if file.progress:
                path = self.root / (file.name if file.progress >= 1 else file.name + '.!qB')
                path.parent.mkdir(exist_ok=True)
                with open(path, 'wb') as handle:
                    handle.truncate(size)
        return task

    def episode(self, *numbers, **fields):
        return [self.library_file(f'Show (2026) - S01E{n:02d} - 1080p.mkv', type='电视剧', seasons='S01',
                                  episodes=f'E{n:02d}', **fields) for n in numbers][-1]

    def rejected(self, *numbers, key='pack'):
        stamp = datetime.fromtimestamp(self.torrents[key].added_on + 100).strftime('%Y-%m-%d %H:%M:%S')
        for n in numbers:
            self.rows.append(self.row(
                self.files[key][n - 1].name, id=100 + n, status=False, errmsg='媒体库存在同名文件，当前覆盖模式为不覆盖',
                download_hash=key, dest='', type='电视剧', tmdbid=42, seasons='S01', episodes=f'E{n:02d}', date=stamp))

    def chosen(self, key='pack'):
        return [file.priority for file in self.files[key]]

    def skipped(self, key='pack'):
        return self.p.data.get('content_pack_skipped_files', {}).get('qb', {}).get(key, {}).get('files', {})

    def allowed(self, task):
        return self.p._content_start_allowed(self.downloader, task, self.clock.now + 5)

    def logged(self, word):
        return [str(c.args[0]) for c in self.log.info.call_args_list if word in str(c.args[0])]


class UnstartableTests(RoundCase):
    """启动核验必定拒绝的新任务不占候选和试速名额。"""

    def blocked_new(self, key='blocked'):
        # 名字里没有清晰度，库里又已有同一集：核验必定拒绝。
        task = self.fresh_new(key, 2, name='Other.S01E05.WEB-DL', num_seeds=50, num_complete=50)
        self.files[key] = [self.file('Other.S01E05.WEB-DL.mkv', size=2 * GIB)]
        self.records[key] = Obj(
            download_hash=key, username='RSS订阅', type='电视剧', tmdbid=77, date=task.added_on, seasons='S01', episodes='E05')
        self.library_file('Other (2026) - S01E05 - 1080p.mkv', type='电视剧', tmdbid=77, seasons='S01', episodes='E05')
        return task

    def startable_new(self):
        task = self.fresh_new('ok', 2, name='Knot.2021.2160p')
        self.records['ok'] = Obj(download_hash='ok', username='RSS订阅', type='电影', tmdbid=42, date=task.added_on)
        return task

    def setUp(self):
        super().setUp()
        self.startable_new()
        self.blocked = self.blocked_new()

    def test_condition_matches_the_start_check(self):
        self.prepare()
        self.assertTrue(self.p._awaiting_identity(self.blocked))
        self.assertFalse(self.allowed(self.blocked))
        self.assertEqual(self.p._last_start_reason, 'local_tmdb_unknown')
        self.assertFalse(self.p._awaiting_identity(self.torrents['ok']))
        self.assertTrue(self.allowed(self.torrents['ok']))
        # 库里没有时兜底规则允许启动，就照常排队。
        self.rows.clear()
        (self.library / 'Other (2026) - S01E05 - 1080p.mkv').unlink()
        self.advance(self.p.DEST_EXISTS_POSITIVE_TTL + 1)
        self.prepare()
        self.assertFalse(self.p._awaiting_identity(self.blocked))
        self.assertTrue(self.allowed(self.blocked))

    def test_scheduler_leaves_it_out_and_says_so(self):
        self.snapshot()
        self.prepare()
        self.schedule()
        self.assertEqual((self.torrents['ok'].state, self.blocked.state), ('downloading', 'stoppedDL'))
        self.assertEqual((self.admission['waiting'], self.admission['waiting_episode']), (1, 1))
        self.assertTrue(self.logged('另有 1 个认不出集号或版本，启动不了，不占名额'))
        self.assertEqual(self.p._metrics['probe']['candidates'], 0)

    def test_quick_refill_does_not_try_it(self):
        self.snapshot()
        self.prepare()
        found = self.p._build_refill_candidates(self.snapshot(), 50 * GIB)
        self.assertIn('ok', str(found))
        self.assertNotIn('blocked', str(found))


class SlowFreshTests(RoundCase):
    """慢的新种只要还在动，有空位就接着下，空间不够才停。"""

    def setUp(self):
        super().setUp()
        self.p._enable_library_dup_guard = False
        self.p.data['backlog_drain_state'] = {'qb': False}

    def slow(self, speed=.2, left=9, **fields):
        return self.partial('slow', GIB, left * GIB, **(dict(
            state='downloading', dlspeed=int(speed * MIB), time_active=900, added_on=self.clock.time() - 3600) | fields))

    def test_keeps_running_while_there_is_room(self):
        task = self.slow()
        for _ in range(3):
            self.schedule()
            self.assertEqual(task.state, 'downloading')
            self.next_round(180)
            task.time_active += 180
        # 照样记成慢的新种，停下后仍要歇 2 小时。
        self.assertGreater(self.p._schedule_entries('fresh_slow_state')['slow']['until'], self.clock.time())
        self.assertFalse(self.p._fresh_ok(task))

    def test_makes_room_for_a_new_one(self):
        task = self.slow(left=30)
        self.fresh_new('new', 30, num_seeds=50, num_complete=50)
        self.budget(40)
        self.p._min_disk_space_threshold = 50
        self.schedule()
        self.assertEqual((task.state, self.torrents['new'].state), ('stoppedDL', 'downloading'))
        self.next_round(600)
        self.torrents.pop('new')
        self.schedule()
        self.assertEqual(task.state, 'stoppedDL')

    def test_without_speed_it_stops_as_before(self):
        task = self.slow(.05)
        self.schedule()
        self.assertEqual(task.state, 'stoppedDL')


class SunkInventoryTests(RoundCase):
    """“半成品太多”只算真会恢复的：库里已有、等着删的不算。"""

    def test_library_copies_are_left_out_and_unknown_ones_still_count(self):
        for key, name in (('dup', 'Knot.2021.2160p'), ('plain', 'Other.2021.2160p')):
            task = self.partial(key, 30 * GIB, 5 * GIB, state='stoppedDL')
            task.name = name
        self.owned(*self.torrents.values())
        count = lambda: self.p._owned_paused_sunk_inventory(self.snapshot())[:2]
        self.assertEqual(count(), (60 * GIB, 60 * GIB))
        self.p._library_dup_hashes = {'dup'}
        self.assertEqual(count(), (30 * GIB, 30 * GIB))
        self.p._library_dup_hashes = set()
        self.p._content_dup_unknown = {'dup'}
        self.assertEqual(count(), (60 * GIB, 60 * GIB))
        # 不在暂停名单里的库里已有任务也一样。
        self.p._library_dup_hashes = {'dup'}
        self.p._save_threshold_paused({'plain'}, self.snapshot())
        self.assertEqual(count(), (30 * GIB, 30 * GIB))


class TrimPartialTests(RoundCase):
    """片库已有的集，下过一点也取消勾选。"""

    def test_partial_episode_in_library_is_deselected(self):
        task = self.pack(.3, .4, 0, state='stoppedDL')
        self.episode(1)
        self.prepare()
        self.assertTrue(self.allowed(task))
        self.assertEqual(self.chosen(), [0, 1, 1])
        self.assertEqual(self.skipped()['0']['progress'], .3)
        self.assertEqual(self.skipped()['0']['reason'], 'library_dup')
        self.assertTrue(self.logged('取消勾选 1 个片库已有、只下了一部分的文件'))
        # 半截文件留在磁盘上，之后每次启动都照常放行。
        self.advance(60)
        self.prepare()
        self.assertTrue(self.allowed(task))
        self.assertEqual(self.chosen(), [0, 1, 1])
        self.assertEqual(set(self.skipped()), {'0'})

    def test_only_finished_files_left_means_nothing_to_start(self):
        task = self.pack(1, .4, state='stoppedDL')
        self.episode(2)
        self.prepare()
        self.assertFalse(self.allowed(task))
        self.assertEqual(self.p._last_start_reason, 'library_dup')
        self.assertEqual(self.chosen(), [1, 0])

    def test_sibling_downloading_the_same_episode_does_not_drop_started_data(self):
        task = self.pack(.3, 0, 0, state='stoppedDL')
        self.auto('peer', 'Show.S01E01-E02.1080p.WEB-DL', kind='电视剧', state='downloading', progress=.1)
        self.records['peer'].seasons, self.records['peer'].episodes = 'S01', 'E01-E02'
        self.episode(3)
        self.prepare()
        self.allowed(task)
        self.assertEqual(self.chosen()[0], 1)

    def test_selected_again_when_the_library_copy_is_gone(self):
        task = self.pack(.3, 0, state='stoppedDL')
        row = self.episode(1)
        self.prepare()
        self.assertTrue(self.allowed(task))
        self.assertEqual(self.chosen(), [0, 1])
        Path(row.dest).unlink()
        self.rows.clear()
        self.advance(self.p.DEST_EXISTS_POSITIVE_TTL + 1)
        self.prepare()
        self.assertTrue(self.allowed(task))
        self.assertEqual(self.chosen(), [1, 1])
        self.assertFalse(self.skipped())

    def test_file_recorded_as_untouched_that_gained_data_is_left_deselected(self):
        task = self.pack(.3, 0, 0, state='stoppedDL')
        self.episode(2)
        self.prepare()
        self.assertTrue(self.allowed(task))
        self.assertNotIn('progress', self.skipped()['1'])
        self.files['pack'][1].progress = .5
        self.advance(self.p.DEST_EXISTS_POSITIVE_TTL + 1)
        self.p._get_torrent_files(self.downloader, 'pack', force_refresh=True)
        self.prepare()
        self.allowed(task)
        # 取消勾选时没下过、现在却有了数据：不是插件弄的，不再替用户恢复勾选。
        self.assertNotIn('1', self.skipped())
        self.assertEqual(self.chosen()[1], 0)

    def test_half_files_left_by_this_rule_do_not_block_the_stalled_cleanup(self):
        self.pack(.3, .2, 0, state='stoppedDL')
        self.files['pack'][0].priority = 0
        files = self.p._get_torrent_files(self.downloader, 'pack')
        self.assertFalse(self.p._zombie_files_eligible(files))
        self.assertTrue(self.p._zombie_files_eligible(files, trimmed=frozenset({0})))
        self.assertFalse(self.p._zombie_files_eligible(files, local={'unselected_present': [0, 2]}, trimmed=frozenset({0})))
        self.assertTrue(self.p._zombie_files_eligible(files, local={'unselected_present': [0]}, trimmed=frozenset({0})))

    def test_trimmed_pack_is_still_removed_once_everything_is_in_the_library(self):
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                self.setUp()
                self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
                self.qbc.torrents_delete.side_effect = lambda torrent_hashes, delete_files: self.torrents.pop(torrent_hashes)
                task = self.pack(.3, .4, 0, state='stoppedDL')
                self.owned(task)
                self.episode(1, 3)
                self.prepare()
                self.assertTrue(self.allowed(task))
                self.assertEqual(self.chosen(), [0, 1, 0])
                if foreign:
                    # 不是插件取消勾选的（记录对不上）就当是用户挑过文件，不自动删。
                    self.p.data['content_pack_skipped_files']['qb']['pack']['files'].pop('0')
                self.episode(2)
                self.advance(60)
                self.assertEqual(self.prepare(), {'pack'})
                for _ in range(3):
                    self.advance(12 * HOUR + 60)
                    self.p._load_temp_path(self.downloader)
                    self.snapshot()
                    self.prepare()
                self.assertEqual(self.qbc.torrents_delete.call_count, 0 if foreign else 1)
                if not foreign:
                    self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='pack')


class ReadoptTests(RoundCase):
    """同名止损停下的包：片库还缺集就交回暂停名单继续排队，一集不缺的保持停止。"""

    def stopped_pack(self, *progress, library=(), rejected=(1, 2), **fields):
        task = self.pack(*progress, state='downloading', dlspeed=5 * MIB, **fields)
        self.episode(*library)
        self.rejected(*rejected)
        self.run_round()
        self.assertEqual(self.torrents['pack'].state, 'stoppedDL')
        self.assertFalse(self.managed())
        return task

    def managed(self):
        return 'pack' in (self.p.data.get('threshold_paused') or ())

    @property
    def entry_(self):
        return self.p.data['same_name_dup_paused']['qb']['pack']

    def later(self, rounds=1):
        for _ in range(rounds):
            self.next_round(180)
            self.run_round()

    def test_missing_episode_brings_the_pack_back_and_it_starts(self):
        self.stopped_pack(1, 1, .3, 0, library=(1, 2, 3))
        self.assertEqual(self.chosen(), [1, 1, 0, 1])
        self.later()
        self.assertEqual(self.torrents['pack'].state, 'downloading')
        self.assertEqual((self.entry_['released'], self.entry_['readopted']), (True, 1))
        self.assertTrue(self.logged('片库还缺 1 集，交回暂停名单继续排队'))
        # 包里那两个被拒收的文件还在，不影响它继续下。
        self.assertEqual(self.p.data['file_upload_guard']['qb']['pack']['states']['0'], 'TRANSFER_FAILED')
        self.later(3)
        self.assertEqual(self.torrents['pack'].state, 'downloading')
        self.assertEqual(self.entry_['readopted'], 1)

    def test_nothing_missing_stays_stopped(self):
        self.stopped_pack(1, 1, .3, 0, library=(1, 2, 3, 4))
        self.later(3)
        self.assertEqual(self.torrents['pack'].state, 'stoppedDL')
        self.assertFalse(self.managed())
        self.assertNotIn('released', self.entry_)

    def test_finished_file_unknown_to_the_library_means_the_names_are_unreliable(self):
        self.stopped_pack(1, 1, 0, 0, library=(1,))
        self.later(2)
        self.assertFalse(self.managed())
        self.assertEqual(self.torrents['pack'].state, 'stoppedDL')

    def test_unreadable_names_stay_stopped(self):
        self.stopped_pack(1, 1, 0, library=(1, 2))
        self.files['pack'][2].name = 'Show.S01.1080p.WEB-DL/[03].mkv'
        self.later(2)
        self.assertFalse(self.managed())
        self.assertEqual(self.torrents['pack'].state, 'stoppedDL')

    def test_user_who_takes_over_keeps_control(self):
        self.stopped_pack(1, 1, .3, 0, library=(1, 2, 3))
        # 停下后用户自己点了开始，之后又自己停下：插件不再插手。
        self.torrents['pack'].state = 'downloading'
        self.later()
        self.assertTrue(self.entry_['released'])
        self.assertNotIn('readopted', self.entry_)
        self.torrents['pack'].state = 'stoppedDL'
        self.downloader.start_torrents.reset_mock()
        self.later(3)
        self.assertFalse(self.managed())
        self.assertNotIn('readopted', self.entry_)
        self.downloader.start_torrents.assert_not_called()

    def test_recheck_after_a_restart_is_not_a_user_resume(self):
        self.stopped_pack(1, 1, .3, 0, library=(1, 2, 3, 4))
        for state in ('checkingDL', 'checkingResumeData'):
            self.torrents['pack'].state = state
            self.later()
            self.assertNotIn('released', self.entry_)

    def test_gives_up_after_three_times(self):
        self.stopped_pack(1, 1, .3, 0, library=(1, 2, 3))
        for number in range(1, 5):
            self.p.data['threshold_paused'] = []
            self.torrents['pack'].state = 'stoppedDL'
            self.p.data['same_name_dup_paused']['qb']['pack'].pop('released', None)
            with patch.object(self.downloader, 'start_torrents', return_value=False):
                self.later()
            self.assertEqual(self.entry_['readopted'], min(number, 3))
            self.assertEqual('released' in self.entry_, number <= 3)

    def test_guarded_or_foreign_tasks_are_not_touched(self):
        self.stopped_pack(1, 1, .3, 0, library=(1, 2, 3))
        self.next_round(180)
        self.prepare()
        tasks = self.snapshot()
        readopt = lambda: self.p._readopt_same_name_packs(self.downloader, tasks, deadline=self.clock.now + 5)
        for change in (patch.object(self.p, '_protected_hashes', {'pack'}),
                       patch.object(self.p, '_recovering_hashes', {'pack'}),
                       patch.object(self.p, '_content_auto', set()),
                       patch.object(self.p, '_candidate_guard', return_value=(True, {})),
                       patch.object(self.p, '_content_unknown_reason', return_value='local_tmdb_unknown'),
                       patch.object(self.p, '_enable_download_threshold', False),
                       patch.dict(self.p.data, spool_paused={'qb': ['pack']})):
            with change:
                readopt()
                self.assertFalse(self.managed())
                self.assertNotIn('released', self.entry_)
        readopt()
        self.assertTrue(self.managed())
