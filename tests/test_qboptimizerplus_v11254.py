"""v1.12.54 传过几集的整季包接着下、先导片混装、集数记错、换种查库与半成品清理的离线回归。"""

import json
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB, Meta, TorrentFilesList
from test_qboptimizerplus_v11220 import ZombieCase
from test_qboptimizerplus_v11230 import ContentCase
from test_qboptimizerplus_v11248 import LibraryFolderCase
from test_qboptimizerplus_v11251 import RoundCase

HOUR = 3600


class ReleaseTests(ContentCase):
    def test_version_matches_manifest(self):
        package = json.loads((Path(__file__).resolve().parents[1] / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = package['QbOptimizerPlus']
        self.assertEqual(self.p.plugin_version, '1.12.54')
        self.assertEqual(plugin['version'], '1.12.54')
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.54')


class PackFileNameTests(LibraryFolderCase):
    """整季包里的文件名带着和集号无关的数字、季名或标题时，也要认得出是哪一集。"""

    def parse(self, path, season=1, part=''):
        keys = self.p._parse_season_pack_media_file(path, ('tv', 42, '1080p', 'SDR', part, season))
        return {key[4:] for key in keys} if keys else None

    def test_words_and_numbers_unrelated_to_the_episode(self):
        folder, tail = 'Show.S01.1080p.WEB-DL-GRP', '1080p.WEB-DL.H.264-GRP.mkv'
        for path, episodes in {
            f'{folder}/Show.S01E01.Episode.1.{tail}': {1},
            f'{folder}/Show.S01E05.Street.Gags.2.Florida.{tail}': {5},
            f'{folder}/Show.S01E05.15.Minutes.{tail}': {5},
            f'{folder}/Show.S01E01.20261211.{tail}': {1},
            f'{folder}/Show.S01E04.Til.Death.Do.Us.Part.{tail}': {4},
            f'{folder}/Show.S01E17.A.Very.Special.Meal.{tail}': {17},
            f'{folder}/Show.S01E03E04.Two.Titles.{tail}': {3, 4},
            f'{folder}/Show.S01E02.V2.{tail}': {2},
            f'Show.1987.S01.1080p.WEB-DL-GRP/Show.S01E01.1987.V2.NF.{tail}': {1},
            f'Show.S01.1080p.WEB.x264-GRP69/Show.S01E03.1080p.WEB.x264-GRP69.mkv': {3},
            f'Show.S01E09-E12.1080p.WEB-DL-GRP/Show.S01E10.{tail}': {10},
            f'Show.E09-E12.1080p.WEB-DL-GRP/Show.S01E10.{tail}': {10},
            f'[剧名 第一季].Show.S01.1080p.WEB-DL-GRP/[剧名 第一季].Show.S01E01.{tail}': {1},
            f'Trailer.Show.S01.1080p.WEB-DL-GRP/Trailer.Show.S01E01.{tail}': {1},
            f'剧名特别季.Show.Special.S01.1080p.WEB-DL-GRP/剧名特别季.Show.Special.S01E02.{tail}': {2},
        }.items():
            with self.subTest(path=path):
                self.assertEqual(self.parse(path), {('', 1, episode) for episode in episodes})
        self.assertEqual(self.parse(f'剧名 第十二季.Show.S12.1080p-GRP/剧名 第十二季.Show.S12E03.{tail}', 12), {('', 12, 3)})
        self.assertEqual(self.parse(f'{folder}/Show.S01E06.Part.One.{tail}'), {('', 1, 6)})
        self.assertEqual(self.parse(f'{folder}/Show.S01E06.The.Plan.Part.2.{tail}'), {('2', 1, 6)})
        self.assertEqual(self.parse(f'{folder}/Show.S01E06.Episode.6.Part.2.{tail}'), {('2', 1, 6)})
        for part in ('CD2', 'PT2', 'Part2'):
            self.assertEqual(self.parse(f'{folder}/Show.S01E06.15.Minutes.1080p.WEB-{part}.mkv'), {('2', 1, 6)})
        self.assertEqual(self.parse(f'Show.Part.2.S01.1080p-GRP/Show.Part.2.S01E13.{tail}', part='2'), {('2', 1, 13)})
        for word in ('ALL4', 'MY5', 'ZEE5', 'TF1', 'TV2', 'VP9', 'MP4', '6Audios', 'AV3A.5.1.4', 'V2'):
            name = f'1080p.{word}.WEB-DL.H264-GRP'
            with self.subTest(word=word):
                self.assertEqual(self.parse(f'Show.S01.{name}/Show.S01E07.{name}.mkv'), {('', 1, 7)})

    def test_doubtful_names_are_still_refused(self):
        folder, tail = 'Show.S01.1080p.WEB-DL-GRP', '1080p.WEB-DL-GRP.mkv'
        for path in (
            f'{folder}/Show.S01E03.Holiday.Special.{tail}',
            f'{folder}/Show.S01E03.Special.Edition.{tail}',
            f'{folder}/Show.S01E03.Extra.Scenes.{tail}',
            f'{folder}/Show.S01E03.Trailer.{tail}',
            f'{folder}/Show.S01E03.番外.{tail}',
            f'{folder}/Show.S01E03.Part.1.&.Part.2.{tail}',
            f'{folder}/Show.S01E14.15.Minutes.{tail}',
            f'{folder}/Show.S01E01.to.02.{tail}',
            f'{folder}/Show.S01E01.nfdv.{tail}',
            f'{folder}/Show.S01E01.Story.2160p.WEB-DL-GRP.mkv',
            f'{folder}/Show.S01E05.Season.2.Recap.{tail}',
            f'{folder}/Show.S01E01.V2.02.{tail}',
            f'{folder}/Show.[v2]03.S01E02.{tail}',
            *(f'{folder}/Show.S01E01.1080p.WEB-{group}.mkv' for group in (
                'P2', 'GRPS02', 'toE02', 'toEP02', 'toE02v2', 'GRPv2', 'GRPx02', 'No02', '01to02', '02of12',
                'Vol2', 'Disc2', '02end', '02fin')),
            f'{folder}/Show.S02E01.Story.{tail}',
            f'Trailer.S01.1080p.WEB-DL-GRP/Show.S01E01.{tail}',
            f'Show.S01E09-E12.1080p.WEB-DL-GRP/Show.S01E08.{tail}',
            f'Show.S02E09-E12.1080p.WEB-DL-GRP/Show.S01E10.{tail}',
            f'Show.E09-E12.1080p.WEB-DL-GRP/Show.S01E08.{tail}',
            f'[剧名 第二季].Show.S01.1080p.WEB-DL-GRP/Show.S01E01.{tail}',
            f'Show.Ⅱ.S01.1080p.WEB-DL-GRP/Show.Ⅱ.S01E01.Episode.1.{tail}',
        ):
            with self.subTest(path=path):
                self.assertIsNone(self.parse(path))

    def test_prologue_has_its_own_key(self):
        folder = 'Show.S01.1080p.WEB-DL-GRP'
        for title in ('Prologue', '20261211'):
            self.assertEqual(self.parse(f'{folder}/Show.S01E00.{title}.1080p.WEB-DL-GRP.mkv'),
                             {(f'show s01e00 {title.lower()}', 1, 0)})
        for name in ('S01E00.Prologue.2160p', 'S02E00.Prologue.1080p', 'S01E00-E02.1080p', 'S01E00E01.1080p'):
            with self.subTest(name=name):
                self.assertIsNone(self.parse(f'{folder}/Show.{name}.WEB-DL-GRP.mkv'))


class UnnamedPackCase(LibraryFolderCase):
    """种子名里没写清晰度，只能从文件名认出是哪些集。"""

    NAME = 'Show.S01.WEB-DL.H264-GRP'

    def unnamed(self, *names, key='pack', season='S01', **fields):
        task = self.auto(key, self.NAME.replace('S01', season), kind='tv', files=[
            self.file(f'{self.NAME}/{name}.1080p.WEB-DL.H264-GRP.mkv', index=index) for index, name in enumerate(names)], **fields)
        self.records[key].seasons, self.records[key].episodes = season, ''
        return task

    def in_library(self, *numbers, **fields):
        for number in numbers:
            name = f'Season 1/Show (2025) - S01E{number:02d} - 1080p.mkv'
            self.put(self.show, name)
            self.imported(self.show / name, seasons='S01', episodes=f'E{number:02d}', **fields)

    def again(self):
        self.advance(180)
        return self.prepare()

    def allowed(self, task):
        return self.p._content_start_allowed(self.downloader, task, self.clock.monotonic() + 30)

    def keys(self, table, key='pack'):
        return {item[6] for item in getattr(self.p, table).get(key, ())}


class UploadedEpisodeTests(UnnamedPackCase):
    """第一集传完被取消勾选后，剩下的集要接着下。"""

    def setUp(self):
        super().setUp()
        self.task = self.unnamed('Show.S01E01', 'Show.S01E02', 'Show.S01E03')
        self.prepare()
        self.files['pack'][0].priority = 0

    def test_pack_is_still_recognised_and_starts(self):
        self.in_library(1, owner='pack')
        self.assertFalse(self.again())
        self.assertEqual(self.keys('_content_keys'), {1, 2, 3})
        self.assertEqual(self.keys('_content_selected_keys'), {2, 3})
        self.assertIsNone(self.p._content_unknown_reason(self.task))
        self.assertTrue(self.allowed(self.task))

    def test_other_seasons_of_the_show_are_not_held_up(self):
        other = self.unnamed('Show.S02E01', key='other', season='S02')
        self.again()
        self.assertTrue(self.allowed(other))

    def test_only_a_complete_library_makes_it_a_duplicate(self):
        self.in_library(2, 3)
        self.assertFalse(self.again())
        self.in_library(1)
        self.assertEqual(self.again(), {'pack'})

    def test_unticked_episode_does_not_block_another_task(self):
        self.task.state, self.task.progress = 'downloading', .5
        waiting = {number: self.auto(f'one{number}', f'Show.S01E{number:02d}.1080p.WEB-DL', kind='tv') for number in (1, 2)}
        for number in waiting:
            self.records[f'one{number}'].seasons, self.records[f'one{number}'].episodes = 'S01', f'E{number:02d}'
        self.again()
        self.assertEqual([self.allowed(waiting[number]) for number in (1, 2)], [True, False])

    def test_pack_read_between_rounds_is_treated_the_same(self):
        self.unnamed('Show.S03E01', 'Show.S03E02', key='late', season='S03')
        self.files['late'][0].priority = 0
        self.prepare(incremental=True)
        self.assertEqual(self.keys('_content_keys', 'late'), {1, 2})
        self.assertEqual(self.keys('_content_selected_keys', 'late'), {2})

    def test_pack_without_resolution_continues_too(self):
        self.torrents.pop('pack')
        for title, names, first, rest in (
            ('文件名都没写清晰度', ('E01.WEB-DL', 'E02.WEB-DL'), {(1, 1), (1, 2)}, {(1, 2)}),
            ('只有先导片', ('E00a.1080p', 'E00b.1080p'), {(1, 0)}, {(1, 0)}),
        ):
            with self.subTest(title):
                task = self.auto('plain', self.NAME, kind='tv', files=[
                    self.file(f'{self.NAME}/Show.S01{name}.H264-GRP.mkv', index=index) for index, name in enumerate(names)])
                self.records['plain'].seasons, self.records['plain'].episodes = 'S01', ''
                self.again()
                self.assertEqual(self.p._content_rescued_specs['plain'][1][-1], first)
                self.files['plain'][0].priority = 0
                self.in_library(int(names[0][1:3]), owner='plain')
                self.again()
                self.assertEqual(self.p._content_rescued_specs['plain'][1][-1], rest)
                self.assertTrue(self.allowed(task))
                self.files['plain'][1].priority = 0
                self.again()
                self.assertNotIn('plain', self.p._content_rescued_specs)

    def test_unreadable_file_or_unticked_film_stays_unknown(self):
        for name in ('Making.Of.1080p', 'Show.S01E04'):
            with self.subTest(name=name):
                self.files['pack'][3:] = [self.file(f'{self.NAME}/{name}.mkv', index=3)]
                self.again()
                self.assertFalse(self.p._content_keys.get('pack'))
        self.auto('film', 'Film.1991', tmdb=43, files=[self.file('Film.1991.1080p.mkv', priority=0)])
        self.again()
        self.assertFalse(self.p._content_keys.get('film'))


class PrologueTests(UnnamedPackCase):
    """先导片（E00）和正片装在一个包里。"""

    def prologue_in_library(self, title='Prologue'):
        name = 'Season 1/Show (2025) - S01E00 - 1080p.mkv'
        self.put(self.show, name)
        return self.imported(self.show / name, seasons='S01', episodes='E00', id=9,
                             src=f'/downloads/Show.S01E00.{title}.1080p.WEB-DL.H264-GRP.mkv')

    def test_mixed_pack_is_recognised_by_file_names(self):
        task = self.unnamed('Show.S01E00.Prologue', 'Show.S01E01', 'Show.S01E02')
        self.prepare()
        self.assertEqual(self.p._content_keys['pack'], self.p._content_selected_keys['pack'])
        self.assertEqual(self.p._content_keys['pack'], self.episodes(1, 2) | {
            ('tv', 42, '1080p', 'SDR', 'show s01e00 prologue', 1, 0)})
        self.assertTrue(self.allowed(task))

    def test_duplicate_only_when_the_same_prologue_is_there_too(self):
        self.unnamed('Show.S01E00.Prologue', 'Show.S01E01', 'Show.S01E02')
        self.in_library(1, 2)
        self.assertFalse(self.prepare())
        row = self.prologue_in_library('Reunion')
        self.assertFalse(self.again())
        self.rows.remove(row)
        self.prologue_in_library()
        self.assertEqual(self.again(), {'pack'})

    def test_prologue_that_cannot_be_told_apart_keeps_the_pack(self):
        self.unnamed('Show.E00', 'Show.E01', 'Show.E02')
        self.in_library(1, 2)
        self.assertFalse(self.prepare())
        self.assertFalse(self.p._content_keys.get('pack'))

    def test_named_pack_only_fetches_what_is_missing(self):
        name = 'Show.S01.1080p.WEB-DL.H264-GRP'
        task = self.auto('pack', name, kind='tv', files=[
            self.file(f'{name}/Show.S01E{number:02d}.1080p.WEB-DL.H264-GRP.mkv', index=number) for number in range(3)])
        self.records['pack'].seasons, self.records['pack'].episodes = 'S01', ''
        self.qbc.torrents_file_priority.side_effect = self.apply_priority
        self.in_library(1)
        self.assertFalse(self.prepare())
        self.assertFalse(self.p._content_unexpanded_seasons.get('pack'))
        self.assertTrue(self.p._trim_season_pack_dup_files(self.downloader, task, self.clock.monotonic() + 30))
        self.assertEqual([file.priority for file in self.files['pack']], [1, 0, 1])


class RecordedEpisodesTests(LibraryFolderCase):
    """MP 下载记录里的集数会写错：片名里的数字、“共 N 集”，或者整包只记了一集。"""

    def setUp(self):
        super().setUp()
        self.qbc.torrents_file_priority.side_effect = self.apply_priority

    def recorded(self, episodes, numbers=(1, 2, 3, 4), key='pack', name='Show.S01.1080p.WEB-DL', **fields):
        task = self.auto(key, name, kind='tv', files=[
            self.file(f'{name}/Show.S01E{number:02d}.1080p.mkv', index=index) for index, number in enumerate(numbers)], **fields)
        self.records[key].seasons, self.records[key].episodes = 'S01', episodes
        return task

    def in_library(self, *numbers):
        for number in numbers:
            name = f'Season 1/Show (2025) - S01E{number:02d} - 1080p.mkv'
            self.put(self.show, name)
            self.imported(self.show / name, seasons='S01', episodes=f'E{number:02d}')

    def again(self, seconds=180):
        self.advance(seconds)
        return self.prepare()

    def allowed(self, task):
        return self.p._content_start_allowed(self.downloader, task, self.clock.monotonic() + 30)

    def known(self, key='pack'):
        return {item[6] for item in self.p._content_keys.get(key, ())}

    def removed(self):
        for seconds in (180, 25 * HOUR, 180):
            self.again(seconds)
        return [call.kwargs['torrent_hashes'] for call in self.qbc.torrents_delete.call_args_list]

    def test_wrong_records_follow_the_file_list(self):
        for text, numbers in (('E12', (1, 2, 3)), ('E10', range(1, 11)), ('E01', range(1, 21)),
                              ('E05-E300', (5,)), ('E05-E12', (5,)), ('E2020', (1, 2)), ('E01-E09', range(1, 13))):
            with self.subTest(text=text):
                self.recorded(text, numbers)
                self.again()
                self.assertEqual(self.known(), set(numbers))
                self.p._record_episode_checks.clear()

    def test_pack_recorded_as_one_episode_is_no_duplicate_of_that_episode(self):
        task = self.recorded('E01')
        self.in_library(1)
        self.assertFalse(self.prepare())
        self.assertTrue(self.allowed(task))
        self.assertEqual([file.priority for file in self.files['pack']], [0, 1, 1, 1])
        # 证实写错以后，别的集传完被取消勾选，剩下的刚好和记录一样，也不改回去。
        for file in self.files['pack']:
            file.priority = int(file is self.files['pack'][0])
        self.again()
        self.assertEqual(self.known(), {1, 2, 3, 4})
        self.in_library(2, 3, 4)
        self.assertEqual(self.again(), {'pack'})

    def test_one_readable_file_is_enough_to_prove_it(self):
        self.recorded('E01')
        self.files['pack'].append(self.file('Show.S01.1080p.WEB-DL/Show.S00E01.1080p.mkv', index=4))
        self.in_library(1)
        self.assertFalse(self.prepare())
        self.assertTrue(self.p._content_unexpanded_seasons.get('pack'))

    def test_selection_made_by_mp_is_kept(self):
        self.recorded('E03-E04')
        for file in self.files['pack'][:2]:
            file.priority = 0
        self.p._enable_library_dup_auto_delete = True
        self.prepare()
        self.assertEqual(self.known(), {3, 4})
        self.assertIs(self.p._record_episode_checks['pack'][2], False)
        self.assertEqual(self.p._content_history_sessions['pack'], self.p._content_session_sig(self.torrents['pack']))
        # 核对过的不用每轮重新取清单。
        self.qbc.torrents_files.reset_mock()
        self.again()
        self.qbc.torrents_files.assert_not_called()
        # 没勾的集不算“没认出来”，勾选的都在库就照常清掉。
        self.in_library(3, 4)
        self.assertEqual(self.removed(), ['pack'])

    def test_episodes_renumbered_by_mp_are_kept(self):
        def renumber(name, description=''):
            meta = Meta(name, description)
            meta.episode_list = [number - 12 if number > 12 else number for number in meta.episode_list]
            return meta

        def other_season(name, description=''):
            meta = Meta(name, description)
            meta.begin_season = 2
            return meta

        # 最后一种：这次没认成（出错），也不能当成写错。
        for text, numbers, meta in (('E01-E02', (13, 14), renumber), ('E01-E02', (1, 14), renumber),
                                    ('E12', (1, 2, 3), other_season), ('E12', (1, 2, 3), ValueError('x'))):
            with self.subTest(text=text, numbers=numbers), patch.object(self.module, 'MetaInfo', side_effect=meta):
                self.recorded(text, numbers)
                self.again()
                self.assertEqual(self.known(), self.p._content_numbers(text, 'E'))
                self.p._record_episode_checks.clear()

    def test_file_name_without_season_still_proves_it(self):
        name = 'Show.S02.1080p.WEB-DL'
        self.auto('pack', name, kind='tv', files=[
            self.file(f'{name}/Show.E{number:02d}.1080p.mkv', index=number) for number in (1, 2, 3)])
        self.records['pack'].seasons, self.records['pack'].episodes = 'S02', 'E12'
        self.prepare()
        self.assertEqual(self.known(), {1, 2, 3})

    def test_file_lists_are_read_a_few_per_round_and_checked_before_starting(self):
        total = self.p.MAX_RECORD_CHECK_FETCHES + 3
        tasks = [self.recorded('E99', key=f'pack{index:02d}', added_on=self.clock.time() - 3600 + index)
                 for index in range(total)]
        self.in_library(99)
        self.p._pack_files_ignore_quota = False
        self.prepare()
        unchecked = [task for task in tasks if self.p._recorded_episodes_unchecked(task)]
        self.assertEqual(len(unchecked), 3)
        # 还没核对的先按记录算；真要启动时当场核对。
        self.assertEqual(self.p._library_dup_hashes, {task.hash for task in unchecked})
        self.assertTrue(self.allowed(unchecked[0]))
        self.assertEqual(self.known(unchecked[0].hash), {1, 2, 3, 4})
        # 每 30 秒一次的快速补位时间很紧，不在这时核对。
        self.advance(30)
        self.p._quick_mode = True
        self.prepare()
        self.assertEqual(len([task for task in tasks if self.p._recorded_episodes_unchecked(task)]), 2)
        self.again()
        self.assertFalse([task for task in tasks if self.p._recorded_episodes_unchecked(task)])
        self.assertFalse(self.p._library_dup_hashes)

    def test_new_task_is_checked_between_rounds_too(self):
        self.prepare()
        self.recorded('E12')
        self.prepare(incremental=True)
        self.assertEqual(self.known(), {1, 2, 3, 4})

    def test_episode_in_the_torrent_name_needs_no_check(self):
        task = self.recorded('E05', (5,), name='Show.S01E05.1080p.WEB-DL')
        with patch.object(self.p, '_files_pack_version', wraps=self.p._files_pack_version) as version:
            self.prepare()
            self.again()
        self.assertEqual(version.call_count, 1)
        self.qbc.torrents_files.assert_not_called()
        self.assertFalse(self.p._recorded_episodes_unchecked(task))

    def test_task_without_metadata_waits(self):
        task = self.recorded('E12', size=0)
        self.prepare()
        self.assertFalse(self.p._recorded_episodes_unchecked(task))
        self.assertNotIn('pack', self.p._record_episode_checks)

    def test_changed_record_is_checked_again(self):
        self.recorded('E01-E04')
        self.prepare()
        row = self.records['pack']
        self.assertFalse(self.p._recorded_episodes_wrong(row))
        row.episodes = 'E12'
        self.again()
        self.assertTrue(self.p._recorded_episodes_wrong(row))
        self.assertEqual(self.known(), {1, 2, 3, 4})
        row.episodes = 'E01-E04'
        self.assertFalse(self.p._recorded_episodes_wrong(row))
        self.again()
        self.assertEqual(self.known(), {1, 2, 3, 4})

    def test_unchecked_record_is_verified_before_removal(self):
        self.p._enable_library_dup_auto_delete = True
        self.p.MAX_RECORD_CHECK_FETCHES = 0
        self.in_library(2)
        for progress in (0, .3):
            with self.subTest(progress=progress):
                self.recorded('E02', (5,), progress=progress, downloaded=int(progress * 1000), completed=int(progress * 1000))
                self.assertEqual(self.again(), {'pack'})
                self.again(25 * HOUR)
                self.qbc.torrents_delete.assert_not_called()
                self.p._record_episode_checks.clear()

    def test_checks_are_dropped_with_the_task(self):
        self.recorded('E12')
        self.prepare()
        self.assertIn('pack', self.p._record_episode_checks)
        self.torrents.pop('pack')
        self.again()
        self.assertFalse(self.p._record_episode_checks)

    def test_pack_with_more_videos_than_known_episodes_is_never_removed(self):
        self.p._enable_library_dup_auto_delete = True
        for progress in (0, .3):
            with self.subTest(progress=progress):
                self.recorded('E02', progress=progress, downloaded=int(progress * 1000), completed=int(progress * 1000))
                for index, name in enumerate(('第一回', '第二回')):
                    self.files['pack'][index].name = f'Show.S01.1080p.WEB-DL/{name}.mkv'
                del self.files['pack'][2:]
                self.in_library(2)
                self.assertEqual(self.again(), {'pack'})
                self.again(25 * HOUR)
                self.again()
                self.qbc.torrents_delete.assert_not_called()
        # 只有一个正片文件时认得全，照常清掉；电影带的花絮也不算。
        self.recorded('E02', (2,))
        self.files['pack'].append(self.file('Show.S01.1080p.WEB-DL/Sample/sample.mkv', index=1))
        self.auto('film', 'Film.1991.1080p', tmdb=43, files=[
            self.file(f'Film.1991.1080p/{name}.mkv', index=index) for index, name in enumerate(('Film.1991.1080p', 'Interview'))])
        film = self.library / 'Film (1991) - 1080p.mkv'
        film.write_bytes(b'x')
        self.imported(film, kind='movie', tmdb=43)
        self.assertEqual(sorted(self.removed()), ['film', 'pack'])


class ReplacementTests(LibraryFolderCase):
    """换种之前先看库里有没有，已有的版本不再下一遍。"""

    def setUp(self):
        super().setUp()
        self.info = dict(hash='old', name='Knot.2021.1080p', size=1000, original_media=self.media)

    def candidate(self, title='Knot.2021.2160p', **updates):
        return super().candidate(title, **updates)

    def select(self, *rows):
        return self.p._select_best_torrent(list(rows), self.info, Meta(self.info['name']))

    def test_version_already_in_library_is_skipped(self):
        better, same = self.candidate(seeders=90), self.candidate('Knot.2021.1080p.WEB', seeders=8)
        self.assertIs(self.select(better, same)[0], better)
        self.library_file('Knot (2021) - 2160p.mkv')
        self.assertIs(self.select(better, same)[0], same)
        self.library_file('Knot (2021) - 1080p.mkv')
        self.recognize.reset_mock()
        self.assertEqual(self.select(better, same), (None, self.p.CANDIDATE_IN_LIBRARY))
        self.recognize.assert_not_called()

    def test_lower_picture_quality_in_library_does_not_count(self):
        better = self.candidate('Knot.2021.2160p.HDR')
        self.library_file('Knot (2021) - 2160p.mkv')
        self.assertIs(self.select(better)[0], better)

    def test_unknown_library_or_disabled_check_replaces_as_before(self):
        better = self.candidate()
        self.library_file('Knot (2021) - 2160p.mkv')
        self.assertIsNone(self.select(better)[0])
        for changes in (dict(_enable_library_dup_guard=False), dict(_content_transfer_targets=lambda *args: None)):
            with self.subTest(changes=list(changes)), patch.multiple(self.p, **changes):
                self.assertIs(self.select(better)[0], better)
        with patch.object(self.p, '_content_transfer_targets', side_effect=OSError('x')):
            self.assertIs(self.select(better)[0], better)

    def test_library_is_read_afresh_for_a_few_seconds_at_most(self):
        better = self.candidate()
        row = self.library_file('Knot (2021) - 2160p.mkv')
        with patch.object(self.p, '_content_transfer_targets', wraps=self.p._content_transfer_targets) as lookup:
            self.assertIsNone(self.select(better)[0])
        self.assertLessEqual(lookup.call_args.args[1], self.clock.monotonic() + self.p.REPLACEMENT_LIBRARY_CHECK_SECONDS)
        Path(row.dest).unlink()
        self.assertIs(self.select(better)[0], better)

    def test_episodes_count_one_by_one(self):
        self.media.type = self.module.MediaType.TV
        self.info.update(name='Knot.S01.1080p', episode_pairs=[[1, 1], [1, 2]])
        pack = self.candidate('Knot.S01.1080p.WEB')
        # 第 1 集是旧任务自己传上去的，同样算库里已有。
        self.library_file('Knot (2021) - S01E01 - 1080p.mkv', type='tv', seasons='S01', episodes='E01', download_hash='old')
        self.assertIs(self.select(pack)[0], pack)
        self.library_file('Knot (2021) - S01E02 - 1080p.mkv', type='tv', seasons='S01', episodes='E02')
        self.assertEqual(self.select(pack), (None, self.p.CANDIDATE_IN_LIBRARY))
        # 还差哪几集认不出来时不拦。
        del self.info['episode_pairs']
        self.assertIs(self.select(pack)[0], pack)

    def test_each_version_is_looked_up_once_and_recognition_stays_limited(self):
        self.library_file('Knot (2021) - 2160p.mkv')
        rows = [self.candidate(f'Knot.2021.2160p.v{index}', seeders=90 - index) for index in range(8)]
        good = self.candidate('Knot.2021.1080p.WEB', seeders=5)
        with patch.object(self.p, '_replacement_in_library', wraps=self.p._replacement_in_library) as lookup:
            self.assertIs(self.select(*rows, good)[0], good)
        self.assertEqual(lookup.call_count, 2)
        self.recognize.reset_mock()
        self.recognize.return_value = None
        rows = [self.candidate(f'Knot.2021.1080p.v{index}') for index in range(8)]
        self.assertEqual(self.select(*rows), (None, self.p.IDENTITY_UNCONFIRMED))
        self.assertEqual(self.recognize.call_count, 5)


class ReplacementVerdictTests(ZombieCase):
    def test_dead_task_is_not_dropped_because_the_version_is_in_library(self):
        audit = dict.fromkeys(self.p.ZOMBIE_SEARCH_BLOCKERS, False) | dict(
            raw_candidates=1, system_stopped=False, incomplete=False, truncated=False, site_count=1, finished_sites=1)
        info = dict(hash='old', known=True, name='Knot.2021.1080p', size=1000, original_media=self.media)
        for reason, verified in ((self.p.CANDIDATE_IN_LIBRARY, False), ('NO_CANDIDATE', True)):
            with self.subTest(reason=reason):
                self.assertEqual(self.p._zombie_search_verdict(info, self.media, audit, reason), reason)
                self.assertIs(bool(info.get('search_verified_for_zombie')), verified)


class LeftoverCleanTests(RoundCase):
    """片库里已经整包都有的半成品，满 24 小时后连文件一起清掉，不再因为共用文件夹、传过几集或没勾选而留下。"""

    def setUp(self):
        super().setUp()
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
        self.task = self.pack(.3, 0, state='stoppedDL')
        self.episode(1, 2)

    def test_separate_files_need_matching_locations(self):
        ours, other = 'Show.S01.1080p.WEB-DL/\u00e9.mkv', 'Show.S01.1080p.WEB-DL/b.mkv'
        folder = self.root / 'Show.S01.1080p.WEB-DL'
        link = self.root / 'link'
        link.symlink_to(self.root)

        def separate(name, content):
            mate = self.torrent('mate', files=[self.file(name)], content_path=str(content))
            return self.p._separate_files(self.torrent('mine', files=[self.file(ours)], content_path=str(folder)),
                                          self.files['mine'], mate, self.files['mate'])

        for name, content, expected in (
            (other, folder, True), (other, self.root / other, True), (other, self.root, True), (other, link / other, True),
            # 只差大小写，或同一个字母的两种编码，在有的磁盘上是同一个文件。
            (ours, folder, False), (ours.upper(), folder, False), (ours.replace('\u00e9', 'e\u0301'), folder, False),
            (other, '', False), (other, self.root / 'Renamed', False)):
            with self.subTest(name=name, content=content):
                self.assertIs(separate(name, content), expected)

    def neighbour(self, *names, **fields):
        """同一个文件夹里还在做的另一个任务。"""
        files = [self.file(name, size=GIB, index=index, progress=.5) for index, name in enumerate(names)]
        return self.auto('mate', 'Other.Name.S01.1080p', kind='电视剧', tmdb=77, username='人工', files=files, **(dict(
            state='downloading', progress=.5, size=GIB * len(files), downloaded=5, completed=5,
            content_path=str(self.root / names[0].split('/')[0])) | fields))

    def removed(self):
        self.prepare()
        self.qbc.torrents_delete.assert_not_called()
        self.advance(25 * HOUR)
        self.prepare()
        return [(call.kwargs['torrent_hashes'], call.kwargs['delete_files'])
                for call in self.qbc.torrents_delete.call_args_list]

    def test_neighbour_with_other_files_in_the_same_folder(self):
        self.neighbour('Show.S01.1080p.WEB-DL/Show.S01E03.1080p.WEB-DL.mkv')
        self.assertEqual(self.removed(), [('pack', True)])

    def test_other_removals_still_refuse_a_shared_folder(self):
        self.neighbour('Show.S01.1080p.WEB-DL/Show.S01E03.1080p.WEB-DL.mkv', content_path=str(self.root))
        self.prepare()
        for share in (False, True):
            self.assertIs(self.p._can_delete_files(
                self.downloader, self.task, list(self.torrents.values()), self.files['pack'], share_folders=share), share)

    def test_neighbour_that_could_lose_a_file_is_protected(self):
        other, ours = 'Show.S01.1080p.WEB-DL/Show.S01E03.1080p.WEB-DL.mkv', self.files['pack'][0].name

        def unreadable():
            self.qbc.torrents_files.side_effect = lambda torrent_hash: (
                TorrentFilesList(self.files[torrent_hash]) if torrent_hash != 'mate' else None)

        def incomplete():
            self.files['mate'][0].priority = None

        def linked():
            folder = self.root / 'Show.S01.1080p.WEB-DL'
            folder.rename(self.root / 'real')
            folder.symlink_to(self.root / 'real')

        for title, names, change in (
            ('同一个文件', (other, ours), None),
            ('只有大小写不同', (other, ours.replace('Show.S01E01', 'show.s01e01')), None),
            ('清单读不出来', (other,), unreadable),
            ('清单不完整', (other,), incomplete),
            ('文件夹是链接', (other,), linked),
        ):
            with self.subTest(title):
                self.neighbour(*names)
                if change:
                    change()
                self.assertEqual(self.removed(), [])
                self.setUp()

    def test_episode_uploaded_earlier(self, priority=0):
        self.task = self.pack(1, .3, state='stoppedDL')
        done = self.files['pack'][0]
        done.priority = priority
        for path in (self.root / done.name).parent.glob('*S01E01*'):
            path.unlink()
        own = self.row(done.name, id=50, ts=self.task.added_on + 60, size=done.size, dest=str(self.library / 'own.mkv'),
                       download_hash='pack', type='电视剧', tmdbid=42, seasons='S01', episodes='E01')
        self.rows.append(own)
        Path(own.dest).touch()
        self.assertEqual(self.removed(), [('pack', True)])

    def test_episode_just_moved_away_is_still_ticked(self):
        self.test_episode_uploaded_earlier(priority=1)

    def test_wrong_record_is_found_before_removal(self):
        self.p.MAX_RECORD_CHECK_FETCHES = 0
        for title, episodes, names in (('记错成别的集', 'E05', ()), ('有集认不出来', 'E02', ('第一回', '第二回'))):
            with self.subTest(title):
                self.pack(*[.3] * max(1, len(names)), state='stoppedDL')
                self.records['pack'].episodes = episodes
                for file, name in zip(self.files['pack'], names):
                    renamed = f'Show.S01.1080p.WEB-DL/{name}.mkv'
                    (self.root / f'{file.name}.!qB').rename(self.root / f'{renamed}.!qB')
                    file.name = renamed
                self.episode(int(episodes[1:]))
                self.prepare()
                self.assertEqual(self.p._library_dup_hashes, {'pack'})
                self.assertEqual(self.removed(), [])
                self.setUp()

    def test_unticked_file(self):
        for title, progress, expected in (('本地没有', 0, [('pack', True)]), ('下过一部分又手动取消', .2, [])):
            with self.subTest(title):
                self.task = self.pack(.3, 0, progress, state='stoppedDL')
                self.episode(3)
                self.p._upload_blocked(self.downloader, self.task, refresh=True)
                self.files['pack'][2].priority = 0
                self.prepare()
                # 会自动清掉的不算进“半成品太多”。
                self.assertIs(self.p._is_pending_library_dup_clean(
                    self.task, read=lambda table: self.p.data.get(table) or {}), bool(expected))
                self.assertEqual(self.removed(), expected)
                self.setUp()
