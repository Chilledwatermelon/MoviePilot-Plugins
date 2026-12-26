"""v1.12.18：新种快车道份额闭环、normal 积压优先级、20–40G 新 4K 季包放行、僵尸口径统一、慢新种真早停与 all_moved 退避测试。"""

from test_qboptimizerplus_v1121 import GIB
from test_qboptimizerplus_v11217 import MIB, V11217Case


class V11218FreshFastTrackRefinementTests(V11217Case):
    def test_normal_backlog_fresh_lane_beats_long_wait_and_slow_fair_rotation(self):
        p = self.p
        p._fair_round = 0  # 命中 SLOW_FAIR_INTERVAL 慢速轮转轮
        items = [
            ('fin', 2 * GIB, 2.0),
            ('hot1', 4 * GIB, 8.0),
            ('fresh1', 6 * GIB, 4.0),
            ('old_wait', 6 * GIB, 7.0),
            ('slow_rot', 6 * GIB, 1.0),
        ]
        wait_credit = {'slow_rot': {'credit': 6.0, 'ts': self.clock.time()}}
        # 预算 12G：fin(2G) + hot1(4G) + fresh1(6G) 占满，24h 老种(long_wait) 与慢速轮转均排在 fresh_lane 之后
        plan = p._drain_select(
            items, 12 * GIB, set(), {'slow_rot'}, set(), wait_credit, {}, [],
            {'fresh1', 'old_wait'}, {'slow_rot'},
            hot={'hot1'}, long_wait=['old_wait'],
            recovery_mode='normal', block_new=False,
            fresh_lane={'fresh1'}, finisher={'fin'},
        )
        self.assertEqual(plan['chosen'], {'fin', 'hot1', 'fresh1'})
        self.assertNotIn('old_wait', plan['chosen'])
        self.assertNotIn('slow_rot', plan['chosen'])

        # 开关关闭（fresh_lane/finisher 为空）时完全维持原有顺序（old_wait 优先）
        plan_legacy = p._drain_select(
            [('fresh1', 6 * GIB, 4.0), ('old_wait', 6 * GIB, 2.0)],
            6 * GIB, set(), set(), set(), {}, {}, [],
            {'fresh1', 'old_wait'}, set(),
            long_wait=['old_wait'], recovery_mode='normal', block_new=False,
        )
        self.assertEqual(plan_legacy['chosen'], {'old_wait'})

    def test_fresh_lane_deducts_running_fresh_and_caps_fresh_keep_protecting_small_finishers(self):
        p = self.p
        p._min_disk_space_threshold = 20
        # 1) 已在跑 2 个高速新种（各 14G=28G），free=80G -> admit=60G, share=0.75 -> lane_limit=40G
        #    剩余快车道额度 = 40 - 28 = 12G，只能再进 1 个 10G（f_new1），不能把 10G+10G 都放进 fresh_lane
        r1 = self.fresh_new('rf1', 14, age_hours=0.5, state='downloading', dlspeed=int(5 * MIB), time_active=200)
        r2 = self.fresh_new('rf2', 14, age_hours=0.6, state='downloading', dlspeed=int(4 * MIB), time_active=200)
        f_new1 = self.fresh_new('fn1', 10, age_hours=0.2)
        f_new2 = self.fresh_new('fn2', 10, age_hours=0.3)
        # 放一个 35G 健康沉没 + 105G 大沉没让 tight 拦住非 fresh_lane 新种，验证 fresh_lane 精确扣除了 28G 已在跑新种
        s1 = self.partial('s1', 35 * GIB, 12 * GIB, time_active=3600)
        big = self.partial('big', 105 * GIB, 200 * GIB, time_active=3600)
        self.owned(s1, big)
        p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
        self.set_free_gb(80)  # high_sunk + free=80 < 120 -> tight! admit=60G, share=0.75 -> lane_limit=40G
        self.schedule()
        self.assertEqual(p._metrics['admission']['disk_recovery']['mode'], 'tight')
        self.assertEqual(p._metrics['admission']['fresh']['keep'], 2)
        self.assertEqual(p._metrics['admission']['fresh']['lane'], 1)
        self.assertEqual([t.state for t in (r1, r2, f_new1, f_new2)],
                         ['downloading', 'downloading', 'downloading', 'stoppedDL'])

        # 2) 已在跑新种已占满 lane_limit 时，不触发“至少放 1 个”兜底继续叠加新种
        self.setUp()
        p = self.p
        p._min_disk_space_threshold = 20
        big = self.partial('big', 105 * GIB, 200 * GIB, time_active=3600)
        s1 = self.partial('s1', 20 * GIB, 4 * GIB, time_active=3600)
        self.owned(big, s1)
        p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
        # free=50 -> admit=30G, share=0.65 -> lane_limit=19.5G; 在跑新种占 20G >= lane_limit -> fresh_lane 应为 0
        rf_full = self.fresh_new('rf_full', 20, age_hours=0.5, state='downloading', dlspeed=int(5 * MIB), time_active=200)
        fn_extra = self.fresh_new('fn_extra', 5, age_hours=0.2)
        self.set_free_gb(50)
        self.schedule()
        self.assertEqual(rf_full.state, 'downloading')
        self.assertEqual(p._metrics['admission']['fresh']['lane'], 0)
        self.assertEqual(fn_extra.state, 'stoppedDL')

        # 3) fresh_keep 受 <=5G 收尾半成品预留保护，不会把只剩 4G 的收尾种挤停
        self.setUp()
        p = self.p
        p._min_disk_space_threshold = 20
        fin = self.partial('fin4', 20 * GIB, 4 * GIB, time_active=3600)
        self.owned(fin)
        p._schedule_entries('speed_ema_meta')['fin4'] = self.entry(fin, ema=2.0)
        # free=32G -> budget=12G；fin 需 4G，rf1(10G) 与 fin(4G) 互斥，rf1 不得在 forced 里挤掉 <=5G 收尾种
        rf1 = self.fresh_new('rf1', 10, age_hours=0.5, state='downloading', dlspeed=int(6 * MIB), time_active=200)
        self.set_free_gb(32)
        self.schedule()
        self.assertEqual(fin.state, 'downloading')
        self.assertEqual(rf1.state, 'stoppedDL')

    def test_fresh_lane_and_backlog_window_admit_20_to_40g_4k_season_pack(self):
        p = self.p
        p._min_disk_space_threshold = 20
        # 1) _backlog_order 让 28G 新 4K 季包在 budget 充足时排在 <=5G 陈旧种前面
        for i in range(18):
            self.fresh_new(f'old{i:02}', 2, age_hours=30 + i)
        pack28 = self.fresh_new('pack28', 28, age_hours=0.5)
        ordered = p._backlog_order(self.snapshot(), 60 * GIB, 15, {})
        self.assertIn(pack28.hash, [t.hash for t in ordered[:5]])

        # 2) 主轮 tight 下，lane_limit=40G 时放行 28G 新 4K 季包，仍拦 45G 超上限大包
        self.setUp()
        p = self.p
        p._min_disk_space_threshold = 20
        big = self.partial('big', 105 * GIB, 200 * GIB, time_active=3600)
        s1 = self.partial('s1', 20 * GIB, 4 * GIB, time_active=3600)
        self.owned(big, s1)
        p._schedule_entries('speed_ema_meta')['s1'] = self.entry(s1, ema=3.0)
        pack28 = self.fresh_new('pack28', 28, age_hours=0.5)
        pack45 = self.fresh_new('pack45', 45, age_hours=0.2)
        self.set_free_gb(115)  # high_sunk tight, admit=95G, share=0.75 -> lane_limit=40G
        self.schedule()
        self.assertEqual(pack28.state, 'downloading')
        self.assertEqual(pack45.state, 'stoppedDL')
        self.assertEqual(p._metrics['admission']['fresh']['lane'], 1)
        self.assertEqual(p._metrics['admission']['fresh_starts'], 1)

    def test_zombie_classification_unified_across_main_inventory_and_quick_refill(self):
        p = self.p
        p._min_disk_space_threshold = 20
        # 低进度（20%，剩 20G）但 active_ema=1.5 >= 1.0（虽有旧 confirmed_slow 标记但已提速）：三处均不算僵尸
        moving = self.partial('mov', 5 * GIB, 20 * GIB, time_active=7200)
        self.owned(moving)
        self.mark_slow(moving, ema=1.5)
        self.assertFalse(p._zombie_sunk(moving))
        # 主轮 scoring 也不应把 moving 计入 zombies
        self.set_free_gb(60)
        self.schedule()
        self.assertEqual(p._metrics['admission']['fresh']['zombies'], 0)

        # 快补位：低进度（20%）但 active_ema=1.5（非僵尸）应排在 fresh 之前；真僵尸（confirmed_slow + ema=0.1）排在 fresh 之后
        self.setUp()
        p = self.p
        p._min_disk_space_threshold = 20
        active_sunk = self.partial('run_s', 10 * GIB, 10 * GIB, state='downloading', dlspeed=int(2 * MIB), time_active=3600)
        big = self.partial('big', 35 * GIB, 80 * GIB, time_active=3600)
        mov_low = self.partial('mov_low', 4 * GIB, 12 * GIB, time_active=7200)  # 25% < 40%，但 ema=1.5 -> 非僵尸！
        self.owned(big, mov_low)
        self.mark_slow(mov_low, ema=1.5)
        f1 = self.fresh_new('f1', 7, age_hours=0.5)
        # free=45 -> budget = 45 - 20 - 10 = 15G（够放 mov_low 12G，不够同时放 f1 7G）
        stats = self.quick(45)
        self.assertEqual(mov_low.state, 'downloading')
        self.assertEqual(f1.state, 'stoppedDL')
        self.assertEqual(stats.get('quick_fresh_started', 0), 0)

    def test_slow_fresh_truly_pauses_with_roomy_budget_and_gets_two_full_retries(self):
        p = self.p
        p._min_disk_space_threshold = 20
        p.data['backlog_drain_state'] = {'qb': False}
        # 1) 预算极宽裕（free=120G，无竞争、非积压）时，跑满 900s 几乎不动（<0.1MB/s）的新种也必须真正暂停进 2h 冷却
        sf = self.partial(
            'sf', 1 * GIB, 9 * GIB, state='downloading', dlspeed=int(0.05 * MIB),
            time_active=900, added_on=self.clock.time() - 3600)
        self.set_free_gb(120)
        self.schedule()
        self.assertEqual(sf.state, 'stoppedDL')
        self.assertEqual(p._metrics['admission']['fresh']['slow'], 1)
        st = p.data['fresh_slow_state']['qb']['sf']
        self.assertEqual(st['count'], 1)
        self.assertFalse(p._fresh_ok(sf))

        # 冷却期内，快补位也不会把它提前拉起
        self.assertEqual(p._quick_paused_candidates(self.snapshot(), {}, set(), {}, recovery=True), [])

        # 2) 冷却 2h 结束后（count=1 <= 2）恢复进行第 1 次重试；恢复后跑满 5 分钟（<900s）虽累计 time_active>=900s，受 retry_grace 保护不立刻再判慢
        self.clock.sleep(7201)
        self.assertTrue(p._fresh_ok(sf))
        sf.state = 'downloading'
        sf.dlspeed = int(0.05 * MIB)
        p.data.setdefault('threshold_switch', {})['sf'] = {'ts': self.clock.time(), 'action': 'resume'}
        self.clock.sleep(300)
        sf.time_active = 1200
        self.schedule()
        self.assertEqual(sf.state, 'downloading')
        self.assertEqual(p.data['fresh_slow_state']['qb']['sf']['count'], 1)

        # 3) 重试第 1 次跑满 15 分钟仍慢 -> 再次真暂停（count=2）；再过 2h 仍允许第 2 次重试
        self.clock.sleep(601)  # 距 resume 901s >= 900s
        sf.time_active = 1801
        self.schedule()
        self.assertEqual(sf.state, 'stoppedDL')
        self.assertEqual(p.data['fresh_slow_state']['qb']['sf']['count'], 2)
        self.clock.sleep(7201)
        self.assertTrue(p._fresh_ok(sf))

        # 4) 重试第 2 次跑满 15 分钟仍慢 -> 暂停（count=3 > 2）；冷却结束后永久退出新种资格
        sf.state = 'downloading'
        sf.dlspeed = int(0.05 * MIB)
        p.data['threshold_switch']['sf'] = {'ts': self.clock.time(), 'action': 'resume'}
        self.clock.sleep(901)
        sf.time_active = 2702
        self.schedule()
        self.assertEqual(sf.state, 'stoppedDL')
        self.assertEqual(p.data['fresh_slow_state']['qb']['sf']['count'], 3)
        self.clock.sleep(7201)
        self.assertFalse(p._fresh_ok(sf))

    def test_all_moved_deferred_paused_torrent_skipped_until_backoff_expires(self):
        p = self.p
        p._min_disk_space_threshold = 20
        moved_fin = self.partial('mfin', 1 * GIB, int(0.05 * GIB), time_active=3600)
        self.owned(moved_fin)
        p._defer_new(moved_fin, 'all_moved')
        p._flush_backoff()
        p._metrics['rejected'].clear()
        self.set_free_gb(80)
        self.schedule()
        # 退避期内主轮直接跳过，不白占恢复 attempts，且保留 threshold_paused 归属
        self.assertEqual(moved_fin.state, 'stoppedDL')
        self.assertIn('mfin', p.data['threshold_paused'])
        self.assertEqual(p._metrics['admission']['attempts'], 0)
        self.assertEqual(p._metrics['rejected'].get('all_moved', 0), 0)

        # 退避过期后重新参与主轮调度
        self.clock.sleep(4000)
        self.schedule()
        self.assertEqual(moved_fin.state, 'downloading')
