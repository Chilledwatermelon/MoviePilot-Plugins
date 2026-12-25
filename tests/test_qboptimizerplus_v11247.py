"""QbOptimizerPlus v1.12.47 FUSE 零 lstat 媒体库目录索引与短期扫描缓存专项回归测试。"""

import json
import os
import unittest
from unittest.mock import patch

from test_qboptimizerplus_v1121 import GIB, ROOT
from test_qboptimizerplus_v11230 import ContentCase


class V11247FuseDirIndexOptimizationTests(ContentCase):
    """验证 v1.12.47 在 FUSE（DT_UNKNOWN）下 [tmdbid-N] 索引与扫描的零 lstat、缓存复用、fresh 实时绕过及 fail-closed 契约。"""

    def test_v11247_version_and_manifest(self):
        self.assertEqual(self.p.plugin_version, '1.12.47')
        pkg = json.loads((ROOT / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = pkg['QbOptimizerPlus']
        self.assertEqual(plugin['version'], '1.12.47')
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.47')

    def test_l2_index_and_scan_zero_lstat_and_non_dir_resilience(self):
        media_root = self.root / 'fuse_zero_lstat'
        cat_movie = media_root / '外语电影'
        cat_tv = media_root / '国产剧'
        mv_dir = cat_movie / 'MovieA (2024) [tmdbid-71001]'
        tv_dir = cat_tv / 'ShowB (2025) [tmdbid-71002]'
        tv_s1 = tv_dir / 'Season 1'
        mv_dir.mkdir(parents=True)
        tv_s1.mkdir(parents=True)
        (mv_dir / 'MovieA.2024.2160p.WEB-DL.mkv').write_bytes(b'm')
        (tv_dir / 'season01-poster.jpg').write_bytes(b'jpg')
        (tv_dir / 'tvshow.nfo').write_bytes(b'nfo')
        (tv_s1 / 'ShowB.S01E01.1080p.mkv').write_bytes(b'e1')
        (tv_s1 / 'ShowB.S01E02.1080p.mkv').write_bytes(b'e2')
        (tv_s1 / 'ShowB.S01E01.nfo').write_bytes(b'nfo')
        # L2 下放一个带后缀的普通文件和一个无后缀的普通文件，都带 [tmdbid-...]
        (cat_movie / 'Stray [tmdbid-71001].mkv').write_bytes(b'file')
        (cat_movie / 'ExtensionlessFile [tmdbid-71001]').write_bytes(b'file')

        orig_scandir = os.scandir
        l2_and_deeper_stat_calls = []
        scandir_paths = []

        class _ProxyEntry:
            def __init__(self, inner, parent):
                self._inner = inner
                self._parent = parent
                self.name = inner.name
                self.path = inner.path

            def is_dir(self, *, follow_symlinks=True):
                if self._parent != str(media_root):
                    l2_and_deeper_stat_calls.append(('is_dir', self.path))
                return self._inner.is_dir(follow_symlinks=follow_symlinks)

            def is_file(self, *, follow_symlinks=True):
                if self._parent != str(media_root):
                    l2_and_deeper_stat_calls.append(('is_file', self.path))
                return self._inner.is_file(follow_symlinks=follow_symlinks)

        class _ProxyCM:
            def __init__(self, path):
                self._path = str(path)
                self._cm = orig_scandir(path)

            def __enter__(self):
                it = self._cm.__enter__()
                return [_ProxyEntry(e, self._path) for e in it]

            def __exit__(self, *args):
                return self._cm.__exit__(*args)

        def _wrapped_scandir(path):
            scandir_paths.append(str(path))
            return _ProxyCM(path)

        dl = self.clock.monotonic() + 10.0
        with patch.object(self.p, 'DISKLESS_TARGET_ROOTS', (str(media_root),)), \
                patch('os.scandir', side_effect=_wrapped_scandir):
            idx = self.p._get_library_tmdb_dir_index(dl)
            self.assertIsNotNone(idx)
            self.assertIn(71001, idx)
            self.assertIn(71002, idx)
            # 带 .mkv 后缀的普通文件应在 L2 直接被跳过
            self.assertFalse(any(p.endswith('.mkv') for p in idx[71001]))
            mv_res = self.p._scan_library_tmdb_dir(71001, '电影', dl)
            tv_res = self.p._scan_library_tmdb_dir(71002, '电视剧', dl)

        # L2 建索与 TMDB/Season 扫描全程必须 0 次 is_dir / is_file 调用（避免 FUSE lstat 风暴）
        self.assertEqual(l2_and_deeper_stat_calls, [])
        # season01-poster.jpg 不得触发 os.scandir
        self.assertNotIn(str(tv_dir / 'season01-poster.jpg'), scandir_paths)
        # 无后缀普通文件捕获 NotADirectoryError 被安全跳过，真实电影仍命中
        self.assertEqual(len(mv_res), 1)
        self.assertEqual(mv_res[0][1], '2160p')
        # 剧集 2 集全部识别
        self.assertEqual(len(tv_res), 2)
        self.assertEqual({next(iter(r[3])) for r in tv_res}, {(1, 1), (1, 2)})

    def test_scan_cache_dedup_fresh_bypass_eviction_and_missing_root_guard(self):
        media_root = self.root / 'fuse_cache_test'
        tv_dir = media_root / '国产剧' / 'PackShow (2025) [tmdbid-72001]'
        tv_s1 = tv_dir / 'Season 1'
        tv_s1.mkdir(parents=True)
        for ep in range(1, 11):
            (tv_s1 / f'PackShow.S01E{ep:02d}.1080p.mkv').write_bytes(b'x')

        self.p._enable_unkeyed_file_rescue = True
        self.p._dedupe_tv_by_resolution = True
        t_pack = self.auto(
            'pack_10', 'PackShow.S01.1080p.WEB-DL', kind='电视剧', tmdb=72001,
            state='stoppedDL', progress=0.0, size=10 * GIB, amount_left=10 * GIB,
            added_on=self.clock.now - 200,
        )
        keys = {('tv', 72001, '1080p', 'SDR', '', 1, ep) for ep in range(1, 11)}

        orig_scandir = os.scandir
        tv_dir_scans = []

        def _counting_scandir(path):
            if str(path) == str(tv_dir):
                tv_dir_scans.append(str(path))
            return orig_scandir(path)

        with patch.object(self.p, 'DISKLESS_TARGET_ROOTS', (str(media_root),)), \
                patch('os.scandir', side_effect=_counting_scandir):
            # 1) 10 集整季包在非 fresh 模式下只扫描 FUSE 一次并命中缓存
            hit1 = self.p._content_library_hit(t_pack, {}, self.clock.monotonic() + 10.0, fresh=False, keys=keys)
            self.assertTrue(hit1)
            self.assertEqual(len(tv_dir_scans), 1)
            # 2) 二次非 fresh 调用复用 300s 缓存，不再扫盘
            hit2 = self.p._content_library_hit(t_pack, {}, self.clock.monotonic() + 10.0, fresh=False, keys=keys)
            self.assertTrue(hit2)
            self.assertEqual(len(tv_dir_scans), 1)
            # 3) fresh=True（如临删核验）必须绕过跨调用缓存，但 10 集同一次调用内仍只扫盘一次
            hit3 = self.p._content_library_hit(t_pack, {}, self.clock.monotonic() + 10.0, fresh=True, keys=keys)
            self.assertTrue(hit3)
            self.assertEqual(len(tv_dir_scans), 2)
            # 4) 按 TMDB 驱逐后再次非 fresh 调用重新扫盘
            self.p._evict_library_tmdb_dir_scan({72001})
            hit4 = self.p._content_library_hit(t_pack, {}, self.clock.monotonic() + 10.0, fresh=False, keys=keys)
            self.assertTrue(hit4)
            self.assertEqual(len(tv_dir_scans), 3)
            # 5) 删除该目录后（root 仍健康），fresh=True 实时发现目录已消失并返回 False（不误判在库）
            for f in tv_s1.iterdir():
                f.unlink()
            tv_s1.rmdir()
            tv_dir.rmdir()
            hit5 = self.p._content_library_hit(t_pack, {}, self.clock.monotonic() + 10.0, fresh=True, keys=keys)
            self.assertFalse(hit5)
            # 6) 若根目录本身离线（_root_dir_ready=False），FileNotFoundError 必须 fail-closed 返回 None
            with patch.object(self.p, '_root_dir_ready', return_value=False):
                res_offline = self.p._scan_library_tmdb_dir(72001, '电视剧', self.clock.monotonic() + 10.0, fresh=True)
                self.assertIsNone(res_offline)

    def test_l2_real_io_error_still_fails_closed(self):
        media_root = self.root / 'fuse_io_err'
        (media_root / '外语电影').mkdir(parents=True)
        orig_scandir = os.scandir

        def _err_scandir(path):
            if str(path) == str(media_root / '外语电影'):
                raise OSError(5, 'Input/output error')
            return orig_scandir(path)

        with patch.object(self.p, 'DISKLESS_TARGET_ROOTS', (str(media_root),)), \
                patch('os.scandir', side_effect=_err_scandir):
            self.assertIsNone(self.p._get_library_tmdb_dir_index(self.clock.monotonic() + 10.0))


if __name__ == '__main__':
    unittest.main()
