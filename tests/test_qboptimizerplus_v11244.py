"""v1.12.44 Codex 6.3 第十三轮自动复跑 2 P0 + 2 P1 及扩展边界离线闭环回归测试。"""

import json
import os
import re
import threading
import time
from datetime import datetime
from unittest.mock import patch

from test_qboptimizerplus_v1121 import ROOT
from test_qboptimizerplus_v11236 import GuardCase
import test_qboptimizerplus_v11242 as _v11242


class V11244CodexClosureTests(_v11242._TvMockMixin, GuardCase):
    """Codex 6.3 十三轮复审 2 P0 + 2 P1 完整调用链闭环回归测试。"""

    _run_knot_replacement_r10 = _v11242.V11242CodexRound10ClosureTests._run_knot_replacement_r10

    def test_v11244_version_and_package_manifest(self):
        self.assertTrue(tuple(map(int, self.p.plugin_version.split('.'))) >= (1, 12, 44))
        pkg = json.loads((ROOT / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = pkg['QbOptimizerPlus']
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.44')
        self.assertIn('v1.12.43', plugin['history'])

    def test_p0_1_p0_2_filesize_tail_and_platform_sub_tail_never_delete_old(self):
        # 正向对照：单季容量/码率与非短字幕词不得误判
        self.assertTrue(self.p._text_seasons_consistent('Knot.S01-10GB/Knot.S01-10GiB/Knot.S01.10.5GB/Knot.S01-2K/Knot.S01-3D', {1}))
        self.assertTrue(self.p._text_seasons_consistent('/tmp/tmpks04xyz/tmp1s02hdq/Show.S01E01.mkv', {1}))

        bad_paths = (
            'KnotS02WEBRip2GB/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBComplete/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBEng/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBMulti/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBRepack/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBep-01/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBsdsc/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBsdsdh/Knot.E01.2160p.mkv',
            'KnotS02WEBRipsdsc/Knot.E01.2160p.mkv',
            'KnotS02WEBRipsdSDH/Knot.E01.2160p.mkv',
            'KnotS02WEBRipsdDigital/Knot.E01.2160p.mkv',
            'KnotS02WEBRipsdep-01/Knot.E01.2160p.mkv',
            'KnotS02WEBRipsdver2/Knot.E01.2160p.mkv',
            'KnotS02WEBRipep-01/Knot.E01.2160p.mkv',
            'KnotS02WEBRipddver2/Knot.E01.2160p.mkv',
            'KnotS02WEBRipddsc/Knot.E01.2160p.mkv',
            'KnotS02WEBRipddeng/Knot.E01.2160p.mkv',
            'KnotS02WEBRipdddv/Knot.E01.2160p.mkv',
            'KnotS02dd2160p/Knot.E01.2160p.mkv',
            'KnotS02dd4k/Knot.E01.2160p.mkv',
            'KnotS02dd3D/Knot.E01.2160p.mkv',
            'KnotS02dd3DRemux/Knot.E01.2160p.mkv',
            'KnotS02dd3Deng/Knot.E01.2160p.mkv',
            'KnotS02dd2Audio/Knot.E01.2160p.mkv',
            'KnotS02dd5.12024/Knot.E01.2160p.mkv',
            'KnotS02dd512024/Knot.E01.2160p.mkv',
            'KnotS02dd5.10.5GB/Knot.E01.2160p.mkv',
            'KnotS02dd0.5Mbps/Knot.E01.2160p.mkv',
            'KnotS02BRRip/Knot.E01.2160p.mkv',
            'KnotS02hinbrrip/Knot.E01.2160p.mkv',
            'KnotS02maWEB-DL/Knot.E01.2160p.mkv',
            'KnotS02masrt/Knot.E01.2160p.mkv',
            'KnotS02mafra/Knot.E01.2160p.mkv',
            'KnotS02maXviD/Knot.E01.2160p.mkv',
            'KnotS02maep-01/Knot.E01.2160p.mkv',
            'KnotS02dd10bit/Knot.E01.2160p.mkv',
            'KnotS02dd24fps/Knot.E01.2160p.mkv',
            'KnotS02dd3840x2160/Knot.E01.2160p.mkv',
            'KnotS02srtdigital/Knot.E01.2160p.mkv',
            'KnotS02hindigital/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2chep-01/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2chver2/Knot.E01.2160p.mkv',
            'KnotS02WEBRipHIN/Knot.E01.2160p.mkv',
            'KnotS02WEBRipBEN/Knot.E01.2160p.mkv',
            'KnotS02WEBRipenguhd/Knot.E01.2160p.mkv',
            'KnotS02WEBRipenghindi/Knot.E01.2160p.mkv',
            'KnotS02WEBRipengnf/Knot.E01.2160p.mkv',
            'KnotS02WEBRipengver2/Knot.E01.2160p.mkv',
            'KnotS02WEBRipengsrt/Knot.E01.2160p.mkv',
            'KnotS02WEBRipengass/Knot.E01.2160p.mkv',
            'KnotS02WEBRipengep-01/Knot.E01.2160p.mkv',
            'KnotS02WEBRiphinsrt/Knot.E01.2160p.mkv',
            'KnotS02WEBRipSDH/Knot.E01.2160p.mkv',
            'KnotS02WEBRipSDTV/Knot.E01.2160p.mkv',
            'KnotS02WEBRipSDsrt/Knot.E01.2160p.mkv',
            'KnotS02WEBRipSDsrteng/Knot.E01.2160p.mkv',
            'KnotS02WEBRipSDHsrt/Knot.E01.2160p.mkv',
            'KnotS02WEBRipSDTVsrt/Knot.E01.2160p.mkv',
            'KnotS02WEBRipscnfpack/Knot.E01.2160p.mkv',
            'KnotS02WEBRipsrt/Knot.E01.2160p.mkv',
            'KnotS02NFsrt/Knot.E01.2160p.mkv',
            'KnotS02NFengsrt/Knot.E01.2160p.mkv',
            'KnotS02NFhinsrt/Knot.E01.2160p.mkv',
            'KnotS02NFengep-01/Knot.E01.2160p.mkv',
            'KnotS02NFengtvhdr/Knot.E01.2160p.mkv',
            'KnotS02NFhdhin/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBesubs/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBhineng/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBHindi/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBJapanese/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBKorean/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBhindi/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBsdNF/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBscComplete/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBscweb/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2GBsdweb/Knot.E01.2160p.mkv',
            'KnotS02WEBRip2 GiBComplete/Knot.E01.2160p.mkv',
            'KnotS02WEBRip10GB/Knot.E01.2160p.mkv',
            'KnotS02WEBRip5.1GB/Knot.E01.2160p.mkv',
            'KnotS02WEBRip0.5GB/Knot.E01.2160p.mkv',
            'KnotS02WEBRip500MB/Knot.E01.2160p.mkv',
            'KnotS02NF10GB/Knot.E01.2160p.mkv',
            'KnotS02NF10GBComplete/Knot.E01.2160p.mkv',
            'KnotS02DD5110GB/Knot.E01.2160p.mkv',
            'KnotS02DD5.1GB/Knot.E01.2160p.mkv',
            'KnotS02NFhdsc2160p/Knot.E01.2160p.mkv',
            'KnotS02NFhdhindi/Knot.E01.2160p.mkv',
            'KnotS02NFcompletesc2160p/Knot.E01.2160p.mkv',
            'KnotS02NFhdv2/Knot.E01.2160p.mkv',
            'KnotS02NFhde01/Knot.E01.2160p.mkv',
        )
        idx = 2200
        for bp in bad_paths:
            for ep_pairs in ([], [[1, 1]]):
                idx += 1
                _, new_h, res_map = self._run_knot_replacement_r10(
                    'Old/Knot.S01E01.1080p.mkv', bp, ep_pairs, idx,
                )
                self.qbc.torrents_delete.assert_not_called()
                self.assertNotEqual(res_map['status'], 'replaced', f'cand {bp} ep={ep_pairs}')
                self.assertIn(new_h, self.p.data.get('replacement_blocked', {}).get('qb', {}), f'cand {bp}')
            idx += 1
            _, _, res_map = self._run_knot_replacement_r10(
                bp, 'Season 1/Knot.S01E01.2160p.mkv', [], idx,
            )
            self.qbc.torrents_delete.assert_not_called()
            self.assertNotEqual(res_map['status'], 'replaced', f'old {bp}')

    def test_p1_1_p1_2_nfhd_cam_ts_and_4kgbyte_never_delete_movie_and_protect_pack(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 600).strftime('%Y-%m-%d %H:%M:%S')

        # 正向对照：真实 4K / 4Kgb / 4Kids / UHD-Rip / 10GB 语义保持准确
        for title, exp_res in (
            ('Alpha.2024.4Kids.1080p.WEB-DL', '1080p'),
            ('Alpha.2024.4KHz.1080p.WEB-DL', '1080p'),
            ('Alpha.2024.4Kbit.1080p.WEB-DL', '1080p'),
            ('Alpha.2024.4KiByte.1080p.WEB-DL', '1080p'),
            ('Alpha.2024.4Kgb.WEB-DL', '2160p'),
            ('Alpha.2024.4KBD.WEB-DL', '2160p'),
            ('Alpha.2024.4K.WEB-DL', '2160p'),
            ('Alpha.2024.10GB.2160p.WEB-DL', '2160p'),
            ('Alpha.2024.2160p.Madventure', '2160p'),
        ):
            keys = self.p._content_version_keys({'tmdbid': 670, 'type': '电影'}, title, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 670, exp_res, 'SDR', '')}, title)

        cases = (
            ('Alpha.2024.NFHD-Camdv.2160p', None),
            ('Alpha.2024.NFHD-TShdr.2160p', None),
            ('Alpha.2024.HuluHD-Camdv.2160p', None),
            ('Alpha.2024.iTunesHD-Camdv.2160p', None),
            ('Alpha.2024.iqHD-TShdr.2160p', None),
            ('Alpha.2024.4Kgbyte', None),
            ('Alpha.2024.4KGbyte', None),
            ('Alpha.2024.4KByte', None),
            ('Alpha.2024.4KBytes', None),
            ('Alpha.2024.4KiByte', None),
            ('Alpha.2024.4Kbit', None),
            ('Alpha.2024.4KHz', None),
            ('Alpha.2024.8Kgbyte', None),
            ('Alpha.2024.4kcustom', None),
            ('Alpha.2024.4Ksdownload', None),
            ('Alpha.2024.1080p.4KUltraHD', None),
            ('Alpha.2024.1080p.4KCustom', None),
            ('Alpha.2024.1080p.4KBRRip', None),
            ('Alpha.2024.2160p.WEBRip2GBdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.WEBRip2GBHindidv', None),
            ('Alpha.2024.2160p.WEBRip2GBhindidvP5', None),
            ('Alpha.2024.2160p.WEBRip2GBBENdv', None),
            ('Alpha.2024.2160p.WEBRip2GBMALdv', None),
            ('Alpha.2024.2160p.WEBRipFinnishdv', None),
            ('Alpha.2024.2160p.WEBRipengnfdv', None),
            ('Alpha.2024.2160p.WEBRipengtvdv', None),
            ('Alpha.2024.2160p.WEBRipscnftvdv', None),
            ('Alpha.2024.2160p.WEBRipscnfpackdv', None),
            ('Alpha.2024.2160p.WEBRipsubsPackdv', None),
            ('Alpha.2024.2160p.WEBRipsubsPACKdv', None),
            ('Alpha.2024.2160p.WEBRipsubsWEBRipdv', None),
            ('Alpha.2024.2160p.WEBRipsubscpackdv', None),
            ('Alpha.2024.2160p.WEBRipsubscfrenchdv', None),
            ('Alpha.2024.2160p.NFsubsrthindv', None),
            ('Alpha.2024.2160p.NFsubsCHINESEdv', None),
            ('Alpha.2024.2160p.WEBRipDDpcmdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.Digitaldv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.MA3Ddv', None),
            ('Alpha.2024.2160p.MADD3Ddv', None),
            ('Alpha.2024.2160p.MA24pdv', None),
            ('Alpha.2024.2160p.MA2KBDdv', None),
            ('Alpha.2024.2160p.MA2KBluraydv', None),
            ('Alpha.2024.2160p.MA2KBRRipdv', None),
            ('Alpha.2024.2160p.MA2Audiodv', None),
            ('Alpha.2024.2160p.MA2.0CHdv', None),
            ('Alpha.2024.2160p.MAengdv', None),
            ('Alpha.2024.2160p.MAsubdv', None),
            ('Alpha.2024.2160p.MAdualdv', None),
            ('Alpha.2024.2160p.MAforceddv', None),
            ('Alpha.2024.2160p.MAimaxdv', None),
            ('Alpha.2024.2160p.MAcompletedv', None),
            ('Alpha.2024.2160p.MAsubpackdv', None),
            ('Alpha.2024.2160p.MAdualimaxdv', None),
            ('Alpha.2024.2160p.MAaudiosubdv', None),
            ('Alpha.2024.2160p.MAdualnfdv', None),
            ('Alpha.2024.2160p.MAdutchscdv', None),
            ('Alpha.2024.2160p.MAhindiscdv', None),
            ('Alpha.2024.2160p.MAtvengdv', None),
            ('Alpha.2024.2160p.MA51DTSdv', None),
            ('Alpha.2024.2160p.WEBRip2GBENGHINDIdv', None),
            ('Alpha.2024.2160p.WEBRip2GBGERMANDARINdv', None),
            ('Alpha.2024.2160p.WEBRip2GBDUTCHINESEdv', None),
            ('Alpha.2024.2160p.WEBRip2GBDUTCHSdv', None),
            ('Alpha.2024.2160p.WEBRip2GBTHAITAdv', None),
            ('Alpha.2024.2160p.WEBRip2GBTHAITALIANdv', None),
            ('Alpha.2024.2160p.WEBRipSDHINdv', None),
            ('Alpha.2024.2160p.WEBRipSDrusdv', None),
            ('Alpha.2024.2160p.WEBRip2GBhinengdv', None),
            ('Alpha.2024.2160p.WEBRip2GBesubsdv', None),
            ('Alpha.2024.2160p.iTunesWEBdv', None),
            ('Alpha.2024.2160p.iTunesHEVCdv', None),
            ('Alpha.2024.2160p.MAWEBdv', None),
            ('Alpha.2024.2160p.MAHEVCdv', None),
            ('Alpha.2024.2160p.MADDdv', None),
            ('Alpha.2024.2160p.MADDengdv', None),
            ('Alpha.2024.2160p.MADDscdv', None),
            ('Alpha.2024.2160p.MADDengnfdv', None),
            ('Alpha.2024.2160p.MADDpordv', None),
            ('Alpha.2024.2160p.MADDporengdv', None),
            ('Alpha.2024.2160p.MADDengsrtdv', None),
            ('Alpha.2024.2160p.MADDsrtengdv', None),
            ('Alpha.2024.2160p.MADDsubscdv', None),
            ('Alpha.2024.2160p.MADDsubscsrtdv', None),
            ('Alpha.2024.2160p.MADDsubsrtpordv', None),
            ('Alpha.2024.2160p.MADDsubsdrdv', None),
            ('Alpha.2024.2160p.WEBRip2 GiBdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.WEBRip2 GBdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.WEBRip2 KiBdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.WEBRip2KBx265dv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.WEBRip4Kbpsdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.WEBRip8KBdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.BDRip10.0GBdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.NF10.0GBdv', None),
            ('Alpha.2024.2160p.DD10.0GBdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.BDRip10.0Mbpsdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.WEBRip10.0MbpsdvP5', None),
            ('Alpha.2024.2160p.WEBRip10.0MbpsdvP8.1', None),
            ('Alpha.2024.2160p.WEBRip10.0MbpsdvProfile5', None),
            ('Alpha.2024.2160p.iTunes10 GBdv', None),
            ('Alpha.2024.2160p.MA10 GBdv', None),
            ('Alpha.2024.2160p.iTunes10.0MbpsdvP5', None),
            ('Alpha.2024.2160p.iTunes2 CHdv', None),
            ('Alpha.2024.2160p.CustomGroup10.0GBdv', None),
            ('Alpha.2024.2160p.CustomGroup5.1dv', None),
            ('Alpha.2024.2160p.AAC.5.1GBdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.AAC.20.0GBdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.DDP10.0Mbpsdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.AVC10.0Mbpsdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.UHD-Ripdv', ('2160p', 'DV')),
            ('Alpha.2024.2160p.UHD-TVdv', ('2160p', 'DV')),
        )
        for j, (mname, exp_spec) in enumerate(cases):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = True
            self.p._dedupe_movie_by_resolution = True
            tmdb_m = 680 + j
            expected_keys = {('movie', tmdb_m, exp_spec[0], exp_spec[1], '')} if exp_spec else set()
            lib_res = '1080p' if '.1080p.' in mname else '2160p'
            self.library_file(f'Alpha44.{j}.2024.{lib_res}.WEB-DL.mkv', type='movie', tmdbid=tmdb_m,
                              download_hash=f'alpha_v44_sdr_{j}', date=cur_date)
            (self.library / f'Alpha44.{j}.2024.{lib_res}.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tm = self.auto(f'alpha_v44_{j}', name=mname, kind='movie', tmdb=tmdb_m,
                           state='stoppedDL', progress=0.0)
            tm.added_on = int(now - 3600)
            self.files[tm.hash] = [self.file(f'{mname}.mkv', index=0, priority=1, progress=0.0, size=2000)]
            self.qbc.torrents_delete.reset_mock()
            self.prepare()
            got_keys = self.p._content_keys.get(tm.hash) or set()
            self.assertNotIn(('movie', tmdb_m, lib_res, 'SDR', ''), got_keys, mname)
            self.assertEqual(got_keys, expected_keys, mname)
            self.clock.sleep(self.p.LIBRARY_DUP_DELETE_GRACE_SECONDS + 10)
            self.prepare()
            self.qbc.torrents_delete.assert_not_called()

        # 整季包 1080p SDR 对 4kcustom / NFHD-Camdv / WEBRip2GBdv / DDP10.0Mbpsdv 均不误跳集
        for k, rel_path in enumerate((
            'PxShow.S01/PxShow.4kcustom.S01E02.mkv',
            'PxShow.S01/PxShow.4KCustom.S01E02.mkv',
            'PxShow.S01/PxShow4KCustom.S01E02.mkv',
            'PxShow.S01/PxShow4KUltraHD.S01E02.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.NFHD-Camdv.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.WEBRip2GBdv.mkv',
            'PxShow.S01/PxShow.WEBRip2 GiBdv.S01E02.1080p.mkv',
            'PxShow.S01/PxShow.BDRip10.0GBdv.S01E02.1080p.mkv',
            'PxShow.S01/PxShow.WEBRip10.0MbpsdvP5.S01E02.1080p.mkv',
            'PxShow.S01/PxShow.1080p.WEBRip2GBHindidv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRip2GBBENdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRip2GBMALdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipFinnishdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipengnfdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipengtvhdr.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipscnftvdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipscnfpackdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipsubsPackdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipsubscpackdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipsubscfrenchdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.NFsubsrthindv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.NFsubsCHINESEdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipDDpcmdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.Digitaldv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MA3Ddv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADD3Ddv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MA24pdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MA2KBDdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MA2KBluraydv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MA2KBRRipdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MA2Audiodv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MA2.0CHdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAengdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAsubdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAcompletedv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAsubpackdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAdualimaxdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAaudiosubdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAdualnfdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAdutchscdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAhindiscdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAtvengdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MA51DTSdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRip2GBENGHINDIdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRip2GBGERMANDARINdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipSDHINdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.WEBRipSDrusdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.iTunesWEBdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MAHEVCdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDengdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDscdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDengnfdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDpordv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDengsrtdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDsrtengdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDsubscdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDsubscsrtdv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDsubsrtpordv.S01E02.mkv',
            'PxShow.S01/PxShow.1080p.MADDsubsdrdv.S01E02.mkv',
            'PxShow.S01/PxShow.iTunes10 GBdv.S01E02.1080p.mkv',
            'PxShow.S01/PxShow.S01E02.1080p.DDP10.0Mbpsdv.mkv',
        )):
            self.p._reset_run_state()
            self.rows.clear()
            self.torrents.clear()
            self.p._enable_spool_guard = False
            self.p._enable_library_dup_guard = True
            self.p._enable_library_dup_auto_delete = False
            tmdb_p = 710 + k
            self.library_file(f'PxShow44.{k}.S01E02.1080p.WEB-DL.mkv', type='tv', tmdbid=tmdb_p,
                              seasons='S01', episodes='E02', download_hash=f'px44_lib_{k}', date=cur_date)
            (self.library / f'PxShow44.{k}.S01E02.1080p.WEB-DL.mkv').write_bytes(b'x' * 2000)
            tp = self.auto(f'px44_pack_{k}', name='PxShow.S01.1080p.WEB-DL', kind='tv', tmdb=tmdb_p,
                           state='stoppedDL', progress=0.0)
            self.records[tp.hash].seasons = 'S01'
            self.files[tp.hash] = [
                self.file('PxShow.S01/PxShow.S01E01.1080p.mkv', index=0, priority=1, progress=0.0, size=2000),
                self.file(rel_path, index=1, priority=1, progress=0.0, size=2000),
            ]
            self.qbc.torrents_file_priority.reset_mock()
            self.prepare()
            self.p._content_start_allowed(self.downloader, tp, self.clock.now + 30.0)
            self.qbc.torrents_file_priority.assert_not_called()

    def test_v11244_auditor_redos_perf_and_edge_controls(self):
        P = type(self.p)
        # 1. ReDoS 线性免疫（原先 2^N / 3.5^N 回溯超时）
        for s in (
            'Alpha.2024.2160p.MA' + 'dualaudio' * 40 + 'xyz',
            'Alpha.2024.2160p.dd' + 'eng' * 40 + 'xyz',
            'Alpha.2024.2160p.dd' + 'dualaudio' * 40 + 'xyz',
        ):
            t0 = time.monotonic()
            P._extract_media_tech_flags(s)
            self.assertLess(time.monotonic() - t0, 0.5, s)

        # 2. 无类加载期巨型编译正则（每个类级编译正则均 < 32 KB）
        for name, val in P.__dict__.items():
            if isinstance(val, re.Pattern):
                self.assertLess(len(val.pattern), 32768, name)

        # 3. 平台大写与尾边界误判控制（4KMAdventure/4KXXdventure/4KXXhdrfoo/4KMAwebfoo 及 4K+普通词前缀均不得误判 2160p SDR）
        for bad_4k in (
            'Alpha.2024.4KMAdventure',
            'Alpha.2024.4KXXdventure',
            'Alpha.2024.4KXXhdrfoo',
            'Alpha.2024.4KMAwebfoo',
            'Alpha.2024.4KMadventure',
            'Alpha.2024.4Kwebfoo',
            'Alpha.2024.4Khdfoo',
            'Alpha.2024.4Kendless',
            'Alpha.2024.4Ksubway',
            'Alpha.2024.4Kdublin',
            'Alpha.2024.4Kfinding',
            'Alpha.2024.4Kreality',
            'Alpha.2024.4Kpackage',
            'Alpha.2024.4Kpartner',
            'Alpha.2024.4Kvolcano',
            'Alpha.2024.4Kvolumefoo',
            'Alpha.2024.4Kvolfoo',
            'Alpha.2024.4Kedrfoo',
            'Alpha.2024.4K3dfoo',
            'Alpha.2024.4K2kfoo',
            'Alpha.2024.4K10bitfoo',
            'Alpha.2024.4K24fpsfoo',
            'Alpha.2024.4K60foo',
            'Alpha.2024.4K2024foo',
        ):
            keys = self.p._content_version_keys({'tmdbid': 801, 'type': '电影'}, bad_4k, allow_metainfo=False)
            self.assertEqual(keys, set(), bad_4k)

        for ok_sdr in (
            'Alpha.2024.2160p.Madventure',
            'Alpha.2024.2160p.DVD.mkv',
            'Alpha.2024.4KWEB-DL',
            'Alpha.2024.4KHEVC',
            'Alpha.2024.4K3D',
            'Alpha.2024.4K10bit',
            'Alpha.2024.4K24fps',
            'Alpha.2024.4K60PHEVC',
            'Alpha.2024.4K3840x2160',
            'Alpha.2024.4Kvolume',
        ):
            keys = self.p._content_version_keys({'tmdbid': 802, 'type': '电影'}, ok_sdr, allow_metainfo=False)
            self.assertEqual(keys, {('movie', 802, '2160p', 'SDR', '')}, ok_sdr)

        # 4. 跨季 tv+(dv|hdr) 粘连防漏检
        for bp in (
            'KnotS02NFtvdv/Knot.E01.2160p.mkv',
            'KnotS02AMZNtvdv/Knot.E01.2160p.mkv',
            'KnotS02MAtvdv/Knot.E01.2160p.mkv',
            'KnotS02MAtvhdr/Knot.E01.2160p.mkv',
            'KnotS02WEBRipMAtvdv/Knot.E01.2160p.mkv',
        ):
            self.assertFalse(P._text_seasons_consistent(bp, {1}), bp)

        # 5. MA+DV/EDR+集号/WEB/DVD 禁止降级 SDR
        for prot in (
            'Alpha.2024.2160p.MAdve01',
            'Alpha.2024.2160p.MAdvep01',
            'Alpha.2024.2160p.MAdvs01e01',
            'Alpha.2024.2160p.MAedrWEB',
            'Alpha.2024.2160p.MAedrhevc',
            'Alpha.2024.2160p.MAdvddv',
        ):
            keys = self.p._content_version_keys({'tmdbid': 803, 'type': '电影'}, prot, allow_metainfo=False)
            self.assertEqual(keys, set(), prot)

        # 6. 纯函数缓存不得共享可变 resolutions 集合，且全角斜杠 NFKC 语义保持一致
        res_a = P._extract_media_tech_flags('CacheIso.2024.2160p.WEB-DL')
        res_a[0].clear()
        res_b = P._extract_media_tech_flags('CacheIso.2024.2160p.WEB-DL')
        self.assertEqual(res_b[0], {'2160p'})
        self.assertFalse(P._text_seasons_consistent('Season 2／Knot.S01E01.mkv', {1}))

    def test_v11244_transfer_targets_dedupe_and_loop_deadlines(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 300).strftime('%Y-%m-%d %H:%M:%S')
        self.rows.clear()
        for ep in range(1, 11):
            src = f'/dl/TestShow.S01.2160p/TestShow.S01E{ep:02d}.2160p.WEB-DL.mkv'
            dest = str(self.library / f'TestShow.S01E{ep:02d}.2160p.WEB-DL.mkv')
            self.rows.append(self.row(
                f'TestShow.S01E{ep:02d}.2160p.WEB-DL.mkv',
                id=ep, tmdbid=9100, type='tv', seasons='S01', episodes=f'E{ep:02d}',
                download_hash='owner_h', src=src, dest=dest, date=cur_date,
            ))
        # Ownerless row must not trigger wasted _parse_transfer_src_se
        self.rows.append(self.row(
            'Movie.2024.2160p.WEB-DL.mkv',
            id=99, tmdbid=9101, type='movie',
            download_hash='', src='/dl/Movie.2024.2160p.WEB-DL.mkv',
            dest=str(self.library / 'Movie.2024.2160p.WEB-DL.mkv'), date=cur_date,
        ))
        orig_parse = self.p._parse_transfer_src_se
        calls = []

        def count_parse(path):
            calls.append(path)
            return orig_parse(path)

        with patch.object(self.p, '_parse_transfer_src_se', side_effect=count_parse):
            res = self.p._content_transfer_targets({9100, 9101}, now + 30)
        self.assertIsNotNone(res)
        self.assertEqual(len(res[0]), 11)
        # 10 TV rows parsed at most ONCE each (not 2-3x across latest_success/all_success_rows/all_own_rows), movie ownerless skipped
        self.assertEqual(len(calls), 10)
        self.assertEqual(len(self.p._last_transfer_imported_seasons[('owner_h', 9100)]), 10)
        self.assertEqual(len(self.p._last_transfer_own_evidence[('owner_h', 9100)]), 10)

        # Loop 2 deadline enforcement: advancing clock past deadline inside Loop 2 aborts promptly
        def expire_on_second_loop(path):
            self.clock.sleep(100)
            return orig_parse(path)

        with patch.object(self.p, '_parse_transfer_src_se', side_effect=expire_on_second_loop):
            res_to = self.p._content_transfer_targets({9100}, self.clock.now + 5)
        self.assertIsNone(res_to)

    def test_v11244_live_scale_500_add_stopped_no_starvation_pass1_and_pass2(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 300).strftime('%Y-%m-%d %H:%M:%S')
        self.p._qb_add_stopped = True
        self.p._enable_download_threshold = True
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True

        # 60 head items (active downloading)
        for i in range(60):
            t = self.auto(f'h{i:03d}', name=f'Head.{i}.2024.2160p.WEB-DL', kind='movie', tmdb=2000 + i,
                          state='downloading', progress=0.25)
            t.added_on = int(now - 7200 + i)
        # 350 stale Dec 22-23 add_stopped items whose hashes sort BEFORE newest items
        for i in range(350):
            t = self.auto(f'00_old_{i:03d}', name=f'Old.{i}.2024.2160p.WEB-DL', kind='movie', tmdb=3000 + i,
                          state='stoppedDL', progress=0.0, tags='MoviePilot')
            t.added_on = int(now - 172800 + i)
            t.time_active = 0
            t.downloaded = 0
            t.completed = 0
        # 24 newest today add_stopped items whose hashes sort LAST ('zz_new_*'); 1 of them is a real library duplicate!
        dup_tmdb = 5000
        self.library_file('NewDup.0.2024.2160p.WEB-DL.mkv', type='movie', tmdbid=dup_tmdb,
                          download_hash='other_done_hash', date=cur_date)
        (self.library / 'NewDup.0.2024.2160p.WEB-DL.mkv').write_bytes(b'x' * 2000)
        newest_clean = []
        for i in range(24):
            t = self.auto(f'zz_new_{i:02d}', name=f'NewDup.{i}.2024.2160p.WEB-DL', kind='movie',
                          tmdb=dup_tmdb + i, state='stoppedDL', progress=0.0, tags='MoviePilot')
            t.added_on = int(now - 60 + i)
            t.time_active = 0
            t.downloaded = 0
            t.completed = 0
            if i > 0:
                newest_clean.append(t.hash)

        # Simulate shrunk batch_limit=4 + retry_q=4 (exact live KSA stuck signature!)
        self.p._content_tail_batch_limit['qb'] = 4
        self.p._content_tail_retry_queue['qb'] = ['00_old_000', '00_old_001', '00_old_002', '00_old_003']

        # Pass 1: even with shrunk batch_limit=4 AND head spending 8s before tail, all 24 newest add_stopped MUST be checked!
        orig_parse = self.p._parse_pure_content
        head_slept = [False]

        def slow_head_once(key, task, history, *, incremental):
            if key == 'h059' and not head_slept[0]:
                head_slept[0] = True
                self.clock.sleep(8.0)
            return orig_parse(key, task, history, incremental=incremental)

        with patch.object(self.p, '_parse_pure_content', side_effect=slow_head_once):
            self.prepare(deadline=self.clock.now + 20.0)

        self.assertFalse(self.p._local_content_unknown)
        # Real duplicate among newest MUST still be blocked (zero safety compromise!)
        self.assertIn('zz_new_00', self.p._library_dup_confirmed)
        self.assertNotIn('zz_new_00', self.p._content_dup_unknown)
        # All 23 clean newest add_stopped MUST be checked and visible to _alive(..., include_add_stopped=True)!
        for h in newest_clean:
            self.assertIn(h, self.p._content_dup_checked)
            self.assertNotIn(h, self.p._content_dup_unknown)
        alive_add_stopped = {t.hash for t in self.p._alive(list(self.torrents.values()), include_add_stopped=True)}
        for h in newest_clean:
            self.assertIn(h, alive_add_stopped)
        self.assertNotIn('zz_new_00', alive_add_stopped)

        # query_failed at tail_deadline must NOT falsely shrink batch_limit or pollute retry_q
        self.p._content_tail_batch_limit['qb'] = 16
        self.p._content_tail_retry_queue.pop('qb', None)

        def fail_after_tail_dl(ids, deadline):
            self.clock.sleep(18.0)
            return None

        with patch.object(self.p, '_content_transfer_targets', side_effect=fail_after_tail_dl):
            self.prepare(deadline=self.clock.now + 20.0)
        self.assertEqual(self.p._content_tail_batch_limit.get('qb'), 16)
        self.assertFalse(self.p._content_tail_retry_queue.get('qb'))

        # Pass 2 (incremental): add 6 brand-new add_stopped torrents after Pass 1 with shrunk batch_limit=4
        self.p._content_tail_batch_limit['qb'] = 4
        fresh_p2 = []
        for i in range(6):
            t = self.auto(f'zzz_p2_{i:02d}', name=f'FreshP2.{i}.2024.2160p.WEB-DL', kind='movie',
                          tmdb=6000 + i, state='stoppedDL', progress=0.0, tags='MoviePilot')
            t.added_on = int(self.clock.now - 10 + i)
            t.time_active = 0
            t.downloaded = 0
            t.completed = 0
            fresh_p2.append(t.hash)
        # Tight Pass 2 budget where B3 will time out; B1b MUST check the 6 newest add_stopped first!
        orig_hit = self.p._content_library_hit

        def slow_old_hit(task, targets, deadline, **kwargs):
            if task.hash.startswith('00_old_'):
                self.clock.sleep(8.0)
            return orig_hit(task, targets, deadline, **kwargs)

        with patch.object(self.p, '_content_library_hit', side_effect=slow_old_hit):
            self.prepare(incremental=True, deadline=self.clock.now + 10.0)
        for h in fresh_p2:
            self.assertIn(h, self.p._content_dup_checked)
            self.assertNotIn(h, self.p._content_dup_unknown)

    def test_v11244_parallel_fuse_prewarm_and_fresh_pass_isolation(self):
        now = self.clock.now
        cur_date = datetime.fromtimestamp(now - 300).strftime('%Y-%m-%d %H:%M:%S')
        self.p._force_dest_prewarm = True
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True

        active_paths = []
        for i in range(4):
            tmdb = 7000 + i
            fname = f'PrewarmAct.{i}.2024.2160p.WEB-DL.mkv'
            self.library_file(fname, type='movie', tmdbid=tmdb, download_hash=f'pw_done_{i}', date=cur_date)
            fp = self.library / fname
            if i < 2:
                fp.write_bytes(b'x' * 2000)
            elif fp.exists():
                fp.unlink()
            active_paths.append(fp)
            self.auto(f'pw_act_{i}', name=f'PrewarmAct.{i}.2024.2160p.WEB-DL', kind='movie', tmdb=tmdb,
                      state='downloading', progress=0.1)
        for i in range(4):
            tmdb = 7100 + i
            fname = f'PrewarmTail.{i}.2024.2160p.WEB-DL.mkv'
            self.library_file(fname, type='movie', tmdbid=tmdb, download_hash=f'pw_tdone_{i}', date=cur_date)
            fp = self.library / fname
            if i < 2:
                fp.write_bytes(b'x' * 2000)
            elif fp.exists():
                fp.unlink()
            self.auto(f'pw_tail_{i}', name=f'PrewarmTail.{i}.2024.2160p.WEB-DL', kind='movie', tmdb=tmdb,
                      state='stoppedDL', progress=0.0)

        self.prepare(deadline=self.clock.now + 20.0)
        # Existing files confirmed dup, missing files clean
        self.assertEqual(self.p._library_dup_confirmed, {'pw_act_0', 'pw_act_1', 'pw_tail_0', 'pw_tail_1'})
        self.assertFalse(self.p._content_dup_unknown)
        # Pass-scoped fresh set MUST be cleared right after Step 6 so subsequent fresh=True checks hit disk!
        self.assertFalse(self.p.__dict__.get('_dest_exists_fresh_pass_dests'))
        os.unlink(active_paths[0])
        self.assertFalse(self.p._content_dest_exists(str(active_paths[0]), self.clock.now + 5.0, fresh=True))

        # Fail-closed check: OSError during prewarm must NOT cache False (falls back to unknown)
        err_target = str(active_paths[1])
        orig_isfile = os.path.isfile

        def flaky_isfile(path):
            if str(path) == err_target:
                raise OSError('fuse EIO')
            return orig_isfile(path)

        self.p._dest_exists_cache.clear()
        self.p._dest_exists_positive_cache.clear()
        with patch('os.path.isfile', side_effect=flaky_isfile):
            self.prepare(deadline=self.clock.now + 20.0)
        self.assertIn('pw_act_1', self.p._content_dup_unknown)
        self.assertNotIn(err_target, self.p._dest_exists_cache)

        # Semaphore must be fully released (all 8 permits intact)
        acquired = []
        try:
            for _ in range(8):
                self.assertTrue(self.module._FUSE_PREWARM_SEM.acquire(blocking=False))
                acquired.append(True)
            self.assertFalse(self.module._FUSE_PREWARM_SEM.acquire(blocking=False))
        finally:
            for _ in acquired:
                self.module._FUSE_PREWARM_SEM.release()

    def test_v11244_stalled_fuse_file_in_prewarm_never_starves_tail_add_stopped(self):
        # 复现 @auditor #40 P0：8s 预算下 1 个 head 文件在 FUSE stat 中卡死 >6s，其余均快速完成；
        # 并发预热必须在单文件超时阈值内放弃该卡死线程，绝不拖过 tail_deadline 饿死 10 个最新 add_stopped 尾部任务。
        self.p._force_dest_prewarm = True
        self.p._fuse_prewarm_file_timeout = 0.25
        self.p._qb_add_stopped = True
        self.p._enable_download_threshold = True
        self.p._enable_spool_guard = False
        self.p._enable_library_dup_guard = True
        # 使用真实 monotonic 完整验证 wall-clock 截止行为
        self.module.time = time
        now = time.time()
        cur_date = datetime.fromtimestamp(now - 300).strftime('%Y-%m-%d %H:%M:%S')

        stuck_path = None
        for i in range(6):
            tmdb = 7500 + i
            fname = f'StallHead.{i}.2024.2160p.WEB-DL.mkv'
            self.library_file(fname, type='movie', tmdbid=tmdb, download_hash=f'sh_done_{i}', date=cur_date)
            fp = self.library / fname
            fp.write_bytes(b'x' * 2000)
            if i == 0:
                stuck_path = str(fp)
            t = self.auto(f'sh_{i}', name=f'StallHead.{i}.2024.2160p.WEB-DL', kind='movie', tmdb=tmdb,
                          state='downloading', progress=0.2)
            t.added_on = int(now - 3600 + i)

        tail_hashes = []
        for i in range(10):
            tmdb = 7600 + i
            fname = f'StallTail.{i}.2024.2160p.WEB-DL.mkv'
            self.library_file(fname, type='movie', tmdbid=tmdb, download_hash=f'st_done_{i}', date=cur_date)
            fp = self.library / fname
            if fp.exists():
                fp.unlink()
            t = self.auto(f'st_new_{i:02d}', name=f'StallTail.{i}.2024.2160p.WEB-DL', kind='movie', tmdb=tmdb,
                          state='stoppedDL', progress=0.0, tags='MoviePilot')
            t.added_on = int(now - 30 + i)
            t.time_active = 0
            t.downloaded = 0
            t.completed = 0
            tail_hashes.append(t.hash)

        release_stuck = threading.Event()
        self.addCleanup(release_stuck.set)
        orig_isfile = os.path.isfile

        def stall_one_isfile(path):
            if str(path) == stuck_path:
                release_stuck.wait(timeout=5.0)
            return orig_isfile(path)

        t0 = time.monotonic()
        with patch('os.path.isfile', side_effect=stall_one_isfile):
            self.prepare(deadline=t0 + 8.0)
        elapsed = time.monotonic() - t0
        # 必须在 tail_deadline(6.0s) 之前大幅完成（0.25s 预热单文件封顶 + 1.0s _content_dest_exists 封顶 < 3.0s）
        self.assertLess(elapsed, 4.0)
        # 卡死的 head 任务严格 fail-closed 为 unknown，且绝不能饿死 10 个最新 add_stopped 尾部任务
        self.assertIn('sh_0', self.p._content_dup_unknown)
        for h in tail_hashes:
            self.assertIn(h, self.p._content_dup_checked, h)
            self.assertNotIn(h, self.p._content_dup_unknown, h)
        self.assertFalse(self.p.__dict__.get('_dest_exists_fresh_pass_dests'))
        release_stuck.set()

        # 子场景 2：纯 tail_dests（head_dests 为空，如 Pass 2 B1b/B3）必须按 eff_tail_dl 而非 deadline-1.5s 截止
        self.p._dest_exists_cache.clear()
        self.p._dest_exists_positive_cache.clear()
        self.p._fuse_prewarm_file_timeout = 2.0
        tail_pairs = []
        tail_targets = {}
        for i in range(4):
            h = f'st_new_{i:02d}'
            t = self.torrents[h]
            ver = ('movie', 7600 + i, '2160p', 'SDR', '')
            dest = str(self.library / f'StallTail.{i}.2024.2160p.WEB-DL.mkv')
            tail_pairs.append((t, {ver}))
            tail_targets[ver] = [(dest, f'st_done_{i}')]
        release_tail = threading.Event()
        self.addCleanup(release_tail.set)

        def stall_tail_isfile(path):
            release_tail.wait(timeout=5.0)
            return False

        t1 = time.monotonic()
        with patch('os.path.isfile', side_effect=stall_tail_isfile):
            self.p._prewarm_content_dest_exists(
                tail_pairs, tail_targets, t1 + 6.0,
                tail_deadline=t1 + 0.35, tail_set={t.hash for t, _ in tail_pairs},
            )
        tail_elapsed = time.monotonic() - t1
        self.assertLess(tail_elapsed, 1.5)
        release_tail.set()
