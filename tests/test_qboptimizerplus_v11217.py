"""v1.12.17：20 GiB 硬下限拆分与新种快车道、收尾优先、低进度僵尸降级回放测试。"""

import json
import math
from collections import Counter
from unittest.mock import Mock, patch

from test_qboptimizerplus_v1121 import GIB, Obj
from test_qboptimizerplus_v11216 import RecoveryCase


MIB = 1024 ** 2


class V11217Case(RecoveryCase):
    def setUp(self):
        super().setUp()
        self.p._fresh_fast_track = True
        self.p._new_first_hours = 24.0

    def set_free_gb(self, free_gb):
        self.p._fetch_qb_server_state.return_value = {'free_space_on_disk': int(free_gb * GIB)}
        self.p._get_free_space_gb.return_value = free_gb

    def fresh_new(self, key, gib, age_hours=1.0, **fields):
        defaults = dict(
            state='stoppedDL',
            progress=0.0,
            completed=0,
            downloaded=0,
            amount_left=int(gib * GIB),
            added_on=self.clock.time() - int(age_hours * 3600),
            num_complete=0,
            num_seeds=0,
        )
        defaults.update(fields)
        return self.sized(key, gib, **defaults)

    def mark_slow(self, task, ema=0.15):
        self.p._schedule_entries('slow_backlog_state')[task.hash] = self.entry(task, confirmed_slow=True)
        self.p._schedule_entries('speed_ema_meta')[task.hash] = self.entry(task, ema=ema, active_ema=ema)


class FloorAndConfigTests(V11217Case):
    def test_floor_defaults_and_form_exposure(self):
        p = self.module.QbOptimizerPlus()
        self.assertEqual(p.MIN_DISK_FLOOR_GB, 20.0)
        self.assertEqual(p.DEFAULT_MIN_DISK_SPACE_THRESHOLD, 50.0)
        self.assertEqual(p.UNTHROTTLE_BUFFER_GB, 8.0)
        self.assertEqual(p._min_disk_space_threshold, 50)
        self.assertFalse(p._fresh_fast_track)

        p.init_plugin({'downloaders': ['qb']})
        self.assertEqual(p._min_disk_space_threshold, 50.0)
        self.assertFalse(p._fresh_fast_track)

        for raw, expected in (
            (None, 50.0), ('', 50.0), (False, 50.0), (True, 50.0),
            ('invalid', 50.0), (math.inf, 50.0), (math.nan, 50.0), (10 ** 400, 50.0),
            (-10, 20.0), (0, 20.0), (1, 20.0), ('15', 20.0), (20, 20.0), ('20', 20.0),
            ('30', 30.0), (60, 60.0),
        ):
            with self.subTest(raw=raw):
                inst = self.module.QbOptimizerPlus()
                inst.init_plugin({'downloaders': ['qb'], 'min_disk_space_threshold': raw})
                self.assertEqual(inst._min_disk_space_threshold, expected)

        inst_on = self.module.QbOptimizerPlus()
        inst_on.init_plugin({'downloaders': ['qb'], 'fresh_fast_track': True, 'min_disk_space_threshold': 20})
        self.assertTrue(inst_on._fresh_fast_track)
        self.assertEqual(inst_on._min_disk_space_threshold, 20.0)

        form, defaults = p.get_form()
        self.assertEqual(defaults['min_disk_space_threshold'], 50)
        self.assertFalse(defaults['fresh_fast_track'])
        form_text = json.dumps(form, ensure_ascii=False)
        self.assertIn('"model": "fresh_fast_track"', form_text)
        self.assertIn('"placeholder": "50"', form_text)
        self.assertIn('20', form_text)

    def test_switch_off_short_circuits_all_new_logic_and_metrics(self):
        self.p._fresh_fast_track = False
        self.p._min_disk_space_threshold = 50
        s1 = self.partial('s1', 18 * GIB, 6 * GIB, time_active=3600)
        s2 = self.partial('s2', 18 * GIB, 6 * GIB, time_active=3600)
        n1 = self.fresh_new('n1', 2, age_hours=0.5)
        self.owned(s1, s2)
        self.p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=5.0)
        self.p._schedule_entries('speed_ema_meta')['s2'] = self.entry(s2, ema=4.0)
        self.assertIsNone(self.p._fresh_age_hours(n1))
        self.assertFalse(self.p._fresh_ok(n1))
        self.assertEqual(self.p._fresh_bonus(n1), 0.0)
        self.assertFalse(self.p._zombie_sunk(s1))
        self.assertFalse(self.p._fresh_gate(70, dict(mode='tight', floor_gb=50.0)))

        self.set_free_gb(70)
        self.schedule()
        self.assertEqual(s1.state, 'downloading')
        self.assertEqual(s2.state, 'downloading')
        self.assertEqual(n1.state, 'stoppedDL')
        self.assertEqual(self.p._metrics['probe']['skip_reason'], 'disk_recovery')
        self.assertNotIn('fresh', self.p._metrics['admission'])


class FreshHelpersAndBonusTests(V11217Case):
    def test_fresh_age_and_bonus_decay_and_negative_evidence(self):
        p = self.p
        t0 = self.fresh_new('t0', 5, age_hours=0.0)
        t6 = self.fresh_new('t6', 5, age_hours=6.0)
        t15 = self.fresh_new('t15', 5, age_hours=15.0)
        t24 = self.fresh_new('t24', 5, age_hours=24.0)
        t_future = self.fresh_new('tf', 5, added_on=self.clock.time() + 10)
        t_bad = self.fresh_new('tb', 5, added_on=0)

        # 未联系 tracker（num_complete=0, num_seeds=0）也放行
        self.assertTrue(p._fresh_ok(t0))
        self.assertEqual(p._fresh_bonus(t0), 3.0)
        self.assertEqual(p._fresh_bonus(t6), 3.0)
        self.assertAlmostEqual(p._fresh_bonus(t15), 1.5, places=2)
        self.assertEqual(p._fresh_bonus(t24), 0.0)
        self.assertIsNone(p._fresh_age_hours(t_future))
        self.assertIsNone(p._fresh_age_hours(t_bad))

        # window <= peak 时窗内全额
        p._new_first_hours = 4.0
        t2 = self.fresh_new('t2', 5, age_hours=2.0)
        self.assertEqual(p._fresh_bonus(t2), 3.0)
        p._new_first_hours = 0.0
        self.assertEqual(p._fresh_bonus(t0), 0.0)
        self.assertFalse(p._fresh_ok(t0))
        p._new_first_hours = 24.0

        # 各类负面证据均归零
        neg = self.fresh_new('neg', 5, age_hours=1.0)
        self.assertTrue(p._fresh_ok(neg))

        p._confirmed_dead.add('neg')
        self.assertFalse(p._fresh_ok(neg))
        self.assertEqual(p._fresh_bonus(neg), 0.0)
        p._confirmed_dead.clear()

        p._schedule_entries('slow_hard_cooldown')['neg'] = dict(added_on=neg.added_on, until=self.clock.time() + 600)
        self.assertFalse(p._fresh_ok(neg))
        p._schedule_entries('slow_hard_cooldown').clear()

        p._schedule_entries('probe_speed_meta')['neg'] = self.entry(neg, speed=0)
        self.assertFalse(p._fresh_ok(neg))
        p._schedule_entries('probe_speed_meta').clear()

        p._schedule_entries('speed_ema_meta')['neg'] = self.entry(neg, ema=0.0, active_ema=0.0)
        self.assertFalse(p._fresh_ok(neg))
        p._schedule_entries('speed_ema_meta').clear()

        p._schedule_entries('probed_seeders')['neg'] = self.entry(neg, source='tracker', seeders=0)
        self.assertFalse(p._fresh_ok(neg))
        p._schedule_entries('probed_seeders').clear()

        p._schedule_entries('slow_backlog_state')['neg'] = self.entry(neg, confirmed_slow=True)
        self.assertFalse(p._fresh_ok(neg))
        p._schedule_entries('slow_backlog_state').clear()

        # fresh_slow_state 冷却与重试上限（最多重试 2 次：首次判慢 count=1，重试 2 次后 count=3 退出）+ 重添失效
        p._schedule_entries('fresh_slow_state')['neg'] = dict(added_on=neg.added_on, count=1, until=self.clock.time() + 100)
        self.assertFalse(p._fresh_ok(neg))
        p._schedule_entries('fresh_slow_state')['neg'] = dict(added_on=neg.added_on, count=1, until=self.clock.time() - 1)
        self.assertTrue(p._fresh_ok(neg))
        p._schedule_entries('fresh_slow_state')['neg'] = dict(added_on=neg.added_on, count=2, until=self.clock.time() - 1)
        self.assertTrue(p._fresh_ok(neg))
        p._schedule_entries('fresh_slow_state')['neg'] = dict(added_on=neg.added_on, count=3, until=self.clock.time() - 1)
        self.assertFalse(p._fresh_ok(neg))
        neg.added_on += 1
        self.assertTrue(p._fresh_ok(neg))

    def test_fresh_gate_boundaries_and_blockers(self):
        p = self.p
        for mode in ('tight', 'soft', 'normal'):
            self.assertFalse(p._fresh_gate(34.9, dict(mode=mode, floor_gb=20.0)))
            self.assertTrue(p._fresh_gate(35.0, dict(mode=mode, floor_gb=20.0)))
            self.assertFalse(p._fresh_gate(64.9, dict(mode=mode, floor_gb=50.0)))
            self.assertTrue(p._fresh_gate(65.0, dict(mode=mode, floor_gb=50.0)))

        p._emergency_low_disk = True
        self.assertFalse(p._fresh_gate(80.0, dict(mode='tight', floor_gb=20.0)))
        p._emergency_low_disk = False

        p._spool_thaw_slots = 2
        self.assertFalse(p._fresh_gate(80.0, dict(mode='tight', floor_gb=20.0)))
        p._spool_thaw_slots = None

        p._enable_spool_guard = True
        p._spool_frozen = True
        self.assertFalse(p._fresh_gate(80.0, dict(mode='tight', floor_gb=20.0)))
        p._spool_frozen = False
        p._enable_spool_guard = False

        self.assertFalse(p._fresh_gate(None, dict(mode='tight', floor_gb=20.0)))
        self.assertFalse(p._fresh_gate(math.nan, dict(mode='tight', floor_gb=20.0)))

    def test_zombie_sunk_classification_and_inventory_exclusion(self):
        p = self.p
        z = self.partial('z', 20 * GIB, 80 * GIB, time_active=7200)
        self.mark_slow(z, ema=0.1)
        self.assertTrue(p._zombie_sunk(z))

        # 剩余 <= 5G 不算僵尸（属于收尾）
        fin = self.partial('fin', 2 * GIB, 4 * GIB, time_active=7200)
        self.mark_slow(fin, ema=0.1)
        self.assertFalse(p._zombie_sunk(fin))

        # 进度 >= 40% 不算僵尸
        mid = self.partial('mid', 20 * GIB, 25 * GIB, time_active=7200)
        self.mark_slow(mid, ema=0.1)
        self.assertFalse(p._zombie_sunk(mid))

        # 速度 >= 1.0 MB/s 不算僵尸
        moving = self.partial('mov', 10 * GIB, 40 * GIB, time_active=7200)
        self.mark_slow(moving, ema=1.2)
        self.assertFalse(p._zombie_sunk(moving))

        # progress=None/0 不算僵尸
        bad = Obj(hash='bad', progress=None, added_on=z.added_on, size=100 * GIB, completed=0)
        self.assertFalse(p._zombie_sunk(bad))

        # _owned_paused_sunk_inventory：scan_snapshot=None 时 Z 类不计入 owned/count，但仍计入 all_bytes
        healthy = self.partial('h', 35 * GIB, 10 * GIB, time_active=3600)
        self.owned(z, healthy)
        owned_b, all_b, cnt = p._owned_paused_sunk_inventory([z, healthy])
        self.assertEqual((owned_b, all_b, cnt), (35 * GIB, 55 * GIB, 1))

        # 有 scan_snapshot 时保持原样（不额外查表）
        snap = p._build_scan_snapshot(self.clock.time() + 8)
        with patch.object(p, 'get_data', side_effect=AssertionError):
            owned_s, all_s, cnt_s = p._owned_paused_sunk_inventory([z, healthy], scan_snapshot=snap)
        self.assertEqual((owned_s, all_s, cnt_s), (55 * GIB, 55 * GIB, 2))


class MainRoundFreshFastTrackTests(V11217Case):
    def test_tight_block_new_admits_fresh_lane_respects_caps_and_blocks_stale_oversize_escaped(self):
        p = self.p
        p._min_disk_space_threshold = 20
        # 2 个健康沉没半成品（各 20G 已占、剩 4G）触发 tight + block_new=True
        s1 = self.partial('s1', 20 * GIB, 4 * GIB, time_active=3600)
        s2 = self.partial('s2', 20 * GIB, 4 * GIB, time_active=3600)
        self.owned(s1, s2)
        p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
        p._schedule_entries('speed_ema_meta')['s2'] = self.entry(s2, ema=3.0)

        # 4 个鲜活未探测新种（1h 内，<=15G，num_complete=0），按时间越新越优先，上限 3 个
        f1 = self.fresh_new('f1', 8, age_hours=0.5)
        f2 = self.fresh_new('f2', 8, age_hours=1.0)
        f3 = self.fresh_new('f3', 8, age_hours=1.5)
        f4 = self.fresh_new('f4', 8, age_hours=2.0)
        stale = self.fresh_new('stale', 2, age_hours=25.0)
        oversize = self.fresh_new('over16', 16, age_hours=0.2)
        esc = self.fresh_new('esc', 2, age_hours=0.1)
        self.escaped(esc, paused=True)

        # free=48G -> floor=20 -> tight_free=50 -> tight! headroom=28G >= 15G -> fresh_gate=True
        # free < 50G -> share=0.50 -> lane_limit = min(40G, 28*0.5=14G) -> 8G 只能放 1 个（f1）；再换 free=77G 测试上限 3
        self.set_free_gb(48)
        self.schedule()
        dr = p._metrics['admission']['disk_recovery']
        self.assertEqual(dr['mode'], 'tight')
        self.assertTrue(dr['block_new'])
        self.assertEqual(f1.state, 'downloading')
        self.assertEqual(f2.state, 'stoppedDL')
        self.assertEqual(stale.state, 'stoppedDL')
        self.assertEqual(oversize.state, 'stoppedDL')
        self.assertEqual(esc.state, 'stoppedDL')
        self.assertEqual(p._metrics['admission']['fresh']['lane'], 1)
        self.assertEqual(p._metrics['admission']['fresh_starts'], 1)

        # 高沉没 tight（free=77G < 120G，share=0.65，admit=57G，lane_limit=min(40,37.05)=37.05G）：恰好放 3 个（f1/f2/f3），f4 拒
        self.setUp()
        p = self.p
        p._min_disk_space_threshold = 20
        big = self.partial('big', 105 * GIB, 200 * GIB, time_active=3600)
        s1 = self.partial('s1', 20 * GIB, 4 * GIB, time_active=3600)
        self.owned(big, s1)
        p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
        f1 = self.fresh_new('f1', 10, age_hours=0.5)
        f2 = self.fresh_new('f2', 10, age_hours=1.0)
        f3 = self.fresh_new('f3', 10, age_hours=1.5)
        f4 = self.fresh_new('f4', 10, age_hours=2.0)
        stale = self.fresh_new('stale', 2, age_hours=25.0)
        esc = self.fresh_new('esc', 2, age_hours=0.1)
        self.escaped(esc, paused=True)
        self.set_free_gb(77)
        self.schedule()
        self.assertEqual(p._metrics['admission']['disk_recovery']['mode'], 'tight')
        self.assertTrue(p._metrics['admission']['disk_recovery']['block_new'])
        self.assertEqual([t.state for t in (f1, f2, f3, f4)], ['downloading', 'downloading', 'downloading', 'stoppedDL'])
        self.assertEqual(stale.state, 'stoppedDL')
        self.assertEqual(esc.state, 'stoppedDL')
        self.assertEqual(p._metrics['admission']['fresh']['lane'], 3)
        self.assertEqual(p._metrics['admission']['fresh_starts'], 3)

    def test_fresh_lane_byte_cap_at_least_one_and_margin_boundary(self):
        # 1) free = floor + 14.9 (34.9G) -> fresh_gate=False，新种被 tight 拦截
        self.p._min_disk_space_threshold = 20
        s1 = self.partial('s1', 35 * GIB, 4 * GIB, time_active=3600)
        self.owned(s1)
        self.p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
        f1 = self.fresh_new('f1', 8, age_hours=0.5)
        self.set_free_gb(34.9)
        self.schedule()
        self.assertFalse(self.p._metrics['admission']['fresh']['gate'])
        self.assertEqual(f1.state, 'stoppedDL')

        # 2) free = floor + 15.0 (35.0G) -> admit=15G, share=0.50 -> lane_limit=7.5G < 10G，但保底“至少放 1 个”（<=admit_cap 且 <=15G）
        self.setUp()
        self.p._min_disk_space_threshold = 20
        s1 = self.partial('s1', 35 * GIB, 4 * GIB, time_active=3600)
        self.owned(s1)
        self.p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
        f1 = self.fresh_new('f1', 10, age_hours=0.5)
        f2 = self.fresh_new('f2', 10, age_hours=1.0)
        self.set_free_gb(35.0)
        self.schedule()
        self.assertTrue(self.p._metrics['admission']['fresh']['gate'])
        self.assertEqual(self.p._metrics['admission']['fresh']['lane'], 1)
        self.assertEqual(f1.state, 'downloading')
        self.assertEqual(f2.state, 'stoppedDL')

        # 3) 40G 总上限封顶（free=115G high_sunk tight，share=0.75 -> 95*0.75=71.25G 被 40G 封顶，3 个 15G 只能选 2 个=30G）
        self.setUp()
        self.p._min_disk_space_threshold = 20
        big = self.partial('big', 105 * GIB, 200 * GIB, time_active=3600)
        s1 = self.partial('s1', 20 * GIB, 4 * GIB, time_active=3600)
        self.owned(big, s1)
        self.p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
        f1 = self.fresh_new('f1', 15, age_hours=0.5)
        f2 = self.fresh_new('f2', 15, age_hours=1.0)
        f3 = self.fresh_new('f3', 15, age_hours=1.5)
        self.set_free_gb(115)
        self.schedule()
        self.assertEqual(self.p._metrics['admission']['fresh']['lane'], 2)
        self.assertEqual([t.state for t in (f1, f2, f3)], ['downloading', 'downloading', 'stoppedDL'])

    def test_fast_running_fresh_kept_in_tight_and_slow_fresh_yields_after_probation(self):
        # 1) 在跑高速新种（>=2MB/s）在 tight 下强制保留，不被沉没种挤停
        self.p._min_disk_space_threshold = 20
        s1 = self.partial('s1', 35 * GIB, 10 * GIB, time_active=3600)
        self.owned(s1)
        self.p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=2.0)
        fast_fresh = self.fresh_new(
            'ff', 10, age_hours=1.0, state='downloading', dlspeed=int(4 * MIB), time_active=300)
        self.set_free_gb(35)  # budget=15G，不够同时跑 s1(10G) + ff(10G)，ff 在 fresh_keep 中必须保留
        self.schedule()
        self.assertEqual(fast_fresh.state, 'downloading')
        self.assertEqual(s1.state, 'stoppedDL')
        self.assertEqual(self.p._metrics['admission']['fresh']['keep'], 1)

        # 2) 在跑新种跑满 900s 仍 <0.5MB/s 且进度 <0.6：进入本轮局部 slow + 写 fresh_slow_state（不污染 slow_backlog_state），被快种挤停
        self.setUp()
        self.p._min_disk_space_threshold = 20
        slow_fresh = self.partial(
            'sf', 1 * GIB, 9 * GIB, state='downloading', dlspeed=int(0.2 * MIB),
            time_active=900, added_on=self.clock.time() - 3600)
        fast_other = self.fresh_new('fo', 8, age_hours=0.5)
        self.p._schedule_entries('probe_speed_meta')['fo'] = self.entry(fast_other, speed=15.0)
        self.set_free_gb(35)  # budget=15G，sf(9G) 与 fo(8G) 互斥；sf 触发 probation 进 slow -> 让位给 fo
        self.schedule()
        self.assertEqual(slow_fresh.state, 'stoppedDL')
        self.assertEqual(fast_other.state, 'downloading')
        self.assertEqual(self.p._metrics['admission']['fresh']['slow'], 1)
        st = self.p.data['fresh_slow_state']['qb']['sf']
        self.assertEqual(st['count'], 1)
        self.assertAlmostEqual(st['until'] - self.clock.time(), 7200, delta=5)
        self.assertFalse(self.p.data.get('slow_backlog_state', {}).get('qb', {}).get('sf', {}).get('confirmed_slow'))
        self.assertFalse(self.p._fresh_ok(slow_fresh))

        # 离开 qB 后 _prune_downloader_state 清理 fresh_slow_state
        self.torrents.pop('sf')
        self.p._prune_downloader_state('qb', self.snapshot())
        self.assertNotIn('sf', self.p.data['fresh_slow_state']['qb'])

    def test_drain_select_priority_order_recovery_and_normal_anti_inversion(self):
        p = self.p
        p._fair_round = 1
        items = [
            ('fin', 4 * GIB, 5.0),
            ('sunk_hot', 6 * GIB, 8.0),
            ('fresh1', 6 * GIB, 4.0),
            ('sunk_norm', 6 * GIB, 3.0),
            ('slow_norm', 6 * GIB, 1.0),
            ('slow_zom', 6 * GIB, 0.5),
            ('stale_new', 6 * GIB, 9.0),
        ]
        # 逐级验证 recovery tight 严格顺序：fin > sunk_hot > fresh1 > sunk_norm > slow_norm > slow_zom
        for budget_gib, expected in (
            (4, {'fin'}),
            (10, {'fin', 'sunk_hot'}),
            (16, {'fin', 'sunk_hot', 'fresh1'}),
            (22, {'fin', 'sunk_hot', 'fresh1', 'sunk_norm'}),
            (28, {'fin', 'sunk_hot', 'fresh1', 'sunk_norm', 'slow_norm'}),
        ):
            plan = p._drain_select(
                items, budget_gib * GIB, set(), {'slow_norm', 'slow_zom'}, set(), {}, {}, [],
                {'fresh1', 'stale_new'}, set(),
                hot={'sunk_hot'}, sunk={'fin', 'sunk_hot', 'sunk_norm', 'slow_norm', 'slow_zom'},
                active_slow={'slow_norm', 'slow_zom'}, recovery_mode='tight', block_new=True,
                recovery_new_hashes={'stale_new'},
                fresh_lane={'fresh1'}, finisher={'fin'}, zombie={'slow_zom'},
            )
            self.assertEqual(plan['chosen'], expected, f'budget={budget_gib}')
            self.assertNotIn('stale_new', plan['chosen'])

        # normal + backlog 防倒挂：finisher（即便 confirmed_slow）最先，fresh_lane 压过带高 wait_credit 的 stale ordinary，非僵尸慢压过僵尸慢
        items_norm = [
            ('fin_slow', 4 * GIB, 2.5),
            ('fresh1', 6 * GIB, 4.0),
            ('stale_hi', 6 * GIB, 7.0),
            ('slow_norm', 6 * GIB, 1.0),
            ('slow_zom', 6 * GIB, 0.9),
        ]
        plan_norm = p._drain_select(
            items_norm, 10 * GIB, set(), {'fin_slow', 'slow_norm', 'slow_zom'}, set(), {}, {}, [],
            {'fresh1', 'stale_hi'}, set(),
            recovery_mode='normal', block_new=False,
            fresh_lane={'fresh1'}, finisher={'fin_slow'}, zombie={'slow_zom'},
        )
        self.assertEqual(plan_norm['chosen'], {'fin_slow', 'fresh1'})

        # slow 软配额下非僵尸慢先于僵尸慢（budget=10G 只能放 1 个 6G，slow_norm 虽分更低但优先于 slow_zom）
        plan_slow = p._drain_select(
            [('slow_norm', 6 * GIB, 0.8), ('slow_zom', 6 * GIB, 1.2)],
            10 * GIB, set(), {'slow_norm', 'slow_zom'}, set(), {}, {}, [], set(), set(),
            recovery_mode='normal', block_new=False, zombie={'slow_zom'},
        )
        self.assertEqual(plan_slow['chosen'], {'slow_norm'})

    def test_normal_backlog_window_admits_5_to_15g_fresh_ahead_of_small_stale(self):
        p = self.p
        p._min_disk_space_threshold = 20
        # 20 个 <=5G 陈旧种（>24h） + 3 个 8G 鲜活新种（<2h）
        for i in range(20):
            self.fresh_new(f'old{i:02}', 2, age_hours=30 + i)
        f1 = self.fresh_new('f1', 8, age_hours=0.5)
        f2 = self.fresh_new('f2', 12, age_hours=1.0)
        f3 = self.fresh_new('f3', 15, age_hours=1.5)
        ordered = p._backlog_order(self.snapshot(), 50 * GIB, 15, {})
        top5 = [t.hash for t in ordered[:5]]
        for key in (f1.hash, f2.hash, f3.hash):
            self.assertIn(key, top5)

    def test_tight_fresh_only_lightweight_probe_and_no_fresh_skips_disk_recovery(self):
        p = self.p
        p._min_disk_space_threshold = 20
        s1 = self.partial('s1', 35 * GIB, 4 * GIB, time_active=3600)
        self.owned(s1)
        p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
        # 填满 3 个快车道新种后，再给 2 个剩余鲜活新种 + 1 个 escaped 鲜活新种 + 35 个陈旧新种（保持 backlog_drain=True）
        for i in range(5):
            self.fresh_new(f'f{i}', 2, age_hours=0.5 + i * 0.1)
        esc_p = self.fresh_new('esc_p', 2, age_hours=0.1)
        self.escaped(esc_p, paused=True)
        for i in range(35):
            self.fresh_new(f'stale{i:02}', 2, age_hours=30 + i)
        self.mock_tracker(3)
        self.set_free_gb(45)  # tight (45 < 50), free >= 35 -> fresh_gate=True
        self.schedule()
        self.assertEqual(p._metrics['probe']['started'], 2)
        probed_set = set(p.data.get('probe_paused', {}).get('qb', {}))
        self.assertEqual(probed_set, {'f3', 'f4'})
        self.assertNotIn('esc_p', probed_set)

        # 无鲜活可试速新种时，回退 skip_reason='disk_recovery'
        self.setUp()
        p = self.p
        p._min_disk_space_threshold = 20
        s1 = self.partial('s1', 35 * GIB, 4 * GIB, time_active=3600)
        self.owned(s1)
        p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
        for i in range(36):
            self.fresh_new(f'stale{i:02}', 2, age_hours=30 + i)
        self.set_free_gb(45)
        self.schedule()
        self.assertEqual(p._metrics['probe']['skip_reason'], 'disk_recovery')

    def test_non_backlog_normal_and_recovery_group_ordering(self):
        p = self.p
        p._min_disk_space_threshold = 20
        p.data['backlog_drain_state'] = {'qb': False}
        fin = self.partial('fin', 10 * GIB, 2 * GIB, time_active=3600)
        zom = self.partial('zom', 10 * GIB, 30 * GIB, time_active=7200)
        self.owned(fin, zom)
        self.mark_slow(zom, ema=0.1)
        p._schedule_entries('speed_ema_meta')['fin'] = self.entry(fin, ema=2.0)
        f1 = self.fresh_new('f1', 8, age_hours=0.5)
        stale = self.fresh_new('stale', 8, age_hours=30)
        self.set_free_gb(35)  # budget=15G, owned_sunk=10G(zom 排除) -> normal! fin(2G)+f1(8G)=10G 优先于 stale(8G) 和 zom
        self.schedule()
        self.assertEqual(fin.state, 'downloading')
        self.assertEqual(f1.state, 'downloading')
        self.assertEqual(stale.state, 'stoppedDL')
        self.assertEqual(zom.state, 'stoppedDL')


class QuickRefillFreshAndFinisherTests(V11217Case):
    def test_quick_refill_tight_runs_fresh_stage_before_zombie_and_caps_at_one(self):
        p = self.p
        p._min_disk_space_threshold = 20
        # 1 个健康大沉没（撑起 tight + active_sunk=1 -> block_new=True），1 个僵尸 tier1，2 个鲜活 7G，1 个陈旧，1 个 escaped 鲜活
        active_sunk = self.partial('run_s', 10 * GIB, 4 * GIB, state='downloading', dlspeed=int(2 * MIB), time_active=3600)
        big = self.partial('big', 35 * GIB, 80 * GIB, time_active=3600)
        zom = self.partial('zom', 5 * GIB, 20 * GIB, time_active=7200)
        self.owned(big, zom)
        self.mark_slow(zom, ema=0.1)
        f1 = self.fresh_new('f1', 7, age_hours=0.5)
        f2 = self.fresh_new('f2', 7, age_hours=1.0)
        stale = self.fresh_new('stale', 2, age_hours=30.0)
        esc = self.fresh_new('esc', 2, age_hours=0.1)
        self.escaped(esc, paused=True)

        # free=38G -> budget=18G（但注意 7G 在 budget<10G 时也能通过 fresh_size_ok），先测 budget=8G（free=38-running 4G... 用 free=35G, active_sunk left=7G -> budget=8G）
        active_sunk.amount_left = 7 * GIB
        self.files['run_s'][0].progress = 10 / 17
        self.files['run_s'][0].size = 17 * GIB
        active_sunk.size = 17 * GIB
        stats = self.quick(35)  # floor=20 -> free=35 >= 35 -> fresh_gate=True, budget=8G
        self.assertEqual(stats['disk_recovery']['mode'], 'tight')
        self.assertTrue(stats['disk_recovery']['block_new'])
        self.assertEqual(stats['quick_fresh_started'], 1)
        self.assertEqual(f1.state, 'downloading')
        self.assertEqual(f2.state, 'stoppedDL')
        self.assertEqual(stale.state, 'stoppedDL')
        self.assertEqual(esc.state, 'stoppedDL')
        self.assertEqual(zom.state, 'stoppedDL')

    def test_quick_paused_candidates_prioritizes_small_remaining_finishers(self):
        p = self.p
        p._min_disk_space_threshold = 20
        big_left = self.partial('big30', 30 * GIB, 30 * GIB, time_active=3600)
        fin_4g = self.partial('fin4', 10 * GIB, 4 * GIB, time_active=3600)
        fin_04g = self.partial('fin04', int(0.6 * GIB), int(0.4 * GIB), time_active=3600)
        fin_01g = self.partial('fin01', int(0.3 * GIB), int(0.1 * GIB), time_active=3600)
        self.owned(big_left, fin_4g, fin_04g, fin_01g)
        p._schedule_entries('speed_ema_meta')['big30'] = self.entry(big_left, ema=5.0, active_ema=5.0)
        p._schedule_entries('speed_ema_meta')['fin4'] = self.entry(fin_4g, ema=1.0, active_ema=1.0)
        p._schedule_entries('speed_ema_meta')['fin04'] = self.entry(fin_04g, ema=0.5, active_ema=0.5)
        # 哪怕是 confirmed_slow，进度 >= 0.70 且剩 0.1G 也能晋升 tier 0 排第一
        self.mark_slow(fin_01g, ema=0.1)

        ranked = p._quick_paused_candidates(self.snapshot(), {}, set(), {}, recovery=True)
        self.assertEqual([(tier, t.hash) for tier, t in ranked],
                         [(0, 'fin01'), (0, 'fin04'), (0, 'fin4'), (0, 'big30')])

    def test_build_refill_candidates_normal_mode_prefers_fresh_5_to_15g_over_stale_small(self):
        p = self.p
        stale = self.fresh_new('stale_s', 2, age_hours=30.0)
        fresh_big = self.fresh_new('fresh_8g', 8, age_hours=0.5)
        # 即使当前速度 >= 20MB/s 且 budget < 10G，fresh_8g 仍排在 stale_s 之前
        cands = p._build_refill_candidates(self.snapshot(), 9 * GIB, set(), speed=30 * MIB)
        self.assertEqual([t.hash for t in cands], [fresh_big.hash, stale.hash])


class SafetyAndMetricsInvariantsTests(V11217Case):
    def test_metrics_containers_safe_and_zero_deletions_with_fresh_fast_track_on(self):
        containers = (
            ('none', lambda: None),
            ('empty_dict', lambda: {}),
            ('counter', lambda: Counter()),
            ('plain_dicts', lambda: dict(admission={}, probe={}, rejected={})),
        )
        for label, factory in containers:
            with self.subTest(container=label):
                self.setUp()
                self.p._min_disk_space_threshold = 20
                self.p._metrics = factory()
                zom = self.partial('zom', 20 * GIB, 80 * GIB, time_active=7200)
                s1 = self.partial('s1', 35 * GIB, 4 * GIB, time_active=3600)
                self.owned(zom, s1)
                self.mark_slow(zom, ema=0.1)
                self.p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
                self.fresh_new('f1', 5, age_hours=0.5)
                self.fresh_new('f2', 5, age_hours=1.0)
                self.set_free_gb(45)
                self.mock_tracker(3)
                self.p._manage_download_threshold(self.downloader, self.snapshot(), 'qb')
                self.qbc.torrents_delete.assert_not_called()
