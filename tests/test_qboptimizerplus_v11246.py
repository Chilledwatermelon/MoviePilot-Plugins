"""QbOptimizerPlus v1.12.46 四项实盘校准优化专项回归测试。"""

import json
import math
from pathlib import Path
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB, ROOT
from test_qboptimizerplus_v11230 import ContentCase


class V11246ProductionAlignedTests(ContentCase):
    """覆盖：1) 剧集同分辨率画质去重（不跨分辨率拦截）2) >0% 防重半成品四重安全清退与陈旧标签清理 3) 无键文件级/目录兜底抢救 4) 慢速1h折算+24h大包预留+0%托管新种快补。"""

    def allowed(self, task):
        return self.p._content_start_allowed(self.downloader, task, self.clock.monotonic() + 60)

    def test_v11246_version_defaults_and_manifest(self):
        self.assertEqual(self.p.plugin_version, '1.12.46')
        pkg = json.loads((ROOT / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = pkg['QbOptimizerPlus']
        self.assertEqual(plugin['version'], '1.12.46')
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.46')
        expected_switches = (
            'dedupe_tv_by_resolution',
            'enable_library_dup_partial_clean',
            'enable_unkeyed_file_rescue',
            'enable_big_task_reservation',
        )
        form_json = json.dumps(self.p.get_form()[0], ensure_ascii=False)
        for key in expected_switches:
            self.assertIs(self.p.SPOOL_DEFAULTS[key], False)
            self.assertIs(getattr(self.p, '_' + key), False)
            self.assertIn(key, form_json)
        # 确认已彻底移除与“4K/1080p 各留一版”冲突的旧草案开关
        for removed in ('block_lower_res_in_library', 'allow_unkeyed_zero_library_start'):
            self.assertNotIn(removed, self.p.SPOOL_DEFAULTS)
            self.assertNotIn(removed, form_json)

    # ── 特性 1：剧集同分辨率画质去重（绝不跨分辨率拦截 4K↔1080p）────────────────

    def test_feature1_dedupe_tv_by_resolution_same_res_only_never_cross_res(self):
        self.p._dedupe_tv_by_resolution = True
        self.p._dedupe_movie_by_resolution = True

        # 库里已有剧集 S01E01 2160p DV 与 S01E02 2160p SDR，以及电影 2160p DV
        self.library_file(
            'DemoShow (2025) - S01E01 - 2160p.WEB-DL.DV.mkv',
            type='电视剧', tmdbid=61001, seasons='S01', episodes='E01',
        )
        self.library_file(
            'DemoShow (2025) - S01E02 - 2160p.WEB-DL.mkv',
            type='电视剧', tmdbid=61001, seasons='S01', episodes='E02',
        )
        self.library_file(
            'DemoMovie (2025) - 2160p.WEB-DL.DV.mkv',
            type='电影', tmdbid=61002,
        )

        # 同分辨率（2160p）：DV 拦 HDR 和 SDR，但不拦不同分辨率（1080p）！
        tv_hdr_e01 = self.auto(
            'tvhdr1', 'DemoShow.S01E01.2160p.WEB-DL.HDR.H265', kind='电视剧', tmdb=61001,
            size=6 * GIB, amount_left=6 * GIB, added_on=self.clock.now - 100,
        )
        tv_sdr_e01 = self.auto(
            'tvsdr1', 'DemoShow.S01E01.2160p.WEB-DL.H265', kind='电视剧', tmdb=61001,
            size=5 * GIB, amount_left=5 * GIB, added_on=self.clock.now - 99,
        )
        tv_1080_e01 = self.auto(
            'tv1080', 'DemoShow.S01E01.1080p.WEB-DL.H264', kind='电视剧', tmdb=61001,
            size=2 * GIB, amount_left=2 * GIB, added_on=self.clock.now - 98,
        )
        # 同分辨率洗版：库里只有 2160p SDR，允许 2160p DV 放行
        tv_dv_e02 = self.auto(
            'tvdv2', 'DemoShow.S01E02.2160p.WEB-DL.DV.H265', kind='电视剧', tmdb=61001,
            size=6 * GIB, amount_left=6 * GIB, added_on=self.clock.now - 97,
        )
        # 电影 4K DV 在库时，1080p 仍须保留（4K、1080p 各留一版）
        mv_1080 = self.auto(
            'mv1080', 'DemoMovie.2025.1080p.WEB-DL.H264', kind='电影', tmdb=61002,
            size=8 * GIB, amount_left=8 * GIB, added_on=self.clock.now - 96,
        )
        # 同队内同分辨率画质竞态：S01E03 2160p DV 压过 2160p HDR
        tv_dv_e03 = self.auto(
            'tvdv3', 'DemoShow.S01E03.2160p.WEB-DL.DV.H265', kind='电视剧', tmdb=61001,
            size=6 * GIB, amount_left=6 * GIB, added_on=self.clock.now - 95,
        )
        tv_hdr_e03 = self.auto(
            'tvhdr3', 'DemoShow.S01E03.2160p.WEB-DL.HDR.H265', kind='电视剧', tmdb=61001,
            size=6 * GIB, amount_left=6 * GIB, added_on=self.clock.now - 94,
        )
        # 在跑 SDR 优先保住当前下载，避免同集同分辨率并发双下
        self.auto(
            'tvsdr4', 'DemoShow.S01E04.2160p.WEB-DL.H265', kind='电视剧', tmdb=61001,
            state='downloading', size=5 * GIB, amount_left=3 * GIB, added_on=self.clock.now - 93,
        )
        tv_dv_e04 = self.auto(
            'tvdv4', 'DemoShow.S01E04.2160p.WEB-DL.DV.H265', kind='电视剧', tmdb=61001,
            size=6 * GIB, amount_left=6 * GIB, added_on=self.clock.now - 92,
        )
        for h, s, e in (
            ('tvhdr1', 'S01', 'E01'), ('tvsdr1', 'S01', 'E01'), ('tv1080', 'S01', 'E01'),
            ('tvdv2', 'S01', 'E02'), ('tvdv3', 'S01', 'E03'), ('tvhdr3', 'S01', 'E03'),
            ('tvsdr4', 'S01', 'E04'), ('tvdv4', 'S01', 'E04'),
        ):
            self.records[h].seasons, self.records[h].episodes = s, e

        self.prepare()
        self.assertIn('tvhdr1', self.p._library_dup_hashes)
        self.assertIn('tvsdr1', self.p._library_dup_hashes)
        self.assertNotIn('tv1080', self.p._library_dup_hashes)
        self.assertNotIn('tvdv2', self.p._library_dup_hashes)
        self.assertNotIn('mv1080', self.p._library_dup_hashes)
        self.assertFalse(self.allowed(tv_hdr_e01))
        self.assertFalse(self.allowed(tv_sdr_e01))
        self.assertTrue(self.allowed(tv_1080_e01))
        self.assertTrue(self.allowed(tv_dv_e02))
        self.assertTrue(self.allowed(mv_1080))
        self.assertTrue(self.allowed(tv_dv_e03))
        self.assertFalse(self.allowed(tv_hdr_e03))
        self.assertFalse(self.allowed(tv_dv_e04))

        # 关闭开关时恢复原默认行为：2160p DV 不再拦截 2160p HDR
        self.p._dedupe_tv_by_resolution = False
        self.advance(60)
        self.prepare()
        self.assertNotIn('tvhdr1', self.p._library_dup_hashes)
        self.assertTrue(self.allowed(tv_hdr_e01))

    # ── 特性 2：已入库防重半成品安全清退 + 陈旧“已入库防重”标签自动摘除 ─────────

    def test_feature2_partial_dup_clean_safety_and_stale_tag_cleanup(self):
        self.p._enable_library_dup_auto_delete = True
        self.p._enable_library_dup_partial_clean = True
        self.library_file('DupFilm (2025) - 2160p.WEB-DL.mkv', type='电影', tmdbid=62001)
        self.library_file('Club Kid (2026) - 1080p.WEB-DL.mkv', type='电影', tmdbid=62002)

        # 1) 满 24h 的孤立半成品防重任务 -> 安全清退并带 delete_files=True
        d_ok = self.root / 'p_ok'
        d_ok.mkdir(exist_ok=True)
        (d_ok / 'DupFilm.2025.2160p.WEB-DL.H265.mkv').write_bytes(b'part')
        dup_ok = self.auto(
            'p_ok', 'DupFilm.2025.2160p.WEB-DL.H265', kind='电影', tmdb=62001,
            state='stoppedDL', progress=0.35, size=10 * GIB, amount_left=6 * GIB,
            save_path=str(d_ok), content_path=str(d_ok / 'DupFilm.2025.2160p.WEB-DL.H265.mkv'),
            added_on=self.clock.now - 3000,
        )
        self.files['p_ok'] = [self.file('DupFilm.2025.2160p.WEB-DL.H265.mkv', size=10 * GIB, progress=0.35)]
        # 2) 与另一活种共享路径的半成品 -> 禁止清退
        d_sib = self.root / 'shared_dir'
        d_sib.mkdir(exist_ok=True)
        (d_sib / 'DupFilm.mkv').write_bytes(b'part')
        dup_sib = self.auto(
            'p_sib', 'DupFilm.2025.2160p.WEB-DL.H265', kind='电影', tmdb=62001,
            state='stoppedDL', progress=0.25, size=10 * GIB, amount_left=7 * GIB,
            save_path=str(d_sib), content_path=str(d_sib / 'DupFilm.mkv'),
            added_on=self.clock.now - 3000,
        )
        self.files['p_sib'] = [self.file('DupFilm.mkv', size=10 * GIB, progress=0.25)]
        self.auto(
            'p_alive', 'OtherMovie.2025.1080p.WEB-DL', kind='电影', tmdb=62099,
            state='downloading', progress=0.5, size=4 * GIB, amount_left=2 * GIB,
            save_path=str(d_sib), content_path=str(d_sib / 'DupFilm.mkv'),
            added_on=self.clock.now - 2900,
        )
        # 3) 已完成任务 (progress=1.0) -> 严禁由半成品分支清理
        dup_done = self.auto(
            'p_done', 'DupFilm.2025.2160p.WEB-DL.H265', kind='电影', tmdb=62001,
            state='stoppedUP', progress=1.0, size=10 * GIB, amount_left=0,
            save_path='/downloads/p_done', content_path='/downloads/p_done/DupFilm.mkv',
            added_on=self.clock.now - 3000,
        )
        self.files['p_done'] = [self.file('DupFilm.mkv', size=10 * GIB, progress=1.0)]
        # 4) 挂着陈旧“已入库防重”标签但实际库里只有 1080p 的 4K HDR 任务 -> 自动摘除旧标签
        stale_tag = self.auto(
            'stale_hdr', 'Club.Kid.2026.2160p.WEB-DL.HDR.H265', kind='电影', tmdb=62002,
            state='stoppedDL', progress=0.0, size=12 * GIB, amount_left=12 * GIB,
            tags='MOVIEPILOT,已入库防重', added_on=self.clock.now - 2000,
        )
        self.files['stale_hdr'] = [self.file('Club.Kid.2026.2160p.WEB-DL.HDR.H265.mkv', size=12 * GIB, progress=0.0)]

        self.p.save_data('threshold_paused', {'qb': ['p_ok', 'p_sib']})
        self.p.save_data('threshold_paused_owners', {'qb': {'p_ok': dup_ok.added_on, 'p_sib': dup_sib.added_on}})

        # 首轮登记 first_seen 并自动摘除 stale_hdr 的陈旧“已入库防重”标签
        self.prepare()
        self.assertIn('p_ok', self.p._library_dup_hashes)
        self.assertIn('p_sib', self.p._library_dup_hashes)
        self.assertNotIn('stale_hdr', self.p._library_dup_hashes)
        self.assertNotIn('已入库防重', stale_tag.tags)
        self.assertEqual(self.qbc.torrents_delete.call_count, 0)

        # 未满 24h 不得删
        self.advance(12 * 3600)
        self.prepare()
        self.assertEqual(self.qbc.torrents_delete.call_count, 0)

        # 满 24h 后仅删孤立半成品 p_ok（带 delete_files=True），并同步清理 threshold_paused
        self.advance(13 * 3600)
        self.prepare()
        deleted = [(c.kwargs.get('torrent_hashes'), c.kwargs.get('delete_files'))
                   for c in self.qbc.torrents_delete.call_args_list]
        self.assertEqual(deleted, [('p_ok', True)])
        tp_data = self.p.get_data('threshold_paused')
        tp_list = tp_data.get('qb', []) if isinstance(tp_data, dict) else (tp_data or [])
        self.assertNotIn('p_ok', tp_list)
        self.assertNotIn('p_ok', (self.p.get_data('threshold_paused_owners') or {}).get('qb', {}))
        self.assertIn('p_sib', self.torrents)
        self.assertIn('p_done', self.torrents)

    def test_feature2_partial_dup_clean_aborts_on_unclosed_upload_guard_or_missing_dest(self):
        self.p._enable_library_dup_auto_delete = True
        self.p._enable_library_dup_partial_clean = True
        self.p._enable_spool_guard = True
        self.sample(100)
        dest_row = self.library_file('GuardFilm (2025) - 2160p.WEB-DL.mkv', type='电影', tmdbid=62101)
        t_guard = self.auto(
            'p_guard', 'GuardFilm.2025.2160p.WEB-DL.H265', kind='电影', tmdb=62101,
            state='stoppedDL', progress=0.4, size=8 * GIB, amount_left=4 * GIB,
            save_path='/downloads/p_guard', content_path='/downloads/p_guard/GuardFilm.mkv',
            added_on=self.clock.now - 3000,
        )
        self.files['p_guard'] = [self.file('GuardFilm.mkv', size=8 * GIB, progress=0.4)]
        # 给 p_guard 挂一条未闭合的上传回执（backlog）
        self.rows.append(self.row(
            'GuardFilm.mkv', src='/downloads/p_guard/GuardFilm.mkv',
            dest='/mnt/media/GuardFilm/GuardFilm.mkv',
            download_hash='p_guard', type='电影', tmdbid=62101,
        ))
        self.write_receipts('/mnt/media/GuardFilm/GuardFilm.mkv', complete=False)

        self.prepare()
        self.advance(25 * 3600)
        # 手动把 file_upload_guard 标记为 unresolved 模拟上传护栏未闭合
        self.p.save_data('file_upload_guard', {'qb': {'p_guard': {'added_on': t_guard.added_on, 'unresolved': True}}})
        self.prepare()
        self.assertEqual(self.qbc.torrents_delete.call_count, 0)

        # 解除上传护栏，但删掉目标 FUSE 文件 -> 临删实存复核不过，仍禁止删
        self.p.save_data('file_upload_guard', {'qb': {}})
        Path(dest_row.dest).unlink()
        self.advance(60)
        self.prepare()
        self.assertEqual(self.qbc.torrents_delete.call_count, 0)

    # ── 特性 3：无版本键真实文件名+目录兜底抢救（含全量实盘案例）─────────────────

    def test_feature3_unkeyed_rescue_ep0_s202_complete_dir_collision_and_no_ep_notify(self):
        self.p._enable_unkeyed_file_rescue = True
        self.p._dedupe_tv_by_resolution = True

        # 构造隔离媒体库根目录，验证 [tmdbid-N] 兜底与电影/剧集 TMDB 撞号隔离
        media_root = self.root / 'fuse_media'
        (media_root / '外语电影' / '龙猫 (1988) [tmdbid-8392]').mkdir(parents=True)
        (media_root / '外语电影' / '龙猫 (1988) [tmdbid-8392]' / '龙猫.1080p.mkv').write_bytes(b'x')
        (media_root / '动漫' / '大力水手 (1960) [tmdbid-8392]' / 'Season 1').mkdir(parents=True)
        (media_root / '动漫' / '大力水手 (1960) [tmdbid-8392]' / 'Season 1' / '大力水手 - S01E01.mkv').write_bytes(b'x')
        (media_root / '动漫' / '海贼王 (1999) [tmdbid-37854]' / 'Season 15').mkdir(parents=True)
        (media_root / '动漫' / '海贼王 (1999) [tmdbid-37854]' / 'Season 15' / '海贼王 - S15E525.mkv').write_bytes(b'x')

        # A) S06E00 特辑（无库记录 -> 放行）
        chosen_ep0 = self.auto(
            'chosen0', 'The.Chosen.S06E00.2160p.WEB-DL.H265', kind='电视剧', tmdb=63001,
            size=4 * GIB, amount_left=4 * GIB, added_on=self.clock.now - 100,
        )
        self.records['chosen0'].seasons, self.records['chosen0'].episodes = 'S06', 'E00'
        self.files['chosen0'] = [self.file('The.Chosen.S06E00.2160p.WEB-DL.H265.mkv', size=4 * GIB)]

        # B1) MP 截断年季 S202 + 文件 S2026E121；库里只有 2010 年老记录(>60天) -> 放行
        aqbwz = self.auto(
            'aqbwz', '爱情保卫战.2026.2160p.WEB-DL', kind='电视剧', tmdb=63002,
            size=3 * GIB, amount_left=3 * GIB, added_on=self.clock.now - 99,
        )
        self.records['aqbwz'].seasons, self.records['aqbwz'].episodes = 'S202', 'E121'
        self.files['aqbwz'] = [self.file('AiQingBaoWeiZhan.S2026E121.2160p.mkv', size=3 * GIB)]
        self.library_file(
            '爱情保卫战 (2010) - S01E121 - 2160p.mkv', type='电视剧', tmdbid=63002,
            seasons='S01', episodes='E121', date=self.clock.now - 120 * 86400,
        )

        # B2) MP 截断年季 S202 + 文件 S2026E05；库里 5 天前已入同分辨率 E05 -> 拦截！
        yanglan = self.auto(
            'yanglan', '杨澜访谈录.2026.2160p.WEB-DL', kind='电视剧', tmdb=63003,
            size=2 * GIB, amount_left=2 * GIB, added_on=self.clock.now - 98,
        )
        self.records['yanglan'].seasons, self.records['yanglan'].episodes = 'S202', 'E05'
        self.files['yanglan'] = [self.file('YangLan.S2026E05.2160p.mkv', size=2 * GIB)]
        self.library_file(
            '杨澜访谈录 (2001) - S202E05 - 2160p.mkv', type='电视剧', tmdbid=63003,
            seasons='S202', episodes='E05', src='/downloads/YangLan.S2026E05.2160p.mkv',
            date=self.clock.now - 5 * 86400,
        )

        # B3) 关键防回归：普通多季剧集 S01E01 昨天入库，绝不能误杀 S02E01！
        drama_s2 = self.auto(
            'drama_s2', 'NormalDrama.S02E01.2160p.WEB-DL.H265', kind='电视剧', tmdb=63004,
            size=5 * GIB, amount_left=5 * GIB, added_on=self.clock.now - 97,
        )
        self.records['drama_s2'].seasons, self.records['drama_s2'].episodes = 'S02', 'E01'
        self.library_file(
            'NormalDrama (2024) - S01E01 - 2160p.mkv', type='电视剧', tmdbid=63004,
            seasons='S01', episodes='E01', date=self.clock.now - 86400,
        )

        # C) S01.Complete 文件夹里实际只有单集 S01E12.2160p.mkv，库里只有 1080p -> 抢救放行
        luanshi = self.auto(
            'luanshi', 'LuanShiQianJin.S01.Complete', kind='电视剧', tmdb=63005,
            size=4 * GIB, amount_left=4 * GIB, added_on=self.clock.now - 96,
        )
        self.records['luanshi'].seasons, self.records['luanshi'].episodes = 'S01', ''
        self.files['luanshi'] = [self.file('LuanShiQianJin.S01.Complete/LuanShiQianJin.S01E12.2160p.mkv', size=4 * GIB)]
        self.library_file(
            '乱世千金 (2026) - S01E12 - 1080p.mkv', type='电视剧', tmdbid=63005,
            seasons='S01', episodes='E12',
        )

        # D) 无历史记录 + [tmdbid-N] 目录兜底（含 8392 电影/剧集撞号测试）
        ninja = self.auto(
            'ninja', 'Ninja Wars 1982', kind='电影', tmdb=77701,
            size=2 * GIB, amount_left=2 * GIB, added_on=self.clock.now - 95,
        )
        self.files['ninja'] = [self.file('Ninja Wars 1982.mp4', size=2 * GIB)]

        totoro = self.auto(
            'totoro', 'My Neighbor Totoro', kind='电影', tmdb=8392,
            size=3 * GIB, amount_left=3 * GIB, added_on=self.clock.now - 94,
        )
        self.files['totoro'] = [self.file('My Neighbor Totoro.mp4', size=3 * GIB)]

        popeye_e2 = self.auto(
            'popeye2', 'Popeye EP02', kind='电视剧', tmdb=8392,
            size=1 * GIB, amount_left=1 * GIB, added_on=self.clock.now - 93,
        )
        self.records['popeye2'].seasons, self.records['popeye2'].episodes = 'S01', 'E02'
        self.files['popeye2'] = [self.file('Popeye EP02.mp4', size=1 * GIB)]

        op_dup = self.auto(
            'op525', 'One Piece EP525-532', kind='电视剧', tmdb=37854,
            size=8 * GIB, amount_left=8 * GIB, added_on=self.clock.now - 92,
        )
        self.records['op525'].seasons, self.records['op525'].episodes = 'S01', 'E525-E532'
        self.files['op525'] = [self.file('One Piece EP525-532.mp4', size=8 * GIB)]

        op_miss = self.auto(
            'op533', 'One Piece EP533-537', kind='电视剧', tmdb=37854,
            size=6 * GIB, amount_left=6 * GIB, added_on=self.clock.now - 91,
        )
        self.records['op533'].seasons, self.records['op533'].episodes = 'S01', 'E533-E537'
        self.files['op533'] = [self.file('One Piece EP533-537.mp4', size=6 * GIB)]

        # E) 无集号综艺特辑 -> 保持暂停（绝不启动）+ 24h 去重提醒
        iqiyi = self.auto(
            'iqiyi26', '[2026爱奇艺尖叫之夜].iQIYI.Scream.Night.20261205.2160p.WEB-DL.H265',
            kind='电视剧', tmdb=279029, size=23 * GIB, amount_left=23 * GIB, added_on=self.clock.now - 90,
        )
        self.records['iqiyi26'].seasons, self.records['iqiyi26'].episodes = '', ''
        self.files['iqiyi26'] = [self.file('iQIYI.Scream.Night.20261205.2160p.mkv', size=23 * GIB)]

        # F) 空磁链 (size=0) -> 严禁放行
        empty_mag = self.auto(
            'mag0', 'Mystery Film', kind='电影', tmdb=77702,
            size=0, amount_left=0, added_on=self.clock.now - 89,
        )

        with patch.object(self.p, 'DISKLESS_TARGET_ROOTS', (str(media_root), str(self.library))):
            self.prepare()
            self.assertTrue(self.allowed(chosen_ep0))
            self.assertTrue(self.allowed(aqbwz))
            self.assertIn('yanglan', self.p._library_dup_hashes)
            self.assertFalse(self.allowed(yanglan))
            self.assertNotIn('drama_s2', self.p._library_dup_hashes)
            self.assertTrue(self.allowed(drama_s2))
            self.assertTrue(self.allowed(luanshi))
            self.assertTrue(self.allowed(ninja))
            self.assertFalse(self.allowed(totoro))
            self.assertTrue(self.allowed(popeye_e2))
            self.assertFalse(self.allowed(op_dup))
            self.assertTrue(self.allowed(op_miss))
            self.assertFalse(self.allowed(iqiyi))
            self.assertEqual(self.p._last_start_reason, 'local_tmdb_unknown')
            self.assertFalse(self.allowed(empty_mag))

            # 验证无集号剧集 24h 去重提醒：首轮发 1 条，次轮不重发
            no_ep_msgs_1 = [c for c in self.p._send.call_args_list if c.args and c.args[0] == 'unkeyed_no_ep']
            self.assertEqual(len(no_ep_msgs_1), 1)
            self.advance(3600)
            self.prepare()
            no_ep_msgs_2 = [c for c in self.p._send.call_args_list if c.args and c.args[0] == 'unkeyed_no_ep']
            self.assertEqual(len(no_ep_msgs_2), 1)

            # 库里补齐 The Chosen S06E00 2160p 后立即拦截 2160p，同时保留 1080p
            self.library_file(
                'The Chosen (2017) - S06E00 - 2160p.mkv', type='电视剧', tmdbid=63001,
                seasons='S06', episodes='E00',
            )
            chosen_ep0_1080 = self.auto(
                'chosen0_1080', 'The.Chosen.S06E00.1080p.WEB-DL.H264', kind='电视剧', tmdb=63001,
                size=2 * GIB, amount_left=2 * GIB, added_on=self.clock.now - 10,
            )
            self.records['chosen0_1080'].seasons, self.records['chosen0_1080'].episodes = 'S06', 'E00'
            self.files['chosen0_1080'] = [self.file('The.Chosen.S06E00.1080p.mkv', size=2 * GIB)]
            self.advance(60)
            self.prepare()
            self.assertFalse(self.allowed(chosen_ep0))
            self.assertTrue(self.allowed(chosen_ep0_1080))

    def test_feature3_unkeyed_same_tmdb_mutual_exclusion(self):
        self.p._enable_unkeyed_file_rescue = True
        media_root = self.root / 'fuse_media_mutex'
        media_root.mkdir(parents=True)
        n1 = self.auto('n1', 'Indie Film A', kind='电影', tmdb=77801, size=3 * GIB, amount_left=3 * GIB, added_on=self.clock.now - 50)
        n2 = self.auto('n2', 'Indie Film B', kind='电影', tmdb=77801, size=3 * GIB, amount_left=3 * GIB, added_on=self.clock.now - 49)
        self.files['n1'] = [self.file('Indie Film A.mp4', size=3 * GIB)]
        self.files['n2'] = [self.file('Indie Film B.mp4', size=3 * GIB)]
        with patch.object(self.p, 'DISKLESS_TARGET_ROOTS', (str(media_root),)):
            self.p._round_deadline = math.inf
            self.prepare()
            chosen = set()
            self.p._plan_group(
                [('n1', 3 * GIB, 10.0), ('n2', 3 * GIB, 9.0)],
                20 * GIB, chosen, set(), 5, {'n1': {'/d/n1'}, 'n2': {'/d/n2'}}, lambda _: True,
            )
            self.assertEqual(len(chosen), 1)
            # 模拟 n1 已进入活动占位后，n2 不可再获批启动
            self.p._local_active_holders.add('n1')
            self.assertFalse(self.allowed(n2))

    # ── 特性 4：0% 托管新种快补 + 慢速在跑 1h 折算 + 满 24h 大包预留位 ──────────

    def test_feature4_zero_byte_managed_fresh_refill_candidate(self):
        self.p._fresh_fast_track = True
        self.p._new_first_hours = 24
        now = self.clock.now
        fresh_ok = self.auto(
            'f_ok', 'Fresh.2026.2160p.WEB-DL', kind='电影', tmdb=64001,
            state='stoppedDL', progress=0.0, size=6 * GIB, amount_left=6 * GIB, added_on=now - 3600,
        )
        fresh_recent_pause = self.auto(
            'f_cool', 'FreshCool.2026.2160p.WEB-DL', kind='电影', tmdb=64002,
            state='stoppedDL', progress=0.0, size=6 * GIB, amount_left=6 * GIB, added_on=now - 3500,
        )
        fresh_partial = self.auto(
            'f_part', 'FreshPart.2026.2160p.WEB-DL', kind='电影', tmdb=64003,
            state='stoppedDL', progress=0.1, size=6 * GIB, amount_left=5 * GIB, added_on=now - 3400,
        )
        old_zero = self.auto(
            'f_old', 'OldZero.2026.2160p.WEB-DL', kind='电影', tmdb=64004,
            state='stoppedDL', progress=0.0, size=6 * GIB, amount_left=6 * GIB, added_on=now - 48 * 3600,
        )
        paused = {'f_ok', 'f_cool', 'f_part', 'f_old'}
        switches = {
            'f_ok': {'ts': now - 2400, 'action': 'pause'},
            'f_cool': {'ts': now - 600, 'action': 'pause'},
        }
        self.assertTrue(self.p._zero_byte_managed_fresh(fresh_ok, paused, switches, now))
        self.assertFalse(self.p._zero_byte_managed_fresh(fresh_recent_pause, paused, switches, now))
        self.assertFalse(self.p._zero_byte_managed_fresh(fresh_partial, paused, switches, now))
        self.assertFalse(self.p._zero_byte_managed_fresh(old_zero, paused, switches, now))

    def _run_threshold_core(self, torrents, *, free_gb, paused_set=None):
        self.p._enable_library_dup_guard = False
        self.p._enable_spool_guard = False
        self.p._enable_download_threshold = True
        self.p._qb_add_stopped = True
        self.p._min_disk_space_threshold = 50
        self.p._enable_big_task_reservation = True
        self.p._fresh_fast_track = True
        self.p._new_first_hours = 24
        self.p._round_deadline = self.clock.monotonic() + 600
        self.qbc._request.return_value.json.return_value = {
            'full_update': True, 'rid': 1,
            'server_state': {'free_space_on_disk': int(free_gb * GIB)},
        }
        self.p._ownership_torrents = list(torrents)
        paused = set(paused_set or ())
        self.p.save_data('threshold_paused', {'qb': sorted(paused)})
        self.p.save_data('threshold_paused_owners', {'qb': {t.hash: t.added_on for t in torrents if t.hash in paused}})
        self.p._manage_download_threshold_core(self.downloader, torrents, paused, {}, {}, set(), '[qb] ')
        started = [c.kwargs['ids'][0] for c in self.downloader.start_torrents.call_args_list if c.kwargs.get('ids')]
        stopped = [c.kwargs['ids'][0] for c in self.downloader.stop_torrents.call_args_list if c.kwargs.get('ids')]
        return started, stopped

    def test_feature4_crawling_1h_projection_unlocks_big_task_in_normal_mode_only(self):
        now = self.clock.now
        torrents = []
        # 4 个在跑龟速老包（各 20 GiB、0.05 MB/s、运行 20 分钟），实占 80 GiB
        for i in range(4):
            h = f'crawl{i}'
            d = self.root / h
            d.mkdir(exist_ok=True)
            t = self.auto(
                h, f'CrawlShow{i}.2025.2160p', kind='电影', tmdb=64100 + i,
                state='downloading', progress=0.1, size=22 * GIB, amount_left=20 * GIB,
                dlspeed=50 * 1024, time_active=1200, save_path=str(d), content_path=str(d / f'{h}.mkv'),
                added_on=now - 48 * 3600,
            )
            self.files[h] = [self.file(f'{h}.mkv', size=22 * GIB, progress=0.1)]
            torrents.append(t)
        # 1 个等待 >24h 的 25 GiB 大包
        dbig = self.root / 'big25'
        dbig.mkdir(exist_ok=True)
        big = self.auto(
            'big25', 'BigWaiting.2025.2160p.REMUX', kind='电影', tmdb=64200,
            state='stoppedDL', progress=0.0, size=25 * GIB, amount_left=25 * GIB,
            save_path=str(dbig), content_path=str(dbig / 'big25.mkv'),
            added_on=now - 30 * 3600, tags='MOVIEPILOT',
        )
        self.files['big25'] = [self.file('big25.mkv', size=25 * GIB, progress=0.0)]
        torrents.append(big)

        # 空盘 150G（预算 100G，原本 80G+25G=105G 超预算）-> 龟速 1h 折算释放空间，立即放行 big25
        started, stopped = self._run_threshold_core(torrents, free_gb=150)
        self.assertIn('big25', started)
        self.assertEqual(stopped, [])

        # 空盘 75G（<80G，不触发折算；预算 25G，在跑 80G 已超预算）-> 不会对龟速做折算放行新大包
        self.downloader.start_torrents.reset_mock()
        self.downloader.stop_torrents.reset_mock()
        self.p._reset_run_state()
        big.state = 'stoppedDL'
        started_low, _ = self._run_threshold_core(torrents, free_gb=75)
        self.assertNotIn('big25', started_low)

    def test_feature4_big_task_sticky_reservation_holds_for_2plus_running_and_cools_after_6h(self):
        now = self.clock.now
        torrents = []
        # 2 个正常快跑任务（各 20 GiB，10 MB/s -> 不折算），总占 40 GiB；空盘 110G - 50G = 预算 60G，余量 20G
        for i in range(2):
            h = f'fast{i}'
            d = self.root / h
            d.mkdir(exist_ok=True)
            t = self.auto(
                h, f'FastFilm{i}.2025.2160p', kind='电影', tmdb=64300 + i,
                state='downloading', progress=0.2, size=25 * GIB, amount_left=20 * GIB,
                dlspeed=10 * 1024 * 1024, time_active=900, save_path=str(d), content_path=str(d / f'{h}.mkv'),
                added_on=now - 1800,
            )
            self.files[h] = [self.file(f'{h}.mkv', size=25 * GIB, progress=0.2)]
            torrents.append(t)
        # 1 个满 24h 的 25 GiB 大包（20G < 25G <= 60G -> 触发预留）
        dbig = self.root / 'big_hold'
        dbig.mkdir(exist_ok=True)
        big = self.auto(
            'big_hold', 'BigHold.2025.2160p', kind='电影', tmdb=64310,
            state='stoppedDL', progress=0.0, size=25 * GIB, amount_left=25 * GIB,
            save_path=str(dbig), content_path=str(dbig / 'big_hold.mkv'),
            added_on=now - 36 * 3600, tags='MOVIEPILOT',
        )
        self.files['big_hold'] = [self.file('big_hold.mkv', size=25 * GIB, progress=0.0)]
        torrents.append(big)
        # 2 个 5 GiB 小包（均已超过 24h 防止进入 fresh_lane）
        for i in range(2):
            h = f'small{i}'
            ds = self.root / h
            ds.mkdir(exist_ok=True)
            t = self.auto(
                h, f'SmallFilm{i}.2025.1080p', kind='电影', tmdb=64320 + i,
                state='stoppedDL', progress=0.0, size=5 * GIB, amount_left=5 * GIB,
                save_path=str(ds), content_path=str(ds / f'{h}.mkv'),
                added_on=now - 30 * 3600, tags='MOVIEPILOT',
            )
            self.files[h] = [self.file(f'{h}.mkv', size=5 * GIB, progress=0.0)]
            torrents.append(t)

        # 第 1 轮：2 个快跑保持运行，20G 余量预留给 big_hold，小包不抢占
        started, stopped = self._run_threshold_core(torrents, free_gb=110)
        self.assertEqual(started, [])
        self.assertEqual(stopped, [])
        bstate = (self.p.get_data('big_task_reserve_state') or {}).get('qb', {})
        self.assertEqual(bstate.get('hash'), 'big_hold')

        # 推进 6.5 小时，预留超时 -> big_hold 转 6h 冷却，小包恢复使用 20G 余量
        self.advance(6.5 * 3600)
        self.downloader.start_torrents.reset_mock()
        self.downloader.stop_torrents.reset_mock()
        started2, stopped2 = self._run_threshold_core(torrents, free_gb=110)
        self.assertTrue({'small0', 'small1'} & set(started2))
        self.assertNotIn('big_hold', started2)
        bstate2 = (self.p.get_data('big_task_reserve_state') or {}).get('qb', {})
        self.assertIn('big_hold', bstate2.get('cooldowns', {}))

        # 只有 1 个在跑任务（40 GiB）时：不满足 >=2 在跑，不得为了预留让带宽空转，允许小包启动
        self.p.save_data('big_task_reserve_state', {})
        self.downloader.start_torrents.reset_mock()
        self.downloader.stop_torrents.reset_mock()
        self.advance(60)
        d_one = self.root / 'one40'
        d_one.mkdir(exist_ok=True)
        one40 = self.auto(
            'one40', 'OneFast40.2025.2160p', kind='电影', tmdb=64399,
            state='downloading', progress=0.2, size=50 * GIB, amount_left=40 * GIB,
            dlspeed=10 * 1024 * 1024, time_active=900, save_path=str(d_one), content_path=str(d_one / 'one40.mkv'),
            added_on=self.clock.now - 1800,
        )
        self.files['one40'] = [self.file('one40.mkv', size=50 * GIB, progress=0.2)]
        small0 = self.torrents['small0']
        small0.state = 'stoppedDL'
        big.state = 'stoppedDL'
        started3, _ = self._run_threshold_core([one40, big, small0], free_gb=110)
        self.assertIn('small0', started3)

    def test_feature4_drain_select_big_task_hold_and_immediate_admit(self):
        """验证高积压快清 (_drain_select) 下的大包预留与立即放行路径（同时保护在跑任务不被暂停）。"""
        self.p._enable_big_task_reservation = True
        self.p._fair_round = 1
        # 2 个正常在跑任务（各 20G）+ 1 个满 24h 25G 大包 + 2 个 5G 小包，预算 60G -> 余量 20G 预留给 big，小包不抢占
        items = [
            ('run0', 20 * GIB, 20.0),
            ('run1', 20 * GIB, 20.0),
            ('big', 25 * GIB, 5.0),
            ('sm0', 5 * GIB, 8.0),
            ('sm1', 5 * GIB, 7.0),
        ]
        paths = {h: {f'/d/{h}'} for h, _, _ in items}
        plan_hold = self.p._drain_select(
            items, 60 * GIB, set(), set(), set(), {}, {}, [],
            {'big', 'sm0', 'sm1'}, set(), start_paths=paths, can_resume=lambda _: True,
            big_reserve_key='big', running_hashes={'run0', 'run1'},
        )
        self.assertEqual(plan_hold['chosen'], {'run0', 'run1'})
        self.assertEqual(plan_hold['big_reserve_bytes'], 20 * GIB)
        self.assertEqual(plan_hold['probe_hashes'], set())

        # 当 run1 完成后（仅剩 run0 20G），余量 40G >= 25G -> big 立即入选，预留归零
        plan_admit = self.p._drain_select(
            [i for i in items if i[0] != 'run1'], 60 * GIB, set(), set(), set(), {}, {}, [],
            {'big', 'sm0', 'sm1'}, set(), start_paths=paths, can_resume=lambda _: True,
            big_reserve_key='big', running_hashes={'run0'},
        )
        self.assertIn('big', plan_admit['chosen'])
        self.assertIn('run0', plan_admit['chosen'])
        self.assertEqual(plan_admit['big_reserve_bytes'], 0)

    # ── 独立对抗终审 P0-1 ~ P0-4 & P1-1 ~ P1-6 回归闭环 ─────────────────────────

    def test_p0_1_extract_rescue_tv_eps_never_swallows_tech_suffix_or_years(self):
        ex = self.p._extract_rescue_tv_eps
        self.assertEqual(ex('The Chosen (2017) - S06E00 - 2160p.mkv'), {(6, 0)})
        for name in (
            'DemoShow (2025) - S01E01 - 2160p.WEB-DL.DV.mkv',
            'DemoShow (2025) - S01E01 - 1080p.mkv',
            'DemoShow (2025) - S01E01 - 720p.mkv',
            'DemoShow.S01E01-2160p.mkv',
            'DemoShow.S01E01-2026.mkv',
            'DemoShow (2025) - S01E01 - 10bit.mkv',
            'DemoShow (2025) - S01E01 - 60fps.mkv',
            'DemoShow (2025) - S01E01 - 5.1.mkv',
        ):
            self.assertEqual(ex(name), {(1, 1)}, name)
        self.assertEqual(ex('One Piece EP533-537.mp4'), {(1, e) for e in range(533, 538)})
        self.assertEqual(ex('One.Piece.EP533-537.1080p.mp4'), {(1, e) for e in range(533, 538)})
        self.assertEqual(ex('One.Piece.EP533-537.2160p.mkv'), {(1, e) for e in range(533, 538)})
        for multi_name, expected_e in (
            ('Show.S01E01-03.2160p.WEB-DL.mkv', {(1, 1), (1, 2), (1, 3)}),
            ('Show.S01E01-05.1080p.mkv', {(1, e) for e in range(1, 6)}),
            ('Show.S01E01-03.720p.mkv', {(1, 1), (1, 2), (1, 3)}),
            ('Show.S01E01-03.2025.WEB-DL.mkv', {(1, 1), (1, 2), (1, 3)}),
            ('Show.S01E01-03.5.1.mkv', {(1, 1), (1, 2), (1, 3)}),
            ('Show.S01E01-03.10bit.mkv', {(1, 1), (1, 2), (1, 3)}),
            ('Show.S01E01-E03.2160p.mkv', {(1, 1), (1, 2), (1, 3)}),
            ('Show.S01E01E02.2160p.mkv', {(1, 1), (1, 2)}),
            ('DemoShow.S01E01-5.1ch.mkv', {(1, 1)}),
            ('DemoShow.S01E01-7.1.mkv', {(1, 1)}),
            ('DemoShow.S01E01-2.0.mkv', {(1, 1)}),
        ):
            self.assertEqual(ex(multi_name), expected_e, multi_name)

        # 端到端目录兜底：标准 MP 命名 'The Chosen (2017) - S06E00 - 2160p.mkv' + Season01 必须命中阻断
        self.p._enable_unkeyed_file_rescue = True
        mroot = self.root / 'p01_media'
        (mroot / '外语剧' / 'The Chosen (2017) [tmdbid-63001]' / 'Season 6').mkdir(parents=True)
        (mroot / '外语剧' / 'The Chosen (2017) [tmdbid-63001]' / 'Season 6' / 'The Chosen (2017) - S06E00 - 2160p.mkv').write_bytes(b'x')
        (mroot / '外语剧' / 'DemoShow (2025) [tmdbid-63099]' / 'Season01').mkdir(parents=True)
        (mroot / '外语剧' / 'DemoShow (2025) [tmdbid-63099]' / 'Season01' / 'DemoShow (2025) - S01E01 - 2160p.mkv').write_bytes(b'x')
        t_ep0 = self.auto('c0', 'The.Chosen.S06E00.2160p.WEB-DL', kind='电视剧', tmdb=63001, size=4 * GIB, amount_left=4 * GIB)
        self.records['c0'].seasons, self.records['c0'].episodes = 'S06', 'E00'
        self.files['c0'] = [self.file('The.Chosen.S06E00.2160p.WEB-DL.mkv', size=4 * GIB)]
        t_s01 = self.auto('d1', 'DemoShow.S01E01.2160p.WEB-DL', kind='电视剧', tmdb=63099, size=4 * GIB, amount_left=4 * GIB)
        self.records['d1'].seasons, self.records['d1'].episodes = 'S01', 'E01'
        with patch.object(self.p, 'DISKLESS_TARGET_ROOTS', (str(mroot),)):
            self.prepare()
            self.assertFalse(self.allowed(t_ep0))
            self.assertIn('d1', self.p._library_dup_hashes)
            self.assertFalse(self.allowed(t_s01))

    def test_p0_2_active_unkeyed_holder_blocks_keyed_and_never_triggers_global_unknown(self):
        self.p._enable_unkeyed_file_rescue = True
        mroot = self.root / 'p02_media'
        mroot.mkdir(parents=True)
        # 在跑无键电影 + 暂停半成品无键电影 + 同 TMDB 有键电影 + 无关剧集
        mv_unkeyed = self.auto(
            'mv_unk', 'Ninja Wars 1982', kind='电影', tmdb=77881,
            state='downloading', progress=0.2, size=3 * GIB, amount_left=2 * GIB,
            downloaded=600 * 1024 * 1024, completed=600 * 1024 * 1024,
        )
        self.files['mv_unk'] = [self.file('Ninja Wars 1982.mp4', size=3 * GIB, progress=0.2)]
        mv_keyed = self.auto(
            'mv_key', 'Ninja.Wars.1982.1080p.WEB-DL', kind='电影', tmdb=77881,
            state='stoppedDL', progress=0.0, size=5 * GIB, amount_left=5 * GIB,
        )
        # 暂停半成品无键剧集（自身恢复应放行，绝不能触发全局 unknown 或自身死锁）
        op_part = self.auto(
            'op_part', 'One Piece EP533-537', kind='电视剧', tmdb=37854,
            state='stoppedDL', progress=0.3, size=6 * GIB, amount_left=4 * GIB,
            downloaded=2 * GIB, completed=2 * GIB,
        )
        self.records['op_part'].seasons, self.records['op_part'].episodes = 'S01', 'E533-E537'
        self.files['op_part'] = [self.file('One Piece EP533-537.mp4', size=6 * GIB, progress=0.3)]
        unrelated = self.auto(
            'unrel', 'OtherShow.S01E01.2160p.WEB-DL', kind='电视剧', tmdb=77889,
            state='stoppedDL', progress=0.0, size=4 * GIB, amount_left=4 * GIB,
        )
        self.records['unrel'].seasons, self.records['unrel'].episodes = 'S01', 'E01'

        with patch.object(self.p, 'DISKLESS_TARGET_ROOTS', (str(mroot),)):
            # 全量轮 + 增量轮均不得触发全局 unknown
            for inc in (False, True):
                if inc:
                    self.advance(60)
                self.prepare(incremental=inc)
                self.assertFalse(self.p._local_content_unknown)
                self.assertFalse(self.p._cross_downloader_unknown)
                self.assertFalse(self.allowed(mv_keyed))
                self.assertTrue(self.allowed(op_part))
                self.assertTrue(self.allowed(unrelated))

    def test_p0_3_multifile_unkeyed_tv_with_bonus_or_unselected_never_partial_deletes(self):
        self.p._enable_unkeyed_file_rescue = True
        self.p._enable_library_dup_auto_delete = True
        self.p._enable_library_dup_partial_clean = True
        self.library_file('MultiShow (2025) - S01E01 - 2160p.mkv', type='电视剧', tmdbid=63201, seasons='S01', episodes='E01')

        d1 = self.root / 'm_bonus'
        d1.mkdir(exist_ok=True)
        (d1 / 'MultiShow.S01E01.2160p.mkv').write_bytes(b'p')
        (d1 / 'MultiShow.Bonus.Interview.2160p.mkv').write_bytes(b'p')
        self.auto(
            'm_bonus', 'MultiShow.S01.Collection', kind='电视剧', tmdb=63201,
            state='stoppedDL', progress=0.4, size=8 * GIB, amount_left=5 * GIB,
            save_path=str(d1), content_path=str(d1), added_on=self.clock.now - 3000,
        )
        self.records['m_bonus'].seasons, self.records['m_bonus'].episodes = 'S01', ''
        self.files['m_bonus'] = [
            self.file('MultiShow.S01E01.2160p.mkv', size=4 * GIB, progress=0.8),
            self.file('MultiShow.Bonus.Interview.2160p.mkv', size=4 * GIB, progress=0.1),
        ]

        d2 = self.root / 'm_skip'
        d2.mkdir(exist_ok=True)
        (d2 / 'MultiShow.S01E01.2160p.mkv').write_bytes(b'p')
        self.auto(
            'm_skip', 'MultiShow.S01.Pack', kind='电视剧', tmdb=63201,
            state='stoppedDL', progress=0.4, size=8 * GIB, amount_left=5 * GIB,
            save_path=str(d2), content_path=str(d2), added_on=self.clock.now - 3000,
        )
        self.records['m_skip'].seasons, self.records['m_skip'].episodes = 'S01', ''
        self.files['m_skip'] = [
            self.file('MultiShow.S01E01.2160p.mkv', size=4 * GIB, progress=0.8, priority=1),
            self.file('MultiShow.S01E02.2160p.mkv', size=4 * GIB, progress=0.1, priority=0),
        ]

        self.prepare()
        self.assertNotIn('m_bonus', self.p._library_dup_confirmed)
        self.assertNotIn('m_skip', self.p._library_dup_confirmed)
        self.advance(25 * 3600)
        self.prepare()
        self.assertEqual(self.qbc.torrents_delete.call_count, 0)

    def test_p0_4_cross_year_s2025_truncated_s202_never_blocks_s2026(self):
        self.p._enable_unkeyed_file_rescue = True
        self.library_file(
            '杨澜访谈录 (2001) - S202E05 - 2160p.mkv', type='电视剧', tmdbid=63301,
            seasons='S202', episodes='E05', src='/downloads/YangLan.S2025E05.2160p.mkv',
            date=self.clock.now - 30 * 86400,
        )
        yl26 = self.auto(
            'yl2026', 'YangLan.S2026E05.2160p.WEB-DL', kind='电视剧', tmdb=63301,
            size=2 * GIB, amount_left=2 * GIB, added_on=self.clock.now - 100,
        )
        self.records['yl2026'].seasons, self.records['yl2026'].episodes = 'S202', 'E05'
        self.files['yl2026'] = [self.file('YangLan.S2026E05.2160p.mkv', size=2 * GIB)]
        self.prepare()
        self.assertEqual(self.p._content_keys.get('yl2026'), {('tv', 63301, '2160p', 'SDR', '', 2026, 5)})
        self.assertNotIn('yl2026', self.p._library_dup_hashes)
        self.assertTrue(self.allowed(yl26))

    def test_p1_1_p1_2_p1_3_big_task_reservation_guards(self):
        # P1-1: 大包预留不得暂停预算内健康慢速在跑任务
        self.p._enable_big_task_reservation = True
        self.p._fair_round = 1
        items = [
            ('fast0', 20 * GIB, 20.0),
            ('fast1', 20 * GIB, 20.0),
            ('slow_run', 10 * GIB, 2.0),
            ('big', 25 * GIB, 5.0),
            ('sm0', 5 * GIB, 8.0),
        ]
        paths = {h: {f'/d/{h}'} for h, _, _ in items}
        plan = self.p._drain_select(
            items, 60 * GIB, set(), {'slow_run'}, set(), {}, {}, [],
            {'big', 'sm0'}, set(), start_paths=paths, can_resume=lambda _: True,
            big_reserve_key='big', running_hashes={'fast0', 'fast1', 'slow_run'},
        )
        self.assertEqual(plan['chosen'], {'fast0', 'fast1', 'slow_run'})
        self.assertEqual(plan['big_reserve_bytes'], 10 * GIB)

        # P1-3: pause_failed=True 时不得把未尝试启动的大包打入 6h 冷却
        now = self.clock.now
        pending_st = {'hash': 'big', 'added_on': now - 90000, 'started_at': now - 600, 'cooldowns': {}}
        big_t = self.auto('big', 'Big.2025.2160p', kind='电影', tmdb=64801, size=25 * GIB, amount_left=25 * GIB, added_on=now - 90000)
        self.p._finalize_big_task_reservation(
            'big', pending_st, True, actually_started=set(), to_resume=['big'],
            info={'big': (big_t, 25 * GIB, 1.0, False, 25 * GIB, None)}, now=now, pause_failed=True,
        )
        saved = (self.p.get_data('big_task_reserve_state') or {}).get('qb', {})
        self.assertEqual(saved.get('hash'), 'big')
        self.assertEqual(saved.get('cooldowns'), {})

        # P1-3: 不可启动的 23G 无集号剧集不得占满 6h 预留饿死小包
        self.p._enable_unkeyed_file_rescue = True
        self.p._enable_library_dup_guard = True
        self.p._round_deadline = self.clock.monotonic() + 600
        iqiyi = self.auto(
            'iqiyi_big', 'iQIYI.Scream.20261205.2160p.WEB-DL', kind='电视剧', tmdb=279029,
            size=23 * GIB, amount_left=23 * GIB, added_on=now - 90000,
        )
        self.records['iqiyi_big'].seasons, self.records['iqiyi_big'].episodes = '', ''
        self.files['iqiyi_big'] = [self.file('iQIYI.Scream.20261205.2160p.mkv', size=23 * GIB)]
        self.prepare()
        picked, _, _ = self.p._pick_big_task_reservation(
            {'iqiyi_big': (iqiyi, 23 * GIB, 1.0, False, 23 * GIB, None)},
            set(), {'iqiyi_big': {'/d/iq'}}, set(), 60 * GIB, lambda _: True,
            new_hashes={'iqiyi_big'}, quota=5, recovery_mode='normal', high_sunk=False,
            block_new=False, unknown=False, free_gb=120.0, now=now,
        )
        self.assertIsNone(picked)

    def test_p1_4_p1_5_p1_6_stale_tag_quick_warm_dir_fail_closed_and_empty_magnet(self):
        # P1-4: 不得误摘无键在库任务和未展开季包的“已入库防重”标签
        self.p._enable_unkeyed_file_rescue = True
        self.p._dedupe_tv_by_resolution = True
        mroot = self.root / 'p14_media'
        (mroot / '外语电影' / '龙猫 (1988) [tmdbid-8392]').mkdir(parents=True)
        (mroot / '外语电影' / '龙猫 (1988) [tmdbid-8392]' / '龙猫.1080p.mkv').write_bytes(b'x')
        totoro_tag = self.auto(
            't_tag', 'My Neighbor Totoro', kind='电影', tmdb=8392,
            state='stoppedDL', progress=0.0, size=3 * GIB, amount_left=3 * GIB,
            tags='MOVIEPILOT,已入库防重',
        )
        self.files['t_tag'] = [self.file('My Neighbor Totoro.mp4', size=3 * GIB)]
        # P1-5: luanshi 主轮抢救出 S01E12 2160p 后，快轮 quick_warm 必须保留该抢救键
        luanshi = self.auto(
            'luanshi_w', 'LuanShiQianJin.S01.Complete', kind='电视剧', tmdb=63505,
            size=4 * GIB, amount_left=4 * GIB, added_on=self.clock.now - 100,
        )
        self.records['luanshi_w'].seasons, self.records['luanshi_w'].episodes = 'S01', ''
        self.files['luanshi_w'] = [self.file('LuanShiQianJin.S01.Complete/LuanShiQianJin.S01E12.2160p.mkv', size=4 * GIB)]
        # P1-6: 空磁链 (size=0) DV 季包不得进入 _tv_best_queued 阻塞就绪 HDR 单集
        mag_dv = self.auto(
            'mag_dv', 'EmptyPack.S01.2160p.WEB-DL.DV', kind='电视剧', tmdb=63506,
            size=0, amount_left=0, added_on=self.clock.now - 90,
        )
        self.records['mag_dv'].seasons, self.records['mag_dv'].episodes = 'S01', ''
        hdr_ep = self.auto(
            'hdr_ep', 'EmptyPack.S01E01.2160p.WEB-DL.HDR', kind='电视剧', tmdb=63506,
            size=5 * GIB, amount_left=5 * GIB, added_on=self.clock.now - 80,
        )
        self.records['hdr_ep'].seasons, self.records['hdr_ep'].episodes = 'S01', 'E01'

        with patch.object(self.p, 'DISKLESS_TARGET_ROOTS', (str(mroot),)):
            self.prepare()
            self.assertIn('已入库防重', totoro_tag.tags)
            self.assertTrue(self.p._content_keys.get('luanshi_w'))
            self.assertTrue(self.allowed(hdr_ep))

            # 模拟快轮 _reset_run_state + quick_warm，验证 luanshi_w 的抢救键不被覆盖清空
            self.p._save_quick_content_warm_cache('qb')
            self.p._reset_run_state()
            self.p._quick_mode = True
            self.prepare()
            self.assertTrue(self.p._content_keys.get('luanshi_w'))
            self.assertNotIn('luanshi_w', self.p._content_rescued_specs)
            self.p._quick_mode = False

            # P1-5: 二级目录 scandir 抛 OSError 时 fail-closed 返回 None 且不写入缓存
            self.p._library_tmdb_dir_index_cache = None
            real_scandir = self.p.__class__.__module__
            import os as _os
            orig_scandir = _os.scandir

            def flaky_scandir(path):
                if str(path).endswith('外语电影'):
                    raise OSError('fuse stale')
                return orig_scandir(path)

            with patch('os.scandir', side_effect=flaky_scandir):
                self.assertIsNone(self.p._get_library_tmdb_dir_index(self.clock.monotonic() + 30))
                self.assertIsNone(self.p._library_tmdb_dir_index_cache)

        # P1-6: _zero_byte_managed_fresh 必须排除 recent_dead
        self.p._reset_run_state()
        self.p._fresh_fast_track = True
        self.p._new_first_hours = 24
        now = self.clock.now
        rd_task = self.auto('rd1', 'RecentDead.2026.2160p', kind='电影', tmdb=63509, state='stoppedDL', progress=0.0, size=5 * GIB, amount_left=5 * GIB, added_on=now - 3600)
        self.p.save_data('recent_dead', {'qb': {'rd1': {'added_on': rd_task.added_on, 'until': now + 3600}}})
        self.assertFalse(self.p._zero_byte_managed_fresh(rd_task, {'rd1'}, {}, now))

    def test_r2_2_expanded_partial_dv_pack_never_blocks_missing_hdr_episode_and_r2_3_early_reject_cools(self):
        # R2-2: 已展开仅含 E01..E05 的 DV 季包不得误拦 S01E06 HDR，但仍可拦截未展开的同季 HDR 季包
        self.p._dedupe_tv_by_resolution = True
        dv_pack = self.auto(
            'dv_p5', 'PartShow.S01.2160p.WEB-DL.DV.H265', kind='电视剧', tmdb=63901,
            size=20 * GIB, amount_left=20 * GIB, added_on=self.clock.now - 100,
        )
        self.records['dv_p5'].seasons, self.records['dv_p5'].episodes = 'S01', ''
        self.files['dv_p5'] = [
            self.file(f'PartShow.S01E{ep:02d}.2160p.WEB-DL.DV.mkv', size=4 * GIB) for ep in range(1, 6)
        ]
        hdr_e1 = self.auto(
            'hdr_e1', 'PartShow.S01E01.2160p.WEB-DL.HDR.H265', kind='电视剧', tmdb=63901,
            size=4 * GIB, amount_left=4 * GIB, added_on=self.clock.now - 90,
        )
        self.records['hdr_e1'].seasons, self.records['hdr_e1'].episodes = 'S01', 'E01'
        hdr_e6 = self.auto(
            'hdr_e6', 'PartShow.S01E06.2160p.WEB-DL.HDR.H265', kind='电视剧', tmdb=63901,
            size=4 * GIB, amount_left=4 * GIB, added_on=self.clock.now - 85,
        )
        self.records['hdr_e6'].seasons, self.records['hdr_e6'].episodes = 'S01', 'E06'
        self.prepare()
        self.assertFalse(self.allowed(hdr_e1))
        self.assertTrue(self.allowed(hdr_e6))
        # 验证未展开的同季 HDR 季包仍会被已展开 DV 季包拦截
        hdr_pack = self.auto(
            'hdr_pk', 'PartShow.S01.2160p.WEB-DL.HDR.H265', kind='电视剧', tmdb=63901,
            size=20 * GIB, amount_left=20 * GIB, added_on=self.clock.now - 80,
        )
        self.records['hdr_pk'].seasons, self.records['hdr_pk'].episodes = 'S01', ''
        self.p._content_auto.add('hdr_pk')
        self.assertTrue(self.p._owners_block_content(hdr_pack, set(), {(63901, '2160p', 'HDR', 1)}))

        # R2-3: _start_guarded 在进入 _try_start 前提前拒绝（未进 _attempted_starts）时，大包仍须转入 6h 冷却
        now = self.clock.now
        d_big = self.root / 'big_early_rej'
        d_big.mkdir(exist_ok=True)
        big_c = self.auto(
            'big_c', 'EarlyRejectBig.2025.2160p.WEB-DL', kind='电影', tmdb=63909,
            state='stoppedDL', progress=0.0, size=25 * GIB, amount_left=25 * GIB,
            save_path=str(d_big), content_path=str(d_big / 'big_c.mkv'),
            added_on=now - 36 * 3600, tags='MOVIEPILOT',
        )
        self.files['big_c'] = [self.file('big_c.mkv', size=25 * GIB, progress=0.0)]

        def early_reject(*args, **kwargs):
            self.p._last_start_status = 'rejected'
            self.p._last_start_reason = 'library_dup'
            return False

        self.p._reset_run_state()
        with patch.object(self.p, '_start_guarded', side_effect=early_reject):
            self._run_threshold_core([big_c], free_gb=120)
        bstate = (self.p.get_data('big_task_reserve_state') or {}).get('qb', {})
        self.assertIsNone(bstate.get('hash'))
        self.assertIn('big_c', bstate.get('cooldowns', {}))
