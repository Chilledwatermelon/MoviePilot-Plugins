"""v1.12.54 传过几集的整季包接着下、先导片混装、集数记错、换种查库与半成品清理的离线回归。"""

import json
import math
import os
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB, Meta, Obj, TorrentFilesList
from test_qboptimizerplus_v11220 import MIB, ZombieCase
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
        for name in ('S01E00.Prologue.2160p', 'S02E00.Prologue.1080p', 'S01E00-E02.1080p', 'S01E00E01.1080p',
                     'S01E00.Episode.1.1080p', 'S01E00.EP1.1080p'):
            with self.subTest(name=name):
                self.assertIsNone(self.parse(f'{folder}/Show.{name}.WEB-DL-GRP.mkv'))

    def test_ep0_title_idempotency_and_valid_version_key(self):
        """P1-5: 嵌套技术词（Dolby.Atmos.Vision / Web.1080p.DL / Blu.1080p.Ray）迭代清洗至不动点，键通过 _valid_version_key。"""
        folder = 'Show.S01.1080p.WEB-DL-GRP'
        version = ('tv', 42, '1080p', 'SDR', '', 1)
        for base in ('Show.S01E00.Dolby.Atmos.Vision.1080p.mkv',
                     'Show.S01E00.Web.1080p.DL.mkv',
                     'Show.S01E00.Blu.1080p.Ray.mkv'):
            with self.subTest(base=base):
                title = self.p._special_ep0_title(base)
                self.assertTrue(title)
                self.assertEqual(self.p._special_ep0_title(title), title)
                keys = self.p._pack_ep0_keys(f'{folder}/{base}', version)
                self.assertTrue(keys)
                for key in keys:
                    self.assertTrue(self.p._valid_version_key(key))
                    self.assertTrue(self.p._valid_content_rows([list(key)], []))

    def test_audit_hardened_extra_words_groups_and_brackets(self):
        """P1-7 / P1-8 / P2-13 / P3-15: 拒绝 OVA/Bonus/Special Cut、无分辨率 -Vol2/-P2/-GRPv2、-E02END、纯附赠目录与花括号 v2。"""
        folder, tail = 'Show.S01.1080p.WEB-DL-GRP', '1080p.WEB-DL-GRP.mkv'
        for path in (
            # P1-7
            f'{folder}/Show.S01E01.OVA.The.Lost.City.{tail}',
            f'{folder}/Show.S01E01.OVA.Part.1.{tail}',
            f'{folder}/Show.S01E01.Bonus.Reel.{tail}',
            f'{folder}/Show.S01E01.Special.Cut.{tail}',
            f'{folder}/Show.S01E01.Special.Recap.{tail}',
            f'{folder}/Show.S01E01.Extra.Commentary.{tail}',
            f'{folder}/Show.S01E01.Special.Part.1.{tail}',
            # P1-8
            f'{folder}/Show.S01E01.WEB-DL-Vol2.mkv',
            f'{folder}/Show.S01E01.WEB-DL-Disc2.mkv',
            f'{folder}/Show.S01E01.WEB-DL-P2.mkv',
            f'{folder}/Show.S01E01.WEB-DL-GRPv2.mkv',
            f'{folder}/Show.S01E01.Vol2.{tail}',
            f'{folder}/Show.S01E01.Disc2.{tail}',
            f'{folder}/Show.S01E01.Title-P2.mkv',
            f'{folder}/Show.S01E01.Title-GRPv2.mkv',
            # P2-13
            f'{folder}/Show.S01E01.1080p.WEB-DL-E02END.mkv',
            f'{folder}/Show.S01E01.1080p.WEB-DL-EP02FIN.mkv',
            f'{folder}/Show.S01E01.1080p.WEB-DL-S02END.mkv',
            f'Specials.S01.1080p/Specials.S01E01.1080p.mkv',
            f'Extras.S01.1080p/Extras.S01E01.1080p.mkv',
            f'Trailer.S01.1080p/Trailer.S01E01.1080p.mkv',
            f'OVA.S01.1080p/OVA.S01E01.1080p.mkv',
            # P3-15
            f'{folder}/Show.{{v2}}03.S01E02.{tail}',
            f'{folder}/Show.【v2】03.S01E02.{tail}',
            f'{folder}/Show.「v2」03.S01E02.{tail}',
        ):
            with self.subTest(path=path):
                self.assertIsNone(self.parse(path))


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

    def test_metainfo_transient_error_is_not_cached_and_blocks_predelete(self):
        """P0-1 / Codex P1-1: MetaInfo 瞬态异常不写永久缓存，且临删复核 fail-closed 不得按错集删盘。"""
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
        self.p.MAX_RECORD_CHECK_FETCHES = 0
        self.in_library(5)
        for progress in (0, .3):
            with self.subTest(progress=progress):
                task = self.recorded('E05', (1,), progress=progress,
                                     downloaded=int(progress * 1000), completed=int(progress * 1000))
                if progress:
                    (self.root / f'{self.files["pack"][0].name}.!qB').parent.mkdir(parents=True, exist_ok=True)
                    (self.root / f'{self.files["pack"][0].name}.!qB').write_bytes(b'data')
                    task.content_path = str(self.root / 'Show.S01.1080p.WEB-DL')
                self.assertEqual(self.again(), {'pack'})
                with patch.object(self.module, 'MetaInfo', side_effect=RuntimeError('transient')):
                    self.again(25 * HOUR)
                    self.qbc.torrents_delete.assert_not_called()
                    self.assertNotIn('pack', self.p._record_episode_checks)
                # MetaInfo 恢复后可正常复检并纠正为真实集号 E01。
                self.p.MAX_RECORD_CHECK_FETCHES = 8
                self.again()
                self.assertEqual(self.known(), {1})
                self.assertTrue(self.p._recorded_episodes_wrong(self.records['pack']))
                self.p.MAX_RECORD_CHECK_FETCHES = 0
                self.p._record_episode_checks.clear()

    def test_confirmed_wrong_record_survives_unticking_with_ready_files_cache(self):
        """P0-2: 已证实 wrong=True 的包在 E02 取消勾选且 _files_cache=READY 时，增量轮与临删均不得覆写回 False。"""
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
        task = self.recorded('E01', (1, 2), progress=.3, downloaded=300, completed=300)
        task.content_path = str(self.root / 'Show.S01.1080p.WEB-DL')
        (self.root / f'{self.files["pack"][0].name}.!qB').parent.mkdir(parents=True, exist_ok=True)
        (self.root / f'{self.files["pack"][0].name}.!qB').write_bytes(b'data')
        self.in_library(1)
        self.assertFalse(self.prepare())
        self.assertEqual(self.known(), {1, 2})
        self.assertIs(self.p._record_episode_checks['pack'][2], True)
        # 仅 E02 取消勾选，文件列表仍在 _files_cache=READY。
        self.files['pack'][1].priority = 0
        self.p._get_torrent_files(self.downloader, 'pack', force_refresh=True)
        self.advance(180)
        self.assertFalse(self.prepare(incremental=True))
        self.assertIs(self.p._record_episode_checks['pack'][2], True)
        self.assertEqual(self.known(), {1, 2})
        self.again(25 * HOUR)
        self.qbc.torrents_delete.assert_not_called()

    def test_duplicate_or_unparseable_files_never_pass_count_gate_to_delete(self):
        """Codex P1-1: 双 E01 重复集号与不可解析视频均不得回退 MP E01-E02 通过数量校验触发删盘。"""
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
        self.in_library(1, 2)
        cases = (
            ('duplicate_e01', ('Show.S01.1080p.WEB-DL/Disc1/Show.S01E01.1080p.mkv',
                               'Show.S01.1080p.WEB-DL/Disc2/Show.S01E01.1080p.mkv')),
            ('unparseable_second', ('Show.S01.1080p.WEB-DL/Show.S01E01.1080p.mkv',
                                    'Show.S01.1080p.WEB-DL/not-a-video-name.mkv')),
        )
        for label, names in cases:
            for progress in (0, .3):
                with self.subTest(label=label, progress=progress):
                    self.qbc.torrents_delete.reset_mock()
                    self.p._record_episode_checks.clear()
                    task = self.auto('pack', 'Show.S01.1080p.WEB-DL', kind='tv', progress=progress,
                                     downloaded=int(progress * 2000), completed=int(progress * 2000),
                                     content_path=str(self.root / 'Show.S01.1080p.WEB-DL'),
                                     files=[self.file(nm, index=i, progress=progress) for i, nm in enumerate(names)])
                    self.records['pack'].seasons, self.records['pack'].episodes = 'S01', 'E01-E02'
                    if progress:
                        for nm in names:
                            p = self.root / f'{nm}.!qB'
                            p.parent.mkdir(parents=True, exist_ok=True)
                            p.write_bytes(b'data')
                    self.assertEqual(self.again(), {'pack'})
                    self.again(25 * HOUR)
                    self.again()
                    self.qbc.torrents_delete.assert_not_called()
                    # 直接校验 _keys_cover_files 亦必须拒绝。
                    self.assertFalse(self.p._keys_cover_files(
                        self.p._content_keys['pack'], self.files['pack'], torrent=task, history=self.records['pack']))

    def test_trailer_show_name_does_not_empty_keys_cover_files(self):
        """P1-6: 剧名含 Trailer（如 Trailer.Park.Boys）时 _keys_cover_files 不得清空视频列表绕过防误删护栏。"""
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
        self.in_library(2)
        name = 'Trailer.Park.Boys.S01.1080p.WEB-DL'
        for progress in (0, .3):
            with self.subTest(progress=progress):
                self.qbc.torrents_delete.reset_mock()
                self.p._record_episode_checks.clear()
                task = self.auto('pack', name, kind='tv', progress=progress,
                                 downloaded=int(progress * 2000), completed=int(progress * 2000),
                                 content_path=str(self.root / name),
                                 files=[self.file(f'{name}/{ep}.mkv', index=i, progress=progress)
                                        for i, ep in enumerate(('第一回', '第二回'))])
                self.records['pack'].seasons, self.records['pack'].episodes = 'S01', 'E02'
                if progress:
                    for ep in ('第一回', '第二回'):
                        p = self.root / name / f'{ep}.mkv.!qB'
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_bytes(b'data')
                self.assertEqual(self.again(), {'pack'})
                self.assertFalse(self.p._keys_cover_files(
                    self.p._content_keys['pack'], self.files['pack'], torrent=task, history=self.records['pack']))
                self.again(25 * HOUR)
                self.again()
                self.qbc.torrents_delete.assert_not_called()

    def test_remapped_cover_still_rejects_duplicates_unparseable_and_cross_season(self):
        """Codex P1-1 / #70 P0: 合法同季重映射逐文件核验放行，但重复集号、不可解析、越界、重叠与跨季异常一律拒绝。"""
        def renumber(name, description=''):
            meta = Meta(name, description)
            meta.episode_list = [n - 12 if n > 12 else n for n in meta.episode_list]
            return meta

        task = self.recorded('E01-E02', (13, 14))
        with patch.object(self.module, 'MetaInfo', side_effect=renumber):
            self.again()
            keys = self.p._content_keys['pack']
            self.assertTrue(self.p._keys_cover_files(keys, self.files['pack'], torrent=task, history=self.records['pack']))
            dup_files = [self.file('Show.S01.1080p.WEB-DL/D1/Show.S01E13.1080p.mkv', index=0),
                         self.file('Show.S01.1080p.WEB-DL/D2/Show.S01E13.1080p.mkv', index=1)]
            self.assertFalse(self.p._keys_cover_files(keys, dup_files, torrent=task, history=self.records['pack']))
            bad_files = [self.file('Show.S01.1080p.WEB-DL/Show.S01E13.1080p.mkv', index=0),
                         self.file('Show.S01.1080p.WEB-DL/not-a-video.mkv', index=1)]
            self.assertFalse(self.p._keys_cover_files(keys, bad_files, torrent=task, history=self.records['pack']))
            cross_files = [self.file('Show.S01.1080p.WEB-DL/Show.S02E01.1080p.mkv', index=0),
                           self.file('Show.S01.1080p.WEB-DL/Show.S02E02.1080p.mkv', index=1)]
            self.assertFalse(self.p._keys_cover_files(keys, cross_files, torrent=task, history=self.records['pack']))
        # 即使缓存标记了 remapped=True，若实时 MetaInfo 异常、映射越界、重叠或空集，_keys_cover_files 仍必须拒绝。
        with patch.object(self.module, 'MetaInfo', side_effect=RuntimeError('transient')):
            self.assertFalse(self.p._keys_cover_files(keys, self.files['pack'], torrent=task, history=self.records['pack']))

        def out_of_range(name, description=''):
            meta = Meta(name, description)
            meta.episode_list = [1 if n == 13 else 3 for n in meta.episode_list]
            return meta

        def colliding(name, description=''):
            meta = Meta(name, description)
            meta.episode_list = [1 for _ in meta.episode_list]
            return meta

        def empty_eps(name, description=''):
            meta = Meta(name, description)
            meta.episode_list = []
            return meta

        def cross_end_season(name, description=''):
            meta = Meta(name, description)
            meta.episode_list = [n - 12 if n > 12 else n for n in meta.episode_list]
            meta.begin_season = 1
            meta.end_season = 2
            meta.season_list = [1, 2]
            return meta

        def cross_season_list(name, description=''):
            meta = Meta(name, description)
            meta.episode_list = [n - 12 if n > 12 else n for n in meta.episode_list]
            meta.begin_season = 1
            meta.season_list = [1, 2]
            return meta

        for label, fn in (
            ('out_of_range', out_of_range), ('colliding', colliding), ('empty_eps', empty_eps),
            ('cross_end_season', cross_end_season), ('cross_season_list', cross_season_list),
        ):
            with self.subTest(label=label), patch.object(self.module, 'MetaInfo', side_effect=fn):
                self.assertFalse(self.p._keys_cover_files(
                    keys, self.files['pack'], torrent=task, history=self.records['pack']))
        # #78 P3-2: 校验 _meta_matches_season 拦截跨季同时保留真实 MoviePilot begin_season=None 默认 season_list=[1]。
        self.assertFalse(self.p._meta_matches_season(Obj(begin_season=1, end_season=2, season_list=[1, 2]), 1))
        self.assertFalse(self.p._meta_matches_season(Obj(begin_season=1, end_season=None, season_list=[1, 2]), 1))
        self.assertTrue(self.p._meta_matches_season(Obj(begin_season=None, end_season=None, season_list=[1]), 2))

    def test_episode_title_with_extra_word_not_dropped_while_same_ep_sample_still_ignored(self):
        """Opus P1: 分集标题含 Trailer/Sample/CM 时不得被花絮过滤丢弃导致误删；已有正片的真 Sample 照常忽略。"""
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
        self.in_library(1, 2)
        folder = 'Show.S01.1080p.WEB-DL'
        for extra_ep in (
            'Show.S01E03.The.Trailer.1080p.WEB-DL.mkv',
            'Show.S01E03.The.Sample.1080p.WEB-DL.mkv',
            'Show.S01E03.CM.Punk.1080p.WEB-DL.mkv',
        ):
            for progress in (0, .3):
                with self.subTest(extra_ep=extra_ep, progress=progress):
                    self.qbc.torrents_delete.reset_mock()
                    self.p._record_episode_checks.clear()
                    names = (
                        f'{folder}/Show.S01E01.1080p.WEB-DL.mkv',
                        f'{folder}/Show.S01E02.1080p.WEB-DL.mkv',
                        f'{folder}/{extra_ep}',
                    )
                    task = self.auto('pack', folder, kind='tv', progress=progress,
                                     downloaded=int(progress * 3000), completed=int(progress * 3000),
                                     content_path=str(self.root / folder),
                                     files=[self.file(nm, index=i, progress=progress) for i, nm in enumerate(names)])
                    self.records['pack'].seasons, self.records['pack'].episodes = 'S01', 'E01-E02'
                    if progress:
                        for nm in names:
                            p = self.root / f'{nm}.!qB'
                            p.parent.mkdir(parents=True, exist_ok=True)
                            p.write_bytes(b'data')
                    kept = self.p._non_extra_video_files(self.files['pack'], folder)
                    self.assertEqual(len(kept), 3)
                    self.again()
                    self.again(25 * HOUR)
                    self.again()
                    self.qbc.torrents_delete.assert_not_called()
        # 对照：已有对应 E02 正片的真 Sample 文件仍正常忽略并按在库清理（重置临时目录避免前面 0.3 载荷残留）。
        self.tearDown()
        self.setUp()
        self.p._enable_library_dup_auto_delete = True
        self.in_library(1, 2)
        self.recorded('E01-E02', (1, 2))
        self.files['pack'].append(self.file(f'{folder}/Sample/Show.S01E02.sample.mkv', index=2))
        self.assertEqual(len(self.p._non_extra_video_files(self.files['pack'], folder)), 2)
        self.assertEqual(self.removed(), ['pack'])

    def test_unticked_empty_metainfo_fails_closed_without_caching_false(self):
        """#78 P2: Loop 3 核验未勾选文件时 MetaInfo 返回空集必须 fail-closed（返回 None、不缓存 wrong=False、不误删）。"""
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
        self.in_library(1, 12)

        # 场景 A（0% 空壳，全取消勾选，MP 错记 E12，MetaInfo 返回空集）
        def always_empty(name, description=''):
            meta = Meta(name, description)
            meta.episode_list = []
            return meta

        self.recorded('E12', (1, 2), progress=0, downloaded=0, completed=0)
        for f in self.files['pack']:
            f.priority = 0
        with patch.object(self.module, 'MetaInfo', side_effect=always_empty):
            self.again()
            self.assertNotIn('pack', self.p._record_episode_checks)
            self.again(25 * HOUR)
            self.again()
            self.qbc.torrents_delete.assert_not_called()

        # 场景 B（半成品，E01 勾选在库且在盘、E02 未勾选不在库且不在盘，MP 错记 E01,E12，MetaInfo(E02) 返回空集）
        self.qbc.torrents_delete.reset_mock()
        self.p._record_episode_checks.clear()

        def empty_on_e02(name, description=''):
            meta = Meta(name, description)
            if 'E02' in name:
                meta.episode_list = []
            return meta

        task = self.recorded('E01,E12', (1, 2), progress=.3, downloaded=300, completed=300)
        task.content_path = str(self.root / 'Show.S01.1080p.WEB-DL')
        self.files['pack'][1].priority = 0
        p = self.root / f'{self.files["pack"][0].name}.!qB'
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'data')
        with patch.object(self.module, 'MetaInfo', side_effect=empty_on_e02):
            self.again()
            self.assertNotIn('pack', self.p._record_episode_checks)
            self.again(25 * HOUR)
            self.again()
            self.qbc.torrents_delete.assert_not_called()

    def test_remapped_full_per_file_check_blocks_unmapped_and_out_of_range_episodes(self):
        """#70 P0: 禁止单文件抽检放行 remapped，[E13, E05] / [E13, E14->E03] / [E13, E14, E05] 均须识破写错且严禁删盘。"""
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
        self.in_library(1, 2)

        def renumber(name, description=''):
            meta = Meta(name, description)
            meta.episode_list = [n - 12 if n > 12 else n for n in meta.episode_list]
            return meta

        def partial_oob(name, description=''):
            meta = Meta(name, description)
            meta.episode_list = [{13: 1, 14: 3}.get(n, n) for n in meta.episode_list]
            return meta

        for label, numbers, fn in (
            ('unmapped_e05', (13, 5), renumber),
            ('partial_oob_e14_to_e03', (13, 14), partial_oob),
            ('three_file_pack_with_unmapped_e05', (13, 14, 5), renumber),
        ):
            with self.subTest(label=label), patch.object(self.module, 'MetaInfo', side_effect=fn):
                self.qbc.torrents_delete.reset_mock()
                self.p._record_episode_checks.clear()
                task = self.recorded('E01-E02', numbers, progress=.3, downloaded=300, completed=300)
                task.content_path = str(self.root / 'Show.S01.1080p.WEB-DL')
                for f in self.files['pack']:
                    p = self.root / f'{f.name}.!qB'
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b'data')
                self.assertEqual(self.again(), set())
                self.assertEqual(self.known(), set(numbers))
                self.assertTrue(self.p._recorded_episodes_wrong(self.records['pack']))
                self.again(25 * HOUR)
                self.again()
                self.qbc.torrents_delete.assert_not_called()

    def test_incremental_eval_drops_removed_record_episode_checks(self):
        """P3-14: _evaluate_content_incremental 同步清理已移除任务的 _record_episode_checks 条目。"""
        self.recorded('E12')
        self.prepare()
        self.assertIn('pack', self.p._record_episode_checks)
        self.torrents.pop('pack')
        self.advance(180)
        self.prepare(incremental=True)
        self.assertNotIn('pack', self.p._record_episode_checks)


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

    def test_library_check_stops_once_recognition_quota_reached(self):
        """P2-10: recognized 达到 5 后立即停止，不再对后续不同版本候选调用 _replacement_in_library。"""
        self.recognize.return_value = None
        rows = [
            *(self.candidate(f'Knot.2021.2160p.DV.v{i}', seeders=90 - i) for i in range(5)),
            self.candidate('Knot.2021.2160p.HDR', seeders=50),
            self.candidate('Knot.2021.2160p.WEB', seeders=40),
            self.candidate('Knot.2021.1080p.WEB', seeders=30),
        ]
        with patch.object(self.p, '_replacement_in_library', wraps=self.p._replacement_in_library) as lookup:
            self.assertEqual(self.select(*rows), (None, self.p.IDENTITY_UNCONFIRMED))
        # 前 5 个同版本只查 1 次，满 5 次识别后直接退出，绝不再查后面 3 个不同版本。
        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(self.recognize.call_count, 5)

    def test_library_checks_never_exhaust_45s_budget_before_recognition(self):
        """Codex P2: 6 个不同版本候选在 45s 预算内，查库总预算/次数受控并预留识别时间，绝不因查库耗干导致 recognize=0 SEARCH_TIMEOUT。"""
        rows = [
            self.candidate('Knot.2021.2160p.DV.WEB', seeders=90),
            self.candidate('Knot.2021.2160p.HDR.WEB', seeders=85),
            self.candidate('Knot.2021.2160p.WEB', seeders=80),
            self.candidate('Knot.2021.1080p.DV.WEB', seeders=75),
            self.candidate('Knot.2021.1080p.HDR.WEB', seeders=70),
            self.candidate('Knot.2021.1080p.WEB', seeders=65),
        ]
        # 模拟每次查片库耗满 8 秒且命中（前两个版本在库），第 3 个起预算耗尽按“照旧换种”直接进入识别并选中。
        calls = []

        def slow_in_lib(info, versions, dl):
            calls.append(dl - self.clock.monotonic())
            self.clock.sleep(self.p.REPLACEMENT_LIBRARY_CHECK_SECONDS)
            return True

        deadline = self.clock.monotonic() + 45
        with patch.object(self.p, '_replacement_in_library', side_effect=slow_in_lib):
            best, reason = self.p._select_best_torrent(rows, self.info, Meta(self.info['name']), deadline=deadline)
        self.assertIsNotNone(best)
        self.assertEqual(reason, '')
        self.assertLessEqual(len(calls), 2)
        self.assertLess(self.clock.monotonic(), deadline - self.p.REPLACEMENT_RECOGNIZE_RESERVE_SECONDS)
        self.assertEqual(self.recognize.call_count, 1)

        # 剩余时间已不足预留窗口（如仅剩 10s）时跳过查库直接识别合法候选。
        self.recognize.reset_mock()
        short_dl = self.clock.monotonic() + 10
        with patch.object(self.p, '_replacement_in_library', side_effect=AssertionError('should skip lib check')):
            best2, reason2 = self.p._select_best_torrent([rows[-1]], self.info, Meta(self.info['name']), deadline=short_dl)
        self.assertIs(best2, rows[-1])
        self.assertEqual(reason2, '')
        self.assertEqual(self.recognize.call_count, 1)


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

    def test_separate_files_blocks_subdir_symlink_normpath_parent_escape_and_file_dir_collision(self):
        """P0-4: _separate_files 拦截子目录/文件符号链接、normpath 等价路径、content_path 链接/越界父目录、文件与目录同名。"""
        base_dir = self.root / 'Show'
        season1 = base_dir / 'Season1'
        season1.mkdir(parents=True, exist_ok=True)
        (season1 / 'ep1.mkv').write_bytes(b'x')
        (base_dir / 'S1').symlink_to(season1)
        t_mine = self.torrent('mine', files=[self.file('Show/Season1/ep1.mkv')], content_path=str(base_dir))
        t_sym = self.torrent('sym', files=[self.file('Show/S1/ep1.mkv')], content_path=str(base_dir))
        self.assertFalse(self.p._separate_files(t_mine, self.files['mine'], t_sym, self.files['sym']))

        # 文件级与 .!qB 别名符号链接
        real_f = self.root / 'real_ep.mkv'
        real_f.write_bytes(b'x')
        (base_dir / 'ep_link.mkv').symlink_to(real_f)
        t_f1 = self.torrent('f1', files=[self.file('Show/ep_other.mkv')], content_path=str(base_dir))
        t_f2 = self.torrent('f2', files=[self.file('Show/ep_link.mkv')], content_path=str(base_dir))
        self.assertFalse(self.p._separate_files(t_f1, self.files['f1'], t_f2, self.files['f2']))
        (base_dir / 'ep_qb.mkv.!qB').symlink_to(real_f)
        t_qb = self.torrent('fqb', files=[self.file('Show/ep_qb.mkv')], content_path=str(base_dir))
        self.assertFalse(self.p._separate_files(t_f1, self.files['f1'], t_qb, self.files['fqb']))

        # content_path 自身是指向 save_path 或祖先的符号链接，或直接落到 save_path 父目录
        show_link = self.root / 'ShowLink'
        show_link.symlink_to(self.root)
        t_clink = self.torrent('clink', files=[self.file('Show/ep2.mkv')], content_path=str(show_link))
        self.assertFalse(self.p._separate_files(t_f1, self.files['f1'], t_clink, self.files['clink']))
        t_parent = self.torrent('parent', files=[self.file('Show/ep2.mkv')], content_path=str(self.root.parent))
        self.assertFalse(self.p._separate_files(t_f1, self.files['f1'], t_parent, self.files['parent']))

        # 未 normpath 的 ./ 与 // 等价路径
        for alias_name in ('Show/./ep_other.mkv', 'Show//ep_other.mkv'):
            t_dup = self.torrent('dup', files=[self.file(alias_name)], content_path=str(base_dir))
            self.assertFalse(self.p._separate_files(t_f1, self.files['f1'], t_dup, self.files['dup']))

        # 文件名与对方子目录名冲突
        t_file = self.torrent('as_file', files=[self.file('Show/sub')], content_path=str(base_dir))
        t_dir = self.torrent('as_dir', files=[self.file('Show/sub/ep1.mkv')], content_path=str(base_dir))
        self.assertFalse(self.p._separate_files(t_file, self.files['as_file'], t_dir, self.files['as_dir']))

    def test_shared_folder_neighbor_rename_toctou_aborts_delete(self):
        """P0-3 / Codex P1-2: 临删窗口内共享目录邻居改名成目标同名文件（stamp 不变）或清单拉取失败，必须中止删盘。"""
        other = 'Show.S01.1080p.WEB-DL/Show.S01E03.1080p.WEB-DL.mkv'
        ours = self.files['pack'][0].name
        self.neighbour(other)
        self.prepare()
        self.advance(25 * HOUR)

        # 在 _verify_library_dup_partial_delete 期间，邻居把 ep3.mkv 重命名为与 pack 相同的 ep1.mkv（保持 stamp 完全不变）。
        orig_verify = self.p._verify_library_dup_partial_delete
        renamed = [False]

        def rename_during_verify(*args, **kwargs):
            ok = orig_verify(*args, **kwargs)
            if not renamed[0]:
                renamed[0] = True
                self.files['mate'][0].name = ours
            return ok

        with patch.object(self.p, '_verify_library_dup_partial_delete', side_effect=rename_during_verify):
            self.prepare()
        self.assertTrue(renamed[0])
        self.qbc.torrents_delete.assert_not_called()

        # 临删窗口邻居清单拉取失败也必须中止删盘。
        self.setUp()
        self.neighbour(other)
        self.prepare()
        self.advance(25 * HOUR)
        orig_verify2 = self.p._verify_library_dup_partial_delete
        orig_files_fn = self.qbc.torrents_files.side_effect
        fail_next = [False]

        def fail_mate_after_verify(*args, **kwargs):
            ok = orig_verify2(*args, **kwargs)
            fail_next[0] = True
            return ok

        def files_side_effect(torrent_hash):
            if fail_next[0] and torrent_hash == 'mate':
                raise OSError('qb timeout')
            return orig_files_fn(torrent_hash)

        self.qbc.torrents_files.side_effect = files_side_effect
        with patch.object(self.p, '_verify_library_dup_partial_delete', side_effect=fail_mate_after_verify):
            self.prepare()
        self.assertTrue(fail_next[0])
        self.qbc.torrents_delete.assert_not_called()

    def test_pending_library_dup_clean_aligns_with_uploaded_unticked_episode(self):
        """P2-11: 自己已上传移走并取消勾选（priority=0, progress=1.0）的半成品，_is_pending_library_dup_clean 返回 True。"""
        self.task = self.pack(1, .3, state='stoppedDL')
        done = self.files['pack'][0]
        done.priority = 0
        for path in (self.root / done.name).parent.glob('*S01E01*'):
            path.unlink()
        own = self.row(done.name, id=50, ts=self.task.added_on + 60, size=done.size, dest=str(self.library / 'own.mkv'),
                       download_hash='pack', type='电视剧', tmdbid=42, seasons='S01', episodes='E01')
        self.rows.append(own)
        Path(own.dest).touch()
        self.prepare()
        self.assertTrue(self.p._is_pending_library_dup_clean(
            self.task, read=lambda table: self.p.data.get(table) or {}))
        # 若上传护栏有未闭合项则仍阻断。
        self.p._schedule_entries('file_upload_guard')['pack'] = {
            'added_on': self.task.added_on, 'unresolved': [0],
        }
        self.assertFalse(self.p._is_pending_library_dup_clean(
            self.task, read=lambda table: self.p.data.get(table) or {}))

    def test_shared_folder_disk_replace_hardlink_and_dir_symlink_toctou_aborts_delete(self):
        """Codex 二轮 P0: _neighbors_unchanged() 返回 True 后真实磁盘 os.replace / 硬链接 / 目录符号链接替换均须阻断删盘。"""
        other = 'Show.S01.1080p.WEB-DL/Show.S01E03.1080p.WEB-DL.mkv'
        mate_disk = self.root / f'{other}.!qB'
        pack_disk = self.root / f'{self.files["pack"][0].name}.!qB'

        # 场景 1: _neighbors_unchanged() 返回 True 后立刻 os.replace(neighbor_payload, current_payload)，qB 元数据不变。
        self.neighbour(other)
        mate_disk.parent.mkdir(parents=True, exist_ok=True)
        mate_disk.write_bytes(b'neighbor-precious-payload')
        self.prepare()
        self.advance(25 * HOUR)
        orig_unchanged = self.p._neighbors_unchanged
        swapped = [False]

        def swap_after_unchanged(*args, **kwargs):
            ok = orig_unchanged(*args, **kwargs)
            if ok and not swapped[0]:
                swapped[0] = True
                os.replace(mate_disk, pack_disk)
            return ok

        with patch.object(self.p, '_neighbors_unchanged', side_effect=swap_after_unchanged):
            self.prepare()
        self.assertTrue(swapped[0])
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(pack_disk.read_bytes(), b'neighbor-precious-payload')

        # 场景 2: 目标文件存在硬链接（st_nlink > 1）时直接阻断 delete_files=True。
        self.setUp()
        pack_disk = self.root / f'{self.files["pack"][0].name}.!qB'
        hardlink_copy = self.root / 'hardlink_copy.mkv'
        os.link(pack_disk, hardlink_copy)
        self.neighbour(other)
        self.assertEqual(self.removed(), [])

        # 场景 3: _neighbors_unchanged() 返回 True 后中间目录被替换为指向同文件的符号链接。
        self.setUp()
        self.neighbour(other)
        (self.root / f'{other}.!qB').write_bytes(b'neighbor-data')
        self.prepare()
        self.advance(25 * HOUR)
        orig_unchanged3 = self.p._neighbors_unchanged
        dir_swapped = [False]

        def symlink_dir_after_unchanged(*args, **kwargs):
            ok = orig_unchanged3(*args, **kwargs)
            if ok and not dir_swapped[0]:
                dir_swapped[0] = True
                folder = self.root / 'Show.S01.1080p.WEB-DL'
                real_dir = self.root / 'Show_real_target'
                folder.rename(real_dir)
                folder.symlink_to(real_dir)
            return ok

        with patch.object(self.p, '_neighbors_unchanged', side_effect=symlink_dir_after_unchanged):
            self.prepare()
        self.assertTrue(dir_swapped[0])
        self.qbc.torrents_delete.assert_not_called()

        # 场景 4（Opus P3-1）: 两次 _can_delete_files 校验之间发生外部 os.replace(neighbor_payload, current_payload)，
        # 第二次校验对照首次基线 lstat 立即阻断删盘。
        self.setUp()
        self.neighbour(other)
        mate_disk4 = self.root / f'{other}.!qB'
        pack_disk4 = self.root / f'{self.files["pack"][0].name}.!qB'
        mate_disk4.parent.mkdir(parents=True, exist_ok=True)
        mate_disk4.write_bytes(b'neighbor-between-passes')
        self.prepare()
        self.advance(25 * HOUR)
        orig_can_del = self.p._can_delete_files
        pass_calls = [0]
        swapped_between = [False]

        def swap_between_can_delete(*args, **kwargs):
            ok = orig_can_del(*args, **kwargs)
            pass_calls[0] += 1
            if ok and pass_calls[0] == 1 and not swapped_between[0]:
                swapped_between[0] = True
                os.replace(mate_disk4, pack_disk4)
            return ok

        with patch.object(self.p, '_can_delete_files', side_effect=swap_between_can_delete):
            self.prepare()
        self.assertTrue(swapped_between[0])
        self.assertEqual(pass_calls[0], 2)
        self.qbc.torrents_delete.assert_not_called()
        self.assertEqual(pack_disk4.read_bytes(), b'neighbor-between-passes')

    def test_unrelated_neighbors_in_same_save_path_not_refetched_in_final_window(self):
        """#70 P2: 同 save_path 下目录完全独立的无关种子不进 shared_neighbor_meta，临删窗口不再重发 torrents_files RPC。"""
        other = 'Show.S01.1080p.WEB-DL/Show.S01E03.1080p.WEB-DL.mkv'
        self.neighbour(other)
        (self.root / f'{other}.!qB').write_bytes(b'shared-neighbor')
        unrelated_hashes = []
        for idx in range(5):
            uh = f'other{idx}'
            unrelated_hashes.append(uh)
            ufile = f'OtherShow{idx}.S01.1080p/OtherShow{idx}.S01E01.mkv'
            self.auto(uh, f'OtherShow{idx}.S01.1080p', kind='电视剧', tmdb=80 + idx, username='人工',
                      state='downloading', progress=.5, size=GIB, downloaded=5, completed=5,
                      content_path=str(self.root / f'OtherShow{idx}.S01.1080p'),
                      files=[self.file(ufile, size=GIB, index=0, progress=.5)])
        self.prepare()
        self.advance(25 * HOUR)
        orig_unchanged = self.p._neighbors_unchanged
        orig_files_fn = self.qbc.torrents_files.side_effect
        in_final_window = [False]
        final_window_fetches = []

        def mark_final_window(*args, **kwargs):
            ok = orig_unchanged(*args, **kwargs)
            if ok:
                in_final_window[0] = True
            return ok

        def track_files(torrent_hash):
            if in_final_window[0]:
                final_window_fetches.append(torrent_hash)
            return orig_files_fn(torrent_hash)

        self.qbc.torrents_files.side_effect = track_files
        with patch.object(self.p, '_neighbors_unchanged', side_effect=mark_final_window):
            self.prepare()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='pack')
        self.assertIn('pack', final_window_fetches)
        self.assertIn('mate', final_window_fetches)
        for uh in unrelated_hashes:
            self.assertNotIn(uh, final_window_fetches)


class GapALibrarySelfOkTests(RoundCase):
    """Gap A / P1-9: 未勾选集（priority=0）允许命中本任务实存在库行，已勾选集仍严格要求外部在库。"""

    def setUp(self):
        super().setUp()
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True

    def _own_row(self, number, *, key='pack', id=50):
        dest = self.library / f'own_S01E{number:02d}.mkv'
        dest.touch()
        f_obj = self.files[key][number - 1]
        row = self.row(f_obj.name,
                       id=id, ts=self.torrents[key].added_on + 60, size=f_obj.size, dest=str(dest),
                       download_hash=key, type='电视剧', tmdbid=42, seasons='S01', episodes=f'E{number:02d}')
        self.rows.append(row)
        return row

    def test_zero_percent_partial_ticked_pack_hits_self_uploaded_unticked_episode(self):
        """0% 整季包 E01-E05 勾选+外部在库，E06 priority=0 仅 self 在库 → 命中防重并 24h 后删壳。"""
        task = self.pack(0, 0, 0, 0, 0, 0, state='stoppedDL')
        for f in self.files['pack']:
            for p in (self.root / f.name).parent.glob(f'*{Path(f.name).stem}*'):
                p.unlink()
        self.files['pack'][5].priority = 0
        self.episode(1, 2, 3, 4, 5)
        self._own_row(6, id=60)
        self.assertEqual(self.prepare(), {'pack'})
        self.assertIn('pack', self.p._library_dup_confirmed)
        self.assertIn('pack', self.p.data['library_dup_state']['qb'])
        # 增量轮复用亦保持一致
        self.advance(60)
        self.assertEqual(self.prepare(incremental=True), {'pack'})
        # 满 24h 后通过 _verify_library_dup_delete 并 delete_files=False 删壳
        self.advance(25 * HOUR)
        self.prepare()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='pack')

    def test_missing_unticked_episode_still_not_duplicate(self):
        """同结构但未勾选 E06 库里不存在 → 仍返回 False（守住 v11254:155）。"""
        self.pack(0, 0, 0, 0, 0, 0, state='stoppedDL')
        self.files['pack'][5].priority = 0
        self.episode(1, 2, 3, 4, 5)
        self.assertFalse(self.prepare())

    def test_fully_ticked_pack_still_requires_external_evidence(self):
        """全勾选包（selected == versions）含 self 行 → 仍返回 False（守住 v11230:643）。"""
        self.pack(0, 0, 0, 0, 0, 0, state='stoppedDL')
        self.episode(1, 2, 3, 4, 5)
        self._own_row(6, id=61)
        self.assertFalse(self.prepare())
        # 取消勾选 E06 后（selected 变化，即使 session sig 未变），增量轮不会复用过期负结果。
        self.files['pack'][5].priority = 0
        self.p._get_torrent_files(self.downloader, 'pack', force_refresh=True)
        self.advance(60)
        self.assertEqual(self.prepare(incremental=True), {'pack'})

    def test_partial_pack_self_uploaded_without_external_e01_cleans_after_grace(self):
        """>0% 半成品 E01 自己上传取消勾选（无外部 E01 行）+ E02 外部在库 → 命中防重并满 24h 删盘；护栏未闭合仍拦截。"""
        task = self.pack(1, .3, state='stoppedDL')
        done = self.files['pack'][0]
        done.priority = 0
        for path in (self.root / done.name).parent.glob('*S01E01*'):
            path.unlink()
        self.episode(2)
        self._own_row(1, id=62)
        self.assertEqual(self.prepare(), {'pack'})
        self.assertIn('pack', self.p._library_dup_confirmed)
        self.assertTrue(self.p._is_pending_library_dup_clean(
            task, read=lambda table: self.p.data.get(table) or {}))
        # UPLOAD_PENDING 护栏未闭合时仍拦截（持久化 file_upload_guard 且刷新不会放行）
        self.p.save_data('file_upload_guard', {'qb': {'pack': {
            'added_on': task.added_on, 'unresolved': [0], 'guard_paused': True, 'states': {'0': 'UPLOAD_PENDING'},
        }}})
        self.advance(25 * HOUR)
        self.prepare()
        self.assertFalse(self.p._is_pending_library_dup_clean(
            task, read=lambda table: self.p.data.get(table) or {}))
        self.qbc.torrents_delete.assert_not_called()
        # 护栏清零后正常 delete_files=True 清退
        self.p.save_data('file_upload_guard', {'qb': {}})
        self.advance(60)
        self.prepare()
        self.qbc.torrents_delete.assert_called_once_with(delete_files=True, torrent_hashes='pack')


class GapBRescueAndProtectedTests(UnnamedPackCase):
    """Gap B / P2-12: protected_holders、混合清晰度、无标识/冲突 E00、全取消勾选均不污染 unknown_tmdbs 且零误删。"""

    def test_protected_holders_rescue_in_full_and_incremental_rounds(self):
        """protected_holders 中的无清晰度包（含可补出 keys 与纯 no_res_tv）在全量与增量轮均不污染 unknown_tmdbs。"""
        # 场景 1: 126395（种子名无清晰度，文件名含 1080p，第 1 集取消勾选，受 _protected_hashes 保护）
        t1 = self.unnamed('Show.S01E01', 'Show.S01E02', key='p1', season='S01',
                          state='stoppedDL', progress=.2, downloaded=200, completed=200)
        self.files['p1'][0].priority = 0
        self.p._protected_hashes.add('p1')
        # 场景 2: 19123（种子名无季/无清晰度，文件名无清晰度，受 _protected_hashes 保护）
        t2 = self.auto('p2', 'Other.Show.WEB-DL', kind='tv', tmdb=99, state='stoppedDL',
                       progress=.9, downloaded=900, completed=900,
                       files=[self.file('Other.Show.WEB-DL/Other.S03E01.WEB-DL.mkv', index=0, progress=.9)])
        self.records['p2'].seasons, self.records['p2'].episodes = '', ''
        self.p._protected_hashes.add('p2')
        # 同剧其他季 & 同集竞争任务
        other_s2 = self.unnamed('Show.S02E01', key='s2', season='S02')
        same_e2 = self.auto('e2', 'Show.S01E02.1080p.WEB-DL', kind='tv')
        self.records['e2'].seasons, self.records['e2'].episodes = 'S01', 'E02'
        other_s4 = self.auto('s4', 'Other.Show.S04E01.1080p.WEB-DL', kind='tv', tmdb=99)
        self.records['s4'].seasons, self.records['s4'].episodes = 'S04', 'E01'

        for incremental in (False, True):
            with self.subTest(incremental=incremental):
                self.advance(60)
                self.p._protected_hashes.update({'p1', 'p2'})
                self.prepare(incremental=incremental)
                self.assertEqual(self.p._local_unknown_tmdbs, set())
                # protected_holders 严禁写入 _content_keys（不进删停）
                self.assertFalse(self.p._content_keys.get('p1'))
                self.assertFalse(self.p._content_keys.get('p2'))
                # 同剧其他季放行，同集仍互斥拦截
                self.assertTrue(self.allowed(other_s2))
                self.assertFalse(self.allowed(same_e2))
                self.assertTrue(self.allowed(other_s4))

    def test_mixed_resolution_and_ep0_unnamed_or_collision_do_not_pollute_unknown_tmdbs(self):
        """混合清晰度、ep0_unnamed+正片、两个 E00 标题碰撞 → 降级 no_res_tv（不产 keys、不污染整剧、同集仍互斥）。"""
        cases = (
            ('mixed_res', ('Show.S01E01.1080p.WEB-DL.mkv', 'Show.S01E02.WEB-DL.mkv')),
            ('ep0_unnamed_with_main', ('Show.E00.720p.WEB-DL.mkv', 'Show.S01E01.720p.WEB-DL.mkv')),
            ('ep0_title_collision', ('Show.S01E00.1080p.WEB-DL-GRP1.mkv', 'Show.S01E00.1080p.BluRay-GRP2.mkv',
                                     'Show.S01E01.1080p.WEB-DL.mkv')),
        )
        for label, fnames in cases:
            with self.subTest(label=label):
                self.torrents.clear()
                self.files.clear()
                self.records.clear()
                self.auto('pack', self.NAME, kind='tv', state='stoppedDL', progress=.3, downloaded=300, completed=300,
                          files=[self.file(f'{self.NAME}/{nm}', index=i, progress=.3) for i, nm in enumerate(fnames)])
                self.records['pack'].seasons, self.records['pack'].episodes = 'S01', ''
                other_s2 = self.unnamed('Show.S02E01', key='s2', season='S02')
                same_e1 = self.auto('e1', 'Show.S01E01.1080p.WEB-DL', kind='tv')
                self.records['e1'].seasons, self.records['e1'].episodes = 'S01', 'E01'
                self.again()
                self.assertEqual(self.p._local_unknown_tmdbs, set())
                self.assertFalse(self.p._content_keys.get('pack'))
                self.assertEqual(self.p._content_rescued_specs['pack'][0], 'no_res_tv')
                self.assertTrue(self.allowed(other_s2))
                self.assertFalse(self.allowed(same_e1))

    def test_ep0_eff_best_uses_ticked_only_and_all_unticked_no_unknown_pollution(self):
        """P2-12: tv_special_ep0 的 eff_best 仅算勾选文件；全部非 sample 视频取消勾选时不污染 unknown_tmdbs。"""
        task = self.auto('ep0p', self.NAME, kind='tv', state='stoppedDL', progress=.4, downloaded=400, completed=400,
                         files=[
                             self.file(f'{self.NAME}/Show.S01E00a.1080p.HDR.WEB-DL.mkv', index=0, priority=0, progress=1),
                             self.file(f'{self.NAME}/Show.S01E00b.1080p.WEB-DL.mkv', index=1, priority=1, progress=.2),
                         ])
        self.records['ep0p'].seasons, self.records['ep0p'].episodes = 'S01', ''
        self.again()
        self.assertEqual(self.p._content_rescued_specs['ep0p'][0], 'tv_special_ep0')
        self.assertEqual(self.p._content_rescued_specs['ep0p'][1][2], 'SDR')

        # 全部非 sample 视频取消勾选：不写 _content_rescued_specs、自身禁启，但同剧其他季放行、不污染 unknown_tmdbs。
        self.files['ep0p'][1].priority = 0
        other_s2 = self.unnamed('Show.S02E01', key='s2', season='S02')
        for incremental in (False, True):
            with self.subTest(incremental=incremental):
                self.advance(60)
                self.prepare(incremental=incremental)
                self.assertNotIn('ep0p', self.p._content_rescued_specs)
                self.assertEqual(self.p._local_unknown_tmdbs, set())
                self.assertFalse(self.allowed(task))
                self.assertTrue(self.allowed(other_s2))

    def test_extract_rescue_tv_eps_supports_3x01_and_episode_word(self):
        """Gap B / #70 P1 / Codex 二轮 P2: 显式集号优先于 NxNN，且 NxNN 须有显式季号佐证或排除宽高比/单文件型号。"""
        # 显式集号严格优先于 16x10 / 16x09 / 10x10 / 5x10
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.16x10.E05.1080p.mkv'), {(1, 5)})
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.16x09.E02.1080p.mkv'), {(1, 2)})
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.10x10.EP05.1080p.mkv'), {(1, 5)})
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.10x10.第05集.1080p.mkv'), {(1, 5)})
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.5x10.Episode.05.1080p.mkv'), {(1, 5)})
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.S02.Episode.05.WEB-DL.mkv'), {(2, 5)})
        # 无季号佐证的单文件 NxNN 与宽高比均返回空
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.1920x1080.16x9.x264.mkv'), set())
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.16x09.1920x1080.mkv'), set())
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.16x09.S16.WEB-DL.mkv'), set())
        self.assertEqual(self.p._extract_rescue_tv_eps('Router.WiFi.6x01.WEB-DL.mkv'), set())
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.3x01.WEB-DL.mkv'), set())
        # 有显式季号佐证（history 或路径/目录季号）正常识别
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.3x01.WEB-DL.mkv', history=Obj(seasons='S03')), {(3, 1)})
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.S03/Show.3x01.WEB-DL.mkv'), {(3, 1)})
        self.assertEqual(self.p._extract_rescue_tv_eps('Show.16x09.WEB-DL.mkv', history=Obj(seasons='S16')), {(16, 9)})

    def test_rescue_nxnn_corroboration_blocks_single_aspect_or_model_and_allows_multi_episode_pack(self):
        """Codex 二轮 P2: 单文件 16x09/6x01 及重复集号不产出 keys 不误删，同包多集 3x01+3x02 正常佐证解析。"""
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
        for label, season_num, ep_num, fnames in (
            ('single_aspect_16x09', 16, 9, ('Show.16x09.1920x1080.mkv',)),
            ('single_model_6x01', 6, 1, ('Router.WiFi.6x01.WEB-DL.mkv',)),
            ('dup_ep_6x01_two_files', 6, 1, ('Router.WiFi.6x01.Part1.mkv', 'Router.WiFi.6x01.Part2.mkv')),
        ):
            with self.subTest(label=label):
                self.torrents.clear()
                self.files.clear()
                self.records.clear()
                self.rows.clear()
                self.qbc.torrents_delete.reset_mock()
                lib_f = self.library / f'Show.S{season_num:02d}E{ep_num:02d}.1080p.mkv'
                lib_f.write_bytes(b'lib')
                self.rows.append(self.row(
                    f'Show.S{season_num:02d}E{ep_num:02d}.1080p.mkv', id=300 + season_num, dest=str(lib_f),
                    download_hash='ext', type='电视剧', tmdbid=42,
                    seasons=f'S{season_num:02d}', episodes=f'E{ep_num:02d}'))
                self.auto('pack', 'Unlabeled.Show.WEB-DL', kind='tv', state='stoppedDL',
                          progress=.3, downloaded=300, completed=300,
                          files=[self.file(f'Unlabeled.Show.WEB-DL/{nm}', index=i, progress=.3)
                                 for i, nm in enumerate(fnames)])
                self.records['pack'].seasons, self.records['pack'].episodes = '', ''
                self.again()
                self.assertFalse(self.p._content_keys.get('pack'))
                self.assertNotIn('pack', self.p._library_dup_hashes)
                self.advance(25 * HOUR)
                self.prepare()
                self.qbc.torrents_delete.assert_not_called()

        # 多文件不同集号 3x01 + 3x02（无 history.seasons）通过整包多集佐证解析出 S03E01/S03E02
        self.torrents.clear()
        self.files.clear()
        self.records.clear()
        self.auto('pack3', 'Unlabeled.Show.WEB-DL', kind='tv', state='stoppedDL',
                  progress=.3, downloaded=300, completed=300,
                  files=[
                      self.file('Unlabeled.Show.WEB-DL/Show.3x01.1080p.WEB-DL.mkv', index=0, progress=.3),
                      self.file('Unlabeled.Show.WEB-DL/Show.3x02.1080p.WEB-DL.mkv', index=1, progress=.3),
                  ])
        self.records['pack3'].seasons, self.records['pack3'].episodes = '', ''
        self.again()
        self.assertEqual({(k[5], k[6]) for k in self.p._content_keys.get('pack3', ())}, {(3, 1), (3, 2)})

        # #78 P3-1: 第 4 季 4x01..4x04（无 history.seasons）不再被 _ASPECT_NXNN 误拦 4x03。
        self.torrents.clear()
        self.files.clear()
        self.records.clear()
        self.auto('pack4', 'Show.S04.WEB-DL', kind='tv', state='stoppedDL',
                  progress=.3, downloaded=300, completed=300,
                  files=[self.file(f'Show.S04.WEB-DL/Show.4x{ep:02d}.1080p.WEB-DL.mkv', index=ep - 1, progress=.3)
                         for ep in range(1, 5)])
        self.records['pack4'].seasons, self.records['pack4'].episodes = '', ''
        self.again()
        self.assertEqual({(k[5], k[6]) for k in self.p._content_keys.get('pack4', ())},
                         {(4, 1), (4, 2), (4, 3), (4, 4)})

    def test_rescue_keeps_episode_title_with_extra_word_and_drops_same_ep_sample(self):
        """Opus P1: 无清晰度兜底解析对含 Trailer/Sample/CM 的未覆盖分集标题按正片保留，同集真 Sample 仍剔除。"""
        self.p._enable_library_dup_auto_delete = self.p._enable_library_dup_partial_clean = True
        for extra_ep in (
            'Show.S01E03.The.Trailer.1080p.WEB-DL.mkv',
            'Show.S01E03.The.Sample.1080p.WEB-DL.mkv',
            'Show.S01E03.CM.Punk.1080p.WEB-DL.mkv',
        ):
            with self.subTest(extra_ep=extra_ep):
                self.torrents.clear()
                self.files.clear()
                self.records.clear()
                self.rows.clear()
                self.qbc.torrents_delete.reset_mock()
                for ep in (1, 2):
                    lib_f = self.library / f'Show.S01E{ep:02d}.1080p.mkv'
                    lib_f.write_bytes(b'lib')
                    self.rows.append(self.row(
                        f'Show.S01E{ep:02d}.1080p.mkv', id=400 + ep, dest=str(lib_f),
                        download_hash='ext', type='电视剧', tmdbid=42, seasons='S01', episodes=f'E{ep:02d}'))
                self.auto('pack', self.NAME, kind='tv', state='stoppedDL', progress=.3, downloaded=300, completed=300,
                          files=[
                              self.file(f'{self.NAME}/Show.S01E01.1080p.WEB-DL.mkv', index=0, progress=.3),
                              self.file(f'{self.NAME}/Show.S01E02.1080p.WEB-DL.mkv', index=1, progress=.3),
                              self.file(f'{self.NAME}/{extra_ep}', index=2, progress=.3),
                          ])
                self.records['pack'].seasons, self.records['pack'].episodes = 'S01', ''
                self.again()
                self.assertEqual({(k[5], k[6]) for k in self.p._content_keys.get('pack', ())},
                                 {(1, 1), (1, 2), (1, 3)})
                self.assertNotIn('pack', self.p._library_dup_hashes)
                self.advance(25 * HOUR)
                self.prepare()
                self.qbc.torrents_delete.assert_not_called()

        # 同集真 Sample 照常剔除（不会把 E01 重复或污染）
        self.torrents.clear()
        self.files.clear()
        self.records.clear()
        self.auto('pack_s', self.NAME, kind='tv', state='stoppedDL', progress=.3, downloaded=300, completed=300,
                  files=[
                      self.file(f'{self.NAME}/Show.S01E01.1080p.WEB-DL.mkv', index=0, progress=.3),
                      self.file(f'{self.NAME}/Show.S01E02.1080p.WEB-DL.mkv', index=1, progress=.3),
                      self.file(f'{self.NAME}/Sample/Show.S01E01.sample.mkv', index=2, progress=.3),
                  ])
        self.records['pack_s'].seasons, self.records['pack_s'].episodes = 'S01', ''
        self.again()
        self.assertEqual({(k[5], k[6]) for k in self.p._content_keys.get('pack_s', ())}, {(1, 1), (1, 2)})


class GapCZombieCoolingTests(ZombieCase):
    """Gap C: 功能 1 写入的无 source NO_CANDIDATE 冷却不得永久饿死成熟僵尸，且功能 1 礼让成熟暂停僵尸。"""

    def setUp(self):
        super().setUp()
        self.mature(size=12 * GIB, completed=1536 * MIB)

    def _record_zero_miss(self, reason='NO_CANDIDATE'):
        self.p._record_miss(self.old.hash, reason, True, True, self.old.added_on, source='zero')
        miss = self.p._get_replacement_miss(self.old.hash)
        self.assertNotIn('source', miss)
        self.assertIn(self.old.hash, self.p._replacement_cooling_hashes([self.old]))

    def test_zero_no_candidate_cooling_penetrates_to_full_zombie_search_never_blind_drop(self):
        """成熟僵尸被功能 1 写入无 source NO_CANDIDATE 冷却：入 queues['zombie']、必重跑完整僵尸搜索、绝不直接删。"""
        self._record_zero_miss('NO_CANDIDATE')
        # 1. _clean_zombie_torrents 不再跳过
        z_queue = self.partial_queue()
        self.assertEqual([row[0].hash for row in z_queue], [self.old.hash])

        # 2. _run_replacement_queues 放进 queues['zombie'] 而非 ready_zombie（受搜索配额约束）
        self.p._search_limit = 0
        with patch.object(self.p, '_replace_torrent', wraps=self.p._replace_torrent) as rep:
            self.p._run_replacement_queues(self.downloader, list(self.torrents.values()), [], [], z_queue)
        rep.assert_not_called()
        self.qbc.torrents_delete.assert_not_called()

        # 3. 放开搜索配额，验证绝不直接删而是完整执行僵尸搜索；真无候选时删除成功
        self.p._search_limit = 3
        self.pages([self.candidate(seeders=0).torrent_info], [])
        ok, failure = self.search_old()
        self.assertTrue(ok)
        self.assertIsNone(failure)
        self.assertEqual(self.search.search_torrents.call_count, 2)
        self.assertEqual(self.p._zombie_metrics['qb_removed'], 1)
        self.qbc.torrents_delete.assert_called_once()

    def test_zero_no_candidate_penetration_error_overwrites_source_zombie_no_storm(self):
        """穿透搜索遇到 SEARCH_ERROR / CANDIDATE_IN_LIBRARY 时覆写 source='zombie'，次轮自动服从僵尸冷却。"""
        for label, side_effect in (
            ('search_error', OSError('site down')),
            ('candidate_in_library', None),
        ):
            with self.subTest(label=label):
                self.setUp()
                self._record_zero_miss('NO_CANDIDATE')
                if side_effect is not None:
                    self.search.search_torrents.side_effect = side_effect
                else:
                    self.pages([self.candidate(seeders=20).torrent_info], [])
                with patch.object(self.p, '_replacement_in_library', return_value=True):
                    ok, _ = self.search_old()
                self.assertFalse(ok)
                miss = self.p._get_replacement_miss(self.old.hash)
                self.assertEqual(miss.get('source'), 'zombie')
                # 次轮必须服从僵尸冷却，不再入队也不再触发搜索
                self.assertEqual(self.partial_queue(), [])
                before = self.search.search_torrents.call_count
                self.assertEqual(self.search_old(), (False, None))
                self.assertEqual(self.search.search_torrents.call_count, before)

    def test_non_empty_zero_cooling_reasons_still_obeyed(self):
        """非 NO_CANDIDATE 的功能 1 冷却（SEARCH_TIMEOUT / SEARCH_ERROR / IDENTITY_UNCONFIRMED）仍服从冷却不穿透。"""
        for reason in ('SEARCH_TIMEOUT', 'SEARCH_ERROR', 'IDENTITY_UNCONFIRMED'):
            with self.subTest(reason=reason):
                self.setUp()
                self._record_zero_miss(reason)
                self.assertEqual(self.partial_queue(), [])
                self.assertEqual(self.search_old(), (False, None))
                self.search.search_torrents.assert_not_called()

    def test_zero_seed_clean_yields_mature_paused_zombie_but_keeps_other_dead_tasks(self):
        """Layer 2: 功能 1 收集时礼让成熟暂停僵尸（drop=False），但 <256MiB / <1% drop=True / 未成熟任务照常处理。"""
        self.p._enable_zero_seed_clean = True
        small = self.torrent('small', name='Small.2021.1080p', state='stoppedDL',
                             added_on=self.clock.now - 100 * HOUR, size=10 * GIB,
                             downloaded=50 * MIB, completed=50 * MIB, progress=0.005,
                             time_active=7 * HOUR, dlspeed=0, num_seeds=0, num_complete=0)
        self.p.data['threshold_paused'].append('small')
        self.p.data['threshold_paused_owners']['qb']['small'] = small.added_on
        immature = self.torrent('young', name='Young.2021.1080p', state='stoppedDL',
                                added_on=self.clock.now - 100 * HOUR, size=10 * GIB,
                                downloaded=1 * GIB, completed=1 * GIB, progress=0.1,
                                time_active=7 * HOUR, dlspeed=0, num_seeds=0, num_complete=0)
        self.p.data['threshold_paused'].append('young')
        self.p.data['threshold_paused_owners']['qb']['young'] = immature.added_on

        snap = self.p._build_scan_snapshot(math.inf)
        with patch.object(self.p, '_verify_no_seeders', return_value=('dead', '0做种')):
            queued = self.p._clean_zero_seed_torrents(
                self.downloader, [self.old, small, immature], 'qb', collect=True, scan_snapshot=snap)
        queued_hashes = [row[0].hash for row in queued]
        self.assertNotIn(self.old.hash, queued_hashes)
        self.assertIn('small', queued_hashes)
        self.assertIn('young', queued_hashes)
