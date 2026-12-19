import asyncio
import fcntl
import hashlib
import os
import json
import logging
import math
import posixpath
import re
import stat
import tempfile
import threading
import time
import unicodedata
from collections import Counter, defaultdict, deque
from collections.abc import Mapping, Set
from contextlib import contextmanager
from copy import copy
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace
from typing import List, Tuple, Dict, Any, Optional
from urllib.parse import urlparse

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.chain.download import DownloadChain
from app.chain.media import MediaChain
from app.chain.search import SearchChain
from app.core.config import settings
from app.core.context import MediaInfo, TorrentInfo, Context
from app.core.event import eventmanager, Event
from app.core.metainfo import MetaInfo
from app.helper.downloader import DownloaderHelper
from app.db.site_oper import SiteOper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import NotificationType, ServiceInfo
from app.schemas.message import Notification
from app.schemas.types import EventType, MediaType
from app.utils.string import StringUtils


# 所有下载器和插件实例共用一个搜索槽，超时后由实际结束的工作线程释放。
_SEARCH_LOCK = threading.Lock()
_TRACKER_RPC_SEM = threading.BoundedSemaphore(2)
_UNSET = object()


class _PathIndex(Set):
    """按目录层级查询占用。每个祖先分别计数，排除自身仍能看到共享路径的其他任务。"""

    def __init__(self, paths=()):
        self.owners = defaultdict(set)
        self.descendants = defaultdict(Counter)
        self.update(paths)

    def __contains__(self, path):
        return path in self.owners

    def __iter__(self):
        return iter(self.owners)

    def __len__(self):
        return len(self.owners)

    @staticmethod
    def _parents(path):
        parent = os.path.dirname(path)
        while parent and parent != path:
            yield parent
            path, parent = parent, os.path.dirname(parent)

    def update(self, paths, owner=None):
        for path in paths:
            if owner in self.owners[path]:
                continue
            self.owners[path].add(owner)
            for parent in self._parents(path):
                self.descendants[parent][owner] += 1

    def conflicts(self, paths, exclude_hash=None):
        def occupied(owners):
            return bool(owners) and (exclude_hash is None or len(owners) > 1 or exclude_hash not in owners)

        for path in paths:
            if occupied(self.owners.get(path)) or occupied(self.descendants.get(path)):
                return True
            if any(occupied(self.owners.get(parent)) for parent in self._parents(path)):
                return True
        return False

    def conflict_owners(self, paths, exclude_hash=None):
        """只在需核实冲突归属时展开集合，保留匿名占用 None。"""
        owners = set()
        for path in paths:
            owners.update(self.owners.get(path, ()))
            owners.update(self.descendants.get(path, ()))
            for parent in self._parents(path):
                owners.update(self.owners.get(parent, ()))
        if exclude_hash is not None:
            owners.discard(exclude_hash)
        return owners


class QbOptimizerPlus(_PluginBase):
    # 插件名称
    plugin_name = "QB种子优化Plus"
    # 插件描述
    plugin_desc = "基于 leG09 的QB种子优化改进：做种数复核防误删、排除过滤、精确重新下载。清理进行中无人做种任务、清理预计下载时长超过N小时且已下载N小时的慢速任务、智能综合评分优先级（下载速度+做种数+进度）、下载阈值控制（当下载中种子总大小超过阈值时优先暂停低速低进度种子，确保磁盘空间不超阈值）"
    # 插件图标
    plugin_icon = "Qbittorrent_A.png"
    # 插件版本
    plugin_version = "1.12.29"
    MIN_DISK_FLOOR_GB = 20.0
    DEFAULT_MIN_DISK_SPACE_THRESHOLD = 50.0
    ACTIVE_DOWNLOAD_STATES = frozenset({'downloading', 'stalleddl', 'queueddl', 'forceddl'})
    THRESHOLD_PAUSE_PENDING_TTL = 1800
    SEARCH_TIMEOUT_BACKOFF_SECONDS = (900, 1800, 3600, 10800)
    DISKLESS_AUDIT_SCHEMA_VERSION = 2
    REPLACEMENT_SEARCH_ROUND_BUDGET_SECONDS = 45
    MAX_REPLACEMENT_SEARCHES_PER_ROUND = 2
    SEARCH_CALL_TIMEOUT = 30.0
    ZOMBIE_SEARCH_ROUND_BUDGET_SECONDS = 90
    ZOMBIE_PAGE_DELAY_SECONDS = 1.0
    ZOMBIE_PAGE_MAX_RETRIES = 1
    ZOMBIE_SEARCH_MAX_RETRIES = 2
    ZOMBIE_RETRY_BACKOFF_SECONDS = 2.0
    ZOMBIE_RETRY_MIN_REMAINING_SECONDS = 15.0
    ZOMBIE_ROW_SIG_FIELDS = ('enclosure', 'page_url', 'title', 'description', 'size', 'seeders', 'peers',
                             'grabs', 'hash', 'info_hash', 'infohash', 'files', 'file_list', 'imdbid',
                             'pubdate', 'category', 'site', 'site_name', 'downloadvolumefactor',
                             'uploadvolumefactor', 'volume_factor')
    CONFLICT_TTL = 900
    REPLACEMENT_FAILURE_TTL = 24 * 3600
    MIN_REBALANCE_COMMIT_SECONDS = 10
    MAX_ADD_STOPPED_DEDUPE_GROUPS = 10
    PIECE_BOUNDARY_OVERLAP_MAX_RATIO = 0.01
    PIECE_BOUNDARY_OVERLAP_MAX_BYTES = 32 * 1024 ** 2
    MAX_ADD_STOPPED_DEDUPE_MEMBERS = 40
    MAX_RESUME_OWNER_READS = 20
    UPLOAD_PENDING_ALERT_GRACE_SECONDS = 900
    SPECIAL_TITLE_RE = re.compile(r'(?:特别篇|番外|special|\bsp\b|\bova\b)', re.I)
    _cleanup_deadline = math.inf
    _replacement_searches = 0
    _dedupe_groups = 0
    _dedupe_members = 0
    # 插件作者
    plugin_author = "Chilledwatermelon"
    # 作者主页
    author_url = "https://github.com/Chilledwatermelon"
    # 插件配置项ID前缀
    plugin_config_prefix = "qboptimizerplus_"
    # 加载顺序
    plugin_order = 10
    # 可使用的用户级别
    auth_level = 1

    # 私有属性
    _event = threading.Event()
    _scheduler = None
    _enabled = False
    _onlyonce = False
    _notify = False
    _downloaders = []
    _cron = None
    
    # 功能开关
    _enable_zero_seed_clean = False  # 启用进行中无人做种任务清理
    _enable_timeout_clean = False    # 启用慢速下载任务清理
    _enable_unrecognized_clean = False  # 启用识别不到媒体信息任务清理
    _enable_auto_redownload = True   # 启用自动重新下载
    
    # 配置参数
    _zero_seed_threshold = 0         # 做种数阈值

    _timeout_hours = 24              # 慢速下载时长阈值（小时）
    _max_download_slots = 5          # 最大下载槽位
    _max_zero_seed_process = 50      # 每次处理的最大无人做种种子数量
    _max_timeout_process = 50        # 每次处理的最大慢速下载种子数量
    _max_unrecognized_process = 50   # 每次处理的最大识别不到媒体信息种子数量
    _max_priority_process = 100      # 每次处理的最大优先级优化种子数量
    # 移除优先级提升倍数，改为按做种数排序
    _search_sites = []               # 重新下载时用于搜索的站点ID列表
    _seeder_metric = 'num_complete'  # 做种数度量方式：固定使用num_complete字段
    
    # 综合评分配置
    _enable_score_priority = True    # 启用综合评分优先级
    _speed_weight = 1.0             # 下载速度权重
    _seeder_weight = 0.5            # 做种数权重
    _min_score_threshold = 1.0      # 最低综合评分阈值
    _new_first_hours = 24.0         # 新种子优先：多少小时内添加的未完成种子排在下载队列最前（0为关闭）
    _fresh_fast_track = False       # 新种快车道 + 收尾优先 + 低进度慢种降级
    
    # 磁盘空间和I/O监控配置
    _enable_disk_monitor = False     # 启用磁盘空间和I/O监控
    _disk_space_threshold = 10       # 磁盘空间不足阈值（GB）
    _io_cache_threshold = 70         # 写入缓存阈值（百分比）
    _io_queue_threshold = 8000       # 队列I/O任务阈值
    _speed_limit_mbps = 1            # 限制下载速度（MB/s）
    _monitor_duration = 30           # 持续监测时长（秒）
    _monitor_interval = 3            # 监测间隔（秒）
    
    # 下载阈值控制配置
    _enable_download_threshold = False  # 启用下载阈值控制
    _min_disk_space_threshold = 50      # 最小磁盘空间阈值（GB）

    # 过滤设置（每行一个，命中的种子不会被清理删除）
    _exclude_keywords = ""
    _exclude_categories = ""
    _exclude_labels = ""

    # 做种数据可靠性
    _seed_check_grace_minutes = 30   # 种子实际活跃满N分钟后才判定无人做种
    _probe_wait_seconds = 30         # 排队种子探测做种数的最长等待时间

    # 重新下载
    _redownload_min_seeders = 3      # 替代资源最少做种数
    _redownload_size_tolerance = 50  # 替代资源与原种子大小允许偏差（%），0为不限制
    _redownload_max_attempts = 3     # 同一资源最多自动重新下载次数

    # AI 辅助识别（可选）
    _ai_enabled = False
    _ai_model = ""
    _ai_base_url = ""
    _ai_api_key = ""
    _ai_calls_this_run = 0

    # 通知设置
    _notify_types = ['summary', 'threshold', 'limit', 'error', 'oversize', 'identity']
    _notify_prefix = "QB优化Plus"
    _notify_name_length = 40
    _notify_max_items = 10
    _notify_compact = True
    _notify_summary_title = ""
    _notify_summary_body = ""

    # 清理已被 MP 整理移走的种子
    _enable_moved_clean = True
    _moved_clean_delay_minutes = 30
    _enable_diskless_shell_clean = False
    _diskless_shell_clean_cross_version = False

    # 错误种子处理
    _enable_error_handle = True
    _error_timeout_hours = 24        # 持续报错超过N小时删除并重新下载，0为不删除

    # qB 中表示“无限”的 ETA 值
    QB_ETA_INFINITY = 8640000
    PROBE_CACHE_TTL = 6 * 3600
    BACKLOG_DRAIN_ENTER = 50
    BACKLOG_DRAIN_EXIT = 35
    PROBE_BACKLOG_PER_RUN = 8
    PROBE_BACKLOG_MIN_SECONDS = 12
    PROBE_BACKLOG_MAX_ITEM_BYTES = 5 * 1024 ** 3
    PROBE_BACKLOG_BUDGET_BYTES = 5 * 1024 ** 3
    SLOW_DRAIN_SPEED_MBPS = 0.5
    SLOW_RECOVER_SPEED_MBPS = 0.8
    SLOW_MIN_ACTIVE_SECONDS = 1800
    SLOW_ENTER_ROUNDS = 3
    SLOW_EXIT_ROUNDS = 2
    SLOW_BACKLOG_MAX_WAIT_CREDIT = 1.0
    SLOW_RUNNING_BONUS = 1.05
    SLOW_RUNNING_MARGIN = 0.10
    SLOW_BUDGET_SHARE = 0.35
    SLOW_FAIR_INTERVAL = 6
    SLOW_TRIAL_FAIL_MBPS = 0.10
    SLOW_TRIAL_FAIL_DELTA_BYTES = 5 * 1024 ** 2
    SLOW_TRIAL_MIN_SECONDS = 300
    SLOW_TRIAL_MIN_SPAN_SECONDS = 240
    SLOW_TRIAL_STALE_SAMPLE_SECONDS = 450
    SLOW_TRIAL_EARLY_CREDIT_CAP = 0.5
    ULTRA_SLOW_WAIT_SECONDS = 6 * 3600
    SLOW_TRIAL_MIN_SAMPLES = 2
    SLOW_TRIAL_COOLDOWN_SECONDS = 6 * 3600
    SLOW_TRIAL_ZERO_COOLDOWN_SECONDS = 24 * 3600
    SLOW_TRIAL_OPEN_KEYS = ('resumed_at', 'resume_seq', 'resume_active', 'resume_bytes',
                            'valid_samples', 'max_delta', 'first_sample_ts', 'last_sample_ts',
                            'last_speed_mbps', 'had_progress')
    SLOW_OLD_LARGE_MAX_PER_RUN = 1
    PAUSED_EMA_HALF_LIFE = 7200
    LARGE_TASK_BYTES = 10 * 1024 ** 3
    LOW_THROUGHPUT_MBPS = 0.2
    MAX_LOW_THROUGHPUT_YIELDS = 1
    ROUND_TIME_BUDGET_SECONDS = 240
    _round_deadline = math.inf
    MAX_ADD_STOPPED_ADMIT_PER_RUN = 15
    MAX_ADD_STOPPED_CHECKS = 30
    MAX_PATH_PREFLIGHTS = 12
    MAX_PACK_PREFLIGHTS = 4
    MAX_QUICK_PACK_PREFLIGHTS = 1
    MAX_EXTRA_WINDOWS = 1
    MAX_MOVED_SHELL_REVIEWS = 8
    MAX_DISKLESS_AUDITS = 10
    DISKLESS_AUDIT_SECONDS = 5
    DISKLESS_DEFERRED_INTERVAL = 4
    MAX_DISKLESS_SHELL_CLEAN_PER_RUN = 10
    DISKLESS_SHELL_CLEAN_SECONDS = 8
    DISKLESS_SHELL_TIMEOUT_DEFER_STREAK = 2
    DISKLESS_SHELL_TIMEOUT_DEFER_SECONDS = 6 * 3600
    DISKLESS_TARGET_ROOTS = ('/mnt/media',)
    MAX_METADATA_CHECKS = 20
    MAX_FRESH_PRIORITY = 15
    MAX_QUEUE_BATCHES = 2
    PRIORITY_SECONDS = 60
    GUARD_PAUSE_CONFIRM_DELAYS = (0.2, 0.3, 0.5)
    UPLOAD_GUARD_PAUSE_CONFIRM_DELAYS = (0.25, 0.5, 0.75, 1.0)
    THRESHOLD_PAUSE_CONFIRM_DELAYS = (0.25, 0.5, 0.75, 1.0)
    SUNK_MIN_BYTES = 256 * 1024 ** 2
    QUICK_RECOVERY_FAIL_BACKOFF_SECONDS = 300
    HIGH_SUNK_MAX_NEW_PER_RUN = 2
    HIGH_SUNK_MAX_QUICK_NEW_PER_RUN = 1
    DISK_RECOVERY_SUNK_BYTES = 30 * 1024 ** 3
    DISK_RECOVERY_HIGH_SUNK_BYTES = 100 * 1024 ** 3
    DISK_RECOVERY_SOFT_MARGIN_GB = 60
    DISK_RECOVERY_TIGHT_MARGIN_GB = 30
    SUNK_BONUS_MAX = 6.0
    SUNK_SLOW_BUDGET_SHARE = 0.50
    FRESH_FAST_TRACK_MARGIN_GB = 15
    FRESH_PEAK_HOURS = 6
    FRESH_BONUS_MAX = 3.0
    FRESH_MAX_ITEM_BYTES = 15 * 1024 ** 3
    FRESH_LANE_MAX_BYTES = 40 * 1024 ** 3
    FRESH_MAX_NEW_PER_RUN = 3
    FRESH_MAX_QUICK_PER_RUN = 1
    FRESH_MAX_PROBES_PER_RUN = 2
    FRESH_KEEP_MBPS = 2.0
    FRESH_PROBATION_SECONDS = 900
    FRESH_SLOW_MBPS = 0.5
    FRESH_SLOW_RETRY_SECONDS = 7200
    FRESH_SLOW_MAX_TRIES = 2
    FINISHER_LEFT_BYTES = 5 * 1024 ** 3
    FINISHER_MIN_MBPS = 0.10
    FINISHER_RESERVE_MAX_BYTES = 5 * 1024 ** 3
    FINISHER_PROGRESS = 0.60
    FINISHER_BONUS = 2.0
    ZOMBIE_PROGRESS = 0.40
    QUICK_START_CONFIRM_DELAYS = (0.2, 0.4, 0.6, 0.8)
    UPLOAD_PAUSE_BUDGET = 8.0
    _upload_pause_budget = UPLOAD_PAUSE_BUDGET
    GUARD_PAUSE_PENDING_TTL = 1800
    SPOOL_DEFAULTS = {
        'enable_spool_guard': False,
        'spool_status_file': '/config/plugins/QbOptimizerPlus/yiyi-spool-status.json',
        'spool_receipts_file': '/config/plugins/QbOptimizerPlus/yiyi-upload-receipts.json',
        'spool_account_id': '',
        'spool_stop_ratio': 0.88,
        'spool_max_write_mbps': 125,
        'spool_schedule_seconds': 300,
    }
    _enable_spool_guard = False
    _spool_account_id = ''

    ZOMBIE_DEFAULTS = {
        'enable_zombie_partial_clean': False,
        'zombie_clean_age_hours': 72.0,
        'zombie_clean_stall_hours': 24.0,
        'zombie_clean_max_progress': 50,
        'zombie_clean_max_ema_mbps': 0.10,
        'zombie_clean_min_active_minutes': 60,
        'zombie_clean_max_per_round': 2,
    }
    ZOMBIE_FIELDS = (
        ('zombie_clean_age_hours', '最短添加时间（小时）', 24.0, 720.0),
        ('zombie_clean_stall_hours', '连续停滞时间（小时）', 6.0, 720.0),
        ('zombie_clean_max_progress', '最高进度（%）', 5, 80),
        ('zombie_clean_max_ema_mbps', '最高活跃均速（MB/s）', 0.01, 0.50),
        ('zombie_clean_min_active_minutes', '最短累计活跃时间（分钟）', 15, 1440),
        ('zombie_clean_max_per_round', '每轮删除上限（全部下载器合计）', 1, 10),
    )
    ZOMBIE_DELETE_UNCERTAIN_GRACE = 900
    ZOMBIE_QUOTA_WAIT_GRACE = 3600
    ZOMBIE_LIBRARY_CHECK_LIMIT = 6
    _enable_zombie_partial_clean = False
    _zombie_clean_age_hours = 72.0
    _zombie_clean_stall_hours = 24.0
    _zombie_clean_max_progress = 50
    _zombie_clean_max_progress_ratio = 0.5
    _zombie_clean_max_ema_mbps = 0.10
    _zombie_clean_min_active_minutes = 60
    _zombie_clean_max_per_round = 2
    _zombie_deletes_this_run = 0
    _CONFIG_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')

    @staticmethod
    def _parse_bool_config(val, default):
        if type(val) is bool:
            return val
        if type(val) is int and val in (0, 1):
            return bool(val)
        if isinstance(val, str):
            val = val.strip().lower()
            if val in ('true', '1', 'yes', 'on'):
                return True
            if val in ('false', '0', 'no', 'off', ''):
                return False
        return default

    @classmethod
    def _parse_float_config(cls, val, default, lo, hi):
        if isinstance(val, str) and not cls._CONFIG_NUMBER.fullmatch(val.strip()):
            val = default
        try:
            number = float(val) if type(val) in (float, int, str) else default
        except (ValueError, OverflowError):
            number = default
        return max(lo, min(hi, number if math.isfinite(number) else default))

    @classmethod
    def _parse_int_config(cls, val, default, lo, hi):
        if isinstance(val, str) and not cls._CONFIG_NUMBER.fullmatch(val.strip()):
            val = default
        try:
            number = Decimal(str(val)) if type(val) in (float, int, str) else Decimal(default)
            if not number.is_finite() or number != number.to_integral_value():
                number = default
        except (InvalidOperation, ValueError, OverflowError):
            number = default
        return int(max(lo, min(hi, number)))

    def _zombie_clean_active(self):
        return self._enable_zombie_partial_clean is True and self._enable_auto_redownload is True

    def _reset_run_state(self):
        if self._cleanup_deadline == math.inf:
            self._replacement_searches = self._dedupe_groups = self._dedupe_members = 0
        self._guard_dirty = False
        self._batch_guards = False
        self._quick_guard_checks = {}
        self._removed_hashes = set()
        self._external_gone_hashes = set()
        self._handled_this_run = set()
        self._rechecked_this_run = set()
        self._rebuild_slots = set()
        self._protected_hashes = set()
        self._zombie_intents = {}
        self._last_zombie_abort_reason = None
        self._last_zombie_preflight_reason = None
        self._has_pending_zombie = False
        self._pending_spool_reserved = {}
        self._last_zombie_budget_detail = {}
        self._replacement_priority = {}
        self._zombie_library_checks = 0
        self._completed_guard_protected = set()
        self._recovering_hashes = set()
        self._moved_shells = {}
        self._moved_removed = 0
        self._reviewed_shells = set()
        self._clean_evidence_seen = set()
        self._emergency_low_disk = False
        self._started_paths = _PathIndex()
        self._conservative_paths = _PathIndex()
        self._recheck_snapshots = {}
        self._start_reservations = {}
        self._diagnosed = set()
        self._occupied_cache = {}
        self._resume_owner_reads = 0
        self._resume_reserved_reads = 0
        self._completed_owners = {}
        self._files_cache = {}
        self._files_cache_meta = {}
        self._refresh_epoch = 0
        self._refresh_failures = set()
        self._refresh_weight_unknown = False
        self._meta_cache = {}
        self._quick_running_base = self._quick_headroom = self._quick_spool_base = 0
        self._transfer_index = {}
        self._quick_mode = False
        self._admission_times = None
        self._ownership_torrents = []
        self._verified_media = {}
        self._identity_fail_cache = {key: value for key, value in getattr(self, '_identity_fail_cache', {}).items()
                                     if value[0] > time.time()}
        self._confirmed_dead = set()
        self._live_peer_evidence = set()
        self._positive_trackers = set()
        self._checked_trackers = set()
        self._site_gone = set()
        self._scan_snapshot = None
        self._scan_dirty = set()
        self._queue_first = 'zero'
        self._search_limit = self.MAX_REPLACEMENT_SEARCHES_PER_ROUND
        self._submitted_hashes = set()
        self._spool_frozen = False
        self._spool_admit_bytes = math.inf
        self._last_available_breakdown = {}
        self._spool_reserved = 0
        self._completing_bytes = 0
        self._spool_thaw_slots = None
        self._receipts_cache = None
        self._download_roots_cache = None
        self._temp_path = ''
        self._paths_known = True
        self._evidence_cache = {}
        self._metadata_hashes = set()
        self._escaped_meta_hashes = set()
        self._qb_stop_on_metadata = False
        self._deferred_metadata_start = False
        self._deferred_magnets = {}
        self._metadata_starts = 0
        self._last_admission_ts = 0
        self._last_start_escaped_new = False
        self._sunk_resident_dirty = False
        self._qb_add_stopped = False
        self._mp_sources = {}
        self._new_starts = 0
        self._lightweight_starts = 0
        self._probe_ownership_dirty = False
        self._checked_new = set()
        self._history_checks = set()
        self._window_records = {}
        self._pack_preflights = set()
        self._path_preflights = set()
        self._attempted_starts = set()
        self._uncertain_start = False
        self._backoff_table = None
        self._backoff_dirty = False
        self._rejections_seen = set()
        self._schedule_tables = {}
        self._tracker_fallback = set()
        self._probe_hosts = {}
        self._promoted_probes = set()

    def init_plugin(self, config: dict = None):
        logger.info(f"【QB种子优化】开始初始化 QbOptimizerPlus {self.plugin_version}")
        self._reset_run_state()
        self._recovery_count = 0
        self._qb_log_warned = {}
        self._zombie_metrics = Counter()
        self._enable_zombie_partial_clean = self._parse_bool_config(
            (config or {}).get('enable_zombie_partial_clean'), False)
        self._enable_auto_redownload = self._parse_bool_config((config or {}).get('enable_auto_redownload'), True)
        for key, _, lo, hi in self.ZOMBIE_FIELDS:
            default = self.ZOMBIE_DEFAULTS[key]
            parse = self._parse_int_config if type(default) is int else self._parse_float_config
            setattr(self, '_' + key, parse((config or {}).get(key), default, lo, hi))
        self._zombie_clean_max_progress_ratio = self._zombie_clean_max_progress / 100.0
        for key, default in self.SPOOL_DEFAULTS.items():
            value = (config or {}).get(key, default)
            setattr(self, '_' + key, value if value not in (None, '') else default)
        self._spool_stop_ratio = min(0.88, max(0.76, float(self._spool_stop_ratio)))
        self._spool_max_write_mbps = max(1, float(self._spool_max_write_mbps))
        self._spool_schedule_seconds = max(15, int(self._spool_schedule_seconds))
        self._maindata_rid = {}
        self._maindata_state = {}
        self._recognized_cache = set()
        self._qb_settings_logged = set()
        self._qb_log_last_id = {}
        self._qb_error_reasons = {}
        self._events = {'replaced': [], 'kept': [], 'deleted': [], 'moved': [], 'synced': []}
        self._last_free_gb = None
        self._current_downloader = None

        if config:
            safe_cfg = {k: ('***' if 'key' in k.lower() or 'secret' in k.lower() or 'token' in k.lower() else v)
                        for k, v in config.items()}
            logger.info(f"【QB种子优化】收到配置: {safe_cfg}")
            
            self._enabled = config.get("enabled")
            self._onlyonce = config.get("onlyonce")
            self._notify = config.get("notify")
            self._downloaders = config.get("downloaders") or []
            if not self._downloaders:
                logger.error("【QB种子优化】错误：未配置下载器，请先在插件配置中选择下载器")
                return
            self._cron = config.get("cron")
            
            # 功能开关
            self._enable_zero_seed_clean = config.get("enable_zero_seed_clean")
            self._enable_timeout_clean = config.get("enable_timeout_clean")
            self._enable_unrecognized_clean = config.get("enable_unrecognized_clean", False)
            self._search_sites = config.get("search_sites") or []
            self._seeder_metric = 'num_complete'  # 固定使用num_complete字段
            
            # 配置参数
            self._zero_seed_threshold = int(config.get("zero_seed_threshold") or 0)

            self._timeout_hours = int(config.get("timeout_hours") or 24)
            self._max_download_slots = int(config.get("max_download_slots") or 5)
            self._max_zero_seed_process = int(config.get("max_zero_seed_process") or 50)
            self._max_timeout_process = int(config.get("max_timeout_process") or 50)
            self._max_unrecognized_process = int(config.get("max_unrecognized_process") or 50)
            self._max_priority_process = int(config.get("max_priority_process") or 100)
            # 移除优先级提升倍数配置
            
            # 综合评分配置
            self._enable_score_priority = config.get("enable_score_priority", True)
            logger.info(f"【QB种子优化】配置加载 - enable_score_priority: {self._enable_score_priority} (原始配置值: {config.get('enable_score_priority', 'NOT_FOUND')})")
            self._speed_weight = float(config.get("speed_weight", 1.0))
            self._seeder_weight = float(config.get("seeder_weight", 0.5))
            self._min_score_threshold = float(config.get("min_score_threshold", 1.0))
            new_first = config.get("new_first_hours")
            self._new_first_hours = float(new_first) if new_first not in (None, '') else 24.0
            self._fresh_fast_track = bool(config.get("fresh_fast_track", False))
            
            # 磁盘空间和I/O监控配置
            self._enable_disk_monitor = config.get("enable_disk_monitor", False)
            self._disk_space_threshold = float(config.get("disk_space_threshold", 10))
            self._io_cache_threshold = float(config.get("io_cache_threshold", 70))
            self._io_queue_threshold = int(config.get("io_queue_threshold", 8000))
            self._speed_limit_mbps = float(config.get("speed_limit_mbps", 1))
            self._monitor_duration = int(config.get("monitor_duration", 30))
            self._monitor_interval = int(config.get("monitor_interval", 3))
            
            # 下载阈值控制配置
            self._enable_download_threshold = config.get("enable_download_threshold", False)
            floor = config.get("min_disk_space_threshold", self.DEFAULT_MIN_DISK_SPACE_THRESHOLD)
            try:
                floor = float(floor) if not isinstance(floor, bool) else self.DEFAULT_MIN_DISK_SPACE_THRESHOLD
            except (TypeError, ValueError, OverflowError):
                floor = self.DEFAULT_MIN_DISK_SPACE_THRESHOLD
            self._min_disk_space_threshold = (max(self.MIN_DISK_FLOOR_GB, floor) if math.isfinite(floor)
                                              else self.DEFAULT_MIN_DISK_SPACE_THRESHOLD)

            self._exclude_keywords = config.get("exclude_keywords") or ""
            self._exclude_categories = config.get("exclude_categories") or ""
            self._exclude_labels = config.get("exclude_labels") or ""

            self._seed_check_grace_minutes = int(config.get("seed_check_grace_minutes") or 30)
            self._probe_wait_seconds = int(config.get("probe_wait_seconds") or 30)
            self._redownload_min_seeders = int(config.get("redownload_min_seeders") or 3)
            self._redownload_size_tolerance = int(config.get("redownload_size_tolerance", 50) or 0)
            self._redownload_max_attempts = int(config.get("redownload_max_attempts") or 3)

            notify_types = config.get("notify_types")
            self._notify_types = list(notify_types) if isinstance(notify_types, list) else list(self.NOTIFY_KINDS)
            self._notify_prefix = (config.get("notify_prefix") or "QB优化Plus").strip()
            self._notify_name_length = int(config.get("notify_name_length") or 40)
            self._notify_max_items = int(config.get("notify_max_items") or 10)
            self._notify_compact = bool(config.get("notify_compact", True))
            self._notify_summary_title = config.get("notify_summary_title") or ""
            self._notify_summary_body = config.get("notify_summary_body") or ""

            self._enable_moved_clean = bool(config.get("enable_moved_clean", True))
            self._moved_clean_delay_minutes = int(config.get("moved_clean_delay_minutes", 30) or 0)
            self._enable_diskless_shell_clean = bool(config.get("enable_diskless_shell_clean", False))
            self._diskless_shell_clean_cross_version = bool(config.get("diskless_shell_clean_cross_version", False))

            self._enable_error_handle = bool(config.get("enable_error_handle", True))
            self._error_timeout_hours = int(config.get("error_timeout_hours", 24) or 0)

            self._ai_enabled = bool(config.get("ai_enabled", False))
            self._ai_model = (config.get("ai_model") or "").strip()
            self._ai_base_url = (config.get("ai_base_url") or "").strip()
            self._ai_api_key = (config.get("ai_api_key") or "").strip()

            logger.info(f"【QB种子优化】配置加载完成:")
            logger.info(f"  - 启用状态: {self._enabled}")
            logger.info(f"  - 立即运行: {self._onlyonce}")
            logger.info(f"  - 发送通知: {self._notify}")
            logger.info(f"  - 下载器: {self._downloaders}")
            logger.info(f"  - 执行周期: {self._cron}")
            logger.info(f"  - 搜索站点: {self._search_sites}")
            logger.info(f"  - 做种数度量: {self._seeder_metric}")
            logger.info(f"  - 清理做种数为0: {self._enable_zero_seed_clean}")
            logger.info(f"  - 清理超时: {self._enable_timeout_clean}")
            logger.info(f"  - 媒体身份只读审计: {self._enable_unrecognized_clean}")
            logger.info(f"  - 做种数阈值: {self._zero_seed_threshold}")
            logger.info(f"  - 慢速下载时长阈值: {self._timeout_hours}小时")
            logger.info(f"  - 最大无人做种处理数: {self._max_zero_seed_process}")
            logger.info(f"  - 最大慢速下载处理数: {self._max_timeout_process}")
            logger.info(f"  - 最大识别不到媒体信息处理数: {self._max_unrecognized_process}")
            logger.info(f"  - 最大优先级优化处理数: {self._max_priority_process}")
            logger.info(f"  - 优先级策略: 综合评分排序")
            logger.info(f"  - 综合评分开关: {self._enable_score_priority}")
            logger.info(f"  - 速度权重: {self._speed_weight}")
            logger.info(f"  - 做种数权重: {self._seeder_weight}")
            logger.info(f"  - 最低评分阈值: {self._min_score_threshold}")
            logger.info(f"  - 磁盘监控开关: {self._enable_disk_monitor}")
            logger.info(f"  - 磁盘空间阈值: {self._disk_space_threshold}GB")
            logger.info(f"  - I/O缓存阈值: {self._io_cache_threshold}%")
            logger.info(f"  - I/O队列阈值: {self._io_queue_threshold}")
            logger.info(f"  - 速度限制: {self._speed_limit_mbps}MB/s")
            logger.info(f"  - 监测时长: {self._monitor_duration}秒")
            logger.info(f"  - 监测间隔: {self._monitor_interval}秒")
            logger.info(f"  - 下载阈值控制开关: {self._enable_download_threshold}")
            logger.info(f"  - 最小磁盘空间阈值: {self._min_disk_space_threshold}GB")
            logger.info(f"  - 新种快车道: {self._fresh_fast_track}")
            logger.info(f"  - 排除关键字: {self._split_lines(self._exclude_keywords)}")
            logger.info(f"  - 排除分类: {self._split_lines(self._exclude_categories)}")
            logger.info(f"  - 排除标签: {self._split_lines(self._exclude_labels)}")
        else:
            logger.warning("【QB种子优化】未收到配置，使用默认值")

        self.stop_service()

        if self.get_state() or self._onlyonce:
            logger.info(f"【QB种子优化】插件状态检查: get_state()={self.get_state()}, onlyonce={self._onlyonce}")
            
            if self._onlyonce:
                logger.info("【QB种子优化】准备立即运行一次...")
                self._scheduler = BackgroundScheduler(timezone=settings.TZ)
                logger.info(f"【QB种子优化】创建调度器，时区: {settings.TZ}")
                
                run_time = datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3)
                logger.info(f"【QB种子优化】设置运行时间: {run_time}")
                
                self._scheduler.add_job(func=self.optimize_torrents, trigger='date',
                                        run_date=run_time)
                
                # 关闭一次性开关
                self._onlyonce = False
                logger.info("【QB种子优化】已关闭立即运行开关")
                
                # 保存设置：沿用提交的完整配置，只关闭立即运行开关，避免新增配置项被覆盖丢失
                config["onlyonce"] = False
                config.update({key: getattr(self, '_' + key) for key in self.SPOOL_DEFAULTS})
                config.update({k: getattr(self, '_' + k) for k in self.ZOMBIE_DEFAULTS})
                self.update_config(config)
                
                if self._scheduler.get_jobs():
                    logger.info("【QB种子优化】调度器任务列表:")
                    self._scheduler.print_jobs()
                    logger.info("【QB种子优化】启动调度器...")
                    self._scheduler.start()
                    logger.info("【QB种子优化】调度器启动成功")
                else:
                    logger.warning("【QB种子优化】调度器没有任务")
            else:
                logger.info("【QB种子优化】插件已启用，等待定时任务执行")

    def get_state(self) -> bool:
        state = True if self._enabled and self._cron and self._downloaders else False
        logger.debug(f"【QB种子优化】插件状态: enabled={self._enabled}, cron={self._cron}, downloaders={self._downloaders}, state={state}")
        return state

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """
        定义远程控制命令
        """
        return [
            {
                "cmd": "/qbp_optimize",
                "event": EventType.PluginAction,
                "desc": "执行QB种子优化Plus",
                "category": "QB优化Plus",
                "data": {"action": "qbp_optimize"},
            },
            {
                "cmd": "/qbp_status",
                "event": EventType.PluginAction,
                "desc": "查看QB优化Plus状态",
                "category": "QB优化Plus",
                "data": {"action": "qbp_status"},
            },
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        pass

    def get_service(self) -> List[Dict[str, Any]]:
        """
        注册插件公共服务
        """
        if self.get_state():
            return [{
                "id": "QbOptimizerPlus",
                "name": "QB种子优化Plus服务",
                "trigger": CronTrigger.from_crontab(self._cron),
                "func": self.optimize_torrents,
                "kwargs": {}
            }, {
                "id": "QbOptimizerPlusQuickRefill",
                "name": "QB种子优化Plus快速补位",
                "trigger": CronTrigger(second=30),
                "func": self.quick_refill,
                "kwargs": {}
            }]
        return []

    @property
    def service_infos(self) -> Optional[Dict[str, ServiceInfo]]:
        """
        服务信息
        """
        logger.debug(f"【QB种子优化】获取服务信息，配置的下载器: {self._downloaders}")
        
        if not self._downloaders:
            logger.warning("【QB种子优化】尚未配置下载器，请检查配置")
            return None

        logger.debug("【QB种子优化】开始获取下载器服务...")
        services = DownloaderHelper().get_services(name_filters=self._downloaders)
        logger.debug(f"【QB种子优化】获取到的服务: {list(services.keys()) if services else 'None'}")
        
        if not services:
            logger.warning("【QB种子优化】获取下载器实例失败，请检查配置")
            return None

        active_services = {}
        for service_name, service_info in services.items():
            logger.debug(f"【QB种子优化】检查下载器: {service_name}")
            
            if service_info.instance.is_inactive():
                logger.warning(f"【QB种子优化】下载器 {service_name} 未连接，请检查配置")
            elif not self.check_is_qb(service_info):
                logger.warning(f"【QB种子优化】不支持的下载器类型 {service_name}，仅支持QB，请检查配置")
            else:
                logger.info(f"【QB种子优化】下载器 {service_name} 连接正常")
                active_services[service_name] = service_info

        logger.info(f"【QB种子优化】活跃下载器数量: {len(active_services)}")
        if not active_services:
            logger.warning("【QB种子优化】没有已连接的下载器，请检查配置")
            return None

        return active_services

    @staticmethod
    def check_is_qb(service_info) -> bool:
        """
        检查下载器类型是否为 qbittorrent
        """
        is_qb = DownloaderHelper().is_downloader(service_type="qbittorrent", service=service_info)
        logger.debug(f"【QB种子优化】检查下载器类型: {service_info.name if service_info else 'None'} -> {'qbittorrent' if is_qb else '其他'}")
        return is_qb

    def __get_downloader(self, name: str):
        """
        根据名称返回下载器实例
        """
        logger.debug(f"【QB种子优化】获取下载器实例: {name}")
        service_info = self.service_infos.get(name)
        if service_info:
            logger.debug(f"【QB种子优化】找到下载器: {name}")
            return service_info.instance
        else:
            logger.error(f"【QB种子优化】未找到下载器: {name}")
            return None

    @eventmanager.register(EventType.PluginAction)
    def handle_qb_optimize(self, event: Event):
        if not self._enabled:
            return
        if event:
            event_data = event.event_data
            if not event_data or event_data.get("action") != "qbp_optimize":
                return
        self.optimize_torrents()

    @eventmanager.register(EventType.PluginAction)
    def handle_qb_status(self, event: Event):
        if not self._enabled:
            return
        if event:
            event_data = event.event_data
            if not event_data or event_data.get("action") != "qbp_status":
                return
        self.show_status()

    # 紧急低盘保护解除缓冲（GB）：若启用了下载阈值控制，必须高于最小保留空间 + 8G（默认 50+8=58G，最低 20+8=28G）才解除限速，
    # 防止刚回升到 20.1G 就在暂停超额种子前全速裸奔，瞬间再次击穿阈值反复震荡
    UNTHROTTLE_BUFFER_GB = 8.0

    def _unthrottle_safe_gb(self) -> float:
        base = float(self._disk_space_threshold or 0) + 5.0
        if self._enable_download_threshold:
            base = max(base, float(self._min_disk_space_threshold or 0) + self.UNTHROTTLE_BUFFER_GB)
        return base

    def _check_downloader_low_disk(self, downloader_obj, downloader_name: str) -> bool:
        """
        单下载器优化前检查紧急低盘水位：
        若低于 disk_space_threshold，立即施加紧急下载限速并返回 True（进入紧急低盘模式）。
        注意：紧急低盘模式下不再跳过清理和阈值暂停！恰恰相反，必须继续清理已移走空壳/死种并由功能5暂停超额下载，
        仅跳过排队探测、I/O采样、新种试速与无把握重下，避免自锁。
        解除紧急限速推迟到功能5完成暂停后再判断，且需达到安全水位（min+8GB）。
        """
        if not self._enable_disk_monitor:
            return False
        free_space_gb = self._get_free_space_gb(downloader_obj)
        if free_space_gb is None:
            return False
        logger.info(f"【QB种子优化】{downloader_name} 磁盘空间检查: 剩余 {free_space_gb:.2f}GB, 紧急限速阈值 {self._disk_space_threshold}GB")
        if free_space_gb >= self._disk_space_threshold:
            return False

        logger.warning(f"【QB种子优化】{downloader_name} 磁盘空间告急 ({free_space_gb:.2f}GB < {self._disk_space_threshold}GB)，进入紧急止血模式")
        try:
            current_download_limit, _ = downloader_obj.get_speed_limit()
            our_limit_kbps = max(1, int(self._speed_limit_mbps * 1024))
            is_limited = 0 < current_download_limit <= our_limit_kbps
            if not is_limited:
                speed_limit_bytes = max(1024, int(self._speed_limit_mbps * 1024 * 1024))
                if self._set_download_speed_limit(downloader_obj, speed_limit_bytes):
                    self._send('limit', "💾 磁盘空间告急，已紧急限速并继续清理",
                               f"剩余 {free_space_gb:.1f}G ＜ 阈值 {self._disk_space_threshold}G\n"
                               f"下载已限速 {self._speed_limit_mbps}MB/s，继续执行空壳清理与超额暂停\n"
                               f"空间恢复至 {self._unthrottle_safe_gb():.0f}G 以上后自动解除限速")
        except Exception as e:
            logger.error(f"【QB种子优化】设置紧急限速异常: {e}")
        return True

    def _maybe_release_low_disk_limit(self, downloader_obj, downloader_name: str):
        """在阈值暂停完成后检查是否已恢复到安全水位，避免提前解限速造成乒乓震荡"""
        if not self._enable_disk_monitor or self._spool_blocked():
            return
        try:
            current_download_limit, _ = downloader_obj.get_speed_limit()
            our_limit_kbps = max(1, int(self._speed_limit_mbps * 1024))
            if not (0 < current_download_limit <= our_limit_kbps):
                return
            free_space_gb = self._get_free_space_gb(downloader_obj)
            safe_gb = self._unthrottle_safe_gb()
            if free_space_gb is None:
                return
            if free_space_gb >= safe_gb:
                if self._set_download_speed_limit(downloader_obj, 0):
                    logger.info(f"【QB种子优化】{downloader_name} 剩余空间 {free_space_gb:.2f}GB ≥ 安全水位 {safe_gb:.1f}GB，已解除紧急下载限速")
                    self._send('limit', "✅ 磁盘空间已恢复安全水位，解除限速",
                               f"剩余 {free_space_gb:.1f}G ≥ 安全水位 {safe_gb:.0f}G\n"
                               f"下载限速 {current_download_limit}KB/s → 不限速")
            else:
                logger.info(f"【QB种子优化】{downloader_name} 当前处于紧急限速 ({current_download_limit}KB/s)，"
                            f"剩余 {free_space_gb:.2f}GB 尚未达到安全恢复水位 {safe_gb:.1f}GB，继续保持限速")
        except Exception as e:
            logger.warning(f"【QB种子优化】检查解除紧急限速异常: {e}")

    @staticmethod
    def _field(item, key, default=None):
        return item.get(key, default) if isinstance(item, Mapping) else getattr(item, key, default)

    @staticmethod
    def _safe_relative(name):
        return bool(name and not name.startswith('/') and '..' not in Path(name).parts
                    and Path(name).parts and '\x00' not in name)

    @staticmethod
    def _alias(name):
        return re.sub(r'\.!qb$', '', str(name), flags=re.I)

    @staticmethod
    def _valid_epoch(value):
        try:
            return type(value) in (int, float) and math.isfinite(value) and value > 0
        except OverflowError:
            return False

    def _get_torrent_files_state(self, downloader_obj, torrent_hash, *, bypass_gone=False, read_only=False):
        if not bypass_gone and torrent_hash in self._external_gone_hashes:
            return 'GONE', []
        try:
            raw = downloader_obj.qbc.torrents_files(torrent_hash=torrent_hash)
            if raw is None or isinstance(raw, (str, bytes, dict)):
                raise ValueError('文件列表格式异常')
            files = []
            indexes = set()
            for position, item in enumerate(raw):
                name = (self._field(item, 'name') or '').replace('\\', '/')
                index = self._file_index(item, position)
                if not self._safe_relative(name) or index < 0 or index in indexes:
                    raise ValueError('无效文件名或索引')
                indexes.add(index)
                progress = self._field(item, 'progress')
                size = self._field(item, 'size')
                priority = self._field(item, 'priority')
                raw_priority_ok = type(priority) is int and priority >= 0
                raw_size_ok = (type(size) is int and size >= 0 or
                               type(size) is float and math.isfinite(size) and size >= 0 and size.is_integer())
                files.append(SimpleNamespace(name=name, index=index, id=index,
                                             size=int(size) if raw_size_ok else 0,
                                             progress=float(self._field(item, 'progress', 0)),
                                             progress_known=type(progress) in (int, float) and math.isfinite(progress),
                                             identity_known=raw_size_ok and raw_priority_ok,
                                             priority=priority if raw_priority_ok else 1))
            if files and bypass_gone and not read_only:
                self._external_gone_hashes.discard(torrent_hash)
            return ('READY' if files else 'NO_METADATA'), files
        except Exception as error:
            if read_only:
                return 'UNKNOWN', []
            if type(error).__name__ == 'NotFound404Error':
                try:
                    check = downloader_obj.qbc.torrents_info(torrent_hashes=torrent_hash)
                    if check is not None and not isinstance(check, (dict, str, bytes)) and not list(check):
                        self._external_gone_hashes.add(torrent_hash)
                        self._files_cache.pop(torrent_hash, None)
                        self._invalidate_transfer_records(torrent_hash)
                        logger.debug(f"qB 种子已移除 {torrent_hash}")
                        return 'GONE', []
                except Exception:
                    pass
            logger.warning(f"未能确认 qB 文件列表 {torrent_hash} ({type(error).__name__})")
            return 'UNKNOWN', []

    def _get_torrent_files(self, downloader_obj, torrent_hash: str, force_refresh=False, bypass_gone=False) -> list:
        if force_refresh or bypass_gone or torrent_hash not in self._files_cache:
            state = self._get_torrent_files_state(downloader_obj, torrent_hash, bypass_gone=bypass_gone)
            self._files_cache_meta.pop(torrent_hash, None)
            previous = self._files_cache.get(torrent_hash)
            if previous and previous != state:
                self._invalidate_transfer_records(torrent_hash)
                self._evidence_cache.pop(torrent_hash, None)
            self._files_cache[torrent_hash] = state
            self._occupied_cache.pop(torrent_hash, None)
        return self._files_cache[torrent_hash][1]

    def _files_ready_known(self, downloader_obj, torrent_hash, *, force_refresh=False, bypass_gone=False):
        files = self._get_torrent_files(downloader_obj, torrent_hash, force_refresh, bypass_gone)
        known = (self._files_cache[torrent_hash][0] == 'READY' and bool(files)
                 and all(getattr(f, 'identity_known', False) is True for f in files))
        return known, files

    def _replacement_pending(self):
        pending = self.get_data('replacement_pending') or {}
        for old_hash, entry in pending.items():
            if entry.get('new_hash') or entry.get('downloader') != self._current_downloader:
                continue
            # 只允许同一次预登记的备用记录恢复提交结果。
            binding = self._schedule_entries('replacement_submitted').get(old_hash)
            if (binding and binding['added_on'] == entry.get('old_added_on')
                    and binding['submitted_at'] == entry.get('submitted_at')):
                entry['new_hash'] = binding['new_hash']
                if binding.get('uncertain_submit') is True:
                    entry['uncertain_submit'] = True
        return pending

    def _pending_hashes(self):
        conflicts = self._schedule_entries('replacement_blocked')
        blocked = {key for key, row in self._zombie_intents.items()
                   if row.get('state') in ('prepared', 'deleting', 'uncertain')}
        blocked.update(key.lower() for key in tuple(blocked))
        stale_lower = set()
        if conflicts:
            conflicts_lower = {k.lower(): v for k, v in conflicts.items() if isinstance(k, str)}
            for torrent in self._ownership_torrents:
                key = getattr(torrent, 'hash', None)
                if isinstance(key, str):
                    key_lower = key.lower()
                    if key_lower in conflicts_lower and torrent.added_on != conflicts_lower[key_lower]['added_on']:
                        stale_lower.add(key_lower)
            for key in conflicts:
                if isinstance(key, str) and key.lower() in stale_lower:
                    continue
                blocked.add(key)
                if isinstance(key, str):
                    blocked.add(key.lower())
        for pending in (self.get_data('partfile_pending') or {}, self._replacement_pending()):
            for old_hash, metadata in pending.items():
                if metadata.get('downloader') == self._current_downloader:
                    blocked.add(old_hash)
                    if isinstance(old_hash, str):
                        blocked.add(old_hash.lower())
                    if metadata.get('new_hash'):
                        blocked.add(metadata['new_hash'])
                        if isinstance(metadata['new_hash'], str):
                            blocked.add(metadata['new_hash'].lower())
        lowered = {item.lower() for item in blocked if isinstance(item, str)}
        for torrent in self._ownership_torrents:
            key = getattr(torrent, 'hash', None)
            if isinstance(key, str) and key.lower() in lowered:
                blocked.add(key)
        return blocked

    def _load_temp_path(self, downloader_obj):
        self._qb_add_stopped = False
        self._qb_stop_on_metadata = False
        self._temp_path = ''
        try:
            prefs = downloader_obj.qbc.app_preferences()
            self._qb_stop_on_metadata = str(prefs.get('torrent_stop_condition') or '').strip().lower() == 'metadatareceived'
            temporary = prefs.get('temp_path') if prefs.get('temp_path_enabled') else ''
            self._paths_known = not prefs.get('temp_path_enabled') or bool(temporary and os.path.isabs(temporary))
            self._temp_path = temporary or ''
            value = prefs.get('add_stopped_enabled', prefs.get('start_paused_enabled'))
            self._qb_add_stopped = (value is True or (type(value) is int and value == 1)
                                    or (isinstance(value, str) and value.strip().lower() in ('true', '1')))
        except Exception as error:
            self._paths_known = False
            logger.warning(f"读取 qB 偏好失败，跳过首次接管 ({type(error).__name__})")
            return
        self._log_qb_add_settings(prefs, self._current_downloader)

    def _roots(self, torrent):
        return {os.path.realpath(path) for path in (
            self._field(torrent, 'save_path'), self._field(torrent, 'download_path'),
            self._field(torrent, 'temp_path'), self._temp_path) if path and os.path.isabs(path)}

    def _ownership(self, torrent, status, files, pending):
        roots = self._roots(torrent)
        content = self._field(torrent, 'content_path') or ''
        save = self._field(torrent, 'save_path') or ''
        if not save or not os.path.isabs(save) or (content and not os.path.isabs(content)):
            return 'UNKNOWN', set()
        paths = {self._alias(os.path.realpath(content))} - roots if content else set()
        if status == 'READY':
            tops = self._file_tops(files)
            if tops:
                paths.update(os.path.join(root, top) for top in tops for root in roots)
                return 'EXACT', paths
        if status == 'NO_METADATA':
            counters = [self._field(torrent, key) for key in ('downloaded', 'completed')]
            state = str(self._field(torrent, 'state') or '').lower()
            key = self._field(torrent, 'hash')
            in_pending = (
                key in pending
                or (isinstance(key, str) and (
                    key.lower() in pending
                    or any(isinstance(item, str) and item.lower() == key.lower() for item in pending)
                ))
            )
            if (state == 'metadl'
                    and all(type(value) in (int, float) and value == 0 for value in counters)
                    and not paths and not in_pending):
                return 'NO_PAYLOAD', set()
            if (not files and not paths and state in ('stoppeddl', 'pauseddl')
                    and isinstance(key, str) and bool(key.strip()) and not in_pending):
                zero_fields = [self._field(torrent, field) for field in ('size', 'downloaded', 'completed', 'progress')]
                added_on = self._field(torrent, 'added_on')
                if (all(type(value) in (int, float) and value == 0 for value in zero_fields)
                        and self._valid_epoch(added_on) and added_on <= time.time()):
                    meta_table = (self.get_data('metadata_wait') or {}).get(self._current_downloader, {})
                    entry = meta_table.get(key)
                    if entry is None:
                        entry = meta_table.get(key.lower())
                    if isinstance(entry, dict) and entry.get('paused') is True and entry.get('added_on') == added_on:
                        return 'NO_PAYLOAD', set()
            return 'INITIALIZING', paths
        return 'UNKNOWN', paths

    @staticmethod
    def _overlap(paths, others):
        if isinstance(others, _PathIndex):
            return others.conflicts(paths)
        return any(os.path.commonpath([left, right]) in (left, right)
                   for left in paths for right in others)

    @staticmethod
    @contextmanager
    def _optimization_lock():
        with open('/tmp/qboptimizerplus.lock', 'a') as run_lock:
            try:
                fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            yield True

    def optimize_torrents(self):
        with self._optimization_lock() as acquired:
            if not acquired:
                logger.info('【下载调度】主轮跳过 phase_ms={} admission={} rejected={"lock":1} probe={"skip_reason":"lock"}')
                return
            self._optimize_torrents_locked()

    def _admission_slots(self):
        if self._admission_times is None:
            self._admission_times = self.get_data('admission_times') or {}
        now = time.time()
        times = self._admission_times.get(self._current_downloader, [])
        recent = [ts for ts in times if now - ts < 300]
        self._admission_times[self._current_downloader] = recent
        return max(0, self.MAX_ADD_STOPPED_ADMIT_PER_RUN - max(self._new_starts, len(recent)))

    def _record_admission(self, *, cancel=False):
        # 启动前先落盘。未下发或确认任务仍暂停时退回，已下发且结果未知时保留。
        if not cancel and not self._admission_slots():
            return False
        times = self._admission_times[self._current_downloader]
        if cancel:
            times.pop()
            self._last_admission_ts = times[-1] if times else 0
        else:
            self._last_admission_ts = time.time()
            times.append(self._last_admission_ts)
        try:
            if self.save_data('admission_times', self._admission_times) is False:
                raise RuntimeError('保存滚动启动额度失败')
        except Exception:
            if not cancel:
                self._record_admission(cancel=True)
            raise
        return True

    def quick_refill(self):
        begin = time.monotonic()
        stats = dict(downloader=','.join(self._downloaders or ()), free_gb=None, budget_gb=None, speed_mbps=0,
                     slots=0, candidates=0, eligible_small=0, eligible_extended=0, skipped_conflict=0,
                     conservative_owner_conflict=0, skipped_group_dup=0, skipped_guard=0, checked=0,
                     started=0, quick_refill_started=0, quick_paused_fallback_started=0, quick_sunk_recovery_started=0,
                     quick_new_started=0, quick_new_start_bytes=0, quick_recovery_oversize_skipped=0,
                     quick_recovery_seq_probed=0, disk_recovery=None, rejected=Counter(), skip_reason='disabled')
        try:
            if not self._enabled or not self._enable_download_threshold or not self._downloaders:
                return 0
            with self._optimization_lock() as acquired:
                if not acquired:
                    stats['skip_reason'] = 'locked'
                    return 0
                if time.time() - (self.get_data('optimization_finished') or 0) < 45:
                    stats['skip_reason'] = 'cooldown'
                    return 0
                modes = self.get_data('backlog_drain_state') or {}
                trials = (self.get_data('slow_trial_state') or {}) if self._fresh_fast_track else {}
                names = [name for name in self._downloaders if modes.get(name) is True or any(
                    entry.get('resumed_at') for entry in trials.get(name, {}).values())]
                if not names:
                    stats['skip_reason'] = 'no_backlog'
                    return 0
                deadline = time.monotonic() + 8
                try:
                    for name in names:
                        self._current_downloader = name
                        self._reset_run_state()
                        self._load_zombie_intent_protection(name)
                        self._quick_mode = True
                        stats['downloader'] = name
                        try:
                            if modes.get(name) is True:
                                reason = self._quick_refill_locked(stats, deadline)
                            else:
                                self._quick_sample_trials(deadline)
                                reason = 'no_backlog'
                        finally:
                            stats['checked'] += len(self._checked_new)
                            self._flush_guards()
                            self._flush_sunk_resident()
                            self._flush_backoff()
                        stats['skip_reason'] = reason
                        if time.monotonic() >= deadline:
                            stats['skip_reason'] = 'deadline'
                            break
                        if self._uncertain_start or stats['started'] >= 3 or stats['checked'] >= 6:
                            break
                    if stats['started'] and not self._uncertain_start and stats['skip_reason'] != 'deadline':
                        stats['skip_reason'] = 'none'
                    elif stats['started'] and stats['skip_reason'] == 'deadline':
                        stats['skip_reason'] = 'partial_deadline'
                finally:
                    self._quick_mode = False
                    self.save_data('optimization_finished', time.time())
        except Exception as error:
            stats.update(skip_reason='exception', error=type(error).__name__)
        finally:
            stats['elapsed_ms'] = round((time.monotonic() - begin) * 1000)
            logger.info('【快速补位】' + json.dumps(stats, ensure_ascii=False))
        return stats['started']

    def _disk_capacity(self, free_gb):
        floor = self._min_disk_space_threshold
        if not self._valid_counter(free_gb) or not self._valid_epoch(floor):
            return 0
        return max(0, free_gb - max(floor, self.MIN_DISK_FLOOR_GB)) * 1024 ** 3

    def _reconcile_round_reservations(self, accounted_map, live_sessions, *, exclude_session=None) -> Tuple[float, float, float, float]:
        # 每组只补足实际计入预算后仍欠的部分。spool 水位已经扣除了本轮启动预留。
        groups = {}
        bound = {}
        for old_hash, entry in self._replacement_pending().items():
            if entry.get('downloader') != self._current_downloader:
                continue
            key = entry.get('new_hash')
            key = key.lower() if key else ('pending', old_hash.lower())
            stamp = entry.get('new_added_on')
            size = entry.get('candidate_size', 0)
            actual = entry.get('actual_remaining', 0) if stamp is not None else 0
            if not self._valid_counter(size) or not self._valid_counter(actual):
                return math.inf, math.inf, 0, 0
            size = max(size, actual)
            if stamp is not None:
                bound[key] = stamp
            group = key, stamp
            groups[group] = max(groups.get(group, (0, 0))[0], size), 0
        for key, (stamp, size) in self._start_reservations.items():
            if not self._valid_counter(size):
                return math.inf, math.inf, 0, 0
            key = key.lower() if isinstance(key, str) else key
            if stamp is None:
                stamp = bound.get(key)
            group = key, stamp
            pending_size, _ = groups.get(group, (0, 0))
            groups[group] = max(size, pending_size), size
        disk_extra = spool_extra = overlap = unreflected = 0.0
        for (key, stamp), (total, started) in groups.items():
            if (key, stamp) == exclude_session:
                continue
            covered = accounted_map.get(key, 0.0) if stamp in (None, live_sessions.get(key)) else 0.0
            overlap += min(started, covered)
            disk_extra += max(0.0, total - covered)
            spool_extra += max(0.0, total - max(covered, started))
            if covered == 0:
                unreflected += started
        return disk_extra, spool_extra, overlap, unreflected

    def _running_file_evidence_known(self, torrent_hash, rinfo):
        status, files = self._files_cache.get(torrent_hash, (None, []))
        return (status == 'READY' and bool(files) and bool(rinfo) and self._valid_counter(rinfo[0])
                and all(getattr(f, 'identity_known', False) is True and (
                    not f.priority or self._valid_file_evidence(f) and f.size > 0) for f in files))

    def _ensure_fresh_files(self, downloader_obj, torrent):
        key = torrent.hash
        epoch_key = (key, getattr(torrent, 'added_on', None), self._refresh_epoch)
        if epoch_key in self._refresh_failures:
            return []
        if self._files_cache_meta.get(key) == epoch_key and key in self._files_cache:
            return self._files_cache[key][1]
        known, files = self._files_ready_known(downloader_obj, key, force_refresh=True, bypass_gone=True)
        if known and all(self._valid_file_evidence(f) and f.size > 0 for f in files if f.priority):
            self._files_cache_meta[key] = epoch_key
            return files
        self._refresh_failures.add(epoch_key)
        self._refresh_weight_unknown = True
        return []

    def _begin_refresh(self, torrents):
        self._refresh_epoch += 1
        self._refresh_weight_unknown = False
        for torrent in torrents:
            key = torrent.hash
            if (key in self._external_gone_hashes or key in self._removed_hashes) and (
                    torrent.progress < 1 and self._is_downloading_state(torrent)):
                self._external_gone_hashes.discard(key)
                self._removed_hashes.discard(key)
                for cache in (self._files_cache, self._files_cache_meta, self._evidence_cache, self._occupied_cache):
                    cache.pop(key, None)
                self._invalidate_transfer_records(key)

    def _available_for_start(self, downloader_obj, torrents, *, exclude_hash=None, force_refresh=False,
                             deadline=math.inf):
        spool = self._spool_admit_bytes
        breakdown = self._last_available_breakdown = dict(
            free_gb=None, capacity_bytes=0, headroom_bytes=0, running_weight_bytes=0,
            disk_extra_bytes=0, spool_admit_bytes=spool if math.isfinite(spool) else None,
            spool_extra_bytes=0, overlap_bytes=0, available_bytes=0, blocked_reason=None)

        def blocked(reason):
            breakdown['blocked_reason'] = reason
            return 0

        if time.monotonic() >= deadline:
            return blocked('deadline')
        free = self._get_free_space_gb(downloader_obj)
        capacity = self._disk_capacity(free)
        breakdown.update(free_gb=free if self._valid_counter(free) else None, capacity_bytes=capacity)
        if self._emergency_low_disk:
            return blocked('emergency_low_disk')
        if self._refresh_weight_unknown:
            return blocked('unknown_running_weight')
        if not capacity:
            return blocked('disk_threshold')
        accounted, sessions, completing = {}, {}, []
        for task in torrents:
            if time.monotonic() >= deadline:
                return blocked('deadline')
            if task.hash == exclude_hash or task.progress >= 1:
                continue
            state = task.state.lower()
            if state not in self.ACTIVE_DOWNLOAD_STATES and not state.startswith('checking') and state != 'allocating':
                continue
            if force_refresh:
                self._get_torrent_files(downloader_obj, task.hash, force_refresh=True, bypass_gone=True)
            if time.monotonic() >= deadline:
                return blocked('deadline')
            info = self._remaining_download_info(downloader_obj, task)
            if not self._running_file_evidence_known(task.hash, info):
                return blocked('unknown_running_weight')
            key = task.hash.lower()
            if key in accounted:
                return blocked('duplicate_hash')
            sessions[key] = task.added_on
            accounted[key] = self._effective_download_weight(downloader_obj, task, info, set())
            completing.append(info[4])
        headroom = min(sum(sorted(completing, reverse=True)[:3]), self.MAX_MOVE_HEADROOM_BYTES)
        running = sum(accounted.values())
        breakdown.update(headroom_bytes=headroom, running_weight_bytes=running)
        spool_blocked = self._spool_blocked()
        spool = self._spool_admit_bytes
        breakdown['spool_admit_bytes'] = spool if math.isfinite(spool) else None
        if spool_blocked:
            return blocked('spool_blocked')
        disk_extra, spool_extra, overlap, _ = self._reconcile_round_reservations(accounted, sessions)
        if not math.isfinite(disk_extra) or not math.isfinite(spool_extra):
            return blocked('unknown_reservations')
        disk_left = capacity - headroom - disk_extra - running
        spool_left = spool + overlap - spool_extra - running
        available = max(0, min(disk_left, spool_left))
        breakdown.update(disk_extra_bytes=disk_extra, spool_extra_bytes=spool_extra,
                         overlap_bytes=overlap, available_bytes=available)
        if not available:
            return blocked('disk_budget' if disk_left <= spool_left else 'spool_budget')
        return available

    def _standalone_available_bytes(self, downloader_obj, *, exclude_hash=None):
        try:
            tasks, error = downloader_obj.get_torrents()
            if error or tasks is None:
                return 0
            return self._available_for_start(downloader_obj, [self._as_torrent_obj(t) for t in tasks],
                                             exclude_hash=exclude_hash, force_refresh=True)
        except Exception as error:
            logger.warning(f'无法核对独立启动预算: {error}')
            return 0

    def _replacement_available_bytes(self, downloader_obj, old, torrents, *, force_refresh=False, deadline=math.inf):
        return self._available_for_start(downloader_obj, torrents,
                                         exclude_hash=old.hash if self._is_paused_state(old) else None,
                                         force_refresh=force_refresh, deadline=deadline)

    def _calculate_admission_budget(self, downloader_obj, free_gb, torrents, deadline):
        accounted, sessions, completing = {}, {}, []
        running = [t for t in torrents if t.progress < 1 and self._is_downloading_state(t)
                   and t.state.lower() not in ('metadl', 'forcedmetadl')]
        seq_running = [t for t in running if self._enable_moved_clean and getattr(t, 'seq_dl', False)]
        if seq_running and time.monotonic() < deadline:
            self._prefetch_transfer_records(downloader_obj, seq_running, deadline=deadline)
        for torrent in running:
            if time.monotonic() >= deadline:
                return None, 'deadline'
            info = self._remaining_download_info(downloader_obj, torrent)
            if time.monotonic() >= deadline:
                return None, 'deadline'
            key = torrent.hash.lower()
            if key in accounted or not self._running_file_evidence_known(torrent.hash, info):
                return None, 'weight_unknown'
            accounted[key] = self._effective_download_weight(downloader_obj, torrent, info, set())
            sessions[key] = torrent.added_on
            completing.append(info[4])
            self._completing_bytes += sum(f.size for f in self._files_cache[torrent.hash][1]
                                          if f.priority and 0.85 <= f.progress < 1)
        if time.monotonic() >= deadline:
            return None, 'deadline'
        if self._spool_blocked() or self._spool_thaw_slots is not None:
            return 0, 'spool_frozen' if self._spool_frozen or self._spool_thaw_slots is not None else 'spool_budget'
        disk_extra, spool_extra, overlap, _ = self._reconcile_round_reservations(accounted, sessions)
        if not math.isfinite(disk_extra) or not math.isfinite(spool_extra):
            return 0, 'weight_unknown'
        self._quick_headroom = min(sum(sorted(completing, reverse=True)[:3]), self.MAX_MOVE_HEADROOM_BYTES)
        disk = self._disk_capacity(free_gb) - self._quick_headroom
        self._quick_running_base = sum(accounted.values()) + disk_extra
        self._quick_spool_base = sum(accounted.values()) + spool_extra - overlap
        disk_net = disk - self._quick_running_base
        spool_net = self._spool_admit_bytes - self._quick_spool_base
        if disk_net <= 0:
            return 0, 'disk_budget' if disk <= 0 else 'running_weight'
        if spool_net <= 0:
            return 0, 'spool_budget'
        return min(disk_net, spool_net), None

    def _sequential_pack(self, torrent):
        return (self._enable_moved_clean and getattr(torrent, 'seq_dl', False) is True
                and bool(self._content_directory(torrent)))

    def _build_refill_candidates(self, torrents, budget, occupied=(), speed=0, stats=None, *,
                                 deadline=math.inf, exclude_sunk=False):
        ranked = []
        occupied = self._path_index(occupied)
        self._thaw_path_backoff(torrents, occupied)
        managed = set(self._threshold_paused_hashes() or ())
        guards = self._schedule_entries('file_upload_guard')
        legacy = self.get_data('moved_files_handled') or {}
        pending = self._pending_hashes()
        speeds = self._session_speeds(torrents)
        hot_packs = set()
        for torrent in torrents:
            if time.monotonic() >= deadline:
                return []
            key = torrent.hash
            if (key in self._metadata_hashes or not self._unfinished_pause(torrent) or key in managed
                    or key in self._attempted_starts or exclude_sunk and self._sunk_bytes(torrent) >= self.SUNK_MIN_BYTES
                    or self._get_exclude_reason(torrent) or self._deferred(torrent)
                    or self._zombie_resume_suppressed(torrent, deadline=deadline)):
                continue
            if stats is not None:
                stats['candidates'] += 1
            blocked, guard = self._candidate_guard(torrent, guards, pending)
            if blocked or key in self._recovering_hashes:
                if stats is not None:
                    stats['skipped_guard'] += 1
                continue
            owned = self._probe_owned(torrent)
            if not owned and not self._is_add_stopped_new(torrent):
                continue
            size = self._candidate_size(torrent)
            if self._sequential_pack(torrent):
                ema = self._effective_schedule_speed(torrent, speeds, {}, time.time())
                sample = self._probe_sample('probe_speed_meta', torrent)
                if (ema is not None or sample.get('speed', 0) >= 2) and self._is_hot_for_selection(torrent, ema):
                    hot_packs.add(key)
            if size <= 0 or (size > budget and key not in hot_packs):
                continue
            history = self._has_guard_history(guard) or key in legacy
            if key in hot_packs or self._hot_candidate(torrent):
                tier = 0
            elif owned:
                continue
            elif self._fresh_fast_track and not history and size <= self.FRESH_MAX_ITEM_BYTES and self._fresh_ok(torrent):
                tier = 1
            elif size < self.PROBE_BACKLOG_MAX_ITEM_BYTES:
                tier = 3 if history else 1
            elif not history and speed < 20 * 1024 ** 2 and budget >= 10 * 1024 ** 3 and size <= 15 * 1024 ** 3:
                tier = 2
            else:
                continue
            sample = self._probe_sample('probe_speed_meta', torrent).get('speed', 0)
            fresh_rank = (not self._fresh_ok(torrent)) if self._fresh_fast_track else False
            rank = (tier, fresh_rank, -sample, -self._schedule_seeders(torrent) if tier == 0 else 0, -torrent.added_on, key)
            ranked.append((rank, torrent))

        candidates = []
        signatures = set()
        for rank, torrent in sorted(ranked, key=lambda pair: pair[0]):
            if time.monotonic() >= deadline:
                return []
            paths = frozenset(self._schedule_paths(torrent))
            if self._path_conflict(paths, occupied, torrent.hash):
                if time.monotonic() >= deadline:
                    return []
                self._defer_new(torrent, 'path_conflict')
                if stats is not None:
                    stats['skipped_conflict'] += 1
                    if self._conservative_paths.conflicts(paths, torrent.hash):
                        stats['conservative_owner_conflict'] += 1
                continue
            if paths and paths in signatures:
                if stats is not None:
                    stats['skipped_group_dup'] += 1
                continue
            if (torrent.hash in hot_packs and (self._candidate_size(torrent) > budget or budget < self.LARGE_TASK_BYTES)
                    and len(self._pack_preflights) < self.MAX_QUICK_PACK_PREFLIGHTS):
                self._pack_preflights.add(torrent.hash)
            elif self._candidate_size(torrent) > budget:
                continue
            if paths:
                signatures.add(paths)
            if stats is not None:
                if rank[0] == 2:
                    stats['eligible_extended'] += 1
                elif rank[0] in (1, 3):
                    stats['eligible_small'] += 1
            candidates.append(torrent)
        return candidates

    def _quick_sample_trials(self, deadline):
        if not self._fresh_fast_track or time.monotonic() >= deadline:
            return
        entries = self._schedule_entries('slow_trial_state')
        keys = [key for key, row in entries.items() if row.get('resumed_at')]
        if not keys:
            return
        downloader = self.__get_downloader(self._current_downloader)
        if not downloader or not self._is_explicit_zero_speed_limit(downloader.get_speed_limit()[0]):
            return
        guards = self._schedule_entries('file_upload_guard')
        pending = self._pending_hashes()
        dirty = False
        if time.monotonic() >= deadline:
            return
        rows = downloader.qbc.torrents_info(torrent_hashes=keys)
        now = time.time()
        for row in rows or ():
            if time.monotonic() >= deadline:
                break
            task = self._as_torrent_obj(row)
            raw = getattr(task, 'dlspeed', None)
            if (task.state.lower() not in ('downloading', 'stalleddl') or task.progress >= 1
                    or not self._valid_counter(raw) or self._trial_rate_limited(task)
                    or self._get_exclude_reason(task) or self._candidate_guard(task, guards, pending)[0]):
                continue
            dirty |= self._sample_slow_trial(task, True, raw / 1024 ** 2, now)
        if dirty:
            self._save_schedule_entries('slow_trial_state')

    def _quick_refill_locked(self, stats, deadline):
        name = self._current_downloader
        self._quick_sample_trials(deadline)
        stats.update(budget_gb=None, free_gb=None)
        run_slots = 3 - stats['started']
        if run_slots <= 0:
            return 'quota'
        stats['slots'] = min(run_slots, self._admission_slots())
        if not stats['slots']:
            has_possible_exempt = any(e.get('guard_paused') is True for e in
                                      (self.get_data('file_upload_guard') or {}).get(name, {}).values()) or any(
                self._valid_epoch(e.get('ts')) and 0 <= time.time() - e['ts'] < 300
                for e in (self.get_data('meta_admitted') or {}).get(name, {}).values())
            if not has_possible_exempt:
                return 'quota'
        spool = (self.get_data('spool_backpressure_state') or {}).get(name, {})
        if (spool.get('frozen') or spool.get('thawing') or self._spool_blocked()
                or self._spool_thaw_slots is not None):
            return ('spool_frozen' if spool.get('frozen') or spool.get('thawing') or self._spool_frozen
                    or self._spool_thaw_slots is not None else 'spool_budget')
        if time.monotonic() >= deadline:
            return 'deadline'
        downloader = self.__get_downloader(name)
        if not downloader:
            return 'no_downloader'
        if time.monotonic() >= deadline:
            return 'deadline'
        free = self._get_free_space_gb(downloader)
        if time.monotonic() >= deadline:
            return 'deadline'
        if not self._disk_capacity(free):
            return 'disk_budget'
        stats['free_gb'] = round(free, 3)
        if free <= self._min_disk_space_threshold or free < self._disk_space_threshold:
            stats['budget_gb'] = 0
            return 'disk_budget'
        self._load_temp_path(downloader)
        if time.monotonic() >= deadline:
            return 'deadline'
        if not self._paths_known:
            return 'paths_unknown'
        torrents, error = downloader.get_torrents()
        if not error and torrents:
            self._ownership_torrents = torrents = list(torrents)
            self._release_active_escaped_ownership(torrents)
        if time.monotonic() >= deadline:
            return 'deadline'
        if error or not torrents:
            return 'snapshot_failed' if error else 'empty'
        waiting = self._schedule_entries('metadata_wait')
        self._metadata_hashes.update(t.hash for t in torrents if t.hash in waiting
                                     and waiting[t.hash].get('added_on', t.added_on) == t.added_on)
        speed = sum(t.dlspeed for t in torrents if t.progress < 1 and self._valid_counter(getattr(t, 'dlspeed', None)))
        stats['speed_mbps'] = round(speed / 1024 ** 2, 3)
        if speed >= 50 * 1024 ** 2 and min((free - self._min_disk_space_threshold) * 1024 ** 3,
                                           self._spool_admit_bytes) < 10 * 1024 ** 3:
            return 'speed_gate'
        budget, reason = self._calculate_admission_budget(downloader, free, torrents, deadline)
        stats['budget_gb'] = round(budget / 1024 ** 3, 3) if budget is not None else None
        if reason:
            return reason
        if speed >= 50 * 1024 ** 2 and budget < 10 * 1024 ** 3:
            return 'speed_gate'
        if time.monotonic() >= deadline:
            return 'deadline'
        self._cache_mp_sources(torrents)
        occupied = self._occupied_paths(downloader, torrents, deadline=deadline)
        if occupied is None:
            return 'deadline'
        guards = self._schedule_entries('file_upload_guard')
        pending = self._pending_hashes()
        guard_candidates = []
        for torrent in torrents:
            if time.monotonic() >= deadline:
                return 'deadline'
            key = torrent.hash
            entry = guards.get(key, {})
            ready_for_quick = (self._pending_only(entry)
                               or (not entry.get('unresolved') and not entry.get('side_blocked')
                                   and not entry.get('receipt_errors')))
            if (key not in self._metadata_hashes and self._unfinished_pause(torrent) and entry.get('guard_paused') is True
                    and torrent.added_on == entry.get('guard_pause_added_on') == entry.get('added_on')
                    and ready_for_quick and key not in pending and not self._get_exclude_reason(torrent)):
                guard_candidates.append((torrent, set(entry.get('unresolved') or ())))
        owned_bytes, all_bytes, _ = self._owned_paused_sunk_inventory(torrents)
        recovery = self._disk_recovery_state(free, owned_bytes)
        normal = recovery['mode'] == 'normal'
        guard_sunk_payload, guard_small_payload, guard_deferred_new = [], [], []
        if not normal:
            escaped_table = self._schedule_entries('meta_escaped_reclaim')
            for task, unresolved in guard_candidates:
                sunk = self._sunk_bytes(task)
                escaped = escaped_table.get(task.hash, {}).get('added_on') == task.added_on
                if self._is_zero_payload_start(task) or (escaped and sunk < self.SUNK_MIN_BYTES):
                    guard_deferred_new.append((task, unresolved))
                elif sunk >= self.SUNK_MIN_BYTES:
                    guard_sunk_payload.append((task, unresolved))
                else:
                    guard_small_payload.append((task, unresolved))
            guard_candidates = guard_small_payload + guard_deferred_new
        if guard_candidates:
            cursors = getattr(self, '_quick_guard_cursors', None)
            if cursors is None:
                cursors = self._quick_guard_cursors = {}
            offset = cursors.get(name, 0) % len(guard_candidates)
            rotated = guard_candidates[offset:] + guard_candidates[:offset]
            chosen_guards = rotated[:3]
            cursors[name] = (offset + len(chosen_guards)) % len(guard_candidates)
            for torrent, unresolved_set in chosen_guards:
                self._quick_guard_checks[torrent.hash] = unresolved_set
        guard_torrents = [item for item in torrents if item.hash in self._quick_guard_checks]
        deferred_guards = {t.hash for t, _ in guard_deferred_new}
        sunk_guards = {t.hash: unresolved for t, unresolved in guard_sunk_payload}
        switches = self.get_data('threshold_switch') or {}
        self._quick_recovery_pack_cursors = getattr(self, '_quick_recovery_pack_cursors', {})
        self._quick_recovery_fail_until = getattr(self, '_quick_recovery_fail_until', {})
        fail_table = self._quick_recovery_fail_until.setdefault(name, {})
        pack_cursors = self._quick_recovery_pack_cursors
        fit_recovery = []
        oversize_seq_recovery = {}
        recovery_tried = False
        local_started = local_sunk_started = quick_new_started = quick_new_start_bytes = 0
        tier1_started = seq_pack_probes = 0
        skipped_quota = False

        def classify_recovery(tier, task):
            nonlocal recovery_tried
            remaining = self._paused_remaining_bytes(task)
            if 0 < remaining <= budget:
                return True
            if remaining > budget and budget >= 2 * 1024 ** 3 and self._sequential_pack(task):
                oversize_seq_recovery[task.hash] = (tier, task)
            else:
                stats['rejected']['budget'] += 1
                stats['quick_recovery_oversize_skipped'] += 1
                recovery_tried = True
            return False

        if not normal:
            recovery_candidates = self._quick_paused_candidates(
                torrents, guards, pending, switches, deadline=deadline, recovery=True)
            if time.monotonic() >= deadline:
                return 'deadline'
            now = time.time()
            sessions = {t.hash: t.added_on for t in torrents}
            for key, (stamp, until) in list(fail_table.items()):
                if sessions.get(key) != stamp or until <= now:
                    fail_table.pop(key)
            combined = [(0, t) for t, _ in guard_sunk_payload]
            combined.extend((tier, t) for tier, t in recovery_candidates if t.hash not in sunk_guards)
            for tier, task in combined:
                if task.hash in fail_table or not classify_recovery(tier, task):
                    continue
                if self._path_conflict(self._schedule_paths(task), occupied, task.hash):
                    stats['skipped_conflict'] += 1
                    recovery_tried = True
                    continue
                fit_recovery.append((tier, task))
            active_sunk = sum(
                1 for t in torrents
                if self._is_downloading_state(t) and t.progress < 1
                and self._sunk_bytes(t) >= self.SUNK_MIN_BYTES
                and ((self._valid_counter(getattr(t, 'dlspeed', None)) and t.dlspeed >= 0.05 * 1024 ** 2)
                     or ((self._active_speed(t) or 0) >= 0.05)
                     or any(self._valid_counter(getattr(t, f, None)) and getattr(t, f) > 0
                            for f in ('num_seeds', 'connected_seeds')))
            )
            recovery = self._disk_recovery_state(
                free, owned_bytes, resumable_sunk=len(fit_recovery), active_sunk=active_sunk)
            stats['disk_recovery'] = dict(
                mode=recovery['mode'], high_sunk=recovery['high_sunk'], block_new=recovery['block_new'],
                owned_paused_sunk_gb=round(owned_bytes / 1024 ** 3, 3),
                all_paused_sunk_gb=round(all_bytes / 1024 ** 3, 3),
                resumable_sunk=len(fit_recovery), active_sunk=active_sunk)
        max_quick_new = self.HIGH_SUNK_MAX_QUICK_NEW_PER_RUN if recovery['high_sunk'] else run_slots
        fresh_gate = not normal and self._fresh_gate(free, recovery)
        fresh_quick_started = 0

        def try_candidates(batch, stage):
            nonlocal budget, local_started, local_sunk_started, quick_new_started, quick_new_start_bytes
            nonlocal tier1_started, seq_pack_probes, skipped_quota, recovery_tried, fresh_quick_started
            recovering_sunk = stage in ('fit', 'sequential')
            for tier, torrent in batch:
                if time.monotonic() >= deadline:
                    return 'deadline'
                used_checks = stats['checked'] + len(self._checked_new)
                if stats['started'] >= 3 or used_checks >= 6:
                    return 'quota'
                if stage in ('small', 'fit') and oversize_seq_recovery and used_checks >= 5:
                    break
                if stage == 'sequential' and seq_pack_probes >= 1:
                    break
                if self._spool_blocked() or self._spool_thaw_slots is not None:
                    return 'spool_frozen' if self._spool_frozen or self._spool_thaw_slots is not None else 'spool_budget'
                key = torrent.hash
                is_guard = key in self._quick_guard_checks or key in sunk_guards
                if stage == 'fresh' and fresh_quick_started >= self.FRESH_MAX_QUICK_PER_RUN:
                    break
                if tier == 1 and tier1_started >= 1:
                    continue
                if stage == 'fit' and not classify_recovery(tier, torrent):
                    continue
                if stage == 'sequential' and budget < 2 * 1024 ** 3:
                    break
                if stage == 'fallback' and not normal and (self._sunk_bytes(torrent) >= self.SUNK_MIN_BYTES
                                                          or not 0 < self._paused_remaining_bytes(torrent) <= budget):
                    continue
                if stage in ('new', 'fallback') and not normal and (
                        recovery['block_new'] or quick_new_started >= max_quick_new):
                    break
                if not is_guard and stage in ('new', 'fresh') and key not in self._pack_preflights:
                    size = self._candidate_size(torrent)
                    fresh_size_ok = stage == 'fresh' or (self._fresh_fast_track and self._fresh_ok(torrent))
                    if size > budget or (size >= self.PROBE_BACKLOG_MAX_ITEM_BYTES and budget < self.LARGE_TASK_BYTES
                                         and not self._hot_candidate(torrent) and not fresh_size_ok):
                        stats['rejected']['budget'] += 1
                        continue
                if self._path_conflict(self._schedule_paths(torrent), occupied, key):
                    stats['skipped_conflict'] += 1
                    recovery_tried |= recovering_sunk
                    continue
                zero = self._is_zero_payload_start(torrent)
                item_exempt = (is_guard and not zero) or (zero and self._zero_payload_meta_exempt(torrent))
                if not item_exempt and not self._admission_slots():
                    skipped_quota = True
                    continue
                if key in sunk_guards:
                    self._quick_guard_checks[key] = sunk_guards[key]
                paused = None
                if stage == 'fallback' or (recovering_sunk and not is_guard and not self._probe_owned(torrent)):
                    paused = {key}
                before = self._spool_reserved
                if stage == 'sequential':
                    pack_cursors[name] = key
                    seq_pack_probes += 1
                    stats['quick_recovery_seq_probed'] += 1
                recovery_tried |= recovering_sunk
                if self._start_guarded(downloader, torrent, disk_available=budget, occupied=occupied,
                                       paused_by_plugin=paused, deadline=deadline, sunk_recovery=recovering_sunk,
                                       block_escaped_reclaim=recovery['block_new'],
                                       escaped_new_quota_blocked=quick_new_started >= max_quick_new):
                    used = self._spool_reserved - before
                    budget -= used
                    local_started += 1
                    stats['started'] += 1
                    stats['quick_refill_started'] += 1
                    fail_table.pop(key, None)
                    if is_guard:
                        self._clear_guard_pause(guards[key])
                        self._save_guard_ownership(key)
                    if is_guard or paused:
                        self._release_threshold_owner(torrent)
                    if self._probe_ownership_dirty:
                        self._save_schedule_entries('probe_paused')
                    switches[key] = dict(ts=time.time(), action='resume')
                    self.save_data('threshold_switch', switches)
                    if not self._last_start_escaped_new and self._sunk_bytes(torrent) >= self.SUNK_MIN_BYTES:
                        local_sunk_started += 1
                        if stats['disk_recovery'] is not None:
                            stats['disk_recovery']['active_sunk'] += 1
                        if recovering_sunk:
                            stats['quick_sunk_recovery_started'] += 1
                        if recovery['mode'] == 'tight' and local_sunk_started:
                            recovery['block_new'] = stats['disk_recovery']['block_new'] = True
                    elif self._last_start_escaped_new or zero or not is_guard:
                        quick_new_started += 1
                        quick_new_start_bytes += used
                    if stage == 'fresh':
                        fresh_quick_started += 1
                        stats['quick_fresh_started'] = stats.get('quick_fresh_started', 0) + 1
                    if tier == 1:
                        tier1_started += 1
                    if stage == 'fallback':
                        stats['quick_paused_fallback_started'] += 1
                        return 'none'
                    continue
                reason, detail = self._last_start_reason, self._last_start_detail
                stats['rejected'][detail or reason] += 1
                if self._uncertain_start:
                    return 'uncertain'
                if time.monotonic() >= deadline:
                    return 'deadline'
                if reason == 'quota':
                    skipped_quota = True
                if recovering_sunk:
                    if (reason not in ('deadline', 'quota', 'spool', 'disk_recovery')
                            and detail not in ('deadline', 'quota', 'spool', 'escaped_reclaim_blocked', 'high_sunk_new_cap')):
                        fail_table[key] = (torrent.added_on, time.time() + self.QUICK_RECOVERY_FAIL_BACKOFF_SECONDS)
                elif (stage in ('new', 'fresh') and not is_guard
                      and reason in ('path_conflict', 'files', 'guard', 'history', 'priority', 'all_moved')):
                    self._defer_new(torrent, reason)
            return None

        def run_batches():
            if normal:
                new_candidates = self._build_refill_candidates(torrents, budget, occupied, speed, stats, deadline=deadline)
                early = try_candidates(((0, t) for t in guard_torrents + new_candidates), 'new')
            else:
                early = try_candidates(((0, t) for t in guard_torrents if t.hash not in deferred_guards), 'small')
                zombie_fit = [(tier, t) for tier, t in fit_recovery if fresh_gate and self._zombie_sunk(t)]
                zombie_fit_keys = {t.hash for _, t in zombie_fit}
                if early is None:
                    early = try_candidates([x for x in fit_recovery if x[1].hash not in zombie_fit_keys], 'fit')
                if early is None and fresh_gate and stats['started'] < 3 and budget > 0 and time.monotonic() < deadline:
                    escaped_table = self._schedule_entries('meta_escaped_reclaim')
                    fresh_candidates = [
                        t for t in self._build_refill_candidates(
                            torrents, budget, occupied, speed, None, deadline=deadline, exclude_sunk=True)
                        if self._fresh_ok(t) and self._candidate_size(t) <= self.FRESH_MAX_ITEM_BYTES
                        and escaped_table.get(t.hash, {}).get('added_on') != t.added_on
                    ]
                    early = try_candidates(((0, t) for t in fresh_candidates), 'fresh')
                if early is None and zombie_fit:
                    early = try_candidates(zombie_fit, 'fit')
                if early is None and oversize_seq_recovery:
                    keys = sorted(oversize_seq_recovery)
                    last = pack_cursors.get(name, '')
                    start = next((i for i, key in enumerate(keys) if key > last), 0)
                    ordered = (oversize_seq_recovery[key] for key in keys[start:] + keys[:start])
                    early = try_candidates(ordered, 'sequential')
                if early is not None:
                    return early
                if recovery['block_new']:
                    if local_started:
                        return 'none'
                    if skipped_quota:
                        return 'quota'
                    attempted_guards = any(t.hash not in deferred_guards for t in guard_torrents)
                    return 'rejected' if attempted_guards or recovery_tried else 'disk_recovery'
                new_candidates = [t for t in guard_torrents if t.hash in deferred_guards]
                if stats['started'] < 3 and budget > 0 and time.monotonic() < deadline:
                    new_candidates.extend(self._build_refill_candidates(
                        torrents, budget, occupied, speed, stats, deadline=deadline, exclude_sunk=True))
                early = try_candidates(((0, t) for t in new_candidates), 'new')
            if early is not None:
                return early
            fallback_candidates = []
            if ((not stats['started'] if normal else not recovery['block_new'] and not local_started)
                    and budget >= 10 * 1024 ** 3 and time.monotonic() < deadline
                    and (speed < 1024 ** 2 or not any(self._is_downloading_state(t) and t.progress < 1 for t in torrents))):
                fallback_candidates = self._quick_paused_candidates(torrents, guards, pending, switches, deadline=deadline)
                early = try_candidates(((0, t) for t in fallback_candidates), 'fallback')
                if early is not None:
                    return early
            if time.monotonic() >= deadline:
                return 'deadline'
            if skipped_quota and not local_started:
                return 'quota'
            return 'rejected' if guard_torrents or new_candidates or recovery_tried or fallback_candidates else 'empty'

        try:
            return run_batches()
        finally:
            stats['quick_new_started'] += quick_new_started
            stats['quick_new_start_bytes'] += quick_new_start_bytes

    def _threshold_owners(self):
        return (self.get_data('threshold_paused_owners') or {}).get(self._current_downloader, {})

    def _release_threshold_owner(self, torrent):
        owners = self.get_data('threshold_paused_owners') or {}
        scoped = owners.get(self._current_downloader, {})
        if scoped.get(torrent.hash) != torrent.added_on:
            return
        scoped.pop(torrent.hash)
        if not any(torrent.hash in entries for entries in owners.values()):
            paused = set(self.get_data('threshold_paused') or ())
            paused.discard(torrent.hash)
            if self.save_data('threshold_paused', sorted(paused)) is False:
                raise RuntimeError('恢复后更新暂停列表失败')
        if self.save_data('threshold_paused_owners', owners) is False:
            raise RuntimeError('恢复后清除暂停归属失败')

    def _active_speed(self, torrent, *, scan_snapshot=None):
        """活跃时采样的 EMA。排除旧平铺表迁入的值和暂停期间的调度衰减。"""
        speeds = (self._schedule_entries('speed_ema_meta') if scan_snapshot is None else
                  scan_snapshot['speed_ema_meta'].get(self._current_downloader, {}))
        entry = speeds.get(torrent.hash, {})
        speed = entry.get('active_ema', entry.get('ema'))
        if (self._valid_counter(torrent.added_on) and entry.get('added_on') == torrent.added_on
                and not entry.get('legacy')
                and self._valid_counter(entry.get('ts')) and 0 < torrent.added_on <= entry['ts'] <= time.time()
                and self._valid_counter(speed)):
            return speed
        return None

    def _finisher_viable(self, torrent, *, current=None, confirmed_slow=None):
        """实时提速立即生效，有正式活跃样本时以其为准，未测或仅有做种数不提档。"""
        if self._valid_counter(current) and current >= self.FINISHER_MIN_MBPS:
            return True
        active = self._active_speed(torrent)
        if active is not None:
            return active >= self.FINISHER_MIN_MBPS
        if confirmed_slow is None:
            entry = self._schedule_entries('slow_backlog_state').get(torrent.hash, {})
            confirmed_slow = entry.get('added_on') == torrent.added_on and entry.get('confirmed_slow')
        if confirmed_slow:
            return False
        probe = self._probe_sample('probe_speed_meta', torrent).get('speed')
        return probe is not None and probe >= self.FINISHER_MIN_MBPS

    def _hard_cooling(self, torrent):
        entry = self._schedule_entries('slow_hard_cooldown').get(torrent.hash, {})
        return (entry.get('added_on') == torrent.added_on and self._valid_epoch(entry.get('until'))
                and entry['until'] > time.time())

    def _track_threshold_resume(self, torrent):
        entries = self._schedule_entries('slow_hard_cooldown')
        previous = entries.get(torrent.hash, {})
        streak = previous.get('streak', 0) if previous.get('added_on') == torrent.added_on else 0
        if 'until' in previous and self._valid_epoch(previous['until']) and previous['until'] <= time.time():
            streak = 0
        entries[torrent.hash] = dict(added_on=torrent.added_on, streak=streak, resumed_at=time.time(),
                                     resume_bytes=getattr(torrent, 'downloaded', None),
                                     resume_active=getattr(torrent, 'time_active', None))
        self._save_schedule_entries('slow_hard_cooldown')

    @staticmethod
    def _is_explicit_zero_speed_limit(val):
        return type(val) in (int, float) and val == 0

    def _sample_hard_cooldown(self, torrent, valid, current, now):
        entry = self._schedule_entries('slow_hard_cooldown').get(torrent.hash, {})
        if entry.get('added_on') != torrent.added_on or 'resumed_at' not in entry:
            return
        downloaded = getattr(torrent, 'downloaded', None)
        previous = entry.get('low_last_bytes', entry.get('resume_bytes'))
        previous_ts = entry.get('low_last_ts', entry.get('low_reset_ts', entry['resumed_at']))
        count = entry.get('low_valid_samples', 0)
        if (not valid or not self._valid_counter(current) or current >= .05 or not self._valid_counter(downloaded)
                or not self._valid_counter(previous) or downloaded < previous or type(count) is not int or count < 0
                or not self._valid_epoch(previous_ts) or not 0 < now - previous_ts <= 450):
            for field in ('low_valid_samples', 'low_first_ts', 'low_last_ts', 'low_last_bytes'):
                entry.pop(field, None)
            entry['low_reset_ts'] = now
            return
        entry.setdefault('low_first_ts', now)
        entry.update(low_last_ts=now, low_last_bytes=downloaded, low_valid_samples=count + 1)

    def _track_threshold_pause(self, torrent, now, *, confirmed=False):
        entries = self._schedule_entries('slow_hard_cooldown')
        entry = entries.get(torrent.hash, {})
        if entry.get('added_on') != torrent.added_on or 'resumed_at' not in entry:
            return
        start = entry.pop('resume_bytes', None)
        resumed = entry.pop('resumed_at')
        downloaded = getattr(torrent, 'downloaded', None)
        ema = self._active_speed(torrent)
        sampled = self._schedule_entries('speed_ema_meta').get(torrent.hash, {}).get('ts', 0)
        slow = (self._valid_counter(start) and self._valid_counter(downloaded)
                and 0 <= downloaded - start < 5 * 1024 ** 2 and ema is not None and ema < .05
                and self._valid_epoch(resumed) and resumed < sampled <= now)
        entry['streak'] = entry.get('streak', 0) + 1 if slow else 0
        active = getattr(torrent, 'time_active', None)
        baseline = entry.pop('resume_active', None)
        first, last = entry.get('low_first_ts'), entry.get('low_last_ts')
        samples = entry.get('low_valid_samples', 0)
        long_slow = (confirmed and self._unfinished_pause(torrent) and slow and now - resumed >= 1800
                     and self._valid_counter(active) and self._valid_counter(baseline) and active - baseline >= 1800
                     and type(samples) is int and samples >= 5 and self._valid_epoch(first) and self._valid_epoch(last)
                     and first >= resumed and last - first >= 1500 and 0 <= now - last <= 450
                     and self._valid_counter(entry.get('low_last_bytes')) and downloaded >= entry['low_last_bytes'])
        for field in ('low_valid_samples', 'low_first_ts', 'low_last_ts', 'low_last_bytes', 'low_reset_ts'):
            entry.pop(field, None)
        if long_slow or entry['streak'] >= 2:
            entry['until'] = now + 3600
        self._save_schedule_entries('slow_hard_cooldown')

    def _trial_cooling(self, torrent) -> bool:
        if not self._fresh_fast_track:
            return False
        entry = self._schedule_entries('slow_trial_state').get(torrent.hash, {})
        return (entry.get('added_on') == torrent.added_on and self._valid_epoch(entry.get('until'))
                and entry['until'] > time.time())

    def _clear_slow_trial_open(self, torrent, *, save=True):
        entry = self._schedule_entries('slow_trial_state').get(torrent.hash, {})
        if entry.get('added_on') != torrent.added_on or not any(k in entry for k in self.SLOW_TRIAL_OPEN_KEYS):
            return False
        for field in self.SLOW_TRIAL_OPEN_KEYS:
            entry.pop(field, None)
        if save:
            self._save_schedule_entries('slow_trial_state')
        return True

    def _track_slow_trial_resume(self, torrent):
        entries = self._schedule_entries('slow_trial_state')
        prev = entries.get(torrent.hash, {})
        seq = int(prev.get('last_resume_seq', 0)) + 1 if prev.get('added_on') == torrent.added_on else 1
        active = getattr(torrent, 'time_active', None)
        downloaded = getattr(torrent, 'downloaded', None)
        entries[torrent.hash] = dict(
            added_on=torrent.added_on, last_resume_seq=seq, resume_seq=seq, resumed_at=time.time(),
            resume_active=active if self._valid_counter(active) else None,
            resume_bytes=downloaded if self._valid_counter(downloaded) else None,
            valid_samples=0, max_delta=0, first_sample_ts=0, last_sample_ts=0,
            last_speed_mbps=None, had_progress=False)
        if prev.get('added_on') == torrent.added_on and prev.get('zero_fail_streak'):
            entries[torrent.hash]['zero_fail_streak'] = prev['zero_fail_streak']
        self._save_schedule_entries('slow_trial_state')

    def _sample_slow_trial(self, torrent, valid, current, now):
        """返回本轮是否需要持久化。计数器重置后不能沿用原恢复基线。"""
        entries = self._schedule_entries('slow_trial_state')
        entry = entries.get(torrent.hash)
        if entry is None:
            return False
        if entry.get('added_on') != torrent.added_on:
            entries.pop(torrent.hash)
            return True
        if 'resumed_at' not in entry:
            return False
        downloaded = getattr(torrent, 'downloaded', None)
        start = entry.get('resume_bytes')
        active = getattr(torrent, 'time_active', None)
        baseline = entry.get('resume_active')
        bytes_known = self._valid_counter(downloaded) and self._valid_counter(start)
        active_known = self._valid_counter(active) and self._valid_counter(baseline)
        if (bytes_known and downloaded < start) or (active_known and active < baseline):
            return self._clear_slow_trial_open(torrent, save=False)
        if not valid or not bytes_known or (baseline is not None and not active_known):
            return False
        delta = downloaded - start
        entry['max_delta'] = max(entry.get('max_delta', 0), delta)
        if current >= self.SLOW_TRIAL_FAIL_MBPS or delta >= self.SLOW_TRIAL_FAIL_DELTA_BYTES:
            entry['had_progress'] = True
        if now != entry.get('last_sample_ts'):
            if not entry.get('first_sample_ts'):
                entry['first_sample_ts'] = now
            entry['valid_samples'] += 1
            entry['last_sample_ts'] = now
            entry['last_speed_mbps'] = current
        return True

    def _cleanup_slow_trials(self, tasks, info, dirty):
        entries = self._schedule_entries('slow_trial_state')
        if entries:
            for task in tasks:
                key = task.hash
                entry = entries.get(key)
                if not entry:
                    continue
                if getattr(task, 'progress', 0) >= 1.0:
                    entries.pop(key)
                    dirty = True
                elif (key not in info or not info[key][3]
                      or str(getattr(task, 'state', '')).lower() not in ('downloading', 'stalleddl', 'forceddl')):
                    dirty |= self._clear_slow_trial_open(task, save=False)
                elif (entry.get('added_on') == task.added_on and entry.get('had_progress')
                      and (self._active_speed(task) or 0) >= self.SLOW_RECOVER_SPEED_MBPS):
                    for field in ('until', 'failed_at', 'zero_fail_streak'):
                        if field in entry:
                            entry.pop(field)
                            dirty = True
        if dirty:
            self._save_schedule_entries('slow_trial_state')

    def _record_confirmed_pauses(self, sessions, now):
        if not self._fresh_fast_track or not sessions:
            return
        entries = self._schedule_entries('slow_trial_state')
        for key, added_on in sessions.items():
            entry = entries.get(key, {})
            if entry.get('added_on') != added_on:
                entry = dict(added_on=added_on)
            for field in self.SLOW_TRIAL_OPEN_KEYS:
                entry.pop(field, None)
            entry['paused_at'] = now
            entries[key] = entry
        self._save_schedule_entries('slow_trial_state')

    def _trial_rate_limited(self, torrent):
        limit = getattr(torrent, 'dl_limit', 0)
        return self._emergency_low_disk or (
            isinstance(limit, (int, float)) and not isinstance(limit, bool) and limit > 0)

    def _slow_trial_counters_valid(self, torrent, trial, guarded):
        baseline = trial.get('resume_active')
        active = getattr(torrent, 'time_active', None)
        start = trial.get('resume_bytes')
        downloaded = getattr(torrent, 'downloaded', None)
        maximum = trial.get('max_delta') or 0
        ema = self._active_speed(torrent)
        return (self._fresh_fast_track and trial.get('added_on') == torrent.added_on
                and not guarded and not self._trial_rate_limited(torrent)
                and self._valid_counter(baseline) and self._valid_counter(active) and active >= baseline
                and self._valid_counter(start) and self._valid_counter(downloaded)
                and self._valid_counter(maximum) and downloaded - start >= int(maximum)
                and ema is not None and ema < self.SLOW_TRIAL_FAIL_MBPS)

    def _slow_trial_failure_eligible(self, torrent, trial, now, *, guarded=False):
        if not self._slow_trial_counters_valid(torrent, trial, guarded):
            return False
        key = torrent.hash
        resumed = trial.get('resumed_at')
        active, baseline = torrent.time_active, trial['resume_active']
        downloaded, start = torrent.downloaded, trial['resume_bytes']
        samples = trial.get('valid_samples')
        first, last = trial.get('first_sample_ts'), trial.get('last_sample_ts')
        last_speed = trial.get('last_speed_mbps')
        raw = getattr(torrent, 'dlspeed', None)
        sampled = self._schedule_entries('speed_ema_meta').get(key, {}).get('ts')
        return (
            self._valid_epoch(resumed) and now - resumed >= self.SLOW_TRIAL_MIN_SECONDS
            and active - baseline >= self.SLOW_TRIAL_MIN_SECONDS
            and type(samples) is int and samples >= self.SLOW_TRIAL_MIN_SAMPLES
            and self._valid_epoch(first) and self._valid_epoch(last) and resumed <= first <= last <= now
            and last - first >= self.SLOW_TRIAL_MIN_SPAN_SECONDS and now - last <= self.SLOW_TRIAL_STALE_SAMPLE_SECONDS
            and (downloaded - start) / (1024 ** 2 * (active - baseline)) < self.SLOW_TRIAL_FAIL_MBPS
            and self._valid_counter(last_speed) and last_speed < self.SLOW_TRIAL_FAIL_MBPS
            and self._valid_counter(raw) and raw / 1024 ** 2 < self.SLOW_TRIAL_FAIL_MBPS
            and self._valid_epoch(sampled) and resumed < sampled <= now)

    def _slow_trial_still_failed(self, downloader, task):
        self._last_trial_changed_reason = None

        def cancel(reason):
            self._last_trial_changed_reason = reason
            return False

        live = self._session(downloader.qbc, task.hash)
        trial = self._schedule_entries('slow_trial_state').get(task.hash, {})
        if not live or live.added_on != task.added_on or self._session_paths(live) != self._session_paths(task):
            return cancel('session')
        if live.state.lower() not in ('downloading', 'stalleddl'):
            return cancel('state')
        if self._get_exclude_reason(live):
            return cancel('excluded')
        if live.progress >= self.FINISHER_PROGRESS:
            return cancel('finisher_progress')
        if live.hash in self._protected_hashes | self._recovering_hashes:
            return cancel('protected')
        if self._candidate_guard(live, self._read_upload_guards(), self._pending_hashes())[0]:
            return cancel('guard')
        if not self._is_explicit_zero_speed_limit(downloader.get_speed_limit()[0]):
            return cancel('speed_limit')
        if not self._slow_trial_failure_eligible(live, trial, time.time()):
            return cancel('not_eligible')
        if live.downloaded - task.downloaded >= self.SLOW_TRIAL_FAIL_DELTA_BYTES:
            return cancel('delta_jump')
        status, files = self._get_torrent_files_state(downloader, live.hash, read_only=True)
        if status != 'READY':
            return cancel('files_not_ready')
        finfo = self._download_file_info(live, files)
        if not finfo or finfo[0] <= self.FINISHER_LEFT_BYTES:
            return cancel('finisher_left')
        if finfo[4] > 0:
            return cancel('completing')
        evidence = self._evidence_cache.get(live.hash) or self._evidence_cache.get(live.hash.lower())
        if evidence and any(evidence.get(k) for k in ('blocked', 'guard_paused', 'guard_pause_pending')):
            return cancel('upload_blocked')
        return True

    def _finish_slow_trial_pause(self, torrent, now, wait_credit, *, confirmed=False, guarded=False) -> bool:
        if not self._fresh_fast_track:
            return False
        key = torrent.hash
        entries = self._schedule_entries('slow_trial_state')
        trial = entries.get(key, {}).copy()
        if confirmed is not True or not self._unfinished_pause(torrent):
            self._clear_slow_trial_open(torrent)
            return False
        if trial.get('added_on') != torrent.added_on or 'resumed_at' not in trial:
            self._record_confirmed_pauses({key: torrent.added_on}, now)
            return False

        entry = entries[key]
        self._clear_slow_trial_open(torrent, save=False)
        entry['paused_at'] = now
        failed = self._slow_trial_failure_eligible(torrent, trial, now, guarded=guarded)
        if failed:
            zero_source = (
                torrent.downloaded == trial['resume_bytes']
                and self._valid_counter(getattr(torrent, 'num_seeds', None)) and torrent.num_seeds == 0
                and self._valid_counter(getattr(torrent, 'num_complete', None)) and torrent.num_complete == 0
                and self._valid_counter(getattr(torrent, 'dlspeed', None)) and torrent.dlspeed == 0)
            streak = (int(entry.get('zero_fail_streak') or 0) + 1) if zero_source else 0
            if streak:
                entry['zero_fail_streak'] = streak
            else:
                entry.pop('zero_fail_streak', None)
            cooldown = (self.SLOW_TRIAL_ZERO_COOLDOWN_SECONDS
                        if streak >= 2 and self._is_confirmed_old_task(torrent, now)
                        else self.SLOW_TRIAL_COOLDOWN_SECONDS)
            entry.update(until=now + cooldown, failed_at=now)
            wait_credit[key] = dict(credit=0.0, ts=now)
            self._backoff_failed_replacement(torrent, now)
        elif (self._slow_trial_counters_valid(torrent, trial, guarded)
              and torrent.time_active - trial['resume_active'] < self.SLOW_TRIAL_MIN_SECONDS
              and torrent.time_active >= self.SLOW_MIN_ACTIVE_SECONDS and not trial.get('had_progress')):
            slow = self._schedule_entries('slow_backlog_state').get(key, {})
            if slow.get('added_on') == torrent.added_on and slow.get('confirmed_slow'):
                current = float((wait_credit.get(key) or {}).get('credit', 0.0))
                wait_credit[key] = dict(credit=round(min(current, self.SLOW_TRIAL_EARLY_CREDIT_CAP), 3), ts=now)
                fresh = (getattr(self, '_metrics', None) or {}).get('admission', {}).get('fresh')
                if fresh is not None:
                    fresh['trial_early_capped'] += 1
        self._save_schedule_entries('slow_trial_state')
        return failed

    def _ultra_slow_waiting(self, torrent, owners, switch, now):
        added = torrent.added_on
        if not self._fresh_fast_track or not self._valid_epoch(added) or owners.get(torrent.hash) != added:
            return False
        entry = self._schedule_entries('slow_trial_state').get(torrent.hash, {})
        paused_at = entry.get('paused_at') if entry.get('added_on') == added else None
        if not self._valid_epoch(paused_at) or not added <= paused_at <= now:
            paused_at = switch.get('ts')
            if (switch.get('action') != 'pause' or switch.get('added_on', added) != added
                    or switch.get('downloader', self._current_downloader) != self._current_downloader
                    or not self._valid_epoch(paused_at) or paused_at < added):
                return False
        return 0 <= now - paused_at < self.ULTRA_SLOW_WAIT_SECONDS

    def _quick_paused_candidates(self, torrents, guards, pending, switches, *, deadline=math.inf, recovery=False):
        owners = self._threshold_owners()
        paused = set(self.get_data('threshold_paused') or ())
        dead = self._schedule_entries('recent_dead')
        slow = self._schedule_entries('slow_backlog_state')
        fresh_slow_entries = self._schedule_entries('fresh_slow_state') if self._fresh_fast_track else {}
        misses = self._miss_tables()
        ranked = []
        now = time.time()
        for torrent in torrents:
            if time.monotonic() >= deadline:
                return []
            key = torrent.hash
            probe_owned = self._probe_owned(torrent)
            if (not torrent.added_on or key in self._metadata_hashes
                    or probe_owned and not recovery
                    or not probe_owned and (owners.get(key) != torrent.added_on or key not in paused)
                    or not self._unfinished_pause(torrent) or key in self._attempted_starts
                    or key in self._confirmed_dead | self._recovering_hashes | self._rebuild_slots
                    or self._get_exclude_reason(torrent) or self._deferred(torrent) or self._hard_cooling(torrent)
                    or self._trial_cooling(torrent) or self._zombie_resume_suppressed(torrent, deadline=deadline)):
                continue
            blocked, guard = self._candidate_guard(torrent, guards, pending)
            switch = switches.get(key, {})
            confirmed_slow = bool(slow.get(key, {}).get('added_on') == torrent.added_on and slow[key].get('confirmed_slow'))
            if (blocked or guard.get('unresolved') or guard.get('side_blocked') or guard.get('receipt_errors')
                    or (not recovery and confirmed_slow)
                    or dead.get(key, {}).get('added_on') == torrent.added_on and dead[key]['until'] > now
                    or (fresh_slow_entries.get(key, {}).get('added_on') == torrent.added_on
                        and fresh_slow_entries[key].get('until', 0) > now)
                    or switch.get('yield_pause') and switch.get('added_on') == torrent.added_on
                    and switch.get('downloader') == self._current_downloader
                    and now - switch.get('ts', 0) < self.SWITCH_COOLDOWN
                    or self._replacement_resume_hold(torrent, paused, miss=self._get_replacement_miss(key, scan_snapshot=misses), switch=switch)):
                continue
            ema = self._active_speed(torrent)
            probe = self._probe_sample('probe_speed_meta', torrent)
            tracker = self._probe_sample('probed_seeders', torrent)
            if recovery:
                if (self._fresh_fast_track and confirmed_slow and ema is not None and ema < self.SLOW_TRIAL_FAIL_MBPS
                        and self._is_confirmed_old_task(torrent, now) and self._candidate_size(torrent) > self.LARGE_TASK_BYTES):
                    continue
                if (switch.get('action') == 'pause' and self._valid_epoch(switch.get('ts'))
                        and 0 <= now - switch['ts'] < 300
                        and (switch.get('downloader') is None or switch.get('downloader') == self._current_downloader)
                        and (switch.get('added_on') is None or switch.get('added_on') == torrent.added_on)):
                    continue
                sunk_b = self._sunk_bytes(torrent)
                if sunk_b < self.SUNK_MIN_BYTES:
                    continue
                if probe.get('speed') == 0 and (ema is None or ema < 0.2):
                    continue
                live_seeds = max(
                    (getattr(torrent, f, 0) for f in ('num_seeds', 'connected_seeds')
                     if self._valid_counter(getattr(torrent, f, None))),
                    default=0,
                )
                tracker_seeds = (tracker['seeders'] if tracker.get('source') == 'tracker'
                                 and self._valid_counter(tracker.get('seeders')) else 0)
                total_seeds = max(live_seeds, tracker_seeds, self._schedule_seeders(torrent))
                if not confirmed_slow and ((ema is not None and ema >= 0.20)
                                           or ema is None and (probe.get('speed', 0) >= 0.20 or total_seeds >= 2)):
                    tier = 0
                elif (confirmed_slow and (sunk_b >= 2 * 1024 ** 3 or torrent.progress >= 0.70)
                      and ((ema is not None and ema >= 0.05) or live_seeds > 0 or tracker_seeds >= 2)):
                    tier = 1
                else:
                    continue
                est_rem = self._paused_remaining_bytes(torrent)
                sunk_ratio = sunk_b / max(sunk_b + est_rem, 1)
                finisher = (self._fresh_fast_track and est_rem <= self.FINISHER_LEFT_BYTES
                            and self._finisher_viable(torrent, confirmed_slow=confirmed_slow))
                if finisher:
                    tier = 0
                ranked.append((tier, not finisher, est_rem if finisher else 0, -(torrent.progress >= 0.70),
                               -sunk_ratio, -(ema or 0), -total_seeds, key, torrent))
                continue
            if probe.get('speed') == 0:
                continue
            if ema is not None:
                if ema < 2:
                    continue
            elif (probe or tracker.get('source') != 'tracker' or tracker['seeders'] < 5
                  or self._schedule_entries('speed_ema_meta').get(key, {}).get('added_on') == torrent.added_on):
                continue
            ranked.append((-(ema or 0), -tracker.get('seeders', 0), key, torrent))
        if recovery:
            return [(item[0], item[-1]) for item in sorted(ranked, key=lambda item: item[:8])]
        return [item[-1] for item in sorted(ranked, key=lambda item: item[:3])]

    def _schedule_entries(self, key):
        if key not in self._schedule_tables:
            self._schedule_tables[key] = self.get_data(key) or {}
        return self._schedule_tables[key].setdefault(self._current_downloader, {})

    def _save_schedule_entries(self, key):
        if self.save_data(key, self._schedule_tables[key]) is False:
            raise RuntimeError(f'保存调度状态失败 {key}')
        if key == 'probe_paused':
            self._probe_ownership_dirty = False
        if key == 'file_upload_guard':
            self._guard_dirty = False

    def _flush_guards(self):
        if self._guard_dirty:
            self._save_schedule_entries('file_upload_guard')

    def _save_guard_ownership(self, key):
        self._guard_dirty = True
        self._flush_guards()
        saved = (self.get_data('file_upload_guard') or {}).get(self._current_downloader, {}).get(key)
        if saved != self._schedule_entries('file_upload_guard')[key]:
            self._guard_dirty = True
            raise RuntimeError(f'上传保护归属未保存 {key}')

    @staticmethod
    def _unfinished_pause(torrent):
        return (str(getattr(torrent, 'state', '')).lower() in ('stoppeddl', 'pauseddl')
                and getattr(torrent, 'progress', 1) < 1)

    def _probe_owned(self, torrent):
        entry = self._schedule_entries('probe_paused').get(torrent.hash)
        return bool(entry and entry.get('added_on') == torrent.added_on and self._unfinished_pause(torrent))

    SESSION_TABLES = (
        'recovery_state_v2', 'file_upload_guard', 'metadata_wait', 'oversize_state', 'add_stopped_backoff',
        'probe_paused', 'probe_pause_pending', 'probed_seeders', 'probe_speed_meta', 'slow_backlog_state',
        'probe_unknown_streaks', 'replacement_resume_hold', 'speed_ema_meta', 'moved_shells_pending',
        'replacement_blocked', 'replacement_conflicts', 'moved_synced_state', 'recent_dead',
        'slow_hard_cooldown', 'slow_trial_state', 'replacement_submitted', 'replacement_miss_scoped',
        'replacement_dispatch_ts', 'wait_credit_meta', 'threshold_pause_pending',
        'zombie_library_waiting', 'zombie_zero_sources', 'replacement_origins',
        'meta_admitted', 'meta_escaped_reclaim', 'sunk_resident_cache', 'fresh_slow_state', 'zombie_stall_state',
    )

    def _prune_downloader_state(self, downloader_name, torrents):
        self._schedule_tables.clear()
        known = dict(self.get_data('downloader_hashes') or {})
        current = {torrent.hash for torrent in torrents}
        current.update(torrent_hash for torrent_hash, metadata in (self.get_data('partfile_pending') or {}).items()
                       if metadata.get('downloader') == downloader_name)
        shared = {torrent_hash for name, hashes in known.items()
                  if name != downloader_name for torrent_hash in hashes}
        added = {t.hash: getattr(t, 'added_on', 0) for t in torrents}
        rebuilt = self.get_data('partfile_rebuilt') or {}
        paused = {t.hash for t in torrents if self._unfinished_pause(t)}
        now = time.time()
        for key in self.SESSION_TABLES:
            data = self.get_data(key) or {}
            entries = data.get(downloader_name, {})
            kept = {}
            for h, value in entries.items():
                if h not in current:
                    continue
                if h in added and value.get('added_on', added[h]) != added[h]:
                    if key == 'replacement_resume_hold':
                        kept[h] = dict(added_on=added[h], released_miss_ts=value.get('miss_ts'))
                        continue
                    if key != 'file_upload_guard' or self._field(rebuilt.get(h), 'added_on') != added[h]:
                        continue
                    value = dict(value)
                    self._clear_guard_pause(value)
                    value.pop('confirmed_files', None)
                    value['added_on'] = added[h]
                if key in ('meta_admitted', 'meta_escaped_reclaim', 'sunk_resident_cache'):
                    if h not in added or value.get('added_on') != added[h]:
                        continue
                    if key == 'meta_admitted' and (
                            not self._valid_epoch(value.get('ts')) or not 0 <= now - value['ts'] < 300):
                        continue
                if key == 'add_stopped_backoff' and (value.get('until', 0) <= now or value.get('reason') == 'budget'):
                    continue
                if key in ('probe_paused', 'moved_shells_pending') and h not in paused:
                    continue
                if key == 'threshold_pause_pending' and (
                        not self._valid_epoch(value.get('ts')) or not 0 <= now - value['ts'] < self.THRESHOLD_PAUSE_PENDING_TTL):
                    continue
                if key == 'probe_pause_pending' and now - value.get('ts', 0) >= self.GUARD_PAUSE_PENDING_TTL:
                    continue
                if key in ('probed_seeders', 'probe_speed_meta') and now - value.get('ts', 0) >= self.PROBE_CACHE_TTL:
                    continue
                kept[h] = value
            if kept != entries:
                if key in ('speed_ema_meta', 'wait_credit_meta'):
                    legacy_key = key.removesuffix('_meta')
                    legacy = self.get_data(legacy_key) or {}
                    stale = entries.keys() - kept.keys() - shared
                    if stale.intersection(legacy):
                        self.save_data(legacy_key, {h: v for h, v in legacy.items() if h not in stale})
                if key == 'replacement_miss_scoped':
                    legacy = self.get_data('replacement_miss') or {}
                    stale = {h for h in entries.keys() - kept.keys()
                             if self._field(legacy.get(h), 'downloader') == downloader_name
                             or (self._field(legacy.get(h), 'downloader') is None and h not in shared)}
                    if stale and not self._save_replacement_misses({h: v for h, v in legacy.items() if h not in stale}):
                        continue
                if key == 'probe_speed_meta':
                    # 兼容初测值也曾写入 speed_ema 的数据，避免过期的零值永久阻止重测。
                    ema = self.get_data('speed_ema') or {}
                    expired = {h for h in entries.keys() - kept.keys() - shared
                               if h in ema and ema[h] == entries[h].get('speed')}
                    if expired:
                        self.save_data('speed_ema', {h: v for h, v in ema.items() if h not in expired})
                data[downloader_name] = kept
                self.save_data(key, data)
        owners = self.get_data('threshold_paused_owners') or {}
        scoped = owners.get(downloader_name, {})
        stale = {h for h, stamp in scoped.items() if h not in current or added.get(h, stamp) != stamp}
        if stale:
            self._save_threshold_paused(set(self._threshold_paused_hashes() or ()) - stale, torrents)
        gone = set(known.get(downloader_name, ())) - current - shared
        configured = set(self._downloaders or [downloader_name])
        snapshots = getattr(self, '_round_snapshots', {})
        snapshots[downloader_name] = current
        complete = bool(torrents) and hasattr(self, '_round_snapshots') and all(snapshots.get(name) for name in configured)
        active = set().union(*(snapshots.get(name, set()) for name in configured))
        for key in ('threshold_paused', 'speed_ema', 'wait_credit', 'oversize_notified',
                    'threshold_switch', 'error_torrents', 'moved_files_handled', 'replacement_miss'):
            data = self.get_data(key)
            if complete and isinstance(data, (dict, list)) and key in (
                    'speed_ema', 'wait_credit', 'oversize_notified', 'threshold_switch', 'replacement_miss'):
                gone_for_key = gone | (set(data) - active)
            else:
                gone_for_key = gone
            if isinstance(data, dict):
                if gone_for_key.intersection(data):
                    self.save_data(key, {torrent_hash: value for torrent_hash, value in data.items()
                                         if torrent_hash not in gone_for_key})
            elif isinstance(data, list) and gone_for_key.intersection(data):
                self.save_data(key, [torrent_hash for torrent_hash in data if torrent_hash not in gone_for_key])
        known[downloader_name] = sorted(current)
        self.save_data('downloader_hashes', known)
        self._backoff_table = None

    def _inc_metric(self, section, key, delta=1):
        metrics = getattr(self, '_metrics', None)
        if isinstance(metrics, dict) and isinstance(metrics.get(section), dict):
            bucket = metrics[section]
            bucket[key] = bucket.get(key, 0) + delta

    def _set_metric(self, section, key, value):
        metrics = getattr(self, '_metrics', None)
        if isinstance(metrics, dict) and isinstance(metrics.get(section), dict):
            metrics[section][key] = value

    def _update_metric(self, section, **kwargs):
        metrics = getattr(self, '_metrics', None)
        if isinstance(metrics, dict) and isinstance(metrics.get(section), dict):
            # Counter.update 会累加，快照字段必须覆盖。
            dict.update(metrics[section], kwargs)

    def _phase(self, name):
        if not isinstance(getattr(self, '_metrics', None), dict):
            return
        now = time.monotonic()
        if hasattr(self, '_phase_start'):
            self._inc_metric('phase_ms', self._phase_name, round((now - self._phase_start) * 1000))
        self._phase_name, self._phase_start = name, now

    def _admission_metric(self, key, count=1):
        self._inc_metric('admission', key, count)

    def _skip_probe(self, reason):
        self._set_metric('probe', 'skip_reason', reason)

    def _optimize_torrents_locked(self):
        self._metrics = dict(phase_ms=Counter(), admission=Counter(completed_owner_conflict=0,
                                                                  completed_shell_released=0,
                                                                  missing_history_backoff=0,
                                                                  recheck_full_reservations=0,
                                                                  recheck_seq_reservations=0,
                                                                  cross_round_checking_bytes=0,
                                                                  paused_recheck_avoided=0,
                                                                  replacement_deferred_orphan_risk=0),
                             rejected=Counter(completed_guard_blocked=0, missing_transfer_history=0,
                                              receipt_pending=0, sidecar_blocked=0),
                             probe=dict(candidates=0, checked=0, started=0, promoted=0, completed=0, slow=0, unknown=0,
                                        promotion_rejected=0, pre_force_missing=0, pre_force_paused=0,
                                        pre_force_readded=0, pre_force_other_state=0, post_sample_changed=0,
                                        partial_batch=0, confirmed_after_retry=0, skip_reason='no_downloader'))
        self._phase_name, self._phase_start = 'init', time.monotonic()
        try:
            return self._run_optimization()
        finally:
            self._phase('done')
            metrics = self._metrics if isinstance(self._metrics, dict) else {}
            probe = metrics.get('probe')
            if time.monotonic() >= self._round_deadline and not (isinstance(probe, dict) and probe.get('started')):
                self._skip_probe('deadline')
            logger.info('【下载调度】' + ' '.join(f'{key}={json.dumps(value, ensure_ascii=False)}'
                                                for key, value in metrics.items()))
            self._metrics = None
            self._cleanup_deadline = math.inf
            self.save_data('optimization_finished', time.time())

    def _run_optimization(self):
        self._zombie_deletes_this_run = 0
        self._zombie_metrics = Counter(dict.fromkeys((
            'candidate_resident_bytes', 'qb_removed', 'library_removed', 'reclaimed_confirmed',
            'reclaimed_bytes_confirmed', 'reclaim_pending', 'reclaim_pending_bytes'), 0))
        self._round_snapshots = {}
        self._cleanup_deadline = math.inf
        self._replacement_searches = self._dedupe_groups = self._dedupe_members = 0
        self._round_deadline = time.monotonic() + self.ROUND_TIME_BUDGET_SECONDS
        self._upload_pause_budget = self.UPLOAD_PAUSE_BUDGET
        logger.info("【QB种子优化】开始执行种子优化任务...")
        logger.info(f"【QB种子优化】配置的下载器: {self._downloaders}")
        
        if not self._downloaders:
            logger.error("【QB种子优化】错误：未配置下载器，无法执行优化任务")
            return
        
        total_zero_seed_removed = 0
        total_priority_boosted = 0
        self._current_downloader = None
        self._ai_calls_this_run = 0
        self._recovery_count = 0
        self._events = {'replaced': [], 'kept': [], 'deleted': [], 'moved': [], 'synced': []}
        self._last_free_gb = None
        self._threshold_paused_hashes()
        total_timeout_removed = 0
        total_error_removed = 0
        total_legacy_replaced = 0
        total_moved_removed = 0
        all_failed_torrents = []  # 收集所有重新下载失败的种子
        all_downloader_torrents = {}
        
        names = list(self._downloaders)
        if len(names) > 1:
            turn = int(self.get_data('replacement_downloader_turn') or 0) % len(names)
            names = names[turn:] + names[:turn]
            self.save_data('replacement_downloader_turn', (turn + 1) % len(names))
        cleanup_left = (max(self.REPLACEMENT_SEARCH_ROUND_BUDGET_SECONDS, self.ZOMBIE_SEARCH_ROUND_BUDGET_SECONDS)
                        if self._zombie_clean_active() else self.REPLACEMENT_SEARCH_ROUND_BUDGET_SECONDS)
        for position, downloader_name in enumerate(names):
            logger.info(f"【QB种子优化】开始处理下载器: {downloader_name}")
            
            try:
                self._phase('snapshot')
                self._skip_probe('snapshot_failed')
                logger.debug(f"【QB种子优化】获取下载器实例: {downloader_name}")
                downloader_obj = self.__get_downloader(downloader_name)
                if not downloader_obj:
                    logger.error(f"【QB种子优化】获取下载器失败: {downloader_name}")
                    continue

                self._current_downloader = downloader_name
                self._reset_run_state()
                self._load_zombie_intent_protection(downloader_name)
                self._load_temp_path(downloader_obj)
                self._refresh_spool()
                reconcile_deadline = min(self._round_deadline - 45, time.monotonic() + 20)
                reconciled = self._reconcile_replacement_pending(downloader_obj, downloader_name,
                                                                  skip_zombie=True, deadline=reconcile_deadline)
                for result in reconciled.values():
                    if result['status'] == 'failed':
                        all_failed_torrents.append(result)
                    elif result['status'] == 'replaced':
                        total_zero_seed_removed += int(result['source'] == 'zero')
                        total_timeout_removed += int(result['source'] == 'timeout')
                        total_error_removed += int(result['source'] == 'error')
                        total_legacy_replaced += int(result['source'] == 'legacy')
                self._protected_hashes.update(self._recover_partfile_pending(
                    downloader_obj, downloader_name, deadline=reconcile_deadline))
                emergency_low_disk = self._check_downloader_low_disk(downloader_obj, downloader_name)
                self._emergency_low_disk = emergency_low_disk
                logger.info(f"【QB种子优化】开始获取种子列表: {downloader_name}")
                # 获取所有种子
                all_ownership_torrents, error = downloader_obj.get_torrents()
                if error or all_ownership_torrents is None:
                    logger.error(f"【QB种子优化】获取下载器:{downloader_name}种子失败: {error}")
                    continue

                self._ownership_torrents = list(all_ownership_torrents)
                all_downloader_torrents[downloader_name] = self._ownership_torrents
                self._phase('guards')
                self._reconcile_zombie_delete_intents(downloader_obj, downloader_name, self._ownership_torrents)
                self._prune_downloader_state(downloader_name, self._ownership_torrents)
                self._release_active_escaped_ownership(self._ownership_torrents)
                self._recheck_threshold_pause_pending(self._ownership_torrents)
                try:
                    self._audit_diskless_completed(downloader_obj, self._ownership_torrents)
                except Exception as error:
                    logger.warning(f'无盘完成任务统计失败 {downloader_name} ({type(error).__name__})')
                self._batch_guards = True
                self._recheck_probe_paused(self._ownership_torrents)
                self._cache_mp_sources(self._ownership_torrents)
                self._recheck_upload_guard_paused(downloader_obj, self._ownership_torrents)
                total_moved_removed += self._review_moved_shells(downloader_obj, self._ownership_torrents)
                self._apply_spool_guard(downloader_obj, self._ownership_torrents)
                self._schedule_metadata(downloader_obj, self._ownership_torrents, defer_if_sunk=True)
                actionable_torrents = self._alive(self._ownership_torrents)
                self._phase('history')
                self._prefetch_transfer_records(downloader_obj, actionable_torrents)
                self._phase('evidence')
                for torrent in actionable_torrents:
                    self._upload_blocked(downloader_obj, torrent)
                self._flush_guards()
                self._flush_sunk_resident()
                if self._zombie_clean_active():
                    self._update_zombie_stall_state(downloader_obj, self._ownership_torrents)
                if self._has_pending_zombie:
                    zombie_reconcile_deadline = min(self._round_deadline - 45, time.monotonic() + 15)
                    late = self._reconcile_replacement_pending(downloader_obj, downloader_name,
                                                               only_zombie=True, deadline=zombie_reconcile_deadline)
                    all_failed_torrents.extend(row for row in late.values() if row['status'] == 'failed')
                all_torrents = self._alive(actionable_torrents)
                total = len(self._ownership_torrents)
                schedulable = len(self._alive(self._ownership_torrents, include_add_stopped=True))
                logger.info(f"【QB种子优化】{downloader_name} qB总计 {total} 个（可操作 {len(all_torrents)}，"
                            f"添加即停止待调度 {schedulable - len(all_torrents)}，受保护/排除 {total - schedulable}）")
                self._update_metric('admission', total=total, actionable=schedulable)
                if not schedulable:
                    if (self._enable_download_threshold and not self._qb_stop_on_metadata
                            and (self._deferred_metadata_start
                                 or any(t.state.lower() in ('metadl', 'forcedmetadl') for t in self._ownership_torrents))):
                        free_gb = self._get_free_space_gb(downloader_obj)
                        if not self._valid_counter(free_gb):
                            self._run_deferred_metadata_starts(
                                downloader_obj, self._ownership_torrents, block_auto_payload=True)
                        elif self._deferred_metadata_start:
                            owned_bytes, _, _ = self._owned_paused_sunk_inventory(
                                self._ownership_torrents, conservative_unverified_probe=True)
                            recovery = self._disk_recovery_state(free_gb, owned_bytes)
                            max_meta = self.HIGH_SUNK_MAX_NEW_PER_RUN if recovery['high_sunk'] else None
                            self._run_deferred_metadata_starts(
                                downloader_obj, self._ownership_torrents, max_meta_starts=max_meta)
                    self._skip_probe('spool_frozen' if self._spool_frozen else 'empty')
                    self._backlog_mode(0)
                    total_moved_removed += self._finish_moved_shells(downloader_obj)
                    if self._enable_diskless_shell_clean and self._paths_known:
                        self._cleanup_deadline = min(self._round_deadline - 45, time.monotonic() + self.DISKLESS_SHELL_CLEAN_SECONDS)
                        total_moved_removed += self._clean_diskless_completed_shells(
                            downloader_obj, self._ownership_torrents, downloader_name)
                    logger.info(f"【QB种子优化】下载器:{downloader_name}没有可操作种子")
                    if self._ownership_torrents and not emergency_low_disk:
                        self._monitor_disk_and_io(downloader_obj, downloader_name, self._ownership_torrents)
                    self._maybe_release_low_disk_limit(downloader_obj, downloader_name)
                    continue

                # 统计种子状态
                downloading_count = len([t for t in all_torrents if self._is_downloading_state(t)])
                uploading_count = len([t for t in all_torrents if self._is_uploading_state(t)])
                logger.info(f"【QB种子优化】下载中: {downloading_count}, 做种中: {uploading_count}")
                
                # 添加状态分布统计
                state_distribution = {}
                for torrent in all_torrents:
                    state = getattr(torrent, 'state', 'unknown')
                    state_distribution[state] = state_distribution.get(state, 0) + 1
                
                logger.info(f"【QB种子优化】状态分布: {state_distribution}")
                
                # 显示前几个下载中种子的详细信息
                downloading_torrents = [t for t in all_torrents if self._is_downloading_state(t)]
                logger.info(f"【QB种子优化】前5个下载中种子详情:")
                for i, torrent in enumerate(downloading_torrents[:5], 1):
                    seeder_count = self._get_seeder_count(torrent)
                    logger.info(f"  {i}. {torrent.name}")
                    logger.info(f"     - 状态: {getattr(torrent, 'state', 'unknown')}")
                    logger.info(f"     - 做种数: {seeder_count}")
                    logger.info(f"     - 原始字段: num_complete={getattr(torrent, 'num_complete', 'N/A')}, num_seeds={getattr(torrent, 'num_seeds', 'N/A')}")
                
                # 执行各项优化
                logger.info(f"【QB种子优化】开始执行优化操作...")
                # 每一步都基于剔除了前面步骤已删除种子的列表，避免重复处理和空间计算错误
                self._phase('cleanup')
                cleanup_start = time.monotonic()
                searches_left = max(0, self.MAX_REPLACEMENT_SEARCHES_PER_ROUND - self._replacement_searches)
                slices = max(1, min(len(names) - position, searches_left))
                self._search_limit = self._replacement_searches + math.ceil(searches_left / slices)
                self._cleanup_deadline = min(self._round_deadline - 45, cleanup_start + cleanup_left / slices)
                pre_dup_removed = 0
                if self._enable_moved_clean:
                    pre_dup_removed = self._clean_already_in_library_new_torrents(downloader_obj, self._alive(all_torrents))
                    self._sync_moved_files(downloader_obj, self._alive(all_torrents))
                self._dedupe_torrents(downloader_obj, self._ownership_torrents)
                available = self._alive(all_torrents)
                cleanup = self._scan_replacements(downloader_obj, available, downloader_name)
                zero_seed_removed, zero_seed_failed = cleanup['zero']
                timeout_removed, timeout_failed = cleanup['timeout']
                if 'zombie' in cleanup:
                    all_failed_torrents.extend(cleanup['zombie'][1])
                self._clean_unrecognized_torrents(
                    downloader_obj, self._alive(all_torrents), downloader_name)
                moved_removed = pre_dup_removed + self._clean_moved_torrents(
                    downloader_obj, self._alive(all_torrents), downloader_name)
                if self._enable_diskless_shell_clean and self._paths_known:
                    moved_removed += self._clean_diskless_completed_shells(
                        downloader_obj, self._ownership_torrents, downloader_name)
                self._phase('recovery')
                error_removed, error_failed = self._handle_error_torrents(
                    downloader_obj, self._alive(all_torrents), downloader_name)
                free_gb = self._get_free_space_gb(downloader_obj)
                cleanup_left = max(0, cleanup_left - (time.monotonic() - cleanup_start))
                self._phase('priority')
                skip_priority = emergency_low_disk or not self._disk_capacity(free_gb)
                priority_boosted = 0 if skip_priority else self._boost_priority_torrents(
                    downloader_obj, self._alive(all_torrents), downloader_name)

                self._phase('io')
                # 执行磁盘空间和I/O监控（紧急低盘时已锁最低速，无需重复采样20秒）
                if not emergency_low_disk:
                    self._monitor_disk_and_io(downloader_obj, downloader_name, self._ownership_torrents)

                # 执行下载阈值控制（优先级调整后状态已变化，重新获取种子列表）
                self._phase('refresh')
                self._skip_probe('refresh_failed')
                fresh_torrents, fresh_error = downloader_obj.get_torrents()
                if not fresh_error and fresh_torrents is not None:
                    self._ownership_torrents = list(fresh_torrents)
                    self._begin_refresh(self._ownership_torrents)
                    self._collect_escaped_metadata(self._ownership_torrents)
                    self._release_active_escaped_ownership(self._ownership_torrents)
                    self._apply_spool_guard(downloader_obj, self._ownership_torrents)
                    self._cache_mp_sources(self._ownership_torrents)
                    self._manage_download_threshold(
                        downloader_obj, self._alive(self._ownership_torrents, include_add_stopped=True), downloader_name)
                    total_moved_removed += self._moved_removed

                self._phase('finish')
                # 在超额种子暂停完毕后再评估是否达到安全水位解除紧急限速
                self._maybe_release_low_disk_limit(downloader_obj, downloader_name)
                self._last_free_gb = self._get_free_space_gb(downloader_obj)
                
                total_zero_seed_removed += zero_seed_removed
                total_priority_boosted += priority_boosted
                total_timeout_removed += timeout_removed
                total_error_removed += error_removed
                total_moved_removed += moved_removed
                
                # 收集重新下载失败信息
                all_failed_torrents.extend(zero_seed_failed)
                all_failed_torrents.extend(timeout_failed)
                all_failed_torrents.extend(error_failed)
                
                logger.info(f"【QB种子优化】{downloader_name} 优化完成:")
                logger.info(f"  - 清理下载中无人做种: {zero_seed_removed}个")
                logger.info(f"  - 综合评分优化: {priority_boosted}个")
                logger.info(f"  - 清理慢速下载: {timeout_removed}个")

            except Exception as e:
                self._skip_probe('exception')
                logger.error(f"【QB种子优化】处理下载器 {downloader_name} 时发生异常：{str(e)}")
                import traceback
                logger.error(f"【QB种子优化】异常详情: {traceback.format_exc()}")
            finally:
                if downloader_name in all_downloader_torrents:
                    gone = self._removed_hashes | self._external_gone_hashes
                    all_downloader_torrents[downloader_name] = [
                        task for task in self._ownership_torrents if task.hash not in gone]
                self._flush_backoff()
                self._flush_guards()
                self._batch_guards = False
        
        # 输出总结信息到日志
        logger.info(f"【QB种子优化】所有下载器处理完成，总计:")
        logger.info(f"  - 清理下载中无人做种: {total_zero_seed_removed}个")
        logger.info(f"  - 综合评分优化: {total_priority_boosted}个")
        logger.info(f"  - 清理慢速下载: {total_timeout_removed}个")
        logger.info(f"  - 清理僵尸半成品: {self._zombie_metrics['qb_removed']}个，"
                    f"删除请求 {self._zombie_deletes_this_run} 次，{json.dumps(self._zombie_metrics)}")
        if self._zombie_clean_active() or any(self._zombie_metrics.values()):
            self._set_metric('admission', 'zombie', dict(self._zombie_metrics))
        logger.info(f"  - 清理长期报错种子: {total_error_removed}个")
        if total_legacy_replaced:
            logger.info(f"  - 旧版待确认换种完成: {total_legacy_replaced}个")
        logger.info(f"  - 清理已整理移走的种子: {total_moved_removed}个")
        logger.info(f"  - 重新下载失败: {len(all_failed_torrents)}个")
        
        self._send_run_summary()
        self._old_zero_diagnostics(all_downloader_torrents)
        if all_downloader_torrents:
            self._emit_identity_unconfirmed_digest(all_downloader_torrents)

    # ---------------- 通知 ----------------
    NOTIFY_KINDS = {
        'summary': '清理汇总（替换/保留/删除）',
        'threshold': '阈值控制暂停/恢复',
        'limit': '磁盘/IO限速与恢复',
        'error': '报错种子提醒',
        'oversize': '超出可用空间的种子',
        'identity': '身份未核实汇总',
    }
    DEFAULT_SUMMARY_TITLE = "🧹 {前缀}｜{摘要}"
    DEFAULT_SUMMARY_BODY = "🖥 下载器：{下载器}　💾 剩余：{剩余空间}\n⏰ {时间}\n{替换列表}{保留列表}{删除列表}{同步列表}{整理列表}"
    DEFAULT_SUMMARY_BODY_COMPACT = "💾 剩余 {剩余空间} · ⏰ {时间}\n{替换列表}{保留列表}\n{删除列表}{同步列表}{整理列表}"
    COMPACT_NAME_LENGTH = 24
    COMPACT_MAX_ITEMS = 8

    class _SafeDict(dict):
        def __missing__(self, key):
            return '{' + key + '}'

    def _short(self, name) -> str:
        name = str(name or '')
        limit = max(self._notify_name_length, 10)
        if self._notify_compact:
            limit = min(limit, self.COMPACT_NAME_LENGTH)
        return name if len(name) <= limit else name[:limit - 1] + '…'

    def _name(self, name) -> str:
        """通知中的种子名：等宽显示，避免 TG Markdown 把 _ * [] 当成格式，点击可复制"""
        return f"`{self._short(name).replace('`', '')}`"

    @staticmethod
    def _brief(info: dict) -> str:
        """种子关键信息：大小 · 进度 · 分类/标签"""
        parts = [StringUtils.str_filesize(info.get('size') or 0)]
        if info.get('progress') is not None:
            parts.append(f"进度 {info['progress'] * 100:.0f}%")
        if info.get('category'):
            parts.append(f"分类 {info['category']}")
        return ' · '.join(parts)

    KEY_LINE_MARKS = ('↳', '✗', '原因：', '处理：')

    def _compact_item(self, item: str) -> str:
        """把多行记录压成一行：名称 + 最关键的一条信息"""
        lines = [l.strip() for l in str(item).split('\n') if l.strip()]
        if not lines:
            return ''
        head, rest = lines[0], lines[1:]
        key = next((l for mark in self.KEY_LINE_MARKS for l in rest if l.startswith(mark)), rest[0] if rest else '')
        if key.startswith('↳'):
            key = '→ ' + key[1:].strip().split('  ')[0]
        key = key.replace('原因：', '').replace('处理：', '')
        if len(key) > 36:
            key = key[:35] + '…'
        return f"{head}｜{key}" if key else head

    def _count_or_section(self, header: str, lines: list, short_header: str = None) -> str:
        """精简模式只给数量，详细模式列出每个种子"""
        if not lines:
            return ''
        if self._notify_compact:
            return f"{short_header or header} {len(lines)} 个\n"
        return self._section(header, lines)

    def _section(self, header: str, lines: list) -> str:
        if not lines:
            return ''
        limit = max(self._notify_max_items, 1)
        if self._notify_compact:
            limit = min(limit, self.COMPACT_MAX_ITEMS)
            lines = [self._compact_item(l) for l in lines]
            header = header.split('（')[0].split('，')[0]
        shown = lines[:limit]
        text = f"\n{header}（{len(lines)}）\n" + "\n".join(shown)
        if len(lines) > len(shown):
            text += f"\n…另有 {len(lines) - len(shown)} 个"
        return text + "\n"

    def _render(self, template: str, default: str, values: dict) -> str:
        for tpl in (template, default):
            if not tpl:
                continue
            try:
                return tpl.format_map(self._SafeDict(values)).strip()
            except Exception as e:
                logger.warning(f"【通知】模板格式有误，改用默认模板: {e}")
        return ''

    def _send(self, kind: str, title: str, text: str):
        if not self._notify or kind not in self._notify_types:
            return
        try:
            self.post_message(mtype=NotificationType.Manual, title=title, text=(text or '').strip())
        except Exception as e:
            logger.warning(f"【通知】发送失败: {e}")

    def _identity_miss(self, tables, downloader, task, now):
        scoped = tables['replacement_miss_scoped'].get(downloader, {})
        legacy = tables['replacement_miss'].get(task.hash, {})
        miss = scoped.get(task.hash, legacy)
        if (not isinstance(miss, Mapping) or miss.get('cleared') or miss.get('reason') != self.IDENTITY_UNCONFIRMED
                or miss.get('downloader', downloader if task.hash in scoped else None) != downloader
                or not self._valid_epoch(getattr(task, 'added_on', None)) or miss.get('added_on') != task.added_on
                or not self._valid_epoch(miss.get('ts')) or not task.added_on <= miss['ts'] <= now):
            return None
        if (isinstance(legacy, Mapping) and legacy.get('downloader') == downloader
                and legacy.get('added_on') == task.added_on and self._valid_epoch(legacy.get('ts'))
                and miss['ts'] < legacy['ts'] <= now):
            return legacy if legacy.get('reason') == self.IDENTITY_UNCONFIRMED and not legacy.get('cleared') else None
        return miss

    def _old_zero_diagnostics(self, all_downloader_torrents):
        now = time.time()
        tables = self._miss_tables()
        owners = self.get_data('threshold_paused_owners') or {}
        counts = dict(exact_zero_managed=0, exact_zero_unmanaged=0, tiny_partial_lt_256m=0, identity_blocked=0)
        for downloader, torrents in all_downloader_torrents.items():
            scoped = owners.get(downloader, {})
            for task in torrents:
                if (not self._valid_counter(getattr(task, 'progress', None)) or not self._unfinished_pause(task)
                        or not self._valid_epoch(getattr(task, 'added_on', None)) or now - task.added_on <= 72 * 3600):
                    continue
                seeds = (getattr(task, 'num_seeds', None), getattr(task, 'num_complete', None))
                downloaded = getattr(task, 'downloaded', None)
                completed = getattr(task, 'completed', None)
                if not self._valid_counter(downloaded) or not all(self._valid_counter(n) and n == 0 for n in seeds):
                    continue
                if task.progress == 0 and downloaded == 0 and self._valid_counter(completed) and completed == 0:
                    managed = scoped.get(task.hash) == task.added_on
                    counts['exact_zero_managed' if managed else 'exact_zero_unmanaged'] += 1
                elif 0 < downloaded < 256 * 1024 ** 2:
                    counts['tiny_partial_lt_256m'] += 1
                else:
                    continue
                if self._identity_miss(tables, downloader, task, now):
                    counts['identity_blocked'] += 1
        self._set_metric('admission', 'old_zero_diag', counts)
        if any(counts.values()):
            logger.info('【老零进度诊断】' + json.dumps(counts))

    def _identity_digest_name(self, name):
        try:
            meta = MetaInfo(name)
            title = self._short(meta.name or name)
            year = getattr(meta, 'year', None)
            seasons = ''.join(f'S{int(n):02d}' for n in getattr(meta, 'season_list', None) or [])
            episodes = ''.join(f'E{int(n):02d}' for n in getattr(meta, 'episode_list', None) or [])
            return ' '.join(filter(None, (title, str(year or ''), seasons + episodes)))
        except Exception:
            return self._short(name)

    def _emit_identity_unconfirmed_digest(self, all_downloader_torrents):
        now = time.time()
        tables = self._miss_tables()
        pending = self.get_data('replacement_pending') or {}
        pending_new = {(row.get('downloader'), row.get('new_hash')): row.get('new_added_on')
                       for row in pending.values() if isinstance(row, Mapping) and row.get('new_hash')}
        members = {}
        for downloader, torrents in all_downloader_torrents.items():
            for task in torrents:
                if not self._valid_counter(getattr(task, 'progress', None)) or task.progress >= 1:
                    continue
                miss = self._identity_miss(tables, downloader, task, now)
                if not miss:
                    continue
                if ((downloader, task.hash) in pending_new
                        and pending_new[downloader, task.hash] in (None, task.added_on)):
                    continue
                entry = pending.get(task.hash)
                if (isinstance(entry, Mapping) and entry.get('downloader', downloader) == downloader
                        and entry.get('old_added_on', task.added_on) == task.added_on):
                    continue
                members[downloader, task.hash, task.added_on, miss['reason']] = (task, miss)

        state_key = 'identity_unconfirmed_digest'
        previous = self.get_data(state_key) or {}
        if not members:
            if previous.get('fingerprint') and set(self._downloaders or ()) <= all_downloader_torrents.keys():
                self.save_data(state_key, dict(fingerprint='', last_ts=now))
            return
        ordered = sorted(members)
        fingerprint = hashlib.sha256(json.dumps(ordered).encode()).hexdigest()
        interval = (self.IDENTITY_DIGEST_UNCHANGED_SECONDS if fingerprint == previous.get('fingerprint')
                    else self.IDENTITY_DIGEST_CHANGED_SECONDS)
        last_ts = previous.get('last_ts')
        if previous.get('fingerprint') and self._valid_epoch(last_ts) and 0 <= now - last_ts < interval:
            return
        lines = []
        for member in ordered:
            task, miss = members[member]
            stamp = datetime.fromtimestamp(miss['ts']).strftime('%Y-%m-%d %H:%M:%S')
            lines.append(f"• {member[0]} | {self._identity_digest_name(task.name)} | "
                         f"失败 {miss.get('count', 1)} 次 | 来源 {miss.get('source') or '未记录'} | 最近 {stamp}")
        title = f'{self._notify_prefix}｜身份未核实汇总（{len(lines)} 项）'
        body = '\n'.join(lines)
        logger.info(f'【身份异常汇总】{title}\n{body}')
        self._send('identity', title, body)
        self.save_data(state_key, dict(fingerprint=fingerprint, last_ts=now))

    def _send_run_summary(self):
        events = self._events
        if not any(events.values()):
            logger.info("【QB种子优化】本次没有替换/保留/删除，无需发送汇总通知")
            return
        if self._notify_compact and not (events['replaced'] or events['kept'] or events['deleted']):
            # 精简模式：已整理清理、跳过已整理集数属于日常维护，只记日志不推送
            logger.info(f"【QB种子优化】日常清理（已整理{len(events['moved'])}个，跳过已整理集数{len(events['synced'])}个），不推送通知")
            return
        values = {
            '前缀': self._notify_prefix,
            '替换数': len(events['replaced']),
            '保留数': len(events['kept']),
            '删除数': len(events['deleted']),
            '替换列表': self._section("♻️ 已替换为新资源", events['replaced']),
            '保留列表': self._section("⚠️ 未找到替代资源，已保留原种子", events['kept']),
            '删除列表': self._count_or_section("🗑️ 已删除", events['deleted']),
            '整理数': len(events['moved']),
            '同步数': len(events['synced']),
            '同步列表': self._count_or_section("🔀 季包部分集数已整理，跳过这些文件继续下载", events['synced'], "🔀 跳过已整理集数"),
            '摘要': ' · '.join(f"{label} {len(events[key])}" for label, key in
                               [('替换', 'replaced'), ('保留', 'kept'), ('删除', 'deleted'), ('跳过已整理文件', 'synced'), ('已整理', 'moved')] if events[key]),
            '整理列表': self._count_or_section("📤 文件已被MP整理移走，清理种子记录", events['moved'], "📤 已整理清理"),
            '下载器': ', '.join(self._downloaders),
            '剩余空间': f"{self._last_free_gb:.1f}G" if self._last_free_gb is not None else '未知',
            '时间': datetime.now().strftime('%m-%d %H:%M'),
        }
        title = self._render(self._notify_summary_title, self.DEFAULT_SUMMARY_TITLE, values)
        body = self._render(self._notify_summary_body,
                            self.DEFAULT_SUMMARY_BODY_COMPACT if self._notify_compact else self.DEFAULT_SUMMARY_BODY, values)
        self._send('summary', title, body)

    @staticmethod
    def _bounded_rpc(fn, deadline, *args, **kwargs):
        if not math.isfinite(deadline):
            return fn(*args, **kwargs)
        wait = deadline - time.monotonic()
        if wait <= 0 or not _TRACKER_RPC_SEM.acquire(timeout=wait):
            return None
        outcome = {}

        def run():
            try:
                outcome['value'] = fn(*args, **kwargs)
            except Exception as error:
                outcome['error'] = error
            finally:
                _TRACKER_RPC_SEM.release()

        try:
            if time.monotonic() >= deadline:
                _TRACKER_RPC_SEM.release()
                return None
            worker = threading.Thread(target=run, daemon=True, name='QbOptimizerPlus-scan')
            worker.start()
        except Exception:
            _TRACKER_RPC_SEM.release()
            raise
        wait = max(0.0, deadline - time.monotonic())
        worker.join(wait)
        if worker.is_alive() or time.monotonic() >= deadline:
            return None
        if 'error' in outcome:
            raise outcome['error']
        return outcome.get('value')

    SCAN_TABLES = (
        'recent_dead', 'replacement_miss_scoped', 'replacement_miss', 'replacement_dispatch_ts',
        'moved_synced_state', 'partfile_pending', 'replacement_pending', 'replacement_submitted',
        'replacement_blocked', 'file_upload_guard', 'speed_ema_meta', 'slow_hard_cooldown',
        'probe_paused', 'probe_pause_pending', 'moved_shells_pending', 'add_stopped_backoff',
        'threshold_paused', 'threshold_paused_owners', 'replacement_scan_cursor', 'replacement_queue_turn',
    )

    def _build_scan_snapshot(self, deadline):
        snapshot = {}
        for table in self.SCAN_TABLES:
            if time.monotonic() >= deadline:
                return None
            try:
                value = self._bounded_rpc(self.get_data, deadline, table)
            except Exception as error:
                logger.warning(f'读取换种扫描状态失败 {table}: {error}')
                return None
            if time.monotonic() >= deadline:
                return None
            snapshot[table] = value or {}
        if time.monotonic() >= deadline:
            return None
        try:
            resident = self._bounded_rpc(self.get_data, deadline, 'sunk_resident_cache')
        except Exception as error:
            logger.warning(f'读取驻留字节缓存失败: {error}')
            return None
        if time.monotonic() >= deadline:
            return None
        snapshot['_sunk_resident_cache'] = resident or {}
        if self._zombie_clean_active():
            for table in ('slow_backlog_state', 'zombie_stall_state', 'spool_paused'):
                try:
                    snapshot['_' + table] = self._bounded_rpc(self.get_data, deadline, table) or {}
                except Exception:
                    return None
                if time.monotonic() >= deadline:
                    return None
        return snapshot

    def _scan_replacements(self, downloader_obj, torrents, name):
        queues = {'zero': [], 'timeout': []}
        enabled = {'zero': self._enable_zero_seed_clean,
                   'timeout': self._enable_timeout_clean and not self._emergency_low_disk}
        if self._zombie_clean_active():
            enabled['zombie'] = True
            queues['zombie'] = []
        end = self._cleanup_deadline - 22.0
        if not any(enabled.values()) or time.monotonic() >= end:
            return self._run_replacement_queues(downloader_obj, torrents, [], [])
        snapshot = self._scan_snapshot = self._build_scan_snapshot(end)
        if snapshot is None:
            return self._run_replacement_queues(downloader_obj, torrents, [], [])
        turns = snapshot['replacement_queue_turn']
        ring = tuple(enabled)
        raw_turn = turns.get(name, 'zero')
        self._queue_first = raw_turn if raw_turn in ring else ring[0]
        offset = ring.index(self._queue_first)
        ring = ring[offset:] + ring[:offset]
        turns[name] = ring[1]
        self._scan_dirty.add('replacement_queue_turn')
        sources = [source for source in ring if enabled[source]]
        scanners = {'zero': self._clean_zero_seed_torrents, 'timeout': self._clean_timeout_torrents,
                    'zombie': self._clean_zombie_torrents}
        now = time.monotonic()
        scan_total = max(0.0, end - now)
        try:
            for index, source in enumerate(sources):
                deadline = end if index + 1 == len(sources) else now + scan_total * (index + 1) / len(sources)
                scan = scanners[source]
                queues[source] = scan(downloader_obj, torrents, name, collect=True, deadline=deadline,
                                      scan_snapshot=snapshot)
        except Exception:
            self._flush_scan()
            raise
        if 'zombie' in queues:
            return self._run_replacement_queues(downloader_obj, torrents, queues['zero'], queues['timeout'], queues['zombie'])
        return self._run_replacement_queues(downloader_obj, torrents, queues['zero'], queues['timeout'])

    def _scan_order(self, tasks, source, snapshot):
        if snapshot is None or not tasks:
            return tasks
        cursors = snapshot['replacement_scan_cursor'].setdefault(self._current_downloader, {})
        offset = cursors.get(source, 0) % len(tasks)
        cursors[source] = (offset + 1) % len(tasks)
        self._scan_dirty.add('replacement_scan_cursor')
        return tasks[offset:] + tasks[:offset]

    def _advance_scan(self, snapshot, source, checked, total):
        if snapshot is not None and total and 1 < checked < total:
            cursors = snapshot['replacement_scan_cursor'][self._current_downloader]
            cursors[source] = (cursors[source] + checked - 1) % total

    def _flush_scan(self):
        if self._scan_snapshot is not None:
            for table in self._scan_dirty:
                try:
                    if self.save_data(table, self._scan_snapshot[table]) is False:
                        logger.warning(f'换种扫描状态保存失败 {table}')
                    self._schedule_tables.pop(table, None)
                except Exception as error:
                    logger.warning(f'换种扫描状态保存失败 {table}: {error}')
        self._scan_dirty.clear()
        self._scan_snapshot = None

    def _run_replacement_queues(self, downloader_obj, torrents, dead, slow, zombie=None):
        totals = {'zero': [0, []], 'timeout': [0, []]}
        if self._zombie_clean_active():
            totals['zombie'] = [0, []]
        else:
            zombie = None
        dispatched = {}
        try:
            if not dead and not slow and not zombie:
                return totals
            tables = self._scan_snapshot or self._miss_tables()
            if 'zombie' in totals:
                direct = {row[0].hash for row in dead if row[-1]}
                zombie = [row for row in zombie or () if row[0].hash not in direct]
                partials = {row[0].hash for row in zombie}
                dead = [row for row in dead if row[0].hash not in partials]
                preferred = partials | {row[0].hash for row in dead}
                slow = [row for row in slow if row[0].hash not in preferred]
            cooling = self._replacement_cooling_hashes([row[0] for row in (*dead, *(zombie or ()))], scan_snapshot=tables)
            ready = [row for row in dead if row[-1] and row[0].hash in cooling]
            queues = {'zero': deque(row for row in dead if row[0].hash not in cooling), 'timeout': deque(slow)}
            ready_zombie = []
            if 'zombie' in totals:
                ready_zombie = [row for row in zombie if row[0].hash in cooling]
                queues['zombie'] = deque(row for row in zombie if row[0].hash not in cooling)
            ring = tuple(queues)
            offset = ring.index(self._queue_first) if self._queue_first in ring else 0
            order = ring[offset:] + ring[:offset]
            seen = set()
            if self._scan_snapshot is not None:
                self._schedule_tables['replacement_dispatch_ts'] = self._scan_snapshot['replacement_dispatch_ts']

            def process(source, item):
                task, reason, prefix, drop = item
                if task.hash in seen or task.hash in self._removed_hashes:
                    return True
                seen.add(task.hash)
                ok, failure = self._replace_torrent(
                    downloader_obj, task, torrents, reason, prefix, drop_if_missing=drop, source=source,
                    site_gone=task.hash in self._site_gone, require_min_active=source == 'zero')
                totals[source][0] += int(ok)
                if failure and failure.get('reason') == 'SEARCH_BUSY':
                    return False
                if failure and failure.get('status') != 'pending':
                    totals[source][1].append(failure)
                if (not ok and time.monotonic() < self._cleanup_deadline and self._enable_auto_redownload
                        and not self._emergency_low_disk and not self._spool_frozen and self._spool_admit_bytes > 0
                        and (task.hash in cooling or failure or self._sites_search_ready())):
                    dispatched[task.hash] = dict(ts=time.time(), added_on=task.added_on)
                return True

            for item in self._prioritize_replacement(ready, len(ready), scan_snapshot=self._scan_snapshot):
                if time.monotonic() >= self._cleanup_deadline:
                    return totals
                process('zero', item)
            for item in ready_zombie:
                if time.monotonic() >= self._cleanup_deadline:
                    return totals
                process('zombie', item)
            while any(queues.values()):
                for source in order:
                    before = self._replacement_searches
                    while queues[source] and self._replacement_searches == before:
                        if (time.monotonic() >= self._cleanup_deadline
                                or before >= min(self._search_limit, self.MAX_REPLACEMENT_SEARCHES_PER_ROUND)):
                            return totals
                        if not process(source, queues[source].popleft()):
                            return totals
            return totals
        finally:
            self._flush_scan()
            for key in self._removed_hashes:
                dispatched.pop(key, None)
            if dispatched:
                self._schedule_entries('replacement_dispatch_ts').update(dispatched)
                self._save_schedule_entries('replacement_dispatch_ts')

    def _resident_bytes(self, task, *, scan_snapshot=None):
        return self._resident_bytes_with_status(task, scan_snapshot=scan_snapshot)[0]

    def _resident_bytes_with_status(self, task, *, scan_snapshot=None, ignore_resident_cache=False) -> Tuple[float, bool]:
        key = task.hash
        completed = getattr(task, 'completed', None)
        fallback = completed if self._valid_counter(completed) else 0
        status, files = self._files_cache.get(key, (None, []))
        paths = list(self._session_paths(task))
        stamp = getattr(task, 'added_on', None)
        if status == 'READY' and files:
            moved = self._evidence_cache.get(key, {}).get('moved')
            if not moved:
                synced = (self._schedule_entries('moved_synced_state') if scan_snapshot is None else
                          scan_snapshot.get('moved_synced_state', {}).get(self._current_downloader, {}))
                entry = synced.get(key, {})
                if (entry.get('added_on') == stamp and entry.get('paths') == paths
                        and entry.get('files') == self._shell_identity(files)):
                    moved = entry.get('moved')
            if moved:
                selected = [f for f in files if f.priority and f.index not in moved]
                if (not set(moved) <= {f.index for f in files}
                        or any(not self._valid_file_evidence(f) or f.size <= 0 for f in selected)):
                    return fallback, False
                resident = sum(f.size * f.progress for f in selected)
                if scan_snapshot is None and self._valid_counter(completed):
                    cache = self._schedule_entries('sunk_resident_cache')
                    record = dict(added_on=stamp, completed=completed, paths=paths, resident=resident)
                    if resident < fallback and cache.get(key) != record:
                        cache[key] = record
                        self._sunk_resident_dirty = True
                    elif resident >= fallback and cache.pop(key, None) is not None:
                        self._sunk_resident_dirty = True
                return resident, True
            elif key in self._evidence_cache:
                if scan_snapshot is None and self._valid_counter(completed):
                    if self._schedule_entries('sunk_resident_cache').pop(key, None) is not None:
                        self._sunk_resident_dirty = True
                return fallback, bool(self._valid_counter(completed))
        if not ignore_resident_cache and self._valid_counter(completed):
            cache = (self._schedule_entries('sunk_resident_cache') if scan_snapshot is None else
                     scan_snapshot.get('_sunk_resident_cache', {}).get(self._current_downloader, {}))
            entry = cache.get(key, {})
            if (entry.get('added_on') == stamp and entry.get('completed') == completed
                    and entry.get('paths') == paths and self._valid_counter(entry.get('resident'))
                    and entry['resident'] <= fallback):
                return entry['resident'], True
        return fallback, False

    def _flush_sunk_resident(self):
        if self._sunk_resident_dirty:
            self._save_schedule_entries('sunk_resident_cache')
            self._sunk_resident_dirty = False

    def _sunk_bytes(self, task, *, scan_snapshot=None, ignore_resident_cache=False):
        progress = getattr(task, 'progress', None)
        if not self._valid_counter(progress) or not (0 < progress < 1):
            return 0
        resident, verified = self._resident_bytes_with_status(
            task, scan_snapshot=scan_snapshot, ignore_resident_cache=ignore_resident_cache)
        if not verified and resident == 0 and getattr(task, 'completed', None) is None:
            downloaded = getattr(task, 'downloaded', None)
            size = getattr(task, 'size', None)
            if (self._valid_counter(downloaded) and downloaded > 0
                    and self._valid_counter(size) and size > 0):
                resident = min(downloaded, size * progress)
        if not self._valid_counter(resident):
            return 0
        size = getattr(task, 'size', None)
        if self._valid_counter(size) and size > 0:
            resident = min(resident, size)
        return resident

    def _is_zero_payload_start(self, torrent) -> bool:
        return (all(self._valid_counter(getattr(torrent, field, None)) and getattr(torrent, field) == 0
                    for field in ('progress', 'downloaded', 'completed'))
                and self._sunk_bytes(torrent) < self.SUNK_MIN_BYTES)

    def _zero_payload_meta_exempt(self, torrent) -> bool:
        entry = self._schedule_entries('meta_admitted').get(torrent.hash, {})
        return (entry.get('added_on') == torrent.added_on and self._valid_epoch(entry.get('ts'))
                and 0 <= time.time() - entry['ts'] < 300)

    def _zero_payload_needs_admission(self, torrent, paused_by_plugin=None) -> bool:
        return (torrent.hash in (paused_by_plugin or ()) and self._is_zero_payload_start(torrent)
                and not self._zero_payload_meta_exempt(torrent))

    def _paused_remaining_bytes(self, torrent):
        amount_left = getattr(torrent, 'amount_left', None)
        if self._valid_counter(amount_left) and amount_left > 0:
            return int(amount_left)
        size = getattr(torrent, 'size', None)
        completed = getattr(torrent, 'completed', None)
        if self._valid_counter(size) and self._valid_counter(completed) and size > completed >= 0:
            return int(size - completed)
        progress = getattr(torrent, 'progress', None)
        if self._valid_counter(size) and self._valid_counter(progress) and size > 0 and 0 <= progress < 1:
            return max(1, int(size * (1 - progress)))
        return self._candidate_size(torrent)

    def _paused_sunk_inventory(self, torrents, *, owned_hashes=None, owners=None, scan_snapshot=None):
        owned_paused_sunk_bytes = 0
        all_paused_sunk_bytes = 0
        owned_sunk_count = 0
        for torrent in torrents:
            if not self._unfinished_pause(torrent):
                continue
            sunk_b = self._sunk_bytes(torrent, scan_snapshot=scan_snapshot)
            if sunk_b < self.SUNK_MIN_BYTES:
                continue
            all_paused_sunk_bytes += sunk_b
            if (owned_hashes is not None and torrent.hash in owned_hashes
                    and (owners is None or owners.get(torrent.hash) == torrent.added_on)):
                owned_paused_sunk_bytes += sunk_b
                owned_sunk_count += 1
        return owned_paused_sunk_bytes, all_paused_sunk_bytes, owned_sunk_count

    def _owned_paused_sunk_inventory(self, torrents, *, paused_hashes=None, scan_snapshot=None,
                                     ignore_resident_cache=False, conservative_unverified_probe=False,
                                     upper_bound=False):
        def read(table):
            return (self.get_data(table) if scan_snapshot is None else scan_snapshot.get(table)) or {}

        if paused_hashes is None:
            paused_hashes = set(read('threshold_paused'))
        owners = read('threshold_paused_owners')
        scoped = owners.get(self._current_downloader, {})
        known = {h for entries in owners.values() for h in entries}
        probes = (self._schedule_entries('probe_paused') if scan_snapshot is None else
                  read('probe_paused').get(self._current_downloader, {}))
        owned_bytes = all_bytes = count = 0
        for task in torrents:
            if not self._unfinished_pause(task):
                continue
            key = task.hash
            probe = key in probes and probes[key].get('added_on') == task.added_on
            owned = probe or (key in paused_hashes and (key not in known or scoped.get(key) == task.added_on))
            unverified = conservative_unverified_probe and probe and self._files_cache.get(key, (None,))[0] != 'READY'
            sunk = self._sunk_bytes(task, scan_snapshot=scan_snapshot,
                                    ignore_resident_cache=ignore_resident_cache or unverified)
            size = getattr(task, 'size', None)
            if (upper_bound and owned and self._valid_counter(task.progress) and 0 < task.progress < 1
                    and self._valid_counter(size) and size > 0):
                sunk = max(sunk, size)
            if sunk < self.SUNK_MIN_BYTES:
                continue
            all_bytes += sunk
            if owned and not (scan_snapshot is None and self._zombie_sunk(task)):
                owned_bytes += sunk
                count += 1
        return owned_bytes, all_bytes, count

    def _disk_recovery_state(self, free_gb, sunk_bytes, *, resumable_sunk=0, active_sunk=0):
        floor_gb = max(self.MIN_DISK_FLOOR_GB, self._min_disk_space_threshold)
        soft_free_gb = max(floor_gb + self.DISK_RECOVERY_SOFT_MARGIN_GB, 120)
        tight_free_gb = floor_gb + self.DISK_RECOVERY_TIGHT_MARGIN_GB
        high_sunk = sunk_bytes >= self.DISK_RECOVERY_HIGH_SUNK_BYTES
        if sunk_bytes >= self.DISK_RECOVERY_SUNK_BYTES:
            if free_gb < tight_free_gb or (high_sunk and free_gb < soft_free_gb):
                mode = 'tight'
            elif free_gb < soft_free_gb or high_sunk:
                mode = 'soft'
            else:
                mode = 'normal'
        else:
            mode = 'normal'
        block_new = (mode == 'tight' and (resumable_sunk > 0 or active_sunk > 0))
        return dict(
            mode=mode,
            high_sunk=high_sunk,
            block_new=block_new,
            free_gb=free_gb,
            floor_gb=floor_gb,
            soft_free_gb=soft_free_gb,
            tight_free_gb=tight_free_gb,
            sunk_bytes=sunk_bytes,
            resumable_sunk=resumable_sunk,
            active_sunk=active_sunk,
        )

    def _prioritize_replacement(self, candidates, limit, *, scan_snapshot=None):
        tables = self._miss_tables(scan_snapshot)
        dispatched = (self._schedule_entries('replacement_dispatch_ts') if scan_snapshot is None else
                      scan_snapshot['replacement_dispatch_ts'].get(self._current_downloader, {}))
        now = time.time()

        def priority(item):
            task = item[0]
            miss = self._get_replacement_miss(task.hash, scan_snapshot=tables)
            last = max((row['ts'] for row in (miss, dispatched.get(task.hash, {}))
                        if row.get('added_on') == task.added_on and self._valid_epoch(row.get('ts'))
                        and row['ts'] <= now), default=0)
            return last > 0, last, -self._resident_bytes(task, scan_snapshot=scan_snapshot), task.added_on, task.hash

        return sorted(candidates, key=priority)[:limit]

    # 僵尸半成品的基线只由实际观测产生。搜索、冷却与调度均不能补写停滞证据。
    @staticmethod
    def _zombie_file_progress_sig(files):
        return hashlib.sha256(repr(sorted((f.index, f.progress) for f in files)).encode()).hexdigest()

    def _zombie_local_files_check(self, torrent, files, *, expected_sig=None, now=None, require_stall_seconds=None):
        roots = self._known_roots(torrent)
        for raw in (*self._session_paths(torrent), self._temp_path):
            if raw and os.path.realpath(raw) != os.path.normpath(raw):
                raise ValueError('zombie_symlink')
        names = set()
        for file in files:
            name = self._alias(file.name)
            if (not self._safe_relative(name) or posixpath.normpath(name) != name or '.' in name.split('/')
                    or '\\' in name or name in names or name + '.!qB' in names):
                raise ValueError('zombie_path_alias')
            names.update((name, name + '.!qB'))
        present, _ = self._local_files(torrent, files, strict=True)
        now = time.time() if now is None else now
        now_ns = int(now * 1e9)
        payload_files, records, seen, inodes = [], [], set(), set()
        allocated = resident = 0
        for root in sorted(roots):
            for file in files:
                path = os.path.join(root, self._alias(file.name))
                pair = (path, path + '.!qB')
                payload_files.append(pair)
                for candidate in pair:
                    if os.path.realpath(candidate) != candidate:
                        raise ValueError('zombie_symlink')
                    try:
                        st = os.lstat(candidate)
                    except FileNotFoundError:
                        continue
                    inode = (st.st_dev, st.st_ino)
                    if not stat.S_ISREG(st.st_mode):
                        raise ValueError('zombie_nonregular')
                    if st.st_nlink > 1 or inode in inodes:
                        raise ValueError('zombie_hardlink')
                    if file.index in seen or st.st_size > file.size or st.st_mtime_ns > now_ns:
                        raise ValueError('zombie_payload_changed')
                    seen.add(file.index)
                    inodes.add(inode)
                    records.append((candidate, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
                    allocated += getattr(st, 'st_blocks', 0) * 512 or st.st_size
                    resident += st.st_size
        if not resident or present != seen:
            raise ValueError('zombie_payload_missing')
        signature = hashlib.sha256(repr(sorted(records)).encode()).hexdigest()
        max_mtime = max(row[-1] for row in records) / 1e9
        if expected_sig is not None and signature != expected_sig:
            raise ValueError('zombie_payload_changed')
        if require_stall_seconds is not None and now - max_mtime < require_stall_seconds:
            raise ValueError('zombie_mtime')
        return dict(local_files_sig=signature, last_file_mtime=max_mtime, allocated_bytes=allocated,
                    resident_bytes=resident, payload_files=payload_files)

    def _zombie_guard_clean(self, torrent, *, evidence=None, guard_entry=None):
        if evidence is None:
            evidence = self._evidence_cache.get(torrent.hash)
        if (not isinstance(evidence, Mapping) or not evidence.get('media') or evidence.get('moved')
                or any(evidence.get(k) is not False for k in ('blocked', 'side_blocked', 'backlog'))
                or any(evidence.get(k) for k in ('all_moved', 'receipt_errors', 'skipped', 'unresolved',
                                                 'guard_paused', 'guard_pause_pending'))):
            return False
        if guard_entry is None:
            guard_entry = (self.get_data('file_upload_guard') or {}).get(self._current_downloader, {}).get(torrent.hash, {})
        return (isinstance(guard_entry, Mapping)
                and (not guard_entry or guard_entry.get('added_on') == torrent.added_on)
                and not any(guard_entry.get(k) for k in (
                    'skipped', 'unresolved', 'receipt_errors', 'guard_paused', 'guard_pause_pending')))

    def _zombie_refresh_guard(self, downloader_obj, torrent, files):
        self._receipts_cache = None
        return (not self._upload_blocked(downloader_obj, torrent, refresh=True, files=files, read_only=True)
                and self._zombie_guard_clean(torrent))

    def _zombie_history_stamp(self, history):
        fields = ('id', 'download_hash', 'downloader', 'tmdbid', 'doubanid', 'title', 'year', 'date', 'type')
        values = [self._field(history, key) for key in fields]
        if isinstance(values[7], datetime):
            values[7] = values[7].isoformat()
        if isinstance(values[8], MediaType):
            values[8] = values[8].value
        return tuple(values)

    def _zombie_history(self, torrent):
        from app.db.downloadhistory_oper import DownloadHistoryOper
        history = DownloadHistoryOper().get_by_hash(torrent.hash)
        stamp = self._zombie_history_stamp(history)
        history_ts = self._timestamp(stamp[7])
        if (not history or str(stamp[1] or '').lower() != torrent.hash.lower()
                or stamp[2] and stamp[2] != self._current_downloader
                or not self._valid_epoch(history_ts) or not self._valid_epoch(torrent.added_on)
                or abs(torrent.added_on - history_ts) > 300):
            return None
        return stamp

    def _zombie_original_identity(self, torrent):
        try:
            stamp = self._zombie_history(torrent)
            if not stamp or not (stamp[3] or stamp[4]):
                return None
            media = self._original_identity(torrent, refresh_history=True, strict_history=True)
            fingerprint = self._media_fingerprint(media)
            if (not fingerprint or any(value and str(value) != actual
                                       for value, actual in zip(stamp[3:5], fingerprint[1:]))
                    or self._zombie_history(torrent) != stamp):
                return None
            return media, stamp
        except Exception:
            return None

    def _zombie_empty_drop_authorized(self, current, evidence, *, files, media, history_stamp, stall_sig,
                                      remaining_pairs=None):
        if not self._zombie_clean_active() or not isinstance(evidence, Mapping):
            return False
        ts, now = evidence.get('ts'), time.time()
        fingerprint = self._media_fingerprint(media)
        return bool(self._current_downloader and evidence.get('source') == 'zombie'
                    and type(evidence.get('evidence_version')) is int and evidence['evidence_version'] == 2
                    and evidence.get('reason') == 'NO_CANDIDATE' and evidence.get('cleared') is not True
                    and all(evidence.get(k) is True for k in (
                        'identity_verified', 'search_succeeded', 'search_verified_for_zombie'))
                    and evidence.get('downloader') == self._current_downloader
                    and self._valid_epoch(current.added_on) and evidence.get('added_on') == current.added_on
                    and self._valid_epoch(ts) and current.added_on <= ts <= now < ts + self.REPLACEMENT_RETRY_SECONDS
                    and fingerprint and evidence.get('media_id') == fingerprint
                    and history_stamp and evidence.get('history_stamp') == list(history_stamp)
                    and files and all(getattr(f, 'identity_known', False) is True for f in files)
                    and evidence.get('file_identity') == self._shell_identity(files)
                    and stall_sig and evidence.get('stall_sig') == stall_sig
                    and (media.type != MediaType.TV or remaining_pairs
                         and self._valid_episode_pairs(evidence.get('episode_pairs'))
                         and evidence['episode_pairs'] == sorted(map(list, remaining_pairs))))

    def _record_zombie_plugin_resume(self, torrent):
        if not self._zombie_clean_active():
            return
        try:
            table = self.get_data('zombie_stall_state') or {}
            entries = table.setdefault(self._current_downloader, {})
            row = entries.get(torrent.hash, {})
            if row.get('added_on') != torrent.added_on:
                row = entries[torrent.hash] = dict(added_on=torrent.added_on)
            row['plugin_rotation'] = dict(started_at=time.time(), added_on=torrent.added_on, active=True, ended_at=None)
            if self.save_data('zombie_stall_state', table) is False:
                raise RuntimeError('保存失败')
            self._schedule_tables.pop('zombie_stall_state', None)
        except Exception as error:
            logger.warning(f'半成品恢复归属记录失败 {torrent.hash} ({type(error).__name__})')

    def _zombie_stall_window(self, row, now):
        since, last = row.get('stall_since'), row.get('last_observed_ts')
        gap = min(8 * 3600.0, self._zombie_clean_stall_hours * 1800.0)
        return (self._valid_epoch(since) and self._valid_epoch(last) and since <= last <= now <= last + gap
                and type(row.get('observations')) is int and row['observations'] > 0)

    def _zombie_observation(self, task, files, local):
        return dict(added_on=task.added_on, paths=[*self._session_paths(task), self._temp_path],
                    file_identity=self._shell_identity(files), file_progress_sig=self._zombie_file_progress_sig(files),
                    progress=task.progress, downloaded=task.downloaded, completed=task.completed,
                    amount_left=getattr(task, 'amount_left', None), size=task.size,
                    last_activity=getattr(task, 'last_activity', None), last_file_mtime=local['last_file_mtime'],
                    local_files_sig=local['local_files_sig'])

    @staticmethod
    def _zombie_stall_sig(row):
        # 观测次数、观测时刻和插件空转时间可以增加，载荷和停滞起点必须原样匹配。
        stable = {k: v for k, v in row.items() if k not in (
            'time_active', 'observations', 'last_observed_ts', 'plugin_rotation', 'managed_paused')}
        return hashlib.sha256(json.dumps(stable, sort_keys=True, allow_nan=False).encode()).hexdigest()

    def _zombie_interruptions(self):
        name = self._current_downloader
        return {key: (self.get_data(key) or {}).get(name, {}) for key in (
            'threshold_paused_owners', 'probe_paused', 'probe_pause_pending', 'probe_speed_meta',
            'file_upload_guard', 'spool_paused')} | {'partfile_pending': self.get_data('partfile_pending') or {}}

    def _zombie_interrupted(self, task, since, tables):
        key = task.hash
        probe = tables['probe_speed_meta'].get(key, {})
        guard = tables['file_upload_guard'].get(key, {})
        return (key in tables['spool_paused'] or self._probe_owned(task)
                or any(tables[k].get(key, {}).get('added_on') == task.added_on
                       for k in ('probe_paused', 'probe_pause_pending'))
                or probe.get('added_on') == task.added_on and probe.get('ts', 0) >= since
                or guard.get('guard_paused') or guard.get('guard_pause_pending')
                or tables['partfile_pending'].get(key, {}).get('downloader') == self._current_downloader
                or key in self._rechecked_this_run or key in self._recovering_hashes)

    def _observe_zombie_sources(self, tasks):
        if not self._zombie_clean_active():
            return
        table = self._schedule_entries('zombie_zero_sources')
        changed = False
        now = time.time()
        for task in tasks:
            key = task.hash
            previous = table.get(key)
            active = task.state.lower() in ('downloading', 'stalleddl')
            if not previous and not active:
                continue
            counters = {k: getattr(task, k, None) for k in ('added_on', 'downloaded', 'completed', 'progress')}
            seeds = [getattr(task, k, None) for k in ('num_seeds', 'num_complete', 'dlspeed')]
            zero = all(self._valid_counter(value) and value == 0 for value in seeds)
            changed_session = previous and any(previous.get(k) != v for k, v in counters.items())
            if previous and (changed_session or not zero and active
                             or any(self._valid_counter(value) and value > 0 for value in seeds)):
                table.pop(key)
                previous = None
                changed = True
            if (not active or not zero or self._trial_rate_limited(task)
                    or not all(self._valid_counter(v) for v in counters.values())
                    or not 0 < task.progress < 1 or not 0 < task.added_on <= now):
                continue
            if not previous:
                table[key] = dict(counters, first=now, last=now, samples=1)
                changed = True
            elif previous['last'] < now:
                previous.update(last=now, samples=previous['samples'] + 1)
                changed = True
        if changed:
            self._save_schedule_entries('zombie_zero_sources')

    def _zombie_zero_source_suppressed(self, task, downloader_obj=None, *, deadline=math.inf):
        if (not self._zombie_clean_active() or not self._unfinished_pause(task)
                or task.hash in self._protected_hashes | self._recovering_hashes):
            return False
        table = self._schedule_entries('zombie_zero_sources')
        row = table.get(task.hash)
        if not row:
            return False
        self._observe_zombie_sources([task])
        if (task.hash not in table or type(row.get('samples')) is not int or row['samples'] < 2
                or not self._valid_epoch(row.get('first')) or not self._valid_epoch(row.get('last'))
                or not task.added_on <= row['first'] <= row['last'] <= time.time()
                or row['last'] - row['first'] < 300):
            return False
        return self._zombie_resume_proof(task, downloader_obj, deadline)

    def _zombie_resume_proof(self, task, downloader, deadline, *, library=False):
        baseline = self._schedule_entries('zombie_stall_state').get(task.hash)
        if not self._zombie_drop_still_safe_memory(task, baseline) or time.monotonic() >= deadline:
            return False
        try:
            status, files = self._files_cache.get(task.hash, (None, []))
            if status != 'READY' or task.hash not in self._evidence_cache:
                downloader = downloader or self.__get_downloader(self._current_downloader)
                known, files = self._files_ready_known(downloader, task.hash, force_refresh=True)
                if not known or not self._zombie_refresh_guard(downloader, task, files):
                    return False
            if time.monotonic() >= deadline or not self._zombie_ready(task, baseline, files):
                return False
            return not library or bool(self._zombie_library_proof(task, files, deadline))
        except Exception as error:
            logger.debug(f'停滞恢复核验失败 {task.hash} ({type(error).__name__})')
            return False

    def _zombie_resume_suppressed(self, task, downloader=None, *, deadline=math.inf):
        if not self._zombie_clean_active() or not self._unfinished_pause(task):
            return False
        if self._zombie_zero_source_suppressed(task, downloader, deadline=deadline):
            return True
        waiting = self._schedule_entries('zombie_library_waiting')
        row = waiting.get(task.hash)
        if not row:
            return False
        if (row.get('added_on') == task.added_on and self._valid_epoch(row.get('ts'))
                and 0 <= time.time() - row['ts'] < self.REPLACEMENT_GRACE
                and self._zombie_resume_proof(task, downloader, deadline, library=True)):
            return True
        waiting.pop(task.hash)
        self._save_schedule_entries('zombie_library_waiting')
        return False

    def _update_zombie_stall_state(self, downloader_obj, torrents):
        if not self._zombie_clean_active():
            return
        self._observe_zombie_sources(torrents)
        table = self.get_data('zombie_stall_state') or {}
        entries = table.setdefault(self._current_downloader, {})
        tables = self._zombie_interruptions()
        changed = False
        for task in torrents:
            key = task.hash
            prior = entries.get(key, {})
            if time.monotonic() >= self._round_deadline - 45:
                break
            try:
                if not self._valid_counter(task.progress) or not 0 < task.progress < 1:
                    if key in entries:
                        del entries[key]
                        changed = True
                    continue
                known, files = self._files_ready_known(downloader_obj, key, force_refresh=True)
                if not known or not all(self._valid_file_evidence(f) for f in files):
                    raise ValueError('zombie_files_unknown')
                now = time.time()
                local = self._zombie_local_files_check(task, files, now=now)
                row = self._zombie_observation(task, files, local)
                managed = self._unfinished_pause(task) and tables['threshold_paused_owners'].get(key) == task.added_on
                rotation = prior.get('plugin_rotation') or {}
                rotating = (rotation.get('active') is True and rotation.get('added_on') == task.added_on
                            and self._valid_epoch(rotation.get('started_at')) and rotation['started_at'] <= now)
                active = task.state.lower() in ('downloading', 'stalleddl', 'queueddl') and rotating
                stable = (self._zombie_stall_window(prior, now)
                          and all(k in prior and prior[k] == value for k, value in row.items())
                          and (managed or active) and self._valid_counter(task.dlspeed) and not task.dlspeed
                          and self._valid_counter(task.time_active) and self._valid_counter(prior.get('time_active'))
                          and task.time_active >= prior['time_active']
                          and (rotating or task.time_active == prior['time_active'])
                          and not self._zombie_interrupted(task, prior['stall_since'], tables))
                if stable and managed and rotating:
                    rotation = dict(rotation, active=False, ended_at=now)
                row.update(time_active=task.time_active, managed_paused=managed,
                           plugin_rotation=(rotation or None) if stable else None,
                           observations=prior['observations'] + int(now > prior['last_observed_ts']) if stable else 1,
                           stall_since=prior['stall_since'] if stable else now, last_observed_ts=now)
                if row != prior:
                    entries[key] = row
                    changed = True
            except (AttributeError, OSError, TypeError, ValueError, OverflowError):
                if key in entries:
                    del entries[key]
                    changed = True
        if changed:
            if self.save_data('zombie_stall_state', table) is False:
                raise RuntimeError('半成品停滞基线保存失败')
            self._schedule_tables.pop('zombie_stall_state', None)

    def _zombie_drop_still_safe_memory(self, task, baseline):
        now = time.time()
        stall = self._zombie_clean_stall_hours * 3600
        if (not self._zombie_clean_active() or not baseline or not self._zombie_stall_window(baseline, now)
                or baseline['observations'] < 3 or now - baseline['stall_since'] < stall
                or not self._valid_epoch(task.added_on) or now - task.added_on < self._zombie_clean_age_hours * 3600
                or baseline.get('added_on') != task.added_on or baseline['stall_since'] < task.added_on
                or not baseline.get('managed_paused') or not self._unfinished_pause(task)
                or self._get_exclude_reason(task) or not self._valid_counter(task.dlspeed) or task.dlspeed
                or not self._valid_counter(task.time_active) or task.time_active < self._zombie_clean_min_active_minutes * 60
                or not self._valid_counter(task.progress) or not 0 < task.progress <= self._zombie_clean_max_progress_ratio
                or not self._valid_epoch(task.size) or not self._valid_counter(task.completed) or task.completed >= task.size
                or not self._valid_counter(task.downloaded) or getattr(task, 'completion_on', 0) > 0
                or baseline.get('paths') != [*self._session_paths(task), self._temp_path]):
            return False
        if hasattr(task, 'upspeed') and (not self._valid_counter(task.upspeed) or task.upspeed):
            return False
        if hasattr(task, 'amount_left') and not self._valid_epoch(task.amount_left):
            return False
        if hasattr(task, 'last_activity') and (not self._valid_epoch(task.last_activity)
                                              or now - task.last_activity < stall):
            return False
        return all(k in baseline and baseline[k] == getattr(task, k, None)
                   for k in (*self.RESUME_COUNTERS, 'size', 'time_active', 'last_activity'))

    def _zombie_ready(self, task, baseline, files, *, scan_snapshot=None):
        if not self._zombie_drop_still_safe_memory(task, baseline):
            return None
        name = self._current_downloader
        if scan_snapshot is None:
            tables = self._zombie_interruptions()
            if self._zombie_interrupted(task, baseline['stall_since'], tables):
                return None
            owners = tables['threshold_paused_owners']
            slow = (self.get_data('slow_backlog_state') or {}).get(name, {})
            speeds = {'speed_ema_meta': self.get_data('speed_ema_meta') or {}}
            guard = tables['file_upload_guard'].get(task.hash, {})
        else:
            owners = scan_snapshot['threshold_paused_owners'].get(name, {})
            slow = scan_snapshot['_slow_backlog_state'].get(name, {})
            speeds = scan_snapshot
            guard = scan_snapshot['file_upload_guard'].get(name, {}).get(task.hash, {})
            if (task.hash in scan_snapshot['_spool_paused'].get(name, ())
                    or any(task.hash in scan_snapshot[k].get(name, {}) for k in ('probe_paused', 'probe_pause_pending'))):
                return None
        speed = self._active_speed(task, scan_snapshot=speeds)
        entry = slow.get(task.hash, {})
        remaining = self._zombie_remaining(files)
        if (owners.get(task.hash) != task.added_on or entry.get('added_on') != task.added_on
                or entry.get('confirmed_slow') is not True or speed is None or speed > self._zombie_clean_max_ema_mbps
                or self._resident_bytes(task, scan_snapshot=scan_snapshot) < self.SUNK_MIN_BYTES
                or remaining is None or remaining <= self.FINISHER_LEFT_BYTES
                or not self._zombie_guard_clean(task, guard_entry=guard)
                or not files or not all(self._valid_file_evidence(f) and f.priority and
                                        (f.progress < 0.85 or not f.name.lower().endswith(self.MEDIA_EXTS)) for f in files)):
            return None
        local = self._zombie_local_files_check(task, files, expected_sig=baseline['local_files_sig'],
                                               require_stall_seconds=self._zombie_clean_stall_hours * 3600)
        if all(baseline.get(k) == v for k, v in self._zombie_observation(task, files, local).items()):
            return local


    def _zombie_library_proof(self, torrent, files, deadline, identity=None):
        """每次重新读取整理历史、回执与目标。返回足以发现 prepared 期间覆盖的证据。"""
        if time.monotonic() >= deadline:
            return None
        identity = identity or self._zombie_original_identity(torrent)
        if not identity:
            return None
        media, stamp = identity
        tmdb_id, year, kind = stamp[3], stamp[6], self._audit_media_type(stamp[8])
        videos = [f for f in files if f.priority and f.name.lower().endswith(self.MEDIA_EXTS)]
        if (not videos or not tmdb_id or str(tmdb_id) != str(getattr(media, 'tmdb_id', None))
                or kind != media.type.value or self._disc_files([f.name for f in files])
                or self._full_disc(torrent.name, '') or time.monotonic() >= deadline):
            return None
        if media.type == MediaType.MOVIE:
            if (len(videos) != 1 or not year or str(year) != str(getattr(media, 'year', None))
                    or re.search(r'(?i)合集|全集|(?:^|[ ._-])(?:collection|trilogy|pack)(?:[ ._-]|$)', torrent.name)):
                return None
            for name in (torrent.name, Path(videos[0].name).name):
                meta = MetaInfo(name)
                if meta.season_list or meta.episode_list or meta.year and str(meta.year) != str(year):
                    return None
        elif media.type != MediaType.TV:
            return None
        latest, conflicts = self._diskless_history(torrent, files, tmdb_id, deadline, check_targets=True)
        if not latest or time.monotonic() >= deadline:
            return None
        audit = dict(meta={}, stats=Counter(), conflicts=conflicts, library=[])
        history = dict(download_hash=torrent.hash, tmdbid=tmdb_id, year=year, type=kind)
        self._receipts_cache = None
        for file in videos:
            if time.monotonic() >= deadline or self._diskless_file_status(
                    torrent, file, history, latest, deadline, audit) != 'cross_version':
                return None
        return (stamp, tuple(audit['library'])) if time.monotonic() < deadline else None

    def _zombie_library_candidate(self, downloader, task, files, baseline, deadline, local=None):
        waiting = self._schedule_entries('zombie_library_waiting')
        if self._zombie_library_checks >= self.ZOMBIE_LIBRARY_CHECK_LIMIT or time.monotonic() >= deadline:
            return False
        self._zombie_library_checks += 1
        try:
            proof = self._zombie_library_proof(task, files, deadline)
        except Exception as error:
            logger.debug(f'在库核验失败 {task.hash} ({type(error).__name__})')
            return False
        if not proof:
            if waiting.pop(task.hash, None) is not None:
                self._save_schedule_entries('zombie_library_waiting')
            return False
        if self._zombie_deletes_this_run >= self._zombie_clean_max_per_round:
            waiting[task.hash] = dict(added_on=task.added_on, ts=time.time())
            self._save_schedule_entries('zombie_library_waiting')
        else:
            outcome = self._delete_torrent(downloader, task, [], '【僵尸在库】', zombie_library=proof,
                                           zombie_baseline=baseline, deadline=deadline)
            if outcome == 'REMOVED':
                self._zombie_metrics['library_removed'] += 1
                if waiting.pop(task.hash, None) is not None:
                    self._save_schedule_entries('zombie_library_waiting')
                reclaimed = (local or {}).get('resident_bytes', 0)
                logger.info(f'【僵尸在库】已删除 [{task.hash[:10]}] {task.name}，回收 {StringUtils.str_filesize(reclaimed)}')
            elif outcome == 'ABORTED':
                waiting[task.hash] = dict(added_on=task.added_on, ts=time.time())
                self._save_schedule_entries('zombie_library_waiting')
        return True

    def _clean_zombie_torrents(self, downloader_obj, torrents, downloader_name, *, collect=False,
                               deadline=math.inf, scan_snapshot=None):
        if not self._zombie_clean_active():
            return [] if collect else (0, [])
        if scan_snapshot is None:
            scan_snapshot = self._build_scan_snapshot(deadline)
        if scan_snapshot is None:
            return [] if collect else (0, [])
        records = scan_snapshot['_zombie_stall_state'].get(downloader_name, {})
        pending = self._scan_pending_hashes(scan_snapshot)
        cooling = self._replacement_cooling_hashes(torrents, scan_snapshot=scan_snapshot)
        queue = []
        checked = 0
        for task in self._scan_order(torrents, 'zombie', scan_snapshot):
            if time.monotonic() >= deadline:
                break
            checked += 1
            key = task.hash
            baseline = records.get(key)
            if (not baseline or key in pending or key.lower() in pending or key in self._protected_hashes
                    or key in self._removed_hashes or key in self._external_gone_hashes):
                continue
            try:
                status, files = self._files_cache.get(key, (None, []))
                if status != 'READY':
                    continue
                local = self._zombie_ready(task, baseline, files, scan_snapshot=scan_snapshot)
                if not local or self._zombie_library_candidate(downloader_obj, task, files, baseline, deadline, local=local):
                    continue
                if key in cooling:
                    miss = self._get_replacement_miss(key, scan_snapshot=scan_snapshot)
                    if (miss.get('source') != 'zombie' or miss.get('search_verified_for_zombie') is not True
                            or miss.get('stall_sig') != self._zombie_stall_sig(baseline)
                            or not miss.get('zombie_baseline')
                            or self._zombie_stall_sig(miss['zombie_baseline']) != miss['stall_sig']):
                        continue
                self._zombie_metrics['candidate_resident_bytes'] += local['resident_bytes']
                queue.append((task, '半成品持续停滞', '【僵尸半成品】', True))
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                continue
        self._advance_scan(scan_snapshot, 'zombie', checked, len(torrents))
        queue = self._prioritize_replacement(queue, len(queue), scan_snapshot=scan_snapshot)
        if collect:
            return queue
        return tuple(self._run_replacement_queues(downloader_obj, torrents, [], [], queue)['zombie'])

    def _drop_prechecked(self, task, miss):
        if isinstance(miss, Mapping) and miss.get('source') == 'zombie':
            return False
        if not self._verified_empty_search(task, miss, max_age=self.REPLACEMENT_RETRY_SECONDS):
            return False
        media_id = miss.get('media_id')
        cached = self._verified_media.get(self._media_cache_key(task))
        if cached and cached[0] and media_id and self._media_fingerprint(cached[0]) != media_id:
            return False
        if not media_id:
            # 兼容旧电影记录，含季集信息的任务必须具备完整的剧集指纹。
            if miss.get('evidence_version', 1) != 1 or 'media_id' in miss or 'file_identity' in miss:
                return False
            if cached and cached[0]:
                return cached[0].type == MediaType.MOVIE
            try:
                meta = MetaInfo(task.name)
                return not (getattr(meta, 'season_list', None) or getattr(meta, 'episode_list', None))
            except Exception:
                return False
        identity = miss.get('file_identity')
        if (not isinstance(media_id, list) or len(media_id) != 3 or not any(media_id[1:])
                or not all(isinstance(part, str) for part in media_id)
                or not isinstance(identity, str) or not re.fullmatch(r'[a-f0-9]{64}', identity)
                or media_id[0] not in (MediaType.TV.value, MediaType.MOVIE.value)):
            return False
        if media_id[0] == MediaType.TV.value and not self._valid_episode_pairs(miss.get('episode_pairs')):
            return False
        status, files = self._files_cache.get(task.hash, (None, []))
        return status != 'READY' or (all(getattr(f, 'identity_known', False) is True for f in files)
                                     and self._shell_identity(files) == miss['file_identity'])

    def _clean_zero_seed_torrents(self, downloader_obj, torrents, downloader_name, *, collect=False,
                                  deadline=math.inf, scan_snapshot=None):
        prefix = '【功能1-无人做种】'
        if not self._enable_zero_seed_clean:
            return [] if collect else (0, [])
        deadline = min(deadline, self._cleanup_deadline)
        if scan_snapshot is None and math.isfinite(deadline):
            scan_snapshot = self._build_scan_snapshot(deadline)
            if scan_snapshot is None:
                return [] if collect else (0, [])
        if scan_snapshot is not None:
            self._scan_snapshot = scan_snapshot
        if scan_snapshot is None:
            managed = set(self._threshold_paused_hashes() or ())
            owners = self._threshold_owners()
        else:
            managed = set(scan_snapshot['threshold_paused'])
            owners = scan_snapshot['threshold_paused_owners'].get(downloader_name, {})
        candidates = []
        for task in torrents:
            if time.monotonic() >= deadline:
                break
            running = task.state.lower() in ('downloading', 'stalleddl')
            paused = task.hash in managed and self._unfinished_pause(task) and not getattr(task, 'dlspeed', 0)
            if ((running or paused) and self._get_seeder_count(task) <= self._zero_seed_threshold
                    and not self._get_exclude_reason(task)):
                candidates.append(task)
        summary = Counter()
        unknown, confirmed = [], []
        for task in self._scan_order(candidates, 'zero', scan_snapshot):
            if time.monotonic() >= deadline:
                break
            verdict, detail = self._verify_no_seeders(downloader_obj, task, deadline=deadline)
            if time.monotonic() >= deadline:
                break
            summary['checked'] += 1
            if verdict == 'alive' and (self._first_int_attr(task, ['num_seeds']) > 0
                                       or self._first_int_attr(task, ['dlspeed']) > 0):
                self._live_peer_evidence.add(task.hash)
            if self._is_paused_state(task) and owners.get(task.hash) != task.added_on:
                summary['stale'] += 1
                continue
            summary[verdict] += 1
            if verdict in ('dead', 'gone'):
                confirmed.append((task, detail))
                self._confirmed_dead.add(task.hash)
                if verdict == 'gone':
                    self._site_gone.add(task.hash)
            else:
                logger.debug(f'{prefix}暂不清理（{detail}）: {task.name}')
                if verdict == 'unknown' and task.state.lower() in ('downloading', 'stalleddl'):
                    unknown.append(task.hash)
        checked = summary['checked']
        self._advance_scan(scan_snapshot, 'zero', checked, len(candidates))
        if unknown and time.monotonic() < deadline:
            if math.isfinite(deadline):
                self._reannounce(downloader_obj, unknown, deadline=deadline)
            else:
                self._reannounce(downloader_obj, unknown)
        logger.info(f"{prefix}总候选{len(candidates)}，已核验{checked}，截止未核验{len(candidates) - checked}，"
                    f"暂停归属失效{summary['stale']}，确认死种{len(confirmed)}，alive={summary['alive']}，"
                    f"young={summary['young']}，unknown={summary['unknown']}，重新汇报{len(unknown)}")
        if confirmed:
            recent = (self._schedule_entries('recent_dead') if scan_snapshot is None else
                      scan_snapshot['recent_dead'].setdefault(downloader_name, {}))
            for task, _ in confirmed:
                recent[task.hash] = dict(added_on=task.added_on, until=time.time() + self.REPLACEMENT_RETRY_SECONDS)
            if scan_snapshot is None:
                self._save_schedule_entries('recent_dead')
            else:
                self._scan_dirty.add('recent_dead')
        tables = self._miss_tables(scan_snapshot)
        cooling = self._replacement_cooling_hashes([t for t, _ in confirmed], scan_snapshot=tables)
        ready, queue = [], []
        for task, detail in confirmed:
            drop = self._droppable_dead(task, task.hash in self._site_gone, strict_live=True)
            item = (task, f'无人做种（{detail}）', prefix, drop)
            if task.hash not in cooling:
                queue.append(item)
            elif drop and self._drop_prechecked(task, self._get_replacement_miss(task.hash, scan_snapshot=tables)):
                ready.append(item)
        queue = ready + self._prioritize_replacement(queue, self._max_zero_seed_process, scan_snapshot=scan_snapshot)
        if collect:
            return queue
        return tuple(self._run_replacement_queues(downloader_obj, torrents, queue, [])['zero'])

    def _boost_priority_torrents(self, downloader_obj, torrents, downloader_name):
        """
        提升做种数多的种子下载优先级
        """
        logger.info(f"【功能3-综合评分】开始综合评分优先级优化，功能开关: {self._enable_score_priority}")
        
        if not self._enable_score_priority:
            logger.info("【功能3-综合评分】综合评分优先级优化功能已禁用，跳过")
            return 0
        if not any((getattr(torrent, 'state', '') or '').lower() == 'queueddl' for torrent in torrents):
            return 0
        deadline = min(self._round_deadline, time.monotonic() + self.PRIORITY_SECONDS)
        if time.monotonic() >= deadline:
            return 0
            
        logger.info(f"【功能3-综合评分】检查条件: 最低综合评分阈值={self._min_score_threshold}")

        high_seed_torrents = []
        checked_count = 0

        # 统计信息用于调试
        state_counter = {}
        downloading_like_counter = 0
        completed_counter = 0
        queued_counter = 0
        seeds_ge_1 = 0
        seeds_ge_5 = 0
        seeds_ge_10 = 0

        # 分类种子
        downloading_torrents = []  # 正在下载的种子
        queued_torrents = []       # 排队中的种子

        for torrent in torrents:
            checked_count += 1
            state_name = getattr(torrent, 'state', '') or ''
            state_counter[state_name] = state_counter.get(state_name, 0) + 1

            # 检查是否为已完成状态
            is_completed = False
            try:
                progress = getattr(torrent, 'progress', 0)
                is_completed = progress >= 1.0  # 进度100%视为已完成
            except Exception:
                is_completed = False
            
            if is_completed:
                completed_counter += 1
                continue  # 跳过已完成的种子

            # 分类种子状态
            state_lower = (state_name or '').lower()
            is_downloading = 'downloading' in state_lower or 'metadl' in state_lower
            is_queued = 'queueddl' in state_lower or state_lower == 'queued'
            
            # 调试日志：查看前几个种子的状态分类
            if checked_count <= 10:
                logger.debug(f"【QB种子优化】状态分类调试: {torrent.name} - 原始状态: '{state_name}' - 小写: '{state_lower}' - 下载中: {is_downloading} - 排队中: {is_queued}")
            
            if is_downloading:
                downloading_like_counter += 1
                downloading_torrents.append(torrent)
            elif is_queued:
                queued_counter += 1
                queued_torrents.append(torrent)
                
        # 只保留真正排队中的种子（排除等待和进行中的）
        true_queued_torrents = []
        for torrent in queued_torrents:
            state_name = getattr(torrent, 'state', '') or ''
            state_lower = state_name.lower()
            
            # 只处理真正排队中的种子，排除其他状态
            if 'queueddl' in state_lower or state_lower == 'queued':
                true_queued_torrents.append(torrent)
            else:
                logger.debug(f"【QB种子优化】跳过非排队状态种子: {torrent.name} (状态: {state_name})")
        
        fresh = self._fresh_torrents(true_queued_torrents)
        fresh_hashes = {t.hash for t in fresh}
        queued_torrents = [t for t in true_queued_torrents if t.hash not in fresh_hashes]
        logger.info(f"【QB种子优化】真正排队中的种子数量: {len(true_queued_torrents)}个")
        # 按队列顺序排序，确保优先处理排在最前的任务（例如 101、102...）
        try:
            queued_torrents.sort(key=lambda t: self._get_queue_position(t))
            logger.info(f"【QB种子优化】按队列位置排序完成，展示前20个队列位置:")
            for idx, t in enumerate(queued_torrents[:20], 1):
                queue_pos = self._get_queue_position(t)
                logger.info(f"  {idx:2d}. 队列位置: {queue_pos:3d} | {getattr(t, 'name', '')}")
        except Exception as e:
            logger.warning(f"【QB种子优化】按队列顺序排序失败，将按默认顺序处理: {str(e)}")

        # 处理正在下载的种子
        logger.info(f"【QB种子优化】处理正在下载的种子: {len(downloading_torrents)}个")
        for torrent in downloading_torrents:
            seeder_count = self._get_seeder_count(torrent)
            dlspeed = getattr(torrent, 'dlspeed', 0)
            progress = getattr(torrent, 'progress', 0) * 100
            
            # 计算综合评分：使用配置的权重
            speed_score = (dlspeed / (1024 * 1024)) * self._speed_weight  # 转换为MB/s并应用权重
            seeder_score = seeder_count * self._seeder_weight  # 做种数权重
            
            total_score = speed_score + seeder_score
            
            logger.debug(f"【QB种子优化】种子评分: {torrent.name}")
            logger.debug(f"  - 做种数: {seeder_count}, 下载速度: {StringUtils.str_filesize(dlspeed)}/s, 进度: {progress:.1f}%")
            logger.debug(f"  - 速度评分: {speed_score:.2f}, 做种评分: {seeder_score:.2f}")
            logger.debug(f"  - 综合评分: {total_score:.2f}")
            
            # 使用综合评分判断是否加入优化
            if total_score >= self._min_score_threshold:
                logger.debug(f"【QB种子优化】下载中种子符合条件: {torrent.name} (综合评分: {total_score:.2f})")
                high_seed_torrents.append({
                    'torrent': torrent,
                    'score': total_score,
                    'seeder_count': seeder_count,
                    'dlspeed': dlspeed,
                    'progress': progress
                })
            
            # 统计做种数分布
            if seeder_count >= 1:
                seeds_ge_1 += 1
            if seeder_count >= 5:
                seeds_ge_5 += 1
            if seeder_count >= 10:
                seeds_ge_10 += 1

        # 处理排队中的种子（分批启动获取做种数）
        if queued_torrents:
            logger.info(f"【QB种子优化】发现排队中的种子: {len(queued_torrents)}个")
            
            # 只处理队列最前面的任务，避免重复处理不合格的任务
            # 限制处理数量，避免负载过高
            max_process_count = min(self._max_priority_process, len(queued_torrents), 10 * self.MAX_QUEUE_BATCHES)
            queued_torrents = queued_torrents[:max_process_count]
            
            logger.info(f"【QB种子优化】准备处理队列最前面的{len(queued_torrents)}个种子:")
            for idx, torrent in enumerate(queued_torrents, 1):
                queue_pos = self._get_queue_position(torrent)
                logger.info(f"  处理第{idx}个: 队列位置 {queue_pos} | {torrent.name}")
            self._process_queued_torrents(downloader_obj, queued_torrents, high_seed_torrents, deadline)

        # 输出统计日志帮助定位为何为0
        logger.info(f"【QB种子优化】已完成种子数量: {completed_counter}")
        logger.info(f"【QB种子优化】正在下载的种子数量: {downloading_like_counter}")
        logger.info(f"【QB种子优化】排队中的种子数量: {queued_counter}")
        logger.info(f"【QB种子优化】做种数分布统计(仅下载中): ≥1:{seeds_ge_1} ≥5:{seeds_ge_5} ≥10:{seeds_ge_10}")
        top_states = sorted(state_counter.items(), key=lambda x: x[1], reverse=True)[:8]
        logger.info(f"【QB种子优化】状态分布Top: {top_states}")
        logger.info(f"【QB种子优化】处理策略: 直接处理下载中种子，分批启动排队种子获取做种数")
        
        logger.info(f"【QB种子优化】检查完成，发现{len(high_seed_torrents)}个高做种数的种子")
        limit = max(0, min(self.MAX_FRESH_PRIORITY, self._max_priority_process))
        newest = sorted(fresh, key=lambda item: self._first_int_attr(item, ['added_on']), reverse=True)[:limit]
        for torrent in reversed(newest):
            if time.monotonic() >= deadline:
                break
            self._set_qb_torrent_priority(downloader_obj, torrent.hash, 1)
        
        if high_seed_torrents:
            # 先按评分排序再截取，保证处理的是评分最高的一批
            high_seed_torrents.sort(key=lambda x: x['score'], reverse=True)
            if len(high_seed_torrents) > self._max_priority_process:
                logger.info(f"【功能3-综合评分】种子数量({len(high_seed_torrents)})超过配置限制({self._max_priority_process})，只处理评分最高的{self._max_priority_process}个")
                high_seed_torrents = high_seed_torrents[:self._max_priority_process]

            logger.info(f"【功能3-综合评分】按综合评分排序后的种子列表:")
            for i, torrent_info in enumerate(high_seed_torrents, 1):
                logger.info(f"  {i}. 评分{torrent_info['score']:.2f} | 做种{torrent_info['seeder_count']} | "
                            f"{StringUtils.str_filesize(torrent_info['dlspeed'])}/s | 进度{torrent_info['progress']:.1f}% | {torrent_info['torrent'].name}")

            # qB 的 API 调用是同步的：从最后一名到第一名依次置顶，第1名最终排在最前，无需先移到底部或等待
            total_count = len(high_seed_torrents)
            success_count = 0
            for torrent_info in reversed(high_seed_torrents):
                if time.monotonic() >= deadline:
                    break
                if self._set_qb_torrent_priority(downloader_obj, torrent_info['torrent'].hash, 1):
                    success_count += 1
            logger.info(f"【功能3-综合评分】优先级设置完成: 成功置顶{success_count}/{total_count}个")
        else:
            # 无匹配时输出采样日志
            sample = torrents[:10]
            logger.info("【QB种子优化】未匹配到高做种种子，采样前10条做种信息：")
            for t in sample:
                logger.info(f"  - {getattr(t, 'name', '')} | state={getattr(t, 'state','')} | seeds={self._get_seeder_count(t)} | raw=[num_seeds={getattr(t,'num_seeds',None)}, seeds={getattr(t,'seeds',None)}, seeders={getattr(t,'seeders',None)}, connected_seeds={getattr(t,'connected_seeds',None)}, num_complete={getattr(t,'num_complete',None)}]")

        # 命中过滤设置的种子（如keep标签）最后置顶，保证排在队列最前
        keep_torrents = [t for t in torrents
                         if getattr(t, 'progress', 0) < 1 and not self._is_paused_state(t) and self._get_exclude_reason(t)]
        for torrent in keep_torrents[:self._max_priority_process]:
            if time.monotonic() >= deadline:
                break
            self._set_qb_torrent_priority(downloader_obj, torrent.hash, 1)

        return len(high_seed_torrents)

    def _fresh_torrents(self, torrents) -> list:
        """新种子优先窗口内添加、未完成且未被停止的种子"""
        if self._new_first_hours <= 0:
            return []
        cutoff = time.time() - self._new_first_hours * 3600
        return [t for t in torrents
                if getattr(t, 'progress', 0) < 1 and not self._is_paused_state(t)
                and self._first_int_attr(t, ['added_on']) >= cutoff]

    def _process_queued_torrents(self, downloader_obj, queued_torrents, high_seed_torrents, deadline=None):
        """
        排队中的种子不会向 tracker 汇报，qB 显示的做种数通常是 0。
        这里临时强制启动一小批种子并主动重新汇报，轮询到 tracker 返回数据后再取消强制启动，
        不合格的移到队尾。探测结果缓存一段时间，避免每次运行重复探测。
        """
        if not queued_torrents:
            return
        if deadline is None:
            deadline = time.monotonic() + self.PRIORITY_SECONDS
        deadline = min(deadline, self._round_deadline)
        if time.monotonic() >= deadline:
            return
        prefix = "【功能3-排队探测】"
        cache = self._load_probe_cache()
        now = int(time.time())

        to_probe = []
        for torrent in queued_torrents:
            if time.monotonic() >= deadline:
                break
            cached = cache.get(torrent.hash)
            if cached and now - cached.get('ts', 0) < self.PROBE_CACHE_TTL:
                self._apply_queued_score(downloader_obj, torrent, cached.get('seeders', 0), 0,
                                         high_seed_torrents, prefix, from_cache=True)
            else:
                to_probe.append(torrent)

        batch_size = 10
        for start in range(0, min(len(to_probe), batch_size * self.MAX_QUEUE_BATCHES), batch_size):
            if (time.monotonic() >= deadline or self._emergency_low_disk or self._spool_blocked()
                    or self._spool_thaw_slots is not None):
                break
            batch = to_probe[start:start + batch_size]
            eligible = []
            claimed = set()
            for torrent in batch:
                if time.monotonic() >= deadline:
                    break
                self._get_torrent_files(downloader_obj, torrent.hash)
                paths = self._schedule_paths(torrent)
                occupied = self._occupied_paths(downloader_obj, self._ownership_torrents, torrent.hash,
                                                deadline=deadline)
                if occupied is None:
                    break
                if paths and not self._overlap(paths, occupied | claimed):
                    eligible.append(torrent)
                    claimed.update(paths)
            batch = eligible
            if not batch:
                continue
            if self._enable_spool_guard:
                eligible = []
                available = self._spool_admit_bytes
                for torrent in batch:
                    if time.monotonic() >= deadline:
                        break
                    remaining = self._remaining_download_bytes(downloader_obj, torrent)
                    if (remaining and remaining <= available
                            and not self._upload_blocked(downloader_obj, torrent, refresh=True)):
                        eligible.append(torrent)
                        available -= remaining
                batch = eligible
                if not batch:
                    continue
            if time.monotonic() >= deadline:
                break
            hashes = [t.hash for t in batch]
            logger.info(f"{prefix}探测第{start // batch_size + 1}批，共{len(batch)}个种子，最长等待{self._probe_wait_seconds}秒")
            forced = self._set_force_start(downloader_obj, hashes, True)
            if forced:
                for torrent in batch:
                    self._started_paths.update(self._schedule_paths(torrent))
            speed_map = {}
            results = {}
            try:
                self._reannounce(downloader_obj, hashes)
                results = self._poll_tracker_seeders(downloader_obj, hashes, deadline)
                if time.monotonic() >= deadline:
                    break
                refreshed, error = downloader_obj.get_torrents(ids=hashes)
                if not error:
                    speed_map = {t.hash: getattr(t, 'dlspeed', 0) for t in (refreshed or [])}
            finally:
                if forced:
                    self._set_force_start(downloader_obj, hashes, False)

            for torrent in batch:
                if time.monotonic() >= deadline:
                    break
                seeders = results.get(torrent.hash)
                if seeders is None:
                    logger.info(f"{prefix}tracker未返回有效数据，保持原队列位置: {torrent.name}")
                    continue
                cache[torrent.hash] = {'seeders': seeders, 'ts': now}
                self._apply_queued_score(downloader_obj, torrent, seeders, speed_map.get(torrent.hash, 0),
                                         high_seed_torrents, prefix)

        self._save_probe_cache(cache, now)

    def _apply_queued_score(self, downloader_obj, torrent, seeders, dlspeed, high_seed_torrents, prefix, from_cache=False):
        score = (dlspeed / (1024 * 1024)) * self._speed_weight + seeders * self._seeder_weight
        source = "缓存" if from_cache else "探测"
        if score >= self._min_score_threshold:
            logger.info(f"{prefix}[{source}] 做种{seeders}，评分{score:.2f}，加入优先级排序: {torrent.name}")
            high_seed_torrents.append({
                'torrent': torrent,
                'score': score,
                'seeder_count': seeders,
                'dlspeed': dlspeed,
                'progress': getattr(torrent, 'progress', 0) * 100
            })
        elif self._get_exclude_reason(torrent):
            logger.info(f"{prefix}[{source}] 做种{seeders}，评分{score:.2f}偏低，但命中过滤设置，保持队列位置: {torrent.name}")
        else:
            logger.info(f"{prefix}[{source}] 做种{seeders}，评分{score:.2f}低于{self._min_score_threshold}，移到队尾: {torrent.name}")
            self._set_qb_torrent_priority(downloader_obj, torrent.hash, 999)

    def _poll_tracker_seeders(self, downloader_obj, hashes: List[str], deadline=math.inf) -> Dict[str, Optional[int]]:
        """轮询直到 tracker 返回做种数或超时。tracker 正常但不提供统计时，退回使用刷新后的 num_complete"""
        results: Dict[str, Optional[int]] = {h: None for h in hashes}
        self._tracker_fallback.clear()
        working_without_stats = set()
        pending = set(hashes)
        deadline = min(deadline, time.monotonic() + max(self._probe_wait_seconds, 5))
        while pending and time.monotonic() < deadline:
            time.sleep(max(0, min(3, deadline - time.monotonic())))
            for torrent_hash in list(pending):
                if time.monotonic() >= deadline:
                    break
                status = self._get_tracker_seed_status(downloader_obj, torrent_hash)
                if not status:
                    continue
                if status['max_seeders'] is not None:
                    results[torrent_hash] = status['max_seeders']
                    pending.discard(torrent_hash)
                elif status['working']:
                    working_without_stats.add(torrent_hash)
                    pending.discard(torrent_hash)
        if working_without_stats and time.monotonic() < deadline:
            refreshed, error = downloader_obj.get_torrents(ids=list(working_without_stats))
            if not error:
                for torrent in refreshed or []:
                    self._tracker_fallback.add(torrent.hash)
                    results[torrent.hash] = self._get_seeder_count(torrent)
        return results

    def _load_probe_cache(self) -> dict:
        try:
            return dict(self.get_data('queued_probe_cache') or {})
        except Exception:
            return {}

    def _save_probe_cache(self, cache: dict, now: int):
        cache = {h: v for h, v in cache.items() if now - v.get('ts', 0) < self.PROBE_CACHE_TTL}
        try:
            self.save_data('queued_probe_cache', cache)
        except Exception as e:
            logger.debug(f"【QB种子优化】保存探测缓存失败: {e}")

    TRACKER_STATUS = {0: '禁用', 1: '未联系', 2: '工作中', 3: '更新中', 4: '出错'}

    @staticmethod
    def _tracker_field(tracker, key):
        if hasattr(tracker, 'get'):
            return tracker.get(key)
        return getattr(tracker, key, None)

    @staticmethod
    def _to_int(value, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _get_tracker_seed_status(self, downloader_obj, torrent_hash: str, *, deadline=math.inf) -> Optional[dict]:
        """
        读取种子各 tracker 的状态和做种数（tracker 返回的整个种群数据，比列表里的 num_complete 可靠）。
        返回 max_seeders（无统计为None）、working（有tracker正常工作）和便于日志的摘要。
        """
        try:
            trackers = self._bounded_rpc(downloader_obj.qbc.torrents_trackers, deadline, torrent_hash=torrent_hash)
            if trackers is None:
                return None
        except Exception as e:
            logger.debug(f"【QB种子优化】获取tracker信息失败 {torrent_hash} ({type(e).__name__})")
            return None
        max_seeders = None
        working = False
        unregistered = False
        summary = []
        for tracker in trackers or []:
            url = str(self._tracker_field(tracker, 'url') or '')
            if url.startswith('** ['):
                continue
            status = self._to_int(self._tracker_field(tracker, 'status'), -1)
            seeds = self._to_int(self._tracker_field(tracker, 'num_seeds'), -1)
            # 只采用“工作中”的统计；“更新中”往往是刚重新汇报、做种数可能是0或旧值
            if status == 2:
                working = True
                if seeds >= 0:
                    max_seeders = seeds if max_seeders is None else max(max_seeders, seeds)
            msg = self._tracker_field(tracker, 'msg') or ''
            if self.UNREGISTERED_RE.search(str(msg)):
                unregistered = True
            host = self._tracker_host(url) or 'unknown'
            summary.append(f"{host}:{self.TRACKER_STATUS.get(status, status)}")
        return {
            'max_seeders': max_seeders,
            'working': working,
            'unregistered': unregistered,
            'summary': ', '.join(summary) or '无tracker'
        }

    # tracker 明确表示种子已不存在（被站点删除）的返回信息；只认指明「种子」的说法，
    # 避免把 passkey/用户不存在等账号级错误当成种子被删，导致整站种子被误判
    UNREGISTERED_RE = re.compile(r'torrent not registered|unregistered torrent|torrent not found|'
                                 r'种子不存在|种子已被删除|种子未注册', re.I)

    def _verify_no_seeders(self, downloader_obj, torrent, *, deadline=math.inf) -> Tuple[str, str]:
        """
        复核候选种子是否真的无人做种。
        返回 (结论, 说明)，结论为 dead / gone / alive / young / unknown；gone 是站点已删除该种子的 dead。
        """
        active_seconds = self._first_int_attr(torrent, ['time_active'])
        if active_seconds < self._seed_check_grace_minutes * 60:
            return 'young', f"实际活跃{active_seconds // 60}分钟，未满{self._seed_check_grace_minutes}分钟"
        if getattr(torrent, 'dlspeed', 0) > 0:
            return 'alive', f"正在以{StringUtils.str_filesize(torrent.dlspeed)}/s下载"
        connected_seeds = self._first_int_attr(torrent, ['num_seeds'])
        if connected_seeds > 0:
            return 'alive', f"已连接{connected_seeds}个做种者"
        availability = getattr(torrent, 'availability', -1)
        if isinstance(availability, (int, float)) and availability >= 1:
            return 'alive', f"可用分布{availability:.2f}≥1，已连接用户拥有完整数据"

        self._checked_trackers.add((torrent.hash, torrent.added_on))
        status = self._get_tracker_seed_status(downloader_obj, torrent.hash, deadline=deadline)
        if status is None:
            return 'unknown', "获取tracker信息失败"
        if status['max_seeders'] is not None:
            if status['max_seeders'] > 0:
                self._positive_trackers.add((torrent.hash, torrent.added_on))
                return 'alive', f"tracker报告做种数{status['max_seeders']}"
            if type(availability) not in (int, float) or not 0 <= availability < 1:
                return 'unknown', "可用分布未知"
            return 'dead', f"tracker报告做种数{status['max_seeders']}，已活跃{active_seconds // 60}分钟"
        if status['working']:
            return 'unknown', "tracker未提供做种统计"
        if status['unregistered'] and type(availability) in (int, float) and 0 <= availability < 1:
            # 站点已删除该种子：不会再有人做种，重新汇报也没用，否则每轮都判成「未就绪」永远卡着
            return 'gone', f"站点已删除该种子（{status['summary']}）"
        return 'unknown', f"tracker尚未成功返回数据（{status['summary']}）"

    def _reannounce(self, downloader_obj, hashes: List[str], *, deadline=math.inf):
        try:
            self._bounded_rpc(downloader_obj.qbc.torrents_reannounce, deadline, torrent_hashes=hashes)
        except Exception as e:
            logger.debug(f"【QB种子优化】重新汇报tracker失败 ({type(e).__name__})")

    def _set_force_start(self, downloader_obj, hashes: List[str], enable: bool) -> bool:
        if enable and (self._spool_blocked() or self._spool_thaw_slots is not None or
                       set(hashes) & (self._pending_hashes() | self._protected_hashes | self._external_gone_hashes)):
            return False
        try:
            downloader_obj.qbc.torrents_set_force_start(enable=enable, torrent_hashes=hashes)
            return True
        except Exception as e:
            logger.warning(f"【QB种子优化】设置强制启动={enable}失败 ({type(e).__name__})")
            return False

    def _alive(self, torrents: list, include_add_stopped=False) -> list:
        blocked = (self._removed_hashes | self._external_gone_hashes | self._protected_hashes
                   | self._pending_hashes() | self._metadata_hashes | self._rechecked_this_run | set(self._moved_shells))
        if not include_add_stopped:
            blocked.update(self._recovering_hashes)
        paused = set(self._threshold_paused_hashes() or [])
        return [torrent for torrent in torrents if torrent.hash not in blocked
                and (not self._is_paused_state(torrent) or (torrent.hash in paused and not self._probe_owned(torrent))
                     or self._field(torrent, 'progress') == 1
                     or include_add_stopped and (self._probe_owned(torrent) or self._is_add_stopped_new(torrent)))
                and str(getattr(torrent, 'state', '')).lower() not in ('metadl', 'forcedmetadl')]

    @staticmethod
    def _snapshot_torrent(torrent) -> dict:
        return {
            'name': torrent.name,
            'size': getattr(torrent, 'size', 0),
            'progress': getattr(torrent, 'progress', None),
            'hash': torrent.hash,
            'tracker': QbOptimizerPlus._tracker_host(getattr(torrent, 'tracker', '')),
            'category': getattr(torrent, 'category', ''),
            'tags': getattr(torrent, 'tags', ''),
            'save_path': getattr(torrent, 'save_path', '') or '',
            'added_on': getattr(torrent, 'added_on', 0),
        }

    @classmethod
    def _neighbor_stamp(cls, task):
        return (task.added_on, cls._session_paths(task), task.state,
                getattr(task, 'completed', None), getattr(task, 'downloaded', None),
                getattr(task, 'size', None), getattr(task, 'progress', None))

    def _record_reject(self, reason):
        self._inc_metric('rejected', reason, 1)

    def _can_delete_files(self, downloader_obj, torrent, snapshot, files, verified_files=None, *,
                          force_refresh_neighbors=False, verified_neighbors=None, non_overlapping=None,
                          resolved_paths=None, deadline=math.inf, verified_neighbor_meta=None, required_neighbors=None):
        required = {str(h).lower() for h in (required_neighbors or ()) if h}
        if not self._paths_known or not self._file_tops(files):
            self._record_reject('delete_files_blocked_paths_or_tops')
            return False
        safe = all(file.priority != 0 for file in files)
        block_reason = None if safe else 'unselected'
        if not safe and not force_refresh_neighbors:
            self._record_reject('delete_files_blocked_unselected')
            return False
        pending = self._pending_hashes()
        kind, paths = self._ownership(torrent, 'READY', files, pending)
        if kind != 'EXACT' or not paths:
            self._record_reject('delete_files_blocked_ownership')
            return False
        if resolved_paths is not None:
            for raw in (*self._session_paths(torrent), self._temp_path):
                if raw and os.path.isabs(raw):
                    resolved_paths.setdefault(raw, os.path.realpath(raw))
        for other in snapshot:
            if time.monotonic() >= deadline:
                self._record_reject('delete_files_blocked_deadline')
                return False
            other_hash = self._field(other, 'hash')
            if other_hash == torrent.hash:
                continue
            if not other_hash or not os.path.isabs(self._field(other, 'save_path') or ''):
                self._record_reject('delete_files_blocked_neighbor_path')
                return False
            content = self._field(other, 'content_path')
            if content and not os.path.isabs(content):
                self._record_reject('delete_files_blocked_neighbor_path')
                return False
            if resolved_paths is not None:
                for raw in self._session_paths(other):
                    if raw and os.path.isabs(raw):
                        resolved_paths.setdefault(raw, os.path.realpath(raw))
            other_roots = self._roots(other)
            content_path = self._alias(os.path.realpath(content)) if content else ''
            conflicting = content_path and content_path not in other_roots and self._overlap(paths, [content_path])
            if conflicting and not force_refresh_neighbors:
                self._record_reject('delete_files_blocked_conflict')
                return False
            verify_active = verified_neighbor_meta is not None and (
                other.state.lower() in self.ACTIVE_DOWNLOAD_STATES or other_hash.lower() in required)
            if not verify_active and not conflicting and not self._overlap(paths, other_roots):
                if non_overlapping is not None:
                    non_overlapping[other_hash.lower()] = self._session_paths(other)
                continue
            if force_refresh_neighbors:
                neighbors = self._get_torrent_files(downloader_obj, other_hash, force_refresh=True, bypass_gone=True)
                status = self._files_cache[other_hash][0]
                if conflicting:
                    safe = False
                    block_reason = block_reason or 'conflict'
                    continue
                if status == 'READY':
                    if not neighbors or any(getattr(f, 'identity_known', False) is not True for f in neighbors):
                        safe = False
                        block_reason = block_reason or 'neighbor_files_unknown'
                        continue
                elif status == 'NO_METADATA':
                    other_kind, _ = self._ownership(other, status, neighbors, pending)
                    if other_kind == 'NO_PAYLOAD':
                        if verified_neighbors is not None:
                            verified_neighbors[other_hash.lower()] = self._neighbor_stamp(other)
                        continue
                    safe = False
                    block_reason = block_reason or 'neighbor_no_metadata'
                    continue
                else:
                    safe = False
                    block_reason = block_reason or 'neighbor_status'
                    continue
                if verified_neighbors is not None:
                    verified_neighbors[other_hash.lower()] = self._neighbor_stamp(other)
            elif verified_files and other_hash in verified_files:
                status, neighbors = 'READY', verified_files[other_hash]
            else:
                status, neighbors = self._get_torrent_files_state(downloader_obj, other_hash)
            kind, claimed = self._ownership(other, status, neighbors, pending)
            if kind == 'NO_PAYLOAD' or status == 'GONE':
                continue
            if (kind != 'EXACT' or self._overlap(paths, claimed)
                    or any(os.path.commonpath((root, path)) == path for root in other_roots for path in paths)):
                if not force_refresh_neighbors:
                    self._record_reject('delete_files_blocked_neighbor_overlap')
                    return False
                safe = False
                block_reason = block_reason or 'neighbor_overlap'
            elif verified_neighbor_meta is not None:
                verified_neighbor_meta[other_hash.lower()] = (
                    self._neighbor_stamp(other), frozenset(claimed), self._file_identity(neighbors))
        if not safe or time.monotonic() >= deadline:
            self._record_reject(f'delete_files_blocked_{"deadline" if time.monotonic() >= deadline else (block_reason or "unsafe")}')
            return False
        for metadata in (self.get_data('partfile_pending') or {}).values():
            if metadata.get('downloader') == self._current_downloader:
                if not metadata.get('tops') or self._overlap(paths, [os.path.join(root, top)
                        for root in self._roots(metadata) for top in metadata['tops']]):
                    self._record_reject('delete_files_blocked_partfile_pending')
                    return False
        return True

    def _verify_unstarted_delete(self, downloader_obj, snapshot, original, current, duplicate_of):
        if not snapshot or len({t.hash for t in snapshot}) != len(snapshot):
            return False
        keeper = next((t for t in snapshot if t.hash == duplicate_of.hash), None)
        if not keeper or current.state != original.state:
            return False
        fresh = []
        for before, after in ((original, current), (duplicate_of, keeper)):
            if (before.added_on != after.added_on or before.name != after.name
                    or self._session_paths(before) != self._session_paths(after)):
                return False
            status, files = self._get_torrent_files_state(downloader_obj, after.hash)
            previous = self._files_cache.get(after.hash)
            if status != 'READY' or (previous and self._file_identity(previous[1]) != self._file_identity(files)):
                return False
            fresh.append(files)
        # 删除前再确认副本没有被接管，依赖的主种跳过记录仍属于同一会话。
        guards = self._read_upload_guards()
        saved = (self.get_data('file_upload_guard') or {}).get(self._current_downloader, {})
        if guards.get(current.hash) != saved.get(current.hash):
            return False
        if self._file_identity(fresh[0]) != self._file_identity(fresh[1]):
            for field in ('added_on', 'skipped'):
                if guards.get(keeper.hash, {}).get(field) != saved.get(keeper.hash, {}).get(field):
                    return False
        self._receipts_cache = None
        status, _ = self._unstarted_duplicate_evidence(downloader_obj, current, keeper, *fresh)
        return status in ('CLEAN', 'SHARED')

    def _zombie_pending_clear(self, old, replacement):
        name = self._current_downloader
        keys = {old.hash.lower()}
        if replacement:
            keys.add(replacement['new_hash'].lower())
        blocked = (self.get_data('replacement_blocked') or {}).get(name, {})
        if keys.intersection(k.lower() for k in blocked):
            return False
        matched = False
        for table, pending in (('partfile_pending', self.get_data('partfile_pending') or {}),
                               ('replacement_pending', self._replacement_pending())):
            for key, row in pending.items():
                if row.get('downloader') != name:
                    continue
                new_key = (row.get('new_hash') or '').lower()
                if not keys.intersection((key.lower(), new_key)):
                    continue
                if (table == 'replacement_pending' and replacement and not matched
                        and row.get('source') == 'zombie' and key.lower() == old.hash.lower()
                        and name == replacement.get('downloader')
                        and row.get('old_added_on') == old.added_on == replacement.get('old_added_on')
                        and self._valid_epoch(row.get('submitted_at'))
                        and row['submitted_at'] == replacement.get('submitted_at')
                        and new_key == replacement['new_hash'].lower()
                        and row.get('new_added_on') == replacement.get('new_added_on')):
                    matched = True
                    continue
                return False
        return matched == bool(replacement)

    def _zombie_strict_occupied_paths(self, downloader_obj, snapshot, *, exclude_old_session, verified_files=None,
                                      deadline=math.inf):
        occupied = _PathIndex(self._started_paths)
        seen = set()
        pending = None
        try:
            for task in snapshot:
                key = task.hash.lower()
                session = (key, task.added_on)
                if key in seen or time.monotonic() >= deadline:
                    return None
                seen.add(key)
                if session == exclude_old_session:
                    continue
                self._known_roots(task)
                files = (verified_files or {}).get(session)
                if files is None:
                    status, files = self._get_torrent_files_state(
                        downloader_obj, task.hash, bypass_gone=True, read_only=True)
                    if (status == 'NO_METADATA'
                            and str(self._field(task, 'state') or '').lower() in ('stoppeddl', 'pauseddl')):
                        if pending is None:
                            pending = self._pending_hashes()
                        kind, _ = self._ownership(task, status, files, pending)
                        if kind == 'NO_PAYLOAD':
                            continue
                        return None
                    if status != 'READY':
                        return None
                if not files or not all(getattr(f, 'identity_known', False) is True for f in files):
                    return None
                kind, paths = self._ownership(task, 'READY', files, set())
                if kind != 'EXACT' or not paths:
                    return None
                occupied.update(paths, owner=key)
        except (OSError, TypeError, ValueError, AttributeError):
            return None
        return occupied if time.monotonic() < deadline else None

    @classmethod
    def _zombie_remaining(cls, files):
        if not files or not all(cls._valid_file_evidence(f) and f.identity_known and
                                (not f.priority or f.size > 0) for f in files):
            return None
        return sum(f.size * (1 - f.progress) for f in files if f.priority)

    def _zombie_new_budget(self, downloader_obj, old, new, snapshot, remaining, deadline):
        detail = self._last_zombie_budget_detail = dict(
            budget_reason=None, rem=remaining, raw=0, eff=0, headroom=0, disk_avail=None, spool_avail=None)

        def blocked(reason):
            detail['budget_reason'] = reason
            return False

        if time.monotonic() >= deadline:
            return blocked('deadline')
        if self._emergency_low_disk:
            return blocked('disk_shortfall')
        if self._spool_frozen:
            return blocked('spool_frozen')
        if self._refresh_weight_unknown:
            return blocked('weight_unknown')
        if not self._valid_counter(remaining) or remaining <= 0:
            return blocked('invalid_weight')
        new_session = (new.hash.lower(), new.added_on)
        accounted, sessions, completing = {}, {}, []
        seen = set()
        for task in snapshot:
            key = task.hash.lower()
            if time.monotonic() >= deadline:
                return blocked('deadline')
            if key in seen or key == new_session[0] and task.added_on != new.added_on:
                return blocked('duplicate_session')
            seen.add(key)
            if (key, task.added_on) == new_session or task.progress == 1:
                continue
            state = task.state.lower()
            if state not in self.ACTIVE_DOWNLOAD_STATES and not state.startswith('checking') and state != 'allocating':
                continue
            status, files = self._get_torrent_files_state(downloader_obj, task.hash, bypass_gone=True, read_only=True)
            if time.monotonic() >= deadline:
                return blocked('deadline')
            if status != 'READY':
                return blocked('files_not_ready')
            raw = self._zombie_remaining(files)
            if not self._valid_counter(raw):
                return blocked('invalid_weight')
            weight = raw
            if (state in self.ACTIVE_DOWNLOAD_STATES and self._enable_moved_clean
                    and getattr(task, 'seq_dl', False)
                    and (task.hash in self._evidence_cache or key in self._evidence_cache)):
                info = self._download_file_info(task, files)
                if info:
                    weight = self._cached_download_weight(task, info, files)
            detail['raw'] += raw
            detail['eff'] += weight
            accounted[key], sessions[key] = weight, task.added_on
            completing.append(max((f.size for f in files if f.priority and 0.85 <= f.progress < 1), default=0))
        # 只排除新种本会话。旧种尚未删除，不能假设它会释放任何可用空间。
        disk_extra, spool_extra, overlap, _ = self._reconcile_round_reservations(
            accounted, sessions, exclude_session=new_session)
        if not math.isfinite(disk_extra) or not math.isfinite(spool_extra):
            return blocked('weight_unknown')
        own = self._pending_spool_reserved.get((old.hash.lower(), new.hash.lower()), 0)
        if not self._valid_counter(own) or own > self._spool_reserved:
            return blocked('own_invalid')
        if own and self._start_reservations.get(new_session[0]) != (new.added_on, own):
            return blocked('own_session_mismatch')
        free = self._get_free_space_gb(downloader_obj)
        if not self._valid_counter(free) or not self._valid_epoch(self._min_disk_space_threshold):
            return blocked('free_unknown')
        headroom = min(sum(sorted(completing, reverse=True)[:3]), self.MAX_MOVE_HEADROOM_BYTES)
        disk = (free - max(self._min_disk_space_threshold, self.MIN_DISK_FLOOR_GB)) * 1024 ** 3
        spool = self._refresh_spool(read_only=True, own_reservation=own)
        disk_left = disk - headroom - disk_extra - detail['eff']
        spool_left = spool + overlap - spool_extra - detail['eff']
        detail.update(headroom=headroom, disk_avail=disk_left, spool_avail=spool_left)
        if time.monotonic() >= deadline:
            return blocked('deadline')
        if disk_left < remaining:
            return blocked('both_shortfall' if spool_left < remaining else 'disk_shortfall')
        if spool_left < remaining:
            return blocked('spool_shortfall')
        return True

    def _zombie_new_startable_preflight(self, downloader_obj, old, new, new_files, snapshot, entry, deadline):
        self._last_zombie_preflight_reason = None

        def fail(reason):
            self._last_zombie_preflight_reason = reason
            return None

        if (not self._zombie_clean_active() or time.monotonic() >= deadline
                or new.hash.lower() != entry['new_hash'].lower() or new.added_on != entry.get('new_added_on')
                or new.hash.lower() == old.hash.lower() or not self._zombie_pending_clear(old, entry)
                or not any(self._same_deletion_session(new, task) for task in snapshot if task.hash == new.hash)
                or not self._valid_epoch(new.added_on) or new.added_on > time.time()
                or self._get_exclude_reason(new) or new.hash in self._protected_hashes | self._recovering_hashes
                or new.hash in self._rechecked_this_run | self._metadata_hashes or self._probe_owned(new)
                or not self._valid_counter(new.progress) or new.progress >= 1 or not self._valid_epoch(new.size)
                or new.hash in (self.get_data('spool_paused') or {}).get(self._current_downloader, ())):
            return fail('basic')
        proof, stamp = 'active', None
        if self._unfinished_pause(new):
            if (self._enable_download_threshold and self._threshold_owners().get(new.hash) == new.added_on
                    and new.hash in (self.get_data('threshold_paused') or ())):
                proof = 'threshold'
            elif self._add_stopped_candidate(new):
                if self._mp_tagged(new):
                    proof = 'tag'
                else:
                    stamp = self._zombie_history(new)
                    if not stamp:
                        return fail('history')
                    proof = 'history'
            else:
                return fail('paused_proof')
        elif new.state.lower() not in self.ACTIVE_DOWNLOAD_STATES:
            return fail('state')
        actual_remaining = self._zombie_remaining(new_files)
        if not actual_remaining or not self._zombie_refresh_guard(downloader_obj, new, new_files):
            return fail('remaining_or_guard')
        kind, paths = self._ownership(new, 'READY', new_files, set())
        session = (new.hash.lower(), new.added_on)
        occupied = self._zombie_strict_occupied_paths(
            downloader_obj, snapshot, exclude_old_session=(old.hash.lower(), old.added_on),
            verified_files={session: new_files}, deadline=deadline)
        old_paths = {os.path.join(root, top) for root in self._known_roots(old) for top in entry['old_tops']}
        if kind != 'EXACT' or not paths or not old_paths:
            return fail('ownership')
        if occupied is None:
            return fail('occupied')
        if occupied.conflicts(old_paths):
            return fail('conflict_old')
        if occupied.conflicts(paths, exclude_hash=session[0]):
            return fail('conflict_new')
        if not self._zombie_new_budget(downloader_obj, old, new, snapshot, actual_remaining, deadline):
            return fail('budget')
        return dict(hash=new.hash, added_on=new.added_on, name=new.name, state=new.state, paths=self._session_paths(new),
                    size=new.size, tags=getattr(new, 'tags', ''), mp_proof=proof, history_stamp=stamp,
                    file_identity=self._file_identity(new_files), new_paths=paths, actual_remaining=actual_remaining,
                    file_progress={f.index: f.progress for f in new_files},
                    selected_indexes={f.index for f in new_files if f.priority != 0})

    def _zombie_final_invariant_check(self, old, snapshot, final, verified_neighbor_meta, new_preflight=None):
        """只读内存。返回需重验的活跃任务集合，None 表示本次必须撤销。"""
        before = {task.hash.lower(): task for task in snapshot}
        after = {task.hash.lower(): task for task in final}
        if len(before) != len(snapshot) or len(after) != len(final) or before.keys() != after.keys():
            return None
        changed = set()
        for key, task in after.items():
            if key == old.hash.lower():
                continue
            prior = before[key]
            if (not self._valid_epoch(task.added_on) or task.added_on > time.time()
                    or self._session_paths(prior) != self._session_paths(task)
                    or any(getattr(prior, k, None) != getattr(task, k, None)
                           for k in ('added_on', 'name', 'state', 'size', 'tags', 'category', 'completion_on'))):
                return None
            if new_preflight and key == new_preflight['hash'].lower():
                if (any(new_preflight[k] != getattr(task, k, '') for k in ('added_on', 'name', 'state', 'size', 'tags'))
                        or new_preflight['paths'] != self._session_paths(task) or self._get_exclude_reason(task)
                        or new_preflight['mp_proof'] == 'tag' and not self._mp_tagged(task)
                        or new_preflight['mp_proof'] in ('tag', 'history') and not self._add_stopped_candidate(task)
                        or new_preflight['mp_proof'] == 'threshold' and not self._enable_download_threshold
                        or not self._valid_counter(task.progress) or task.progress >= 1):
                    return None
            for field in self.RESUME_COUNTERS:
                a, b = getattr(prior, field, None), getattr(task, field, None)
                if a == b:
                    continue
                if (task.state.lower() not in self.ACTIVE_DOWNLOAD_STATES or key not in verified_neighbor_meta
                        or not self._valid_counter(a) or not self._valid_counter(b)
                        or (b > a if field == 'amount_left' else b < a)
                        or not self._valid_counter(task.progress) or task.progress >= 1):
                    return None
                changed.add(key)
                if len(changed) > 30:
                    return None
        return changed


    def _load_zombie_intent_protection(self, downloader_name):
        self._zombie_intents = (self.get_data('zombie_delete_intent') or {}).get(downloader_name, {})
        for key, intent in self._zombie_intents.items():
            if intent.get('state') in ('prepared', 'deleting', 'uncertain', 'reclaim_pending'):
                self._protected_hashes.update((key, key.lower()))

    def _save_zombie_intent(self, key, intent, *, previous=None):
        # prepared 落盘后先读回确认。撤销和结案只能修改本次提交，不能覆盖同哈希的新意图。
        name = self._current_downloader
        try:
            table = self.get_data('zombie_delete_intent') or {}
            entries = table.setdefault(name, {})
            if entries.get(key) != previous:
                return False
            if intent is None:
                entries.pop(key, None)
            else:
                entries[key] = intent
            if self.save_data('zombie_delete_intent', table) is False:
                return False
            self._zombie_intents = (self.get_data('zombie_delete_intent') or {}).get(name, {})
            return self._zombie_intents.get(key) == intent
        except Exception as error:
            logger.warning(f'半成品删除意图保存失败 {key} ({type(error).__name__})')
            return False

    def _forget_zombie_miss(self, key, added_on):
        try:
            if not self._clear_replacement_miss(key, expected_added_on=added_on):
                raise RuntimeError('删除授权清理失败')
            return True
        except Exception as error:
            logger.warning(f'半成品旧搜索记录清理失败 {key} ({type(error).__name__})')
            return False
        finally:
            for tables in (self._schedule_tables, self._scan_snapshot or {}):
                for rows in (tables.get('replacement_miss_scoped', {}).get(self._current_downloader, {}),
                             tables.get('replacement_miss', {})):
                    row = rows.get(key, {})
                    if (self._field(row, 'added_on') == added_on
                            and self._field(row, 'downloader') == self._current_downloader):
                        rows.pop(key, None)

    def _cleanup_removed_session_state(self, current):
        key, added, name = current.hash, current.added_on, self._current_downloader
        complete = self._forget_zombie_miss(key, added)
        try:
            self._release_threshold_owner(current)
        except Exception as error:
            complete = False
            logger.warning(f'半成品暂停归属清理失败 {key} ({type(error).__name__})')
        for tables in (self._schedule_tables, self._scan_snapshot or {}):
            owners = tables.get('threshold_paused_owners', {})
            if owners.get(name, {}).get(key) == added:
                owners[name].pop(key)
                if not any(key in values for values in owners.values()):
                    tables['threshold_paused'] = [h for h in tables.get('threshold_paused', []) if h != key]
        for table in self.SESSION_TABLES:
            if table == 'replacement_miss_scoped':
                continue
            for tables in (self._schedule_tables, self._scan_snapshot or {}):
                for cached in (table, '_' + table):
                    rows = tables.get(cached, {}).get(name, {})
                    if self._field(rows.get(key), 'added_on') == added:
                        rows.pop(key)
            try:
                data = self.get_data(table) or {}
                rows = data.get(name, {})
                if self._field(rows.get(key), 'added_on') == added:
                    rows.pop(key)
                    if self.save_data(table, data) is False:
                        raise RuntimeError('保存失败')
            except Exception as error:
                complete = False
                logger.warning(f'半成品会话状态清理失败 {table} {key} ({type(error).__name__})')
        if self._backoff_table is not None:
            rows = self._backoff_table.get(name, {})
            if self._field(rows.get(key), 'added_on') == added:
                rows.pop(key)
        for cache in (self._files_cache, self._files_cache_meta, self._occupied_cache, self._evidence_cache,
                      self._moved_shells, self._mp_sources):
            cache.pop(key, None)
        self._invalidate_transfer_records(key)
        return complete

    def _zombie_payload_gone(self, intent, deadline, readded=None, *, downloader_obj=None):
        pairs = intent.get('payload_files')
        if not pairs:
            return False
        end = min(deadline, time.monotonic() + 2.0)
        try:
            if readded:
                # 同一下载目录内可以有多个任务。新会话占用旧载荷路径或归属不明时保留清单。
                self._known_roots(readded)
                result = self._bounded_rpc(self._get_torrent_files_state, end, downloader_obj, readded.hash,
                                           bypass_gone=True, read_only=True)
                if not result or result[0] != 'READY' or not all(f.identity_known for f in result[1]):
                    return False
                kind, occupied = self._ownership(readded, 'READY', result[1], set())
                if kind != 'EXACT' or not occupied or _PathIndex(occupied).conflicts(path for pair in pairs for path in pair):
                    return False
            while time.monotonic() < end:
                clear = True
                for pair in pairs:
                    if len(pair) != 2 or not os.path.isabs(pair[0]) or pair[1] != pair[0] + '.!qB':
                        return False
                    for path in pair:
                        if time.monotonic() >= end:
                            return False
                        try:
                            os.lstat(path)
                            clear = False
                        except FileNotFoundError:
                            pass
                if clear:
                    return True
                if intent.get('state') == 'reclaim_pending':
                    # 后续轮次每份清单只复查一次，避免前几份残留耗完整轮对账时间。
                    return False
                time.sleep(min(0.2, max(0, end - time.monotonic())))
        except (OSError, TypeError, ValueError, AttributeError):
            return False
        return False

    def _zombie_removed(self, downloader_obj, current, intent, deadline, *, readded=None):
        key = current.hash
        if readded is None:
            self._removed_hashes.add(key)
        else:
            self._protected_hashes.add(key)
        cleanup_ok = intent.get('cleanup_complete') is True or self._cleanup_removed_session_state(current)
        if intent['state'] != 'reclaim_pending':
            self._zombie_metrics['qb_removed'] += 1
        amount = intent.get('allocated_bytes', 0)
        cleared = intent.get('reclaimed') or self._zombie_payload_gone(
            intent, deadline, readded, downloader_obj=downloader_obj)
        if cleared:
            if not intent.get('reclaimed'):
                self._zombie_metrics['reclaimed_confirmed'] += 1
                self._zombie_metrics['reclaimed_bytes_confirmed'] += amount
        else:
            self._zombie_metrics['reclaim_pending'] += 1
            self._zombie_metrics['reclaim_pending_bytes'] += amount
            logger.warning(f'qB 旧会话已移除，半成品文件回收尚未确认 {key}，占用 {amount} 字节')
        pending = None if cleared and cleanup_ok else dict(
            intent, state='reclaim_pending', reclaimed=bool(cleared), cleanup_complete=cleanup_ok)
        if pending == intent or not self._save_zombie_intent(key, pending, previous=intent) or pending:
            self._protected_hashes.add(key)

    def _zombie_uncertain(self, key, intent):
        self._protected_hashes.add(key)
        if intent['state'] == 'reclaim_pending':
            return
        self._forget_zombie_miss(key, intent['added_on'])
        if intent['state'] != 'uncertain':
            self._save_zombie_intent(key, dict(intent, state='uncertain'), previous=intent)

    def _reconcile_zombie_delete_intents(self, downloader_obj, downloader_name, torrents):
        if not self._zombie_intents or downloader_name != self._current_downloader:
            return
        sessions = {task.hash.lower(): task for task in torrents}
        if len(sessions) != len(torrents):
            return
        deadline = min(self._round_deadline - 45, time.monotonic() + 10)
        entries = sorted(self._zombie_intents.items(), key=lambda item: item[1].get('state') == 'reclaim_pending')
        for key, row in entries:
            if time.monotonic() >= deadline:
                break
            if (row.get('downloader') != downloader_name or row.get('hash') != key
                    or not self._valid_epoch(row.get('added_on')) or not self._valid_epoch(row.get('issued_at'))):
                continue
            self._protected_hashes.add(key)
            task = sessions.get(key.lower())
            try:
                grace_elapsed = time.time() - row['issued_at'] >= self.ZOMBIE_DELETE_UNCERTAIN_GRACE
                if task is None or getattr(task, 'added_on', None) != row['added_on'] or grace_elapsed:
                    task = self._session(downloader_obj.qbc, key)
                if task is not None and (not self._valid_epoch(getattr(task, 'added_on', None))
                                         or task.added_on > time.time()):
                    self._zombie_uncertain(key, row)
                    continue
                if task is None or task.added_on != row['added_on']:
                    current = SimpleNamespace(hash=key, added_on=row['added_on'])
                    self._zombie_removed(downloader_obj, current, row, deadline, readded=task)
                elif row['state'] != 'reclaim_pending':
                    if grace_elapsed:
                        if self._forget_zombie_miss(key, row['added_on']):
                            self._save_zombie_intent(key, None, previous=row)
                    else:
                        self._zombie_uncertain(key, row)
            except Exception as error:
                self._zombie_uncertain(key, row)
                logger.warning(f'半成品删除仍待确认 {key} ({type(error).__name__})')


    def _zombie_verify_old(self, downloader_obj, old, baseline, evidence, replacement, deadline, zombie_library=False):
        if (time.monotonic() >= deadline or not baseline
                or old.hash in self._protected_hashes | self._removed_hashes | self._external_gone_hashes
                or not self._zombie_pending_clear(old, replacement)):
            raise ValueError('zombie_protected')
        saved = (self.get_data('zombie_stall_state') or {}).get(self._current_downloader, {}).get(old.hash)
        if not saved or self._zombie_stall_sig(saved) != self._zombie_stall_sig(baseline):
            raise ValueError('zombie_stall_changed')
        known, files = self._files_ready_known(downloader_obj, old.hash, force_refresh=True, bypass_gone=True)
        if not known or not self._zombie_refresh_guard(downloader_obj, old, files):
            raise ValueError('zombie_upload_blocked')
        local = self._zombie_ready(old, saved, files)
        if not local:
            raise ValueError('zombie_not_stalled')
        identity = self._zombie_original_identity(old)
        if not identity or time.monotonic() >= deadline:
            raise ValueError('zombie_history')
        media, stamp = identity
        pairs = None
        if media.type == MediaType.TV:
            _, pairs = self._remaining_episodes(downloader_obj, old, deadline=deadline)
            if not pairs:
                raise ValueError('zombie_episodes')
        if replacement:
            if (replacement.get('history_stamp') != list(stamp)
                    or replacement.get('media_id') != self._media_fingerprint(media)
                    or sorted(self._file_tops(files)) != replacement.get('old_tops')
                    or media.type == MediaType.TV and sorted(map(list, pairs)) != list(
                        map(list, replacement.get('episode_pairs') or []))):
                raise ValueError('zombie_replacement_changed')
        elif zombie_library:
            proof = self._zombie_library_proof(old, files, deadline, identity)
            if not proof or zombie_library is not True and proof != zombie_library:
                raise ValueError('zombie_library_changed')
            zombie_library = proof
        elif not self._zombie_empty_drop_authorized(
                old, evidence, files=files, media=media, history_stamp=stamp, stall_sig=self._zombie_stall_sig(saved),
                remaining_pairs=pairs):
            raise ValueError('zombie_unauthorized')
        return dict(files=files, local=local, baseline=saved, history_stamp=stamp, zombie_library=zombie_library,
                    file_identity=self._file_identity(files), selected_indexes={f.index for f in files if f.priority})

    def _zombie_prepare(self, downloader_obj, old, snapshot, baseline, evidence, replacement, deadline, zombie_library=False):
        # A. 两次严格文件归属检查之间更新会话集，第二次强制读取重叠邻居的文件。
        verified = self._zombie_verify_old(downloader_obj, old, baseline, evidence, replacement, deadline, zombie_library)
        if not self._can_delete_files(downloader_obj, old, snapshot, verified['files'], deadline=deadline):
            raise ValueError('zombie_files_blocked')
        if time.monotonic() >= deadline:
            raise ValueError('deadline')
        checked = self._deletion_snapshot(downloader_obj.qbc)
        sessions = {task.hash.lower(): task for task in checked}
        current = sessions.get(old.hash.lower())
        if not self._same_deletion_session(old, current) or not self._zombie_drop_still_safe_memory(current, verified['baseline']):
            raise ValueError('zombie_session_changed')
        neighbors = {}
        required_neighbors = {replacement['new_hash'].lower()} if replacement and replacement.get('new_hash') else None
        if not self._can_delete_files(downloader_obj, current, checked, verified['files'],
                                      force_refresh_neighbors=True, verified_neighbor_meta=neighbors,
                                      required_neighbors=required_neighbors, deadline=deadline):
            raise ValueError('zombie_files_blocked')
        if self._zombie_final_invariant_check(old, snapshot, checked, neighbors) is None:
            raise ValueError('zombie_neighbors_changed')
        _, paths = self._ownership(current, 'READY', verified['files'], set())
        if self._started_paths.conflicts(paths):
            raise ValueError('zombie_files_blocked')
        preflight = None
        if replacement:
            new = sessions.get(replacement['new_hash'].lower())
            if not new or new.added_on != replacement.get('new_added_on') or new.hash.lower() == old.hash.lower():
                raise ValueError('zombie_new_session')
            known, files = self._files_ready_known(downloader_obj, new.hash, force_refresh=True, bypass_gone=True)
            if (not known or not self._replacement_ready_detail(
                    downloader_obj, current, new, files, replacement, deadline=deadline)[0]):
                raise ValueError('zombie_not_ready')
            preflight = self._zombie_new_startable_preflight(
                downloader_obj, current, new, files, checked, replacement, deadline)
            # 换种核验重新读取过文件列表，必须与第二次归属核验看到的同一份清单一致。
            if not preflight or neighbors.get(new.hash.lower()) != (
                    self._neighbor_stamp(new), preflight['new_paths'], preflight['file_identity']):
                cause = 'preflight' if not preflight else 'neighbor_mismatch'
                detail = f" detail={self._last_zombie_preflight_reason or 'unknown'}" if not preflight else ''
                if not preflight and self._last_zombie_preflight_reason == 'budget':
                    detail += f' {self._last_zombie_budget_detail}'
                logger.warning(f'zombie_new_blocked {old.hash} → {new.hash} {cause} '
                               f'in_neighbors={new.hash.lower() in neighbors}{detail}')
                raise ValueError('zombie_new_blocked')
        verified = self._zombie_verify_old(downloader_obj, current, baseline, evidence, replacement, deadline,
                                           verified['zombie_library'])
        return current, checked, neighbors, verified, preflight

    def _zombie_recheck_prepared(self, downloader_obj, current, verified, new_preflight, deadline):
        # B.5. 落盘期间文件选择可能改变，即使两个文件恰好等大也必须发现。
        old_files = None
        for proof in (verified, new_preflight):
            if proof is None:
                continue
            if time.monotonic() >= deadline:
                return False
            key = proof.get('hash', current.hash)
            known, files = self._files_ready_known(downloader_obj, key, force_refresh=True, bypass_gone=True)
            if (not known or self._file_identity(files) != proof['file_identity']
                    or {f.index for f in files if f.priority != 0} != proof['selected_indexes']
                    or any(not self._valid_file_evidence(f) for f in files)):
                return False
            if proof is verified:
                old_files = files
                if self._zombie_file_progress_sig(files) != verified['baseline']['file_progress_sig']:
                    return False
                self._zombie_local_files_check(current, files, expected_sig=verified['baseline']['local_files_sig'],
                                               require_stall_seconds=self._zombie_clean_stall_hours * 3600)
            elif (not 0 < self._zombie_remaining(files) <= proof['actual_remaining']
                  or any(f.progress < proof['file_progress'][f.index] for f in files)):
                return False
        if time.monotonic() >= deadline or self._zombie_history(current) != verified['history_stamp']:
            return False
        if verified.get('zombie_library'):
            if (not old_files or not self._zombie_refresh_guard(downloader_obj, current, old_files)
                    or not self._zombie_ready(current, verified['baseline'], old_files)
                    or self._zombie_library_proof(current, old_files, deadline) != verified['zombie_library']):
                return False
        if new_preflight and new_preflight['mp_proof'] == 'history':
            return (self._zombie_history(SimpleNamespace(**new_preflight)) == new_preflight['history_stamp']
                    and time.monotonic() < deadline)
        return time.monotonic() < deadline

    def _delete_zombie(self, downloader_obj, torrent, baseline, evidence, replacement, deadline, abort,
                       zombie_library=False):
        self._last_zombie_abort_reason = None
        key = torrent.hash
        qbc = downloader_obj.qbc
        if self._zombie_deletes_this_run >= self._zombie_clean_max_per_round:
            return abort('zombie_quota')
        prepared = None
        moving_neighbors = {}
        try:
            snapshot = self._deletion_snapshot(qbc)
            for attempt in range(3):
                old = next((task for task in snapshot if task.hash == key), None)
                if not self._same_deletion_session(torrent, old):
                    return abort('zombie_session_changed')
                current, checked, neighbors, verified, preflight = self._zombie_prepare(
                    downloader_obj, old, snapshot, baseline, evidence, replacement, deadline, zombie_library)
                if any(h not in neighbors or neighbors[h][1:] != prior for h, prior in moving_neighbors.items()):
                    return abort('zombie_neighbor_files_changed')
                if time.monotonic() >= deadline:
                    return abort('deadline')
                # B. 先持久化回收清单。prepared 同时覆盖 qB 接受请求后立即崩溃的窗口。
                local = verified['local']
                intent = dict(state='prepared', downloader=self._current_downloader, hash=key,
                              added_on=current.added_on, issued_at=time.time(), miss_ts=(evidence or {}).get('ts'),
                              payload_files=list(map(list, local['payload_files'])),
                              file_identity=verified['baseline']['file_identity'], local_files_sig=local['local_files_sig'],
                              allocated_bytes=local['allocated_bytes'], resident_bytes=local['resident_bytes'])
                if not self._save_zombie_intent(key, intent):
                    self._protected_hashes.add(key)
                    return abort('zombie_prepare_failed')
                prepared = intent
                if not self._zombie_recheck_prepared(downloader_obj, current, verified, preflight, deadline):
                    raise ValueError('zombie_prepared_changed')
                # C. 此快照至 D 仅比较内存中的不可变证据，不做文件、数据库、日志或 API 调用。
                final = self._deletion_snapshot(qbc)
                final_old = next((task for task in final if task.hash == key), None)
                if (not self._same_deletion_session(current, final_old)
                        or not self._zombie_drop_still_safe_memory(final_old, verified['baseline'])
                        or not (replacement or zombie_library) and not evidence['ts'] <= time.time() < evidence['ts'] + self.REPLACEMENT_RETRY_SECONDS):
                    raise ValueError('zombie_final_session')
                changed = self._zombie_final_invariant_check(current, checked, final, neighbors, preflight)
                if changed is None:
                    raise ValueError('zombie_final_neighbors')
                unverified_moving = changed - moving_neighbors.keys()
                if unverified_moving and attempt == 2:
                    raise ValueError('zombie_final_neighbors')
                if unverified_moving:
                    if not self._save_zombie_intent(key, None, previous=prepared):
                        self._protected_hashes.add(key)
                        return abort('zombie_revoke_failed')
                    prepared = None
                    moving_neighbors.update({h: neighbors[h][1:] for h in changed})
                    snapshot = final
                    continue
                if (time.monotonic() >= deadline or not self._zombie_clean_active()
                        or self._zombie_deletes_this_run >= self._zombie_clean_max_per_round):
                    raise ValueError('zombie_final_budget')
                # D. 请求一经发出即计配额。异常也必须回查，不能重新提交。
                self._zombie_deletes_this_run += 1
                try:
                    qbc.torrents_delete(delete_files=True, torrent_hashes=key)
                except Exception:
                    pass
                break
        except Exception as error:
            if prepared is not None and not self._save_zombie_intent(key, None, previous=prepared):
                self._protected_hashes.add(key)
            reason = str(error) if isinstance(error, ValueError) and str(error).startswith('zombie_') else 'exception'
            return abort(reason)
        try:
            post = self._session(qbc, key)
            removed = post is None or (self._valid_epoch(getattr(post, 'added_on', None))
                                       and post.added_on <= time.time() and post.added_on != current.added_on)
        except Exception:
            removed = False
        if not removed:
            self._zombie_uncertain(key, intent)
            return 'DELETE_UNCERTAIN'
        self._zombie_removed(downloader_obj, current, intent, deadline, readded=post)
        return 'REMOVED'


    def _delete_torrent(self, downloader_obj, torrent, all_torrents, prefix, *, record_only=False,
                        replacement=None, require_unstarted_moved=False, verified_drop=False, duplicate_of=None,
                        drop_evidence=None, site_gone=False, require_min_active=False, deadline=math.inf,
                        zombie_drop=False, zombie_baseline=None, zombie_library=False):
        zombie_replacement = bool(replacement and replacement.get('source') == 'zombie')
        zombie_mode = bool(zombie_drop or zombie_replacement or zombie_library)
        guarded = bool(verified_drop or replacement or zombie_mode)

        def abort(reason):
            if zombie_mode:
                self._last_zombie_abort_reason = reason
                logger.info(f'【僵尸临删中止】[{torrent.hash[:10]}] {torrent.name}: {reason}')
            if guarded:
                self._record_reject(f'delete_abort_{reason}')
            return 'ABORTED' if zombie_mode else False

        if guarded and (record_only or duplicate_of is not None or require_unstarted_moved
                        or sum(map(bool, (verified_drop, replacement, zombie_drop, zombie_library))) > 1):
            return abort('invalid_mode')
        if zombie_mode and not self._zombie_clean_active():
            return abort('zombie_disabled')
        if time.monotonic() >= deadline:
            return abort('deadline')
        if zombie_mode:
            if zombie_replacement:
                zombie_baseline = replacement.get('zombie_baseline')
            return self._delete_zombie(downloader_obj, copy(torrent), zombie_baseline, drop_evidence, replacement,
                                       deadline, abort, zombie_library)
        if verified_drop:
            evidence = drop_evidence if drop_evidence is not None else self._get_replacement_miss(torrent.hash)
            if not self._verified_empty_search(torrent, evidence, max_age=self.REPLACEMENT_RETRY_SECONDS):
                return abort('unverified_empty_search')
        if guarded:
            torrent = copy(torrent)
        torrent_hash = torrent.hash
        if require_unstarted_moved:
            record_only = True
            original = self._file_identity(self._get_torrent_files(downloader_obj, torrent_hash))
            if not original or not getattr(torrent, 'added_on', 0):
                return False
        if (torrent_hash in self._removed_hashes | self._external_gone_hashes | self._protected_hashes
                or (not guarded and not record_only
                    and torrent_hash in self._replacement_cooling_hashes([torrent]))
                or (torrent_hash in self._pending_hashes() and not replacement)
                or self._get_exclude_reason(torrent) or (not guarded and not record_only and not self._original_identity(torrent))):
            return abort('precheck')
        try:
            raw_snapshot = downloader_obj.qbc.torrents_info()
            if raw_snapshot is None or isinstance(raw_snapshot, (dict, str, bytes)):
                raise ValueError('下载器快照无效')
            snapshot = [self._as_torrent_obj(item) for item in raw_snapshot]
            if guarded:
                snapshot = [copy(task) for task in snapshot]
                if len({task.hash.lower() for task in snapshot}) != len(snapshot):
                    return abort('duplicate_snapshot')
            self._ownership_torrents = snapshot
        except Exception:
            if guarded:
                return abort('snapshot_error')
            snapshot = None
        try:
            check = snapshot if snapshot is not None else downloader_obj.qbc.torrents_info(torrent_hashes=torrent_hash)
            current = next((item for item in check if self._field(item, 'hash') == torrent_hash), None)
            current = self._as_torrent_obj(current)
            if (current is None or self._field(current, 'added_on') != getattr(torrent, 'added_on', None)
                    or self._field(current, 'save_path') != torrent.save_path
                    or self._field(current, 'name') != torrent.name or self._get_exclude_reason(current)):
                return abort('session_changed')
            if record_only and duplicate_of and self._add_stopped_candidate(torrent):
                if (replacement or require_unstarted_moved
                        or not self._verify_unstarted_delete(downloader_obj, snapshot, torrent, current, duplicate_of)):
                    return False
                if time.monotonic() >= deadline:
                    return False
                return self._remove_verified_torrent(downloader_obj, current, prefix, delete_files=False)
            if not record_only:
                cur_prog = float(getattr(current, 'progress', 0) or 0)
                cur_state = str(getattr(current, 'state', '') or '').lower()
                if cur_prog >= 1 or cur_state in ('uploading', 'stalledup', 'forcedup', 'queuedup', 'stoppedup', 'pausedup'):
                    return abort('completed')
                if verified_drop and not self._drop_still_safe(torrent, current, strict_live=require_min_active):
                    return abort('drop_unsafe')
            if guarded:
                known, files = self._files_ready_known(downloader_obj, torrent_hash, force_refresh=True, bypass_gone=True)
                if not known or self._session_paths(current) != self._session_paths(torrent):
                    return abort('files_or_paths')
                old_file_id = self._file_identity(files)
            else:
                files = self._get_torrent_files(downloader_obj, torrent_hash, force_refresh=True)
            if duplicate_of:
                keeper = next((item for item in snapshot or [] if item.hash == duplicate_of.hash), None)
                keeper_guard = self._schedule_entries('file_upload_guard').get(keeper.hash, {}) if keeper else {}
                keeper_protected = bool(keeper and (keeper.hash in self._protected_hashes or keeper_guard.get('guard_paused')))
                if (not record_only or not keeper or not keeper.added_on or not current.added_on
                        or keeper.added_on != duplicate_of.added_on or keeper.hash in self._pending_hashes()
                        or (keeper_protected and not self._add_stopped_candidate(current))
                        or os.path.normpath(keeper.save_path) != os.path.normpath(current.save_path)
                        or keeper.name.strip() != current.name.strip()
                        or not self._dedupe_allowed(current) or current.state != torrent.state
                        or current.progress > keeper.progress or not files
                        or self._add_stopped_candidate(current)
                        or self._file_identity(files) != self._file_identity(
                            self._get_torrent_files(downloader_obj, keeper.hash, force_refresh=True))):
                    return False
            if require_unstarted_moved and (snapshot is None or self._file_identity(files) != original
                                            or self._session_paths(current) != self._session_paths(torrent)
                                            or not self._unfinished_pause(current)):
                return False
            if require_unstarted_moved:
                self._receipts_cache = None
            if not files or self._upload_blocked(downloader_obj, current, refresh=True, files=files):
                return abort('upload_blocked')
            guard = self._evidence_cache[torrent_hash]
            if require_unstarted_moved and not self._verified_moved_shell(current, files):
                return False
            guard_entry = self._schedule_entries('file_upload_guard').get(torrent_hash, {})
            if (guard['side_blocked']
                    or (not record_only and (guard['backlog'] or guard_entry.get('receipt_errors')))
                    or (guard['moved'] and not record_only and not replacement)):
                return abort('guard_blocked')
            if guarded:
                if time.monotonic() >= deadline:
                    return abort('deadline')
                media = self._original_identity(current, refresh_history=True, strict_history=True)
                if not media:
                    return abort('identity_missing')
                recognized_history_stamp = self._verified_media[self._media_cache_key(current)][1]
                remaining = None
                if verified_drop and media.type == MediaType.TV:
                    _, remaining = self._remaining_episodes(downloader_obj, current, deadline=deadline)
                if verified_drop and not self._verified_empty_drop_authorized(
                        current, evidence, files=files, media=media, remaining_pairs=remaining,
                        live=drop_evidence is not None):
                    return abort('empty_drop_unauthorized')
            if record_only and getattr(current, 'progress', 0) >= 1 and (
                    guard['moved'] != guard['media'] or guard['partial'] or not self._only_sidecars(current, files)):
                return False
            verified_files = {}
            if replacement:
                if snapshot is None or sorted(self._file_tops(files)) != replacement['old_tops']:
                    return abort('old_tops_changed')
                new_hash = replacement['new_hash']
                new = self._as_torrent_obj(next(
                    (item for item in snapshot if str(self._field(item, 'hash') or '').lower() == new_hash.lower()),
                    None))
                if not new or not new.added_on or new.added_on != replacement.get('new_added_on'):
                    return abort('new_session_changed')
                known, new_files = self._files_ready_known(downloader_obj, new.hash, force_refresh=True, bypass_gone=True)
                if not known:
                    return abort('new_files_unknown')
                new_file_id = self._file_identity(new_files)
                if not self._replacement_ready_detail(downloader_obj, current, new, new_files, replacement,
                                                      deadline=deadline)[0]:
                    return abort('replacement_not_ready')
                verified_files[new.hash] = new_files
            delete_files = (not record_only and snapshot is not None
                            and self._can_delete_files(downloader_obj, current, snapshot, files, verified_files,
                                                       deadline=deadline))
            # 先复查重叠任务的文件归属。此处到最终快照之间仍可能有任务加入。
            if guarded and (replacement or delete_files):
                if time.monotonic() >= deadline:
                    return abort('deadline')
                final_snap = self._deletion_snapshot(downloader_obj.qbc)
                verified_neighbors, non_overlapping, resolved_paths = {}, {}, {}
                can_delete = self._can_delete_files(downloader_obj, current, final_snap, files,
                                                    force_refresh_neighbors=True,
                                                    verified_neighbors=verified_neighbors,
                                                    non_overlapping=non_overlapping,
                                                    resolved_paths=resolved_paths,
                                                    deadline=deadline)
                delete_files = delete_files and can_delete
                _, payload_paths = self._ownership(current, 'READY', files, set())
            if time.monotonic() >= deadline:
                return abort('deadline')
            if replacement and not record_only and not delete_files:
                _, old_paths = self._ownership(current, 'READY', files, set())
                new_paths = {os.path.join(root, top) for root in self._roots(new)
                             for top in self._file_tops([f for f in new_files if f.priority])}
                if not old_paths or any(self._path_has_payload(path) for path in old_paths - new_paths):
                    self._admission_metric('replacement_deferred_orphan_risk')
                    logger.warning(f'{prefix}旧种载荷未被接管，推迟删除 {torrent_hash}')
                    return abort('orphan_risk')
            if guarded:
                # 所有文件和历史查询必须在最后一次会话快照之前完成。
                from app.db.downloadhistory_oper import DownloadHistoryOper
                targets = [(current, old_file_id)]
                if replacement:
                    targets.append((new, new_file_id))
                for task, identity in targets:
                    if time.monotonic() >= deadline:
                        return abort('deadline')
                    known, refreshed = self._files_ready_known(downloader_obj, task.hash,
                                                              force_refresh=True, bypass_gone=True)
                    if not known or self._file_identity(refreshed) != identity:
                        return abort('file_identity_changed')
                if time.monotonic() >= deadline:
                    return abort('deadline')
                if self._history_stamp(DownloadHistoryOper().get_by_hash(torrent_hash)) != recognized_history_stamp:
                    return abort('history_changed')
                if time.monotonic() >= deadline:
                    return abort('deadline')
                if replacement or delete_files:
                    final = self._deletion_snapshot(downloader_obj.qbc)
                    sessions = {task.hash.lower(): task for task in final}
                    final_old = sessions.get(torrent_hash.lower())
                    if replacement and not self._same_deletion_session(new, sessions.get(new_hash.lower())):
                        return abort('new_final_changed')
                    if delete_files and not self._neighbors_unchanged(
                            current, final, verified_neighbors, payload_paths, non_overlapping, resolved_paths):
                        return abort('neighbors_changed')
                else:
                    final_old = copy(self._session(downloader_obj.qbc, torrent_hash))
                if not self._same_deletion_session(current, final_old):
                    return abort('final_session_changed')
                if verified_drop and (
                        not self._drop_still_safe(current, final_old, strict_live=require_min_active)
                        or require_min_active and not self._droppable_dead(final_old, site_gone, strict_live=True)
                        or not self._verified_empty_drop_authorized(final_old, evidence, files=files, media=media,
                                                                   remaining_pairs=remaining,
                                                                   live=drop_evidence is not None)):
                    return abort('final_drop_unsafe')
                current = final_old
        except Exception as error:
            logger.warning(f'{prefix}删除前身份或归属核验失败 {torrent.name}: {error}')
            return abort('exception')
        if time.monotonic() >= deadline:
            return abort('deadline')
        return self._remove_verified_torrent(downloader_obj, current, prefix, delete_files=delete_files)

    def _deletion_snapshot(self, qbc):
        tasks = [copy(self._as_torrent_obj(item)) for item in qbc.torrents_info()]
        if not tasks or len({task.hash.lower() for task in tasks if task.hash}) != len(tasks):
            raise ValueError('临删快照缺失或会话重复')
        return tasks

    def _same_deletion_session(self, before, current):
        if (not current or before.hash.lower() != current.hash.lower() or before.name != current.name
                or not self._valid_epoch(current.added_on) or current.added_on > time.time()
                or self._neighbor_stamp(before) != self._neighbor_stamp(current) or self._get_exclude_reason(current)):
            return False
        for field in self.RESUME_COUNTERS:
            value = getattr(current, field, None)
            if value != getattr(before, field, None) or value is not None and not self._valid_counter(value):
                return False
        return self._valid_counter(current.progress) and current.progress <= 1

    def _neighbors_unchanged(self, old, final, verified, paths, non_overlapping=None, resolved_paths=None):
        # 仅使用快照中的路径字符串与 Step 2 已解析映射，最后一次读取后不再访问文件系统或查询 qB。
        remaining = set(verified)
        non_overlapping = non_overlapping or {}
        resolved_paths = resolved_paths or {}
        for task in final:
            key = task.hash.lower()
            if key == old.hash.lower():
                continue
            locations = self._session_paths(task)
            if not locations[0] or any(path and (not os.path.isabs(path) or '..' in Path(path).parts or '\x00' in path)
                                       for path in locations):
                return False
            if key in verified:
                if self._neighbor_stamp(task) != verified[key]:
                    return False
                remaining.discard(key)
            elif key in non_overlapping and locations == non_overlapping[key]:
                continue
            else:
                candidates = []
                for path in (*locations, self._temp_path):
                    if not path:
                        continue
                    resolved = resolved_paths.get(path)
                    if resolved is None:
                        return False
                    candidates.append(self._alias(resolved))
                if self._overlap(paths, candidates):
                    return False
        return not remaining

    def _remove_verified_torrent(self, downloader_obj, torrent, prefix, *, delete_files):
        torrent_hash = torrent.hash
        try:
            downloader_obj.qbc.torrents_delete(delete_files=delete_files, torrent_hashes=torrent_hash)
        except Exception as error:
            logger.warning(f'{prefix}删除结果未知，回查 qB [{torrent_hash[:10]}] {torrent.name}: {error}')
        try:
            if self._session(downloader_obj.qbc, torrent_hash) is not None:
                return False
        except Exception:
            return False
        self._invalidate_transfer_records(torrent_hash)
        self._removed_hashes.add(torrent_hash)
        self._occupied_cache.pop(torrent_hash, None)
        guards = self._schedule_entries('file_upload_guard')
        if guards.get(torrent_hash, {}).get('added_on') == torrent.added_on:
            del guards[torrent_hash]
            self._guard_dirty = True
        if self._backoff_entries().get(torrent_hash, {}).get('added_on') == torrent.added_on:
            del self._backoff_entries()[torrent_hash]
            self._backoff_dirty = True
        pending = self._schedule_entries('moved_shells_pending')
        if pending.get(torrent_hash, {}).get('added_on') == torrent.added_on:
            del pending[torrent_hash]
            self._save_schedule_entries('moved_shells_pending')
        if not self._batch_guards:
            self._flush_guards()
            self._flush_backoff()
        logger.info(f'{prefix}已删除种子记录 [{torrent_hash[:10]}] {torrent.name}，删除数据={delete_files}')
        return True

    # 未找到替代资源时，同一种子间隔多久再搜索
    REPLACEMENT_RETRY_SECONDS = 6 * 3600
    # 无人做种且进度低于此值的种子，找不到替代资源时直接删除（几乎没下到内容，保留只会永远卡着）
    DEAD_DROP_MAX_PROGRESS = 0.01
    # 直接删除前至少实际活跃这么久：PT 新种刚发布时发种人还没上线、0 做种很常见，不能活跃半小时就删
    DEAD_DROP_MIN_ACTIVE_SECONDS = 6 * 3600

    @classmethod
    def _zero_connections(cls, torrent, strict_live):
        counts = [getattr(torrent, field) for field in ('num_seeds', 'connected_seeds') if hasattr(torrent, field)]
        return (bool(counts) or not strict_live) and all(cls._valid_counter(n) and n == 0 for n in counts)

    def _droppable_dead(self, torrent, site_gone=False, *, strict_live=False) -> bool:
        progress = getattr(torrent, 'progress', None)
        added = getattr(torrent, 'added_on', None)
        active = getattr(torrent, 'time_active', None)
        minimum = max(self._seed_check_grace_minutes * 60, 1800) if site_gone else self.DEAD_DROP_MIN_ACTIVE_SECONDS
        return (self._valid_epoch(added) and added <= time.time() and self._valid_counter(active)
                and active >= minimum and self._valid_counter(progress) and progress < self.DEAD_DROP_MAX_PROGRESS
                and self._zero_connections(torrent, strict_live))

    def _drop_still_safe(self, before, current, *, strict_live=False):
        progress = getattr(current, 'progress', None)
        availability = getattr(current, 'availability', None)
        if (hasattr(before, 'availability') or availability is not None) and (
                not self._valid_counter(availability) or availability >= 1):
            return False
        added = getattr(current, 'added_on', None)
        speed = getattr(current, 'dlspeed', None)
        if (not self._valid_epoch(added) or added > time.time() or not self._valid_epoch(getattr(before, 'added_on', None))
                or added != before.added_on
                or not self._valid_counter(getattr(before, 'time_active', None))
                or not self._valid_counter(getattr(current, 'time_active', None))
                or current.time_active < before.time_active or not self._zero_connections(current, strict_live)
                or not self._zero_connections(before, strict_live)
                or not self._valid_counter(progress) or progress >= self.DEAD_DROP_MAX_PROGRESS
                or not self._valid_counter(before.progress) or progress > before.progress
                or not self._valid_counter(speed) or speed != 0 or current.state != before.state
                or not self._valid_counter(getattr(before, 'num_complete', 0))
                or not self._valid_counter(getattr(current, 'num_complete', 0))
                or getattr(current, 'num_complete', 0) > getattr(before, 'num_complete', 0)
                or self._session_paths(before) != self._session_paths(current)):
            return False
        for key in ('downloaded', 'completed', 'amount_left'):
            baseline = getattr(before, key, None)
            live = getattr(current, key, None)
            if (baseline is not None or live is not None) and (not self._valid_counter(live) or baseline != live):
                return False
        return True

    @staticmethod
    def _media_fingerprint(media):
        kind = getattr(media, 'type', None)
        ids = [str(getattr(media, field, None) or '') for field in ('tmdb_id', 'douban_id')]
        if kind in (MediaType.MOVIE, MediaType.TV) and any(ids):
            return [str(kind.value), *ids]

    def _verified_empty_search(self, torrent, miss=None, *, max_age=None):
        if miss is None:
            miss = self._get_replacement_miss(torrent.hash)
        if not self._current_downloader or not isinstance(miss, Mapping) or miss.get('cleared') is True:
            return False
        now = time.time()
        added = getattr(torrent, 'added_on', None)
        ts = miss.get('ts')
        return (self._valid_epoch(added) and self._valid_epoch(ts) and added <= ts <= now
                and miss.get('source') != 'zombie'
                and (max_age is None or now < ts + max_age)
                and miss.get('identity_verified') is True and miss.get('search_succeeded') is True
                and miss.get('reason') == 'NO_CANDIDATE' and self._valid_epoch(miss.get('added_on'))
                and miss.get('added_on') == added
                and miss.get('downloader') == self._current_downloader)

    @staticmethod
    def _valid_episode_pairs(pairs):
        return (isinstance(pairs, list) and bool(pairs)
                and all(isinstance(pair, list) and len(pair) == 2 and all(type(n) is int for n in pair)
                        for pair in pairs))

    def _verified_empty_drop_authorized(self, current, evidence, *, files, media, remaining_pairs=None, live=False):
        if isinstance(evidence, Mapping) and evidence.get('source') == 'zombie':
            return False
        if not isinstance(evidence, Mapping) or not self._verified_empty_search(
                current, evidence, max_age=self.REPLACEMENT_RETRY_SECONDS):
            return False
        fingerprint = self._media_fingerprint(media)
        version = evidence.get('evidence_version', 1)
        if (not fingerprint or not files or any(getattr(f, 'identity_known', False) is not True for f in files)
                or type(version) is not int or version < 1):
            return False
        tv = media.type == MediaType.TV
        if tv and (not remaining_pairs or not self._valid_episode_pairs(evidence.get('episode_pairs'))
                   or evidence['episode_pairs'] != sorted(map(list, remaining_pairs))):
            return False
        if not live and not tv and version == 1 and 'media_id' not in evidence and 'file_identity' not in evidence:
            return True
        return evidence.get('media_id') == fingerprint and evidence.get('file_identity') == self._shell_identity(files)

    RESUME_COUNTERS = ('progress', 'downloaded', 'completed', 'amount_left')

    def _replacement_resume_hold(self, torrent, paused_by_plugin=None, *, miss=None, switch=None):
        """按一次已核实的空搜索限制恢复。释放标记独立于每轮重置的停滞采样。"""
        key = torrent.hash
        entries = self._schedule_entries('replacement_resume_hold')
        previous = entries.get(key, {})
        if previous and previous.get('added_on') != torrent.added_on:
            previous = entries[key] = dict(added_on=torrent.added_on, released_miss_ts=previous.get('miss_ts'))
            self._save_schedule_entries('replacement_resume_hold')
        if miss is None:
            miss = self._get_replacement_miss(key)
        stamp = self._field(miss, 'ts')
        now = time.time()
        if (not self._verified_empty_search(torrent, miss, max_age=None)
                or previous.get('released_miss_ts') == stamp):
            return False
        if switch is None:
            switch = (self.get_data('threshold_switch') or {}).get(key, {})
        held = previous.get('miss_ts') == stamp
        yielded = (switch.get('action') == 'pause'
                   and (switch.get('yield_pause') is True or switch.get('verified_miss_ts') == stamp)
                   and switch.get('downloader') == self._current_downloader
                   and switch.get('added_on') == torrent.added_on)
        if not (held or key in self._confirmed_dead or yielded):
            return False
        if paused_by_plugin is None:
            paused_by_plugin = self._threshold_paused_hashes() or ()
        managed = key in paused_by_plugin and self._unfinished_pause(torrent)
        if not held and not managed:
            return False

        values = {field: getattr(torrent, field, None) for field in self.RESUME_COUNTERS}
        speed = getattr(torrent, 'dlspeed', None)
        seeds = getattr(torrent, 'num_seeds', None)
        valid = all(self._valid_counter(v) for v in (*values.values(), speed, seeds))
        slow = self._schedule_entries('slow_backlog_state').get(key, {})
        if slow.get('added_on') != torrent.added_on:
            slow = {}
        baseline = previous if held else dict(zip(self.RESUME_COUNTERS, slow.get('stalled_snapshot', ())))
        if not held and yielded and switch.get('verified_miss_ts') == stamp:
            baseline = switch.get('pause_snapshot', baseline)
        changed = any(baseline.get(field) is not None and self._valid_counter(value) and baseline[field] != value
                      for field, value in values.items())
        probed = self._probe_sample('probed_seeders', torrent)
        positive = (any(self._valid_epoch(v) for v in (speed, seeds))
                    or self._first_int_attr(torrent, ['num_complete']) > 0
                    or self._first_int_attr(torrent, ['availability']) >= 1
                    or (key, torrent.added_on) in self._positive_trackers
                    or probed.get('source') != 'fallback' and probed.get('seeders', 0) > 0
                    or self._probe_sample('probe_speed_meta', torrent).get('speed', 0) > 0
                    or slow.get('positive_until', 0) > now)
        until = stamp + self.REPLACEMENT_RETRY_SECONDS
        if now >= until or positive or changed:
            entries[key] = dict(added_on=torrent.added_on, miss_ts=stamp, hold_until=until,
                                released_miss_ts=stamp, **values)
            self._save_schedule_entries('replacement_resume_hold')
            return False
        if (not valid or not managed or self._get_exclude_reason(torrent) or self._probe_owned(torrent)
                or key in self._recovering_hashes | self._rebuild_slots
                or self._candidate_guard(torrent, self._read_upload_guards(), self._pending_hashes())[0]):
            return False
        if not held:
            entries[key] = dict(added_on=torrent.added_on, miss_ts=stamp, hold_until=until,
                                released_miss_ts=previous.get('released_miss_ts'), **values)
            self._save_schedule_entries('replacement_resume_hold')
        return True

    def _miss_tables(self, scan_snapshot=None):
        read = self.get_data if scan_snapshot is None else scan_snapshot.get
        return {key: read(key) or {} for key in ('replacement_miss_scoped', 'replacement_miss')}

    def _get_replacement_miss(self, key, *, scan_snapshot=None):
        tables = self._miss_tables(scan_snapshot)
        scoped = tables['replacement_miss_scoped'].get(self._current_downloader, {})
        miss = scoped.get(key, tables['replacement_miss'].get(key))
        if (not isinstance(miss, Mapping) or miss.get('cleared') is True
                or miss.get('downloader') not in (None, self._current_downloader)):
            return {}
        return miss

    def _replacement_cooling_hashes(self, all_torrents, *, include_timeout=True, scan_snapshot=None) -> set:
        now = time.time()
        cooling = set()
        tables = self._miss_tables(scan_snapshot)
        scoped = tables['replacement_miss_scoped'].get(self._current_downloader, {})
        for task in all_torrents:
            miss = self._get_replacement_miss(task.hash, scan_snapshot=tables)
            ts = miss.get('ts')
            timeout = miss.get('reason') == 'SEARCH_TIMEOUT'
            if not self._valid_epoch(ts) or ts > now or (timeout and not include_timeout):
                continue
            if timeout or task.hash in scoped:
                if (not self._current_downloader or not self._valid_epoch(miss.get('added_on'))
                        or not self._valid_epoch(task.added_on) or task.added_on > ts
                        or miss.get('added_on') != task.added_on or miss.get('downloader') != self._current_downloader):
                    continue
            else:
                if (miss.get('downloader') is not None
                        and (not self._current_downloader or miss.get('downloader') != self._current_downloader)):
                    continue
                if miss.get('added_on') is not None:
                    if (not self._valid_epoch(miss.get('added_on'))
                            or not self._valid_epoch(task.added_on)
                            or task.added_on > ts
                            or miss.get('added_on') > task.added_on):
                        continue
            window = self.SEARCH_TIMEOUT_BACKOFF_SECONDS[-1] if timeout else self.REPLACEMENT_RETRY_SECONDS
            until = miss.get('retry_after', ts + window)
            if self._valid_epoch(until) and now < min(until, ts + window):
                cooling.add(task.hash)
        return cooling

    IDENTITY_UNCONFIRMED = 'IDENTITY_UNCONFIRMED'
    IDENTITY_DIGEST_UNCHANGED_SECONDS = 86400
    IDENTITY_DIGEST_CHANGED_SECONDS = 3600
    REPLACEMENT_GRACE = 900

    def _record_miss(self, torrent_hash, reason, verified=False, searched=False, added_on=None, *, evidence=None,
                     source=None):
        tables = self._miss_tables()
        previous = self._get_replacement_miss(torrent_hash, scan_snapshot=tables)
        count = previous.get('count', 0)
        if (previous.get('added_on') != added_on or previous.get('reason') != reason
                or previous.get('downloader') != self._current_downloader or type(count) is not int
                or count < 0 or not self._valid_epoch(previous.get('ts')) or previous['ts'] > time.time()):
            count = 0
        entry = dict(ts=time.time(), reason=reason, identity_verified=verified, search_succeeded=searched,
                     count=count + 1, added_on=added_on, downloader=self._current_downloader)
        if source == 'zombie':
            entry['source'] = source
        if reason == 'NO_CANDIDATE' and verified and searched:
            if evidence and evidence.get('media_id') and evidence.get('file_identity'):
                entry.update(evidence, evidence_version=2)
            else:
                entry['identity_verified'] = False
        elif reason == 'CONFLICT_EXISTING':
            entry['retry_after'] = entry['ts'] + (self.CONFLICT_TTL if source == 'zombie' else 0)
        elif reason == 'SEARCH_TIMEOUT':
            windows = self.SEARCH_TIMEOUT_BACKOFF_SECONDS
            entry['retry_after'] = entry['ts'] + windows[min(count, len(windows) - 1)]
        scoped = tables['replacement_miss_scoped']
        scoped.setdefault(self._current_downloader, {})[torrent_hash] = entry
        if self.save_data('replacement_miss_scoped', scoped) is False:
            return False
        tables['replacement_miss'][torrent_hash] = entry
        logger.warning(f'保留原种 {torrent_hash}: {reason}')
        return self._save_replacement_misses(tables['replacement_miss'])

    def _clear_replacement_miss(self, key, *, expected_added_on=None):
        tables = self._miss_tables()
        scoped = tables['replacement_miss_scoped']
        legacy = tables['replacement_miss']
        entries = scoped.setdefault(self._current_downloader, {})
        if expected_added_on is not None:
            current = entries.get(key, legacy.get(key, {}))
            if (self._field(current, 'added_on') != expected_added_on
                    or self._field(current, 'downloader') != self._current_downloader):
                # 新的分下载器记录可能与旧平铺记录并存，分别按会话清理。
                if (self._field(legacy.get(key), 'added_on') == expected_added_on
                        and self._field(legacy.get(key), 'downloader') == self._current_downloader):
                    legacy.pop(key)
                    return self._save_replacement_misses(legacy)
                return True
        entries[key] = dict(cleared=True, downloader=self._current_downloader, ts=time.time())
        if expected_added_on is not None:
            entries[key]['added_on'] = expected_added_on
        if self.save_data('replacement_miss_scoped', scoped) is False:
            return False
        if (self._field(legacy.get(key), 'downloader') in (None, self._current_downloader)
                and (expected_added_on is None or self._field(legacy.get(key), 'added_on') == expected_added_on
                     and self._field(legacy.get(key), 'downloader') == self._current_downloader)):
            legacy.pop(key, None)
            if not self._save_replacement_misses(legacy):
                return False
        entries.pop(key)
        return self.save_data('replacement_miss_scoped', scoped) is not False

    def _media_cache_key(self, torrent):
        return self._current_downloader, torrent.hash, getattr(torrent, 'added_on', None), torrent.name

    def _original_identity(self, torrent, *, record_miss=False, refresh_history=False, strict_history=False):
        key = self._media_cache_key(torrent)
        verified = self._verified_media.get(key)
        failed = self._identity_fail_cache.get(key)
        if not verified or failed or refresh_history or strict_history:
            try:
                from app.db.downloadhistory_oper import DownloadHistoryOper
                history = DownloadHistoryOper().get_by_hash(torrent.hash)
            except Exception as error:
                logger.warning(f'查询原任务下载历史失败 {torrent.hash}: {error}')
                if strict_history:
                    return None
                history = None
            stamp = self._history_stamp(history)
            if failed and (failed[0] <= time.time() or failed[1] != stamp):
                self._identity_fail_cache.pop(key, None)
                verified = failed = None
            if not verified or verified[1] != stamp:
                media = None
                if not failed:
                    try:
                        media = self._recognize_for_redownload(torrent.hash, MetaInfo(torrent.name), history=history)
                    except Exception as error:
                        logger.warning(f'原任务识别失败 {torrent.name}: {error}')
                    if not media:
                        self._identity_fail_cache[key] = (time.time() + 21600, stamp)
                verified = self._verified_media[key] = (media, stamp)
        if record_miss and not verified[0]:
            self._record_miss(torrent.hash, self.IDENTITY_UNCONFIRMED, added_on=getattr(torrent, 'added_on', None))
        return verified[0]

    def _history_stamp(self, history):
        return tuple(self._field(history, field) for field in ('id', 'tmdbid', 'doubanid', 'title', 'year', 'date', 'type'))

    def _replace_torrent(self, downloader_obj, torrent, all_torrents, reason: str, prefix: str,
                         drop_if_missing=False, source='error', *, site_gone=False,
                         require_min_active=False) -> Tuple[bool, Optional[dict]]:
        zombie = source == 'zombie'
        if zombie and (not self._zombie_clean_active() or self._zombie_deletes_this_run >= self._zombie_clean_max_per_round):
            return False, None
        if (time.monotonic() >= self._cleanup_deadline
                or torrent.hash in self._pending_hashes() | self._protected_hashes or self._get_exclude_reason(torrent)
                or not self._enable_auto_redownload or not zombie and (self._emergency_low_disk or self._spool_blocked())):
            return False, None
        # qB 客户端可能复用并更新对象，搜索之前固定临删比对基线。
        if drop_if_missing or zombie:
            torrent = copy(torrent)
        deadline = self._cleanup_deadline
        if torrent.hash in self._replacement_cooling_hashes([torrent]):
            if zombie:
                miss = self._get_replacement_miss(torrent.hash)
                if miss.get('source') != 'zombie' or miss.get('search_verified_for_zombie') is not True:
                    return False, None
                outcome = self._delete_torrent(
                    downloader_obj, torrent, all_torrents, prefix, zombie_drop=True, drop_evidence=miss,
                    zombie_baseline=miss.get('zombie_baseline'), deadline=deadline)
                if outcome == 'REMOVED':
                    self._events['deleted'].append(f'• {self._name(torrent.name)} {reason}，已复核上次搜索证据')
                return outcome == 'REMOVED', None
            if (not drop_if_missing or time.monotonic() >= deadline
                    or not self._verified_empty_search(torrent, max_age=self.REPLACEMENT_RETRY_SECONDS)):
                return False, None
            deleted = self._delete_torrent(downloader_obj, torrent, all_torrents, prefix, verified_drop=True,
                                           site_gone=site_gone, require_min_active=require_min_active, deadline=deadline)
            if deleted:
                self._events['deleted'].append(f'• {self._name(torrent.name)} {reason}，上次已核实无可用替代资源')
            return deleted, None
        if (self._replacement_searches >= min(self._search_limit, self.MAX_REPLACEMENT_SEARCHES_PER_ROUND)
                or time.monotonic() >= deadline or not zombie and not self._sites_search_ready()):
            return False, None
        if _SEARCH_LOCK.locked():
            return False, dict(hash=torrent.hash, name=torrent.name, reason='SEARCH_BUSY', status='pending')
        if zombie:
            baseline = (self.get_data('zombie_stall_state') or {}).get(self._current_downloader, {}).get(torrent.hash)
            try:
                known, files = self._files_ready_known(downloader_obj, torrent.hash, force_refresh=True, bypass_gone=True)
                if (not known or not self._zombie_refresh_guard(downloader_obj, torrent, files)
                        or not self._zombie_ready(torrent, baseline, files)):
                    return False, None
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                return False, None
            original, stamp = self._zombie_original_identity(torrent) or (None, None)
            if not original:
                self._record_miss(torrent.hash, self.IDENTITY_UNCONFIRMED,
                                  added_on=getattr(torrent, 'added_on', None), source='zombie')
        else:
            if self._upload_blocked(downloader_obj, torrent, refresh=True) or time.monotonic() >= deadline:
                return False, None
            original = self._original_identity(torrent, record_miss=True)
        if not original:
            return False, {'hash': torrent.hash, 'name': torrent.name, 'reason': self.IDENTITY_UNCONFIRMED}
        info = self._snapshot_torrent(torrent)
        known, files = self._files_ready_known(downloader_obj, torrent.hash)
        if zombie:
            info.update(known=known, zombie_baseline=baseline, history_stamp=list(stamp))
        guard = self._evidence_cache[torrent.hash]
        if (not guard['media'] or guard['side_blocked'] or not info['added_on'] or not self._file_tops(files)):
            return False, None
        pairs = set()
        if original.type == MediaType.TV:
            partial, pairs = self._remaining_episodes(downloader_obj, torrent, deadline=deadline)
            if partial is None:
                return False, None
            if partial and pairs == set():
                return False, None
            if not pairs:
                info['unparsed_media'] = True
        elif guard['moved']:
            return False, None
        seasons = set(getattr(MetaInfo(torrent.name), 'season_list', None) or ())
        episodes = {episode for _, episode in pairs or ()} if len(seasons) == 1 else set()
        info.update(episode_pairs=sorted(pairs or ()), source=source)
        if time.monotonic() >= deadline:
            return False, None
        snapshot = self._ownership_torrents or all_torrents
        available = self._replacement_available_bytes(downloader_obj, torrent, snapshot, deadline=deadline)
        if available <= 0 and not zombie or time.monotonic() >= deadline:
            return False, None
        info.update(original_media=original, old_tops=sorted(self._file_tops(files)), episodes=sorted(episodes or []),
                    available_bytes=available)
        try:
            self._invalidate_transfer_records(torrent.hash)
            info['downloader_obj'] = downloader_obj
            ok, detail = self._re_download_torrent(info)
        except Exception as error:
            logger.warning(f'{prefix}搜索或提交异常，保留原种 {torrent.name}: {error}')
            ok, detail = False, 'API_ERROR'
        if ok:
            results = self._reconcile_replacement_pending(downloader_obj, self._current_downloader,
                                                          only=torrent.hash, poll=True, deadline=deadline)
            result = results.get(torrent.hash, {})
            return result.get('status') == 'replaced', result if result.get('status') == 'failed' else None
        if (detail in ('SEARCH_BUSY', 'SUBMIT_UNCERTAIN', 'PRE_SUBMIT_TIMEOUT')
                or detail == 'PENDING_SAVE_FAILED' and torrent.hash in self._protected_hashes):
            return False, {'hash': torrent.hash, 'name': torrent.name, 'reason': detail, 'status': 'pending'}
        verified = info.get('identity_verified') is True and detail != self.IDENTITY_UNCONFIRMED
        searched = (info.get('search_succeeded') is True and detail != 'SEARCH_TIMEOUT'
                    and (info.get('search_verified_for_zombie') is True if zombie else bool(self._sites_search_ready())))
        evidence = None
        if verified and searched and detail == 'NO_CANDIDATE' and known and (original.type != MediaType.TV or pairs):
            evidence = dict(ts=time.time(), added_on=torrent.added_on, downloader=self._current_downloader,
                            reason=detail, identity_verified=True, search_succeeded=True, evidence_version=2,
                            media_id=self._media_fingerprint(original), file_identity=self._shell_identity(files))
            if original.type == MediaType.TV:
                evidence['episode_pairs'] = sorted(map(list, pairs or ()))
            if zombie:
                evidence.update(source='zombie', search_verified_for_zombie=True, history_stamp=list(stamp),
                                stall_sig=self._zombie_stall_sig(baseline), zombie_baseline=baseline)
                outcome = self._delete_torrent(downloader_obj, torrent, all_torrents, prefix, zombie_drop=True,
                                               drop_evidence=evidence, zombie_baseline=baseline, deadline=deadline)
                if outcome == 'REMOVED':
                    self._events['deleted'].append(f'• {self._name(torrent.name)} {reason}，已核实无可用替代资源')
                    return True, None
                if outcome != 'ABORTED':
                    return False, dict(hash=torrent.hash, name=torrent.name, reason=outcome, status='pending')
            elif drop_if_missing and self._delete_torrent(
                    downloader_obj, torrent, all_torrents, prefix, verified_drop=True, drop_evidence=evidence,
                    site_gone=site_gone, require_min_active=require_min_active, deadline=deadline):
                self._events['deleted'].append(f'• {self._name(torrent.name)} {reason}，已核实无可用替代资源')
                return True, None
        self._record_miss(torrent.hash, detail, verified, searched, torrent.added_on, evidence=evidence, source=source)
        self._events['kept'].append(f'• {self._name(torrent.name)} {reason}，{detail}')
        return False, {'hash': torrent.hash, 'name': torrent.name, 'reason': detail}

    @classmethod
    def _session(cls, qbc, torrent_hash):
        items = qbc.torrents_info(torrent_hashes=torrent_hash)
        if items is None or isinstance(items, (dict, str, bytes)):
            raise ValueError('qB 会话返回异常')
        rows = list(items)
        if not rows:
            return None
        session = cls._as_torrent_obj(rows[0])
        if len(rows) != 1 or session.hash.lower() != torrent_hash.lower():
            raise ValueError('qB 会话身份异常')
        return session

    @classmethod
    def _stale_replacement(cls, new, entry):
        return (not cls._valid_epoch(getattr(new, 'added_on', None))
                or not cls._valid_epoch(entry.get('submitted_at'))
                or new.added_on < entry['submitted_at'] - 120)

    def _replacement_ready(self, downloader_obj, old, new, files, entry) -> bool:
        ready, reason = self._replacement_ready_detail(downloader_obj, old, new, files, entry)
        if not ready:
            logger.warning(f'换种核验未通过 {old.hash} → {new.hash} {reason}')
        return ready

    def _replacement_ready_detail(self, downloader_obj, old, new, files, entry, *, deadline=math.inf) -> Tuple[bool, str]:
        if time.monotonic() >= deadline:
            return False, 'deadline'
        guard = self._schedule_entries('file_upload_guard').get(new.hash, {})
        backoff = self._backoff_entries().get(new.hash, {})
        expected = {h.lower() for h in entry.get('candidate_hashes') or () if h}
        if (not self._valid_epoch(new.added_on) or new.added_on > time.time() or self._stale_replacement(new, entry)
                or entry.get('new_added_on', new.added_on) != new.added_on
                or entry.get('old_added_on', old.added_on) != old.added_on):
            return False, 'stale_session'
        if (expected and new.hash.lower() not in expected
                or entry.get('new_hash') and new.hash.lower() != entry['new_hash'].lower()):
            return False, 'hash_mismatch'
        if (guard.get('added_on', new.added_on) == new.added_on
                and (guard.get('guard_paused') or guard.get('guard_pause_pending'))
                or backoff.get('reason') == 'guard' and backoff.get('added_on', new.added_on) == new.added_on
                and backoff.get('until', math.inf) > time.time()):
            return False, 'guard_blocked'
        if (not self._paths_known or not new.save_path or old.save_path != entry['old_save_path']
                or os.path.realpath(new.save_path) != os.path.realpath(old.save_path)):
            return False, 'path_changed'
        if (not files or not self._file_tops(files) or any(not getattr(f, 'identity_known', True) for f in files)
                or self._field(new, 'state', '').lower() in ('error', 'missingfiles')):
            return False, 'files_unknown'
        if self._disc_files(files) or self._full_disc(new.name):
            return False, 'disc_blocked'
        try:
            original = self._original_identity(old)
            if time.monotonic() >= deadline:
                return False, 'deadline'
            if not original:
                return False, 'recognize_error'
            if str(original.tmdb_id) != str(entry['candidate_tmdbid']):
                return False, 'media_mismatch'
            tv = original.type == MediaType.TV
            if tv and bool(self.SPECIAL_TITLE_RE.search(new.name)) != bool(self.SPECIAL_TITLE_RE.search(old.name)):
                return False, 'special_mismatch'
            actual_meta = MetaInfo(new.name)
            if time.monotonic() >= deadline:
                return False, 'deadline'
            actual = MediaChain().recognize_by_meta(metainfo=actual_meta)
            if time.monotonic() >= deadline:
                return False, 'deadline'
            if not actual:
                return False, 'recognize_error'
            if not self._same_media(original, actual, actual_meta, new.name):
                return False, 'media_mismatch'
            seasons = set(entry.get('seasons') or ())
            if seasons and set(getattr(actual_meta, 'season_list', None) or ()) != seasons:
                return False, 'season_mismatch'
            requested = {tuple(pair) for pair in entry.get('episode_pairs') or ()}
            if tv:
                if old.hash not in self._evidence_cache and self._upload_blocked(downloader_obj, old, refresh=True):
                    return False, 'guard_blocked'
                partial, remaining = self._remaining_episodes(downloader_obj, old, deadline=deadline)
                if partial is None:
                    return False, 'deadline'
                if remaining is None:
                    return False, 'unparsed_media'
                if not remaining:
                    return False, 'files_unknown'
                requested.update(remaining)
                # 旧版待确认记录只有集号。多季必须重新以原文件核验，不能猜测所属季。
                if entry.get('episodes') and not entry.get('episode_pairs'):
                    if len(seasons) != 1:
                        return False, 'season_mismatch'
                    requested.update((next(iter(seasons)), ep) for ep in entry['episodes'])
            elif entry.get('episodes') or requested:
                return False, 'episode_uncovered'
            videos = [f for f in files if f.priority and f.name.lower().endswith(self.MEDIA_EXTS)]
            if not videos or any(f.size <= 0 for f in videos):
                return False, 'files_unknown'
            covered = set()
            for file in videos:
                if time.monotonic() >= deadline:
                    return False, 'deadline'
                meta = MetaInfo(Path(file.name).stem)
                if time.monotonic() >= deadline:
                    return False, 'deadline'
                if tv:
                    pairs = self._episode_pairs(meta, seasons)
                    if not pairs:
                        return False, 'unparsed_media'
                    if seasons and any(season not in seasons for season, _ in pairs):
                        return False, 'season_mismatch'
                    covered.update(pairs)
                if (getattr(meta, 'year', None) and str(meta.year) != str(original.year)
                        and not self._same_media(original, actual, meta, file.name)):
                    return False, 'media_mismatch'
                if (not tv or getattr(meta, 'year', None)) and not self._title_set(meta) & self._title_set(original):
                    return False, 'media_mismatch'
            if not requested <= covered:
                return False, 'episode_uncovered'
            return True, ''
        except Exception as error:
            if time.monotonic() >= deadline:
                return False, 'deadline'
            logger.warning(f'换种媒体识别失败 {new.hash} ({type(error).__name__})')
            return False, 'recognize_error'

    def _renew_replacement_lease(self, old_hash, entry):
        metadata = {'save_path': entry['old_save_path'], 'tops': entry['old_tops'], 'temp_path': self._temp_path}
        lease_id = 'replacement_' + hashlib.sha256(old_hash.encode()).hexdigest()
        for path, tops in self._partfile_leases(lease_id, metadata).items():
            if not path.parent.parent.is_dir() or path.parent.is_symlink() or not tops:
                raise OSError('无法保护换种路径')
            self._atomic_write(path, json.dumps({'hash': old_hash, 'new_hash': entry.get('new_hash'),
                                                 'tops': tops, 'ts': time.time()}).encode())

    def _clear_replacement(self, pending, old_hash):
        entry = pending.pop(old_hash)
        try:
            if self.save_data('replacement_pending', pending) is False:
                raise RuntimeError('清除换种记录失败')
        except Exception:
            pending[old_hash] = entry
            raise
        if self._schedule_entries('replacement_submitted').pop(old_hash, None):
            try:
                self._save_schedule_entries('replacement_submitted')
            except Exception:
                logger.warning(f'换种备用哈希清理失败 {old_hash}')
        metadata = {'save_path': entry['old_save_path'], 'tops': entry['old_tops'], 'temp_path': self._temp_path}
        lease_id = 'replacement_' + hashlib.sha256(old_hash.encode()).hexdigest()
        for path in self._partfile_leases(lease_id, metadata):
            try:
                if (not path.parent.is_symlink() and not path.is_symlink() and path.is_file()
                        and json.loads(path.read_text(encoding='utf-8')).get('hash') == old_hash):
                    path.unlink()
            except (ValueError, OSError, AttributeError) as error:
                logger.warning(f'换种租约清理失败 {old_hash}: {error}')

    def _bind_replacement(self, pending, old_hash, entry, new):
        bound = dict(entry, new_hash=new.hash.lower(), new_added_on=new.added_on,
                     attempt_v2=True, attempt_recorded=False)
        if self.save_data('replacement_pending', {**pending, old_hash: bound}) is False:
            raise RuntimeError('换种会话保存失败')
        entry.update(bound)
        key = bound['new_hash']
        provisional = self._start_reservations.pop(('pending', old_hash.lower()), None)
        start = self._start_reservations.get(key, provisional)
        if start and start[0] is None:
            self._start_reservations[key] = (new.added_on, start[1])
        reserved = self._pending_spool_reserved.pop((old_hash.lower(), ''), None)
        if reserved is not None:
            self._pending_spool_reserved[old_hash.lower(), key] = reserved

    def _reserve_ready_replacement(self, pending, old_hash, entry, new, files):
        actual = self._zombie_remaining(files)
        declared = entry.get('candidate_size', 0)
        if not self._valid_counter(actual) or not self._valid_counter(declared):
            return
        key = new.hash.lower()
        pair = old_hash.lower(), key
        own = self._pending_spool_reserved.get(pair)
        size = max(declared, actual)
        if (own is not None and self._valid_counter(own) and own <= self._spool_reserved
                and self._start_reservations.get(key) == (new.added_on, own)):
            self._spool_reserved += size - own
            self._start_reservations[key] = (new.added_on, size)
            self._pending_spool_reserved[pair] = size
        # 跨轮只保留超出申报的部分，常规预留对账会按会话取最大值。
        if actual > declared or 'actual_remaining' in entry:
            if entry.get('actual_remaining') != actual:
                updated = dict(entry, actual_remaining=actual)
                if self.save_data('replacement_pending', {**pending, old_hash: updated}) is False:
                    raise RuntimeError('换种实际预留保存失败')
                entry.update(updated)

    def _replacement_expiry(self, entry):
        submitted = entry['submitted_at']
        now = time.time()
        waits = [entry[k] for k in ('quota_wait_since', 'budget_wait_since') if k in entry
                 and self._valid_epoch(entry[k]) and submitted <= entry[k] <= now]
        if waits and entry.get('source') == 'zombie':
            return min(waits) + self.ZOMBIE_QUOTA_WAIT_GRACE
        return submitted + self.REPLACEMENT_GRACE

    def _bind_uncertain_submit(self, qbc, pending, old_hash, entry, deadline):
        absent = set(entry.get('pre_existing_absent_hashes') or ())
        if (entry.get('pre_existing_verified') is not True or not absent
                or not self._valid_epoch(entry.get('submitted_at')) or time.monotonic() >= deadline):
            return False
        fresh = [copy(self._as_torrent_obj(row)) for row in qbc.torrents_info()]
        matches = [task for task in fresh if task.hash.lower() in absent and self._valid_epoch(task.added_on)
                   and entry['submitted_at'] - 5 <= task.added_on <= time.time()]
        if len(matches) != 1 or time.monotonic() >= deadline:
            return False
        self._bind_replacement(pending, old_hash, entry, matches[0])
        self._renew_replacement_lease(old_hash, entry)
        return True

    def _reconcile_replacement_pending(self, downloader_obj, downloader_name, only=None, poll=False, *,
                                       deadline=math.inf, skip_zombie=False, only_zombie=False):
        pending = self._replacement_pending()
        if skip_zombie:
            self._has_pending_zombie = any(entry.get('downloader') == downloader_name and entry.get('source') == 'zombie'
                                           for entry in pending.values())
        results = {}
        for old_hash, entry in list(pending.items()):
            if time.monotonic() >= deadline:
                break
            if entry.get('downloader') != downloader_name or (only and old_hash != only):
                continue
            zombie = entry.get('source') == 'zombie'
            if skip_zombie and zombie or only_zombie and not zombie:
                continue
            new_hash = entry.get('new_hash')
            result = results[old_hash] = dict(hash=old_hash, status='pending', reason='metadata',
                                              source=entry.get('source', 'legacy'))
            try:
                if zombie and self._zombie_intents.get(old_hash, {}).get('state') in ('prepared', 'deleting', 'uncertain'):
                    result['reason'] = 'DELETE_UNCERTAIN'
                    continue
                if zombie and not self._zombie_clean_active():
                    self._protected_hashes.add(old_hash)
                    self._clear_replacement(pending, old_hash)
                    result.update(status='failed', reason='zombie_disabled')
                    continue
                old = copy(self._session(downloader_obj.qbc, old_hash))
                if time.monotonic() >= deadline:
                    result['detail'] = 'deadline'
                    break
                if not old or old.added_on != entry['old_added_on']:
                    self._clear_replacement(pending, old_hash)
                    self._protected_hashes.add(old_hash)
                    result.update(status='failed', reason='stale_session')
                    continue
                result['name'] = old.name
                if zombie:
                    known, files = self._files_ready_known(downloader_obj, old_hash, force_refresh=True, bypass_gone=True)
                    if not known or not self._zombie_refresh_guard(downloader_obj, old, files):
                        self._protected_hashes.add(old_hash)
                        result['reason'] = 'guard_blocked'
                        expires = self._replacement_expiry(entry)
                        if (time.time() >= entry['submitted_at'] + self.REPLACEMENT_GRACE
                                and time.time() < expires and new_hash):
                            status, _ = self._get_torrent_files_state(downloader_obj, new_hash, bypass_gone=True)
                            if status != 'READY':
                                expires = entry['submitted_at'] + self.REPLACEMENT_GRACE
                        if time.time() >= expires:
                            self._clear_replacement(pending, old_hash)
                            result['status'] = 'failed'
                        continue
                    if time.monotonic() >= deadline:
                        result['detail'] = 'deadline'
                        break
                if old.save_path != entry['old_save_path'] or old_hash.lower() == str(new_hash).lower():
                    failure = '原任务路径变化或返回同一哈希'
                elif {old_hash, new_hash} & set(self.get_data('partfile_pending') or {}):
                    result['reason'] = 'rebuilding'
                    continue
                else:
                    self._renew_replacement_lease(old_hash, entry)
                    if entry.get('uncertain_submit') and not new_hash:
                        if not self._bind_uncertain_submit(downloader_obj.qbc, pending, old_hash, entry, deadline):
                            if time.monotonic() >= deadline:
                                result['detail'] = 'deadline'
                                break
                            if (not self._valid_epoch(entry.get('submitted_at'))
                                    or time.time() - entry['submitted_at'] >= self.REPLACEMENT_GRACE):
                                failure = '换种提交结果未能确认'
                            else:
                                result['reason'] = 'uncertain_submit'
                                continue
                        else:
                            failure = self._poll_replacement(downloader_obj, old, entry, pending, result, poll, deadline=deadline)
                    else:
                        failure = self._poll_replacement(downloader_obj, old, entry, pending, result, poll, deadline=deadline)
                    # 旧种恢复活动时，沿用待处理对账的延后状态，具体原因保留到结案。
                    if zombie and result['reason'] == 'zombie_stall_changed':
                        result.update(reason='delete_deferred', detail='zombie_stall_changed')
                    if time.monotonic() >= deadline and result['status'] == 'pending':
                        result['detail'] = 'deadline'
                        break
                if failure:
                    self._protected_hashes.add(old_hash)
                    self._clear_replacement(pending, old_hash)
                    result.update(status='failed', reason=failure)
                    self._record_miss(old_hash, failure, added_on=old.added_on, source=entry.get('source'))
                    self._events['kept'].append(f'• {self._name(old.name)} {failure}')
                    self._send('error', '换种核验失败，已保留原种', f'{old.name} {failure}')
            except Exception as error:
                logger.warning(f'换种对账接口异常，继续保留原种及待确认记录 {old_hash}: {error}')
        for result in results.values():
            if result['status'] != 'pending':
                self._admission_metric('replacement_' + result['status'])
        return results

    def _poll_replacement(self, downloader_obj, old, entry, pending, result, poll, *, deadline=math.inf):
        new_hash = entry.get('new_hash')
        zombie = entry.get('source') == 'zombie'
        if zombie:
            now_wait = time.time()
            for field in ('quota_wait_since', 'budget_wait_since'):
                if field in entry:
                    since = entry[field]
                    if not self._valid_epoch(since) or not entry['submitted_at'] <= since <= now_wait:
                        return '配额等待记录无效'
        expires = self._replacement_expiry(entry)
        timeout_reason = (zombie and entry.get('last_block_reason')) or '新种元数据等待超时'
        for attempt in range(11 if poll else 1):
            if time.monotonic() >= deadline:
                result['detail'] = 'deadline'
                return
            new = copy(self._session(downloader_obj.qbc, new_hash)) if new_hash else None
            if time.monotonic() >= deadline:
                result['detail'] = 'deadline'
                return
            expired = time.time() >= expires
            if expired and not (new and entry.get('attempt_v2') is True and entry.get('new_added_on') is not None
                                and not entry.get('attempt_recorded')):
                return timeout_reason
            if not new:
                if entry.get('new_added_on') is not None:
                    return '新种已消失'
            else:
                if self._stale_replacement(new, entry):
                    if entry.get('candidate_size') and entry.get('candidate_title'):
                        candidate = SimpleNamespace(title=entry['candidate_title'], size=entry['candidate_size'])
                        self._remember_conflict(self._snapshot_torrent(old), candidate, new.hash.lower(), new.added_on)
                    return 'CONFLICT_EXISTING'
                if not self._valid_epoch(new.added_on) or new.added_on > time.time():
                    return '新种会话时间异常'
                if entry.get('new_added_on') is None:
                    if not entry.get('attempt_key'):
                        entry['attempt_key'] = self._redownload_key(MetaInfo(old.name), old.name)
                    if not entry.get('candidate_title'):
                        entry['candidate_title'] = new.name
                    self._bind_replacement(pending, old.hash, entry, new)
                elif entry['new_added_on'] != new.added_on:
                    return '新种已被重新添加'
                if (entry.get('attempt_v2') is True and not entry.get('attempt_recorded')
                        and (not entry.get('candidate_hashes') or new.hash.lower() in entry['candidate_hashes'])):
                    if not self._record_replacement_attempt(entry, old.hash):
                        result['reason'] = 'attempt_save_failed'
                        return
                    recorded = dict(entry, attempt_recorded=True)
                    if self.save_data('replacement_pending', {**pending, old.hash: recorded}) is False:
                        result['reason'] = 'attempt_save_failed'
                        return
                    entry.update(recorded)
                if expired:
                    return timeout_reason
                if time.monotonic() >= deadline:
                    result['detail'] = 'deadline'
                    return
                status, files = self._get_torrent_files_state(downloader_obj, new_hash, bypass_gone=True)
                if time.monotonic() >= deadline:
                    result['detail'] = 'deadline'
                    return
                if (time.time() >= expires or zombie and status != 'READY'
                        and time.time() >= entry['submitted_at'] + self.REPLACEMENT_GRACE):
                    return timeout_reason if status == 'READY' else '新种元数据等待超时'
                if status == 'UNKNOWN':
                    result['reason'] = 'files_unknown'
                    return
                if status == 'GONE':
                    return '新种已消失'
                if status == 'READY':
                    ready, detail = self._replacement_ready_detail(downloader_obj, old, new, files, entry,
                                                                    deadline=deadline)
                    if detail == 'deadline' or time.monotonic() >= deadline:
                        result['detail'] = 'deadline'
                        return
                    if not ready:
                        result['detail'] = detail
                        logger.warning(f'换种核验未通过 {old.hash} → {new.hash} {detail}')
                        if detail in ('hash_mismatch', 'media_mismatch', 'special_mismatch', 'season_mismatch',
                                      'episode_uncovered', 'unparsed_media', 'disc_blocked'):
                            self._protected_hashes.add(new.hash)
                            self._schedule_entries('replacement_blocked')[new.hash] = dict(
                                added_on=new.added_on, old_hash=old.hash, reason=detail)
                            self._save_schedule_entries('replacement_blocked')
                        return self.IDENTITY_UNCONFIRMED
                    if entry.get('attempt_recorded') and entry.get('candidate_tmdbid'):
                        origins = self._schedule_entries('replacement_origins')
                        origin = dict(added_on=new.added_on, tmdb_id=str(entry['candidate_tmdbid']),
                                      kind=entry.get('candidate_type') or (entry.get('media_id') or [None])[0])
                        if origins.get(new.hash) != origin:
                            origins[new.hash] = origin
                            self._save_schedule_entries('replacement_origins')
                    if zombie:
                        self._reserve_ready_replacement(pending, old.hash, entry, new, files)
                        self._last_zombie_preflight_reason = None
                    if zombie and self._zombie_deletes_this_run >= self._zombie_clean_max_per_round:
                        if 'quota_wait_since' not in entry:
                            snapshot = self._deletion_snapshot(downloader_obj.qbc)
                            self._zombie_prepare(downloader_obj, old, snapshot, entry.get('zombie_baseline'),
                                                 None, entry, deadline)
                            if time.monotonic() >= deadline:
                                result['detail'] = 'deadline'
                                return
                            waiting = dict(entry, quota_wait_since=time.time())
                            if self.save_data('replacement_pending', {**pending, old.hash: waiting}) is False:
                                return
                            entry.update(waiting)
                        result['reason'] = 'zombie_quota'
                        return
                    outcome = self._delete_torrent(downloader_obj, old, [], '【换种对账】',
                                                   replacement=entry, deadline=deadline)
                    if zombie and outcome == 'DELETE_UNCERTAIN':
                        result['reason'] = outcome
                        return
                    if zombie and outcome != 'REMOVED':
                        block_reason = self._last_zombie_abort_reason or 'delete_deferred'
                        result['reason'] = block_reason
                        blocked = dict(entry, last_block_reason=block_reason)
                        if block_reason == 'zombie_new_blocked' and self._last_zombie_preflight_reason == 'budget':
                            blocked.setdefault('budget_wait_since', time.time())
                        if blocked != entry:
                            if self.save_data('replacement_pending', {**pending, old.hash: blocked}) is not False:
                                entry.update(blocked)
                        return
                    if not outcome:
                        result['reason'] = 'delete_deferred'
                        return
                    self._clear_replacement(pending, old.hash)
                    if zombie:
                        self._replacement_priority[new.hash.lower()] = new.added_on
                    result.update(status='replaced', reason='verified')
                    self._events['replaced'].append(f'• {self._name(old.name)} → {self._name(new.name)}')
                    if not zombie:
                        self._clear_replacement_miss(old.hash)
                    return
            if poll and attempt < 10:
                time.sleep(min(0.5, max(0, deadline - time.monotonic())))

    def _save_replacement_misses(self, misses: dict):
        try:
            return self.save_data('replacement_miss', misses) is not False
        except Exception as e:
            logger.debug(f"【重新下载】保存记录失败: {e}")
            return False

    @staticmethod
    def _split_lines(text) -> List[str]:
        if not text:
            return []
        return [line.strip() for line in str(text).splitlines() if line.strip()]

    def _get_exclude_reason(self, torrent) -> Optional[str]:
        """命中排除条件时返回原因，否则返回None"""
        name = getattr(torrent, 'name', '') or ''
        name_lower = name.lower()
        if 'keep' in {tag.strip().casefold() for tag in (getattr(torrent, 'tags', '') or '').split(',')}:
            return '标签「keep」'
        for keyword in self._split_lines(self._exclude_keywords):
            if keyword.lower() in name_lower:
                return f"名称包含排除关键字「{keyword}」"

        category = (getattr(torrent, 'category', '') or '').strip()
        if category and category in self._split_lines(self._exclude_categories):
            return f"分类「{category}」在排除列表中"

        exclude_labels = self._split_lines(self._exclude_labels)
        if exclude_labels:
            tags = [t.strip() for t in (getattr(torrent, 'tags', '') or '').split(',') if t.strip()]
            for tag in tags:
                if tag in exclude_labels:
                    return f"标签「{tag}」在排除列表中"
        return None

    def _filter_excluded(self, torrents: list, log_prefix: str) -> list:
        """从待清理列表中剔除命中排除条件的种子"""
        kept = []
        for torrent in torrents:
            reason = self._get_exclude_reason(torrent)
            if reason:
                logger.info(f"{log_prefix}跳过（{reason}）: {getattr(torrent, 'name', '')}")
            else:
                kept.append(torrent)
        if len(kept) != len(torrents):
            logger.info(f"{log_prefix}过滤设置排除了{len(torrents) - len(kept)}个种子，剩余{len(kept)}个待清理")
        return kept

    def _get_seeder_count(self, torrent) -> int:
        """获取做种数，支持多种度量方式：num_complete/connected/availability/auto"""
        metric = (self._seeder_metric or 'num_complete').lower()
        # 优先使用显式度量
        if metric == 'num_complete':
            # 直接使用 num_complete 字段作为做种数
            return self._first_int_attr(torrent, ['num_complete'])
        if metric == 'connected':
            # connected peers as seeders fallback (有的客户端会提供connected种子数)
            return self._first_int_attr(torrent, ['connected_seeds', 'num_complete', 'seeds'])
        if metric == 'availability':
            # 可用性近似：可用性*10 作为粗略整数（避免浮点），仅用于排序
            avail = getattr(torrent, 'availability', None)
            try:
                if isinstance(avail, (int, float)):
                    return int(max(avail, 0) * 10)
            except Exception:
                pass
            return self._first_int_attr(torrent, ['num_seeds', 'seeds', 'seeders'])
        # auto：按照常见字段顺序尝试（包含总计字段）
        return self._first_int_attr(torrent, [
            'num_complete', 'num_seeds', 'seeds', 'seeders', 'connected_seeds'
        ])

    @staticmethod
    def _get_queue_position(torrent) -> int:
        """
        获取种子的队列位置（用于排序）。不同版本的对象可能字段名不同，做兼容。
        优先顺序：priority -> queue_position -> queue_pos -> qpos -> index。
        取不到时返回一个较大的数，避免被优先处理。
        """
        fallback = 10 ** 9
        for name in ['priority', 'queue_position', 'queue_pos', 'qpos', 'index']:
            try:
                val = getattr(torrent, name, None)
                if isinstance(val, (int, float)):
                    return int(val)
                # 字符串数字也尝试转为int
                if isinstance(val, str) and val.isdigit():
                    return int(val)
            except Exception:
                continue
        return fallback

    @staticmethod
    def _first_int_attr(obj, names: list) -> int:
        for name in names:
            try:
                val = getattr(obj, name, None)
                if isinstance(val, (int, float)) and val is not None:
                    return int(val)
            except Exception:
                continue
        return 0

    def _set_qb_torrent_priority(self, downloader_obj, torrent_hash: str, priority_rank: int) -> bool:
        """
        使用qBittorrent原生HTTP API设置种子优先级
        :param downloader_obj: 下载器对象
        :param torrent_hash: 种子哈希
        :param priority_rank: 优先级排名（1为最高）
        :return: 是否设置成功
        """
        try:
            logger.debug(f"【QB种子优化】开始设置种子优先级: hash={torrent_hash}, rank={priority_rank}")
            
            # 获取qBittorrent客户端实例
            qb_client = downloader_obj.qbc
            if not qb_client:
                logger.error("【QB种子优化】无法获取qBittorrent客户端")
                return False
            
            # 使用qBittorrentAPI客户端的_request方法直接调用API
            try:
                # 根据优先级排名选择API端点和调用策略
                if priority_rank == 1:
                    # 最高优先级：设置为顶部
                    logger.debug(f"【QB种子优化】设置种子为最高优先级: topPrio")
                    response = qb_client._request(
                        http_method='POST',
                        api_namespace='torrents',
                        api_method='topPrio',
                        data={'hashes': torrent_hash}
                    )
                    
                elif priority_rank == 2:
                    # 下移优先级
                    logger.debug(f"【QB种子优化】设置种子为下移优先级: decreasePrio")
                    response = qb_client._request(
                        http_method='POST',
                        api_namespace='torrents',
                        api_method='decreasePrio',
                        data={'hashes': torrent_hash}
                    )
                    
                elif priority_rank <= 5:
                    # 高优先级：多次上移（rank=3调用1次，rank=4调用2次，rank=5调用3次）
                    logger.debug(f"【QB种子优化】设置种子为高优先级: increasePrio, 调用次数: {priority_rank - 2}")
                    
                    # 多次调用increasePrio
                    for i in range(priority_rank - 2):
                        response = qb_client._request(
                            http_method='POST',
                            api_namespace='torrents',
                            api_method='increasePrio',
                            data={'hashes': torrent_hash}
                        )
                        logger.debug(f"【QB种子优化】第{i+1}次上移成功")
                    
                elif priority_rank == 999:
                    # 最低优先级：设置为底部
                    logger.debug(f"【QB种子优化】设置种子为最低优先级: bottomPrio")
                    response = qb_client._request(
                        http_method='POST',
                        api_namespace='torrents',
                        api_method='bottomPrio',
                        data={'hashes': torrent_hash}
                    )
                    
                else:
                    # 普通优先级：设置为底部
                    logger.debug(f"【QB种子优化】设置种子为普通优先级: bottomPrio")
                    response = qb_client._request(
                        http_method='POST',
                        api_namespace='torrents',
                        api_method='bottomPrio',
                        data={'hashes': torrent_hash}
                    )
                
                logger.info(f"【QB种子优化】优先级设置成功: {torrent_hash}")
                return True
                
            except Exception as api_error:
                logger.error(f"【QB种子优化】qBittorrent API调用失败: {str(api_error)}")
                return False
                
        except Exception as e:
            logger.error(f"【QB种子优化】设置优先级时发生异常: {str(e)}")
            import traceback
            logger.error(f"【QB种子优化】设置优先级异常详情: {traceback.format_exc()}")
            return False

    def _estimate_remaining_seconds(self, torrent) -> Optional[int]:
        """预计剩余下载时间（秒），无法估算（速度为0）时返回None"""
        eta = self._first_int_attr(torrent, ['eta'])
        if 0 < eta < self.QB_ETA_INFINITY:
            return eta
        dlspeed = getattr(torrent, 'dlspeed', 0) or 0
        if dlspeed > 0:
            amount_left = getattr(torrent, 'amount_left', None)
            if not isinstance(amount_left, (int, float)):
                amount_left = getattr(torrent, 'size', 0) * (1 - getattr(torrent, 'progress', 0))
            return int(amount_left / dlspeed)
        return None

    def _scan_pending_hashes(self, snapshot):
        name = self._current_downloader
        pending = set(self._zombie_intents)
        for key in snapshot['replacement_blocked'].get(name, {}):
            pending.add(key)
            if isinstance(key, str):
                pending.add(key.lower())
        submitted = snapshot['replacement_submitted'].get(name, {})
        for table in ('replacement_pending', 'partfile_pending'):
            for key, entry in snapshot[table].items():
                if entry.get('downloader') != name:
                    continue
                pending.add(key)
                if isinstance(key, str):
                    pending.add(key.lower())
                new_hash = entry.get('new_hash') or submitted.get(key, {}).get('new_hash')
                if new_hash:
                    pending.add(new_hash)
                    if isinstance(new_hash, str):
                        pending.add(new_hash.lower())
        return pending

    def _paused_slow_eta(self, downloader_obj, torrent, *, scan_snapshot=None, deadline=math.inf):
        key = torrent.hash
        if math.isfinite(deadline) and scan_snapshot is None or time.monotonic() >= deadline:
            return None
        ema = self._active_speed(torrent, scan_snapshot=scan_snapshot)
        if ema is None:
            return None
        if scan_snapshot is None:
            if (self._probe_owned(torrent) or self._deferred(torrent)
                    or self._candidate_guard(torrent, self._read_upload_guards(), self._pending_hashes())[0]):
                return None
            history = self._get_download_history(key)
            if self._upload_blocked(downloader_obj, torrent):
                return None
            files = self._get_torrent_files(downloader_obj, key)
        else:
            name = self._current_downloader
            guards = scan_snapshot['file_upload_guard'].get(name, {})
            backoff = scan_snapshot['add_stopped_backoff'].get(name, {}).get(key, {})
            probe = scan_snapshot['probe_paused'].get(name, {}).get(key, {})
            status, files = self._files_cache.get(key, (None, []))
            if (status != 'READY' or not files or key not in self._evidence_cache
                    or probe.get('added_on') == torrent.added_on
                    or backoff.get('added_on') == torrent.added_on and backoff.get('until', 0) > time.time()
                    or self._candidate_guard(torrent, guards, self._scan_pending_hashes(scan_snapshot),
                                             scan_snapshot=scan_snapshot)[0]):
                return None
            try:
                from app.db.downloadhistory_oper import DownloadHistoryOper
                history = self._bounded_rpc(DownloadHistoryOper().get_by_hash, deadline, key)
            except Exception:
                return None
        guard = self._evidence_cache.get(key, {})
        if (time.monotonic() >= deadline or self._field(history, 'download_hash', key) != key
                or not self._automatic_source(history) or guard.get('blocked') or guard.get('side_blocked')
                or guard.get('backlog') or not guard.get('media') or 'moved' not in guard
                or not guard['media'] - guard['moved']):
            return None
        selected = [f for f in files if f.priority and f.index not in guard['moved']]
        if (not selected or any(not self._valid_file_evidence(f) or f.size <= 0 for f in selected)
                or any(f.index in guard['media'] - guard['moved'] and f.progress >= 1 for f in files)
                or any(.85 <= f.progress < 1 for f in selected)):
            return None
        remaining = sum(f.size * (1 - f.progress) for f in selected)
        if not remaining:
            return None
        return remaining / (ema * 1024 ** 2) if ema else math.inf

    def _clean_timeout_torrents(self, downloader_obj, torrents, downloader_name, *, collect=False,
                                deadline=math.inf, scan_snapshot=None):
        """活跃时长和预计剩余时长均超过阈值，仅在找到有效替代时换种。"""
        if not self._enable_timeout_clean:
            return [] if collect else (0, [])
        prefix = '【功能2-慢速下载】'
        timeout = self._timeout_hours * 3600
        deadline = min(deadline, self._cleanup_deadline)
        if scan_snapshot is None and math.isfinite(deadline):
            scan_snapshot = self._build_scan_snapshot(deadline)
            if scan_snapshot is None:
                return [] if collect else (0, [])
        if scan_snapshot is not None:
            self._scan_snapshot = scan_snapshot
        cooling = self._replacement_cooling_hashes(torrents, scan_snapshot=scan_snapshot)
        if scan_snapshot is None:
            owners = self._threshold_owners()
            paused = set(self.get_data('threshold_paused') or ())
        else:
            owners = scan_snapshot['threshold_paused_owners'].get(downloader_name, {})
            paused = set(scan_snapshot['threshold_paused'])
        queue = []
        checked = 0
        for torrent in self._scan_order(torrents, 'timeout', scan_snapshot):
            if time.monotonic() >= deadline:
                break
            checked += 1
            key = torrent.hash
            active = self._first_int_attr(torrent, ['time_active'])
            managed = (self._unfinished_pause(torrent) and torrent.added_on and key in paused
                       and owners.get(key) == torrent.added_on)
            if (not managed and torrent.state.lower() not in ('downloading', 'stalleddl')
                    or active <= timeout or not self._valid_counter(torrent.progress) or torrent.progress >= 1
                    or key in cooling or key in self._confirmed_dead
                    or self._get_exclude_reason(torrent)):
                continue
            if (self._get_seeder_count(torrent) <= self._zero_seed_threshold
                    and (key, torrent.added_on) not in self._positive_trackers and key not in self._live_peer_evidence):
                if (key, torrent.added_on) in self._checked_trackers:
                    continue
                self._checked_trackers.add((key, torrent.added_on))
                status = self._get_tracker_seed_status(downloader_obj, key, deadline=deadline)
                if not status or (status.get('max_seeders') or 0) <= 0:
                    continue
                self._positive_trackers.add((key, torrent.added_on))
            if managed:
                remaining = self._paused_slow_eta(downloader_obj, torrent, scan_snapshot=scan_snapshot, deadline=deadline)
                if remaining is None:
                    continue
            else:
                remaining = self._estimate_remaining_seconds(torrent)
            if remaining is not None and remaining <= timeout:
                continue
            eta = '无法估算' if not remaining or not math.isfinite(remaining) else f'{remaining / 3600:.1f}小时'
            queue.append((torrent, f'慢速下载：活跃{active / 3600:.1f}小时，预计剩余{eta}', prefix, False))
        self._advance_scan(scan_snapshot, 'timeout', checked, len(torrents))
        queue = self._prioritize_replacement(queue, self._max_timeout_process, scan_snapshot=scan_snapshot)
        logger.info(f'{prefix}总任务{len(torrents)}，已扫描{checked}，截止未扫描{len(torrents) - checked}，待换种{len(queue)}')
        if collect:
            return queue
        return tuple(self._run_replacement_queues(downloader_obj, torrents, [], queue)['timeout'])

    def _has_recognized_history(self, torrent_hash: str) -> bool:
        """MoviePilot 添加该种子时已识别过媒体信息（下载历史里有 TMDB/豆瓣 ID）"""
        history = self._get_download_history(torrent_hash)
        return bool(history and (getattr(history, 'tmdbid', None) or getattr(history, 'doubanid', None)))

    @staticmethod
    def _get_download_history(torrent_hash: str):
        try:
            from app.db.downloadhistory_oper import DownloadHistoryOper
            return DownloadHistoryOper().get_by_hash(torrent_hash)
        except Exception as e:
            logger.debug(f"【QB种子优化】查询下载历史失败 {torrent_hash}: {e}")
            return None

    # ---------------- AI 辅助识别（可选） ----------------
    AI_MAX_CALLS_PER_RUN = 10
    AI_CACHE_TTL = 7 * 24 * 3600
    AI_TIMEOUT = 60
    AI_PROMPT = (
        "你是影视资源命名解析助手。根据给出的种子名称，推断它对应的影视作品。"
        "只输出一个JSON对象，不要输出其它内容，格式："
        '{"title": "作品中文名或最常用的名称", "original_title": "原名/英文名，没有则为空字符串", '
        '"year": 首播或上映年份整数，不确定则为null, "type": "movie" 或 "tv", "season": 季号整数，不确定则为null}。'
        "如果无法判断是什么作品，title 输出空字符串。"
    )

    def _ai_recognize(self, torrent_name: str) -> Optional[MediaInfo]:
        """
        让 AI 根据种子名推测片名、年份、类型，再交给 TMDB 识别核对。
        AI 只提供线索，必须 TMDB 识别成功才采用；结果按种子名缓存，避免重复调用。
        """
        guess = self._ai_guess(torrent_name)
        if not guess or not guess.get('title'):
            return None
        prefix = "【AI辅助识别】"
        media_chain = MediaChain()
        for title in [guess.get('title'), guess.get('original_title')]:
            if not title:
                continue
            meta = MetaInfo(title)
            if guess.get('year'):
                meta.year = str(guess['year'])
            if guess.get('type') == 'tv':
                meta.type = MediaType.TV
                if guess.get('season'):
                    meta.begin_season = guess['season']
            elif guess.get('type') == 'movie':
                meta.type = MediaType.MOVIE
            try:
                mediainfo = media_chain.recognize_by_meta(metainfo=meta)
            except Exception as e:
                logger.warning(f"{prefix}TMDB核对异常: {e}")
                mediainfo = None
            if mediainfo:
                logger.info(f"{prefix}{torrent_name} -> AI推测「{title} {guess.get('year') or ''}」-> TMDB确认: {mediainfo.title_year}")
                return mediainfo
        logger.info(f"{prefix}AI推测「{guess.get('title')} {guess.get('year') or ''}」但TMDB未能确认，不采用: {torrent_name}")
        return None

    def _ai_guess(self, torrent_name: str, *, deadline=math.inf) -> Optional[dict]:
        """AI 根据种子名推测作品信息（带缓存和每轮调用上限），未启用或失败时返回None"""
        deadline = min(deadline, self._cleanup_deadline)
        if not self._ai_enabled or not torrent_name or time.monotonic() >= deadline:
            return None
        prefix = "【AI辅助识别】"
        now = int(time.time())
        try:
            cache = dict(self.get_data('ai_guess_cache') or {})
        except Exception:
            cache = {}
        cached = cache.get(torrent_name)
        if cached and now - cached.get('ts', 0) < self.AI_CACHE_TTL:
            guess = cached.get('guess')
        else:
            if self._ai_calls_this_run >= self.AI_MAX_CALLS_PER_RUN:
                logger.info(f"{prefix}本轮调用已达上限{self.AI_MAX_CALLS_PER_RUN}次，下轮再识别: {torrent_name}")
                return None
            self._ai_calls_this_run += 1
            guess = self._ask_ai_for_media(torrent_name, deadline=deadline)
            if time.monotonic() >= deadline:
                return None
            cache[torrent_name] = {'guess': guess, 'ts': now}
            cache = {k: v for k, v in cache.items() if now - v.get('ts', 0) < self.AI_CACHE_TTL}
            try:
                self.save_data('ai_guess_cache', cache)
            except Exception as e:
                logger.debug(f"{prefix}保存缓存失败: {e}")

        if not guess or not guess.get('title'):
            logger.info(f"{prefix}AI未能判断作品: {torrent_name}")
        return guess

    def _ask_ai_for_media(self, torrent_name: str, *, deadline=math.inf) -> Optional[dict]:
        """调用 MoviePilot 系统中配置的大模型；插件里填写了模型/地址/密钥时覆盖系统设置"""
        prefix = "【AI辅助识别】"
        try:
            from app.agent.llm.helper import LLMHelper
        except Exception as e:
            logger.warning(f"{prefix}当前 MoviePilot 版本不支持 AI 接口: {e}")
            return None

        overrides = {}
        if self._ai_model:
            overrides['model'] = self._ai_model
        if self._ai_base_url:
            overrides['base_url'] = self._ai_base_url
        if self._ai_api_key:
            overrides['api_key'] = self._ai_api_key

        async def _ask():
            llm = await LLMHelper.get_llm(streaming=False, thinking_level="off", **overrides)
            try:
                reply = await asyncio.wait_for(
                    llm.ainvoke([("system", self.AI_PROMPT), ("human", torrent_name)]), timeout=self.AI_TIMEOUT)
                return LLMHelper.extract_text_content(reply.content, fallback_to_string=True)
            finally:
                try:
                    await LLMHelper.close_llm(llm)
                except Exception:
                    pass

        try:
            from concurrent.futures import ThreadPoolExecutor
            deadline = min(deadline, self._cleanup_deadline, time.monotonic() + self.AI_TIMEOUT + 30)
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                return None
            pool = ThreadPoolExecutor(max_workers=1)
            try:
                future = pool.submit(lambda: asyncio.run(_ask()))
                text = future.result(timeout=max(0, deadline - time.monotonic()))
                if time.monotonic() >= deadline:
                    return None
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        except Exception as e:
            logger.warning(f"{prefix}调用AI失败: {e}")
            return None
        return self._parse_ai_json(text)

    @staticmethod
    def _parse_ai_json(text: str) -> Optional[dict]:
        if not text:
            return None
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        year = data.get('year')
        season = data.get('season')
        return {
            'title': str(data.get('title') or '').strip(),
            'original_title': str(data.get('original_title') or '').strip(),
            'year': int(year) if isinstance(year, (int, float)) or (isinstance(year, str) and year.isdigit()) else None,
            'type': data.get('type') if data.get('type') in ('movie', 'tv') else None,
            'season': int(season) if isinstance(season, (int, float)) or (isinstance(season, str) and season.isdigit()) else None,
        }

    def _clean_unrecognized_torrents(self, downloader_obj, torrents, downloader_name):
        if not self._enable_unrecognized_clean or time.monotonic() >= self._cleanup_deadline:
            return 0
        seen = self.get_data('unrecognized_seen') or {}
        cooling = self._replacement_cooling_hashes(torrents)
        processed = 0
        for torrent in torrents:
            if time.monotonic() >= self._cleanup_deadline:
                break
            if processed >= self._max_unrecognized_process:
                break
            session_key = (downloader_name, torrent.hash, getattr(torrent, 'added_on', None), torrent.name)
            if (torrent.state.lower() not in ('downloading', 'stalleddl') or torrent.hash in cooling
                    or session_key in self._recognized_cache or self._get_exclude_reason(torrent)
                    or not self._get_torrent_files(downloader_obj, torrent.hash)):
                continue
            cached_fail = self._identity_fail_cache.get(session_key)
            if cached_fail and cached_fail[0] > time.time() and cached_fail[1] == self._history_stamp(self._get_download_history(torrent.hash)):
                seen.setdefault(torrent.hash, time.time())
                continue
            processed += 1
            if self._original_identity(torrent, record_miss=False):
                self._recognized_cache.add(session_key)
                seen.pop(torrent.hash, None)
            else:
                if torrent.hash not in seen:
                    logger.info(f'仅记录识别异常，不自动删除 {torrent.name}')
                seen.setdefault(torrent.hash, time.time())
        self.save_data('unrecognized_seen', seen)
        return 0

    def _mp_download_roots(self) -> List[str]:
        """MoviePilot 目录设置中的下载目录（MP 视角的路径），用于按源路径查询整理记录"""
        if self._download_roots_cache is not None:
            return self._download_roots_cache
        try:
            from app.helper.directory import DirectoryHelper
            roots = [str(d.download_path) for d in DirectoryHelper().get_download_dirs() if d.download_path]
        except Exception as e:
            logger.debug(f"【QB种子优化】读取下载目录失败: {e}")
            roots = []
        self._download_roots_cache = list(dict.fromkeys(r.replace('\\', '/').rstrip('/') for r in roots if r))
        return self._download_roots_cache

    MEDIA_EXTS = tuple('.mkv .mp4 .avi .ts .m2ts .m2v .iso .mov .wmv .flv .webm .m4v .mpg .mpeg .vob .rmvb .rm .asf .divx .ogm .ogv .3gp .3g2 .tp .trp .rec .wtv .dvr-ms .mxf .f4v .mpe .m1v .bdmv .mpls'.split())
    SUB_EXTS = tuple('.srt .ass .ssa .sub .idx .sup .vtt .smi .sami .mks .usf .ssf .psb .aqt .jss .rt .stl .dks .pjs .subtitles'.split())
    SIDE_EXTS = tuple('.nfo .md5 .sfv .txt .jpg .jpeg .png .webp .sha1 .srr .srs .url .gif .bmp'.split())
    MOVED_RECHECK_INTERVAL = 3600
    MAX_RECHECK_PER_RUN = 2

    @staticmethod
    def _timestamp(value):
        try:
            if isinstance(value, datetime):
                return value.timestamp()
            if isinstance(value, str) and not value.replace('.', '', 1).isdigit():
                return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
            stamp = float(value)
            if not math.isfinite(stamp) or stamp <= 0:
                return 0
            while stamp >= 1e11:
                stamp /= 1000
            return stamp
        except (ValueError, TypeError, OverflowError, OSError):
            return 0

    @classmethod
    def _record_ts(cls, record):
        return cls._timestamp(cls._field(record, 'date') or cls._field(record, 'ts'))

    @classmethod
    def _history_order(cls, record):
        return cls._record_ts(record), int(cls._field(record, 'id', 0) or 0)

    @classmethod
    def _file_index(cls, file, position: int) -> int:
        value = cls._field(file, 'index')
        return int(value if value is not None else cls._field(file, 'id', position))

    @staticmethod
    def _episode_pairs(meta, seasons):
        file_seasons = set(getattr(meta, 'season_list', None) or seasons)
        episodes = set(getattr(meta, 'episode_list', None) or ())
        if len(file_seasons) != 1 or not episodes:
            return None
        season = next(iter(file_seasons))
        return {(season, episode) for episode in episodes}

    @classmethod
    def _file_tops(cls, files):
        names = [str(cls._field(file, 'name') or '').replace('\\', '/') for file in files]
        if any(not cls._safe_relative(name) for name in names):
            return set()
        return {cls._alias(Path(name).parts[0]) for name in names} - {''}

    def _source_paths(self, torrent, name):
        return {str(Path(root) / self._alias(name)) for root in self._source_roots(torrent)}

    def _source_roots(self, torrent):
        save = os.path.realpath(torrent.save_path)
        return {torrent.save_path} | {root for root in self._mp_download_roots() if os.path.realpath(root) == save}

    def _content_directory(self, torrent):
        content = getattr(torrent, 'content_path', '') or ''
        if not content or content.lower().endswith(self.MEDIA_EXTS):
            return None
        path = Path(content)
        if path.is_absolute() and path.parent == Path(torrent.save_path) and self._safe_relative(path.name):
            return path.name
        return None

    def _invalidate_transfer_records(self, torrent_hash=None):
        if torrent_hash is None:
            self._transfer_index.clear()
            self._window_records.clear()
        else:
            self._transfer_index.pop(torrent_hash, None)
            self._window_records.pop(torrent_hash, None)

    def _transfer_identity(self, torrent, files):
        return (self._current_downloader, torrent.hash, getattr(torrent, 'added_on', None),
                frozenset(self._source_roots(torrent)), self._file_identity(files))

    def _index_transfer_records(self, identities, paths, directories, rows, *, deadline=math.inf):
        # 仅在所有分批查询都成功之后发布完整索引，空列表也表示完整覆盖。
        indexed = {key: {} for key in identities}
        for row in rows:
            if time.monotonic() >= deadline:
                return
            key = self._field(row, 'download_hash') or self._field(row, 'hash')
            src = str(self._field(row, 'src') or '').replace('\\', '/')
            owners = set(paths.get(src, ()))
            if key in indexed:
                owners.add(key)
            for parent in Path(src).parents:
                if time.monotonic() >= deadline:
                    return
                owners.update(directories.get(str(parent) + '/', ()))
            row_id = self._field(row, 'id')
            for owner in owners:
                if time.monotonic() >= deadline:
                    return
                indexed[owner][('id', row_id) if row_id is not None else ('object', id(row))] = row
        result = {}
        for key, identity in identities.items():
            if time.monotonic() >= deadline:
                return
            result[key] = identity, sorted(indexed[key].values(), key=self._history_order, reverse=True)
        if time.monotonic() < deadline:
            self._transfer_index.update(result)

    def _prefetch_transfer_records(self, downloader_obj, torrents, *, deadline=math.inf):
        self._transfer_index.clear()
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory
            identities, paths, directories = {}, defaultdict(set), defaultdict(set)
            for torrent in self._alive(torrents):
                if time.monotonic() >= deadline:
                    return
                key = torrent.hash
                files = self._get_torrent_files(downloader_obj, key)
                if time.monotonic() >= deadline:
                    return
                if not files:
                    continue
                if self._deferred_completed(torrent, files):
                    continue
                identity = self._transfer_identity(torrent, files)
                identities[key] = identity
                for root in identity[3]:
                    if time.monotonic() >= deadline:
                        return
                    for file in files:
                        if time.monotonic() >= deadline:
                            return
                        path = Path(self._alias(file.name))
                        paths[str(Path(root) / path)].add(key)
                        if len(path.parts) > 1:
                            directory = str(Path(root) / path.parts[0])
                            paths[directory].add(key)
                            directories[directory + '/'].add(key)
            if not identities:
                return
            rows = []
            with ScopedSession() as session:
                for column, values in ((TransferHistory.download_hash, identities), (TransferHistory.src, paths)):
                    if time.monotonic() >= deadline:
                        return
                    values = sorted(values)
                    for start in range(0, len(values), 500):
                        if time.monotonic() >= deadline:
                            return
                        condition = column.in_(values[start:start + 500])
                        rows.extend(session.query(TransferHistory).filter(condition).all())
                prefixes = sorted(directories)
                for start in range(0, len(prefixes), 250):
                    if time.monotonic() >= deadline:
                        return
                    condition = None
                    for prefix in prefixes[start:start + 250]:
                        if time.monotonic() >= deadline:
                            return
                        match = TransferHistory.src.startswith(prefix, autoescape=True)
                        condition = match if condition is None else condition | match
                    rows.extend(session.query(TransferHistory).filter(condition).all())
                if time.monotonic() < deadline:
                    self._index_transfer_records(identities, paths, directories, rows, deadline=deadline)
        except Exception as error:
            self._transfer_index.clear()
            logger.warning(f'批量整理历史不可用，逐项复核 ({type(error).__name__})')

    def _filter_transfer_records(self, torrent, records, include_old):
        if include_old:
            return list(records)
        cutoff = self._transfer_cutoff(torrent)
        return [row for row in records if not self._record_ts(row) or self._record_ts(row) >= cutoff]

    def _get_transfer_records(self, torrent, files=None, include_old=False, force_refresh=False):
        cached = self._transfer_index.get(torrent.hash)
        if cached and files is not None and not force_refresh:
            try:
                if cached[0] == self._transfer_identity(torrent, files):
                    return self._filter_transfer_records(torrent, cached[1], include_old)
            except Exception as error:
                logger.debug(f'整理历史索引失效，逐项复核 ({type(error).__name__})')
        self._transfer_index.pop(torrent.hash, None)
        records = self._query_transfer_records(torrent, files)
        return self._filter_transfer_records(torrent, records, include_old)

    def _query_transfer_records(self, torrent, files):
        from app.db import ScopedSession
        from app.db.models.transferhistory import TransferHistory
        from app.db.transferhistory_oper import TransferHistoryOper
        roots = self._source_roots(torrent)
        paths = {str(Path(root) / self._alias(file.name)) for root in roots for file in files or []}
        directories = {Path(file.name).parts[0] for file in files or [] if len(Path(file.name).parts) > 1}
        if files is None:
            # 整包已超预算时先按 qB 给出的目录找历史，命中才读取文件列表。
            top = self._content_directory(torrent)
            if top:
                directories.add(top)
                paths.update(self._source_paths(torrent, top))
        if hasattr(TransferHistory, '__table__'):
            with ScopedSession() as session:
                condition = TransferHistory.download_hash == torrent.hash
                if paths:
                    condition = condition | TransferHistory.src.in_(paths)
                for root in roots:
                    for directory in directories:
                        condition = condition | TransferHistory.src.startswith(str(Path(root) / directory) + '/', autoescape=True)
                return sorted(session.query(TransferHistory).filter(condition).all(), key=self._history_order, reverse=True)
        oper = TransferHistoryOper()
        records = list(oper.list_by_hash(torrent.hash) or [])
        if hasattr(oper, 'get_by_src'):
            for path in sorted(paths):
                row = oper.get_by_src(path)
                if row:
                    records.append(row)
        for root in roots:
            for top in self._file_tops(files or []):
                if hasattr(oper, 'list_success_by_src'):
                    records.extend(oper.list_success_by_src(src=str(Path(root) / top), recursive=True) or [])
        with ScopedSession() as session:
            if paths:
                condition = TransferHistory.src.in_(paths)
                for root in roots:
                    for directory in directories:
                        condition = condition | TransferHistory.src.startswith(str(Path(root) / directory) + '/', autoescape=True)
                records.extend(session.query(TransferHistory).filter(condition).all())
        return sorted(records, key=self._history_order, reverse=True)

    def _transfer_cutoff(self, torrent):
        added = self._first_int_attr(torrent, ['added_on'])
        rebuilt = (self.get_data('partfile_rebuilt') or {}).get(torrent.hash)
        if (isinstance(rebuilt, dict) and rebuilt.get('orig_added_on')
                and rebuilt.get('added_on', added) == added):
            added = min(added, rebuilt['orig_added_on'])
        return added - 60

    @classmethod
    def _item_info(cls, record, field):
        item = cls._field(record, field) or {}
        return json.loads(item) if isinstance(item, str) else item

    @classmethod
    def _record_size(cls, record):
        return int(cls._field(cls._item_info(record, 'src_fileitem'), 'size') or cls._field(record, 'size')
                   or cls._field(record, 'total_size') or 0)

    @staticmethod
    def _norm_receipt_path(path) -> str:
        text = str(path or '').replace('\\', '/').strip()
        while '//' in text:
            text = text.replace('//', '/')
        if text.startswith('/mnt/media/'):
            text = text[len('/mnt/media/'):]
        return text.lstrip('/')

    def _receipt_state(self, record, expected_size, details=None):
        try:
            path = Path(self._spool_receipts_file)
            stat = path.stat()
            key = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if not self._receipts_cache or self._receipts_cache[0] != key:
                loaded = json.loads(path.read_text(encoding='utf-8'))
                raw_receipts = loaded['receipts']
                if isinstance(raw_receipts, dict):
                    raw_receipts = list(raw_receipts.values())
                index: Dict[Tuple[str, str], list] = {}
                for item in raw_receipts:
                    if not isinstance(item, Mapping):
                        continue
                    acct = str(item['account_id'])
                    tpath = item['target_path']
                    index.setdefault((acct, self._norm_receipt_path(tpath)), []).append(item)
                self._receipts_cache = (key, loaded, index)
            _, data, index = self._receipts_cache
            sampled = self._timestamp(data.get('sampled_at') or data.get('generated_at'))
            if not 0 <= time.time() - sampled <= 90 or data.get('complete') is not True:
                return 'UNKNOWN'
            dest = self._item_info(record, 'dest_fileitem')
            account = (self._field(record, 'account_id') or self._field(dest, 'account_id')
                       or self._spool_account_id or data.get('account_id'))
            target = self._field(record, 'target_path') or self._field(dest, 'path') or self._field(record, 'dest')
            if (not account or not target or expected_size <= 0 or
                    (self._spool_account_id and str(account) != str(self._spool_account_id))):
                return 'UNKNOWN'
            norm_target = self._norm_receipt_path(target)
            matches = index.get((str(account), norm_target), [])
            if not matches:
                if details is not None:
                    details['receipt_missing'] = True
                return 'UPLOAD_PENDING'
            def order(item):
                return (self._timestamp(item.get('updated_at') or item.get('created_at') or item.get('uploaded_at')),
                        self._to_int(item.get('task_id') or item.get('id'), 0))
            latest = max(matches, key=order)
            if (any(re.search('FAILED|ERROR|CANCELLED|CANCELED', str(latest.get(field)), re.I)
                    for field in ('status', 'task_status', 'phase'))
                    or ((latest.get('status') == 'DONE' or latest.get('task_status') == 'SUCCEEDED'
                         or latest.get('phase') == 'COMPLETED')
                        and (latest.get('size') != expected_size or latest.get('bytes_uploaded') != expected_size))):
                if details is not None:
                    details['receipt_error'] = True
                return 'UNKNOWN'
            if any((not order(item)[0] or order(item) >= order(latest))
                   and (item.get('task_status') != 'SUCCEEDED' or item.get('status') != 'DONE'
                        or item.get('phase') != 'COMPLETED' or item.get('size') != expected_size
                        or item.get('bytes_uploaded') != expected_size or not self._timestamp(item.get('uploaded_at')))
                   for item in matches):
                return 'UPLOAD_PENDING'
            uploaded = self._timestamp(latest.get('uploaded_at'))
            if (latest.get('status') == 'DONE' and latest.get('task_status') == 'SUCCEEDED'
                    and latest.get('phase') == 'COMPLETED' and latest.get('bytes_uploaded') == latest.get('size') == expected_size
                    and uploaded and self._record_ts(record) - 60 <= uploaded <= sampled + 5):
                if details is not None:
                    details['uploaded_at'] = uploaded
                return 'CONFIRMED'
            return 'UPLOAD_PENDING'
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return 'UNKNOWN'

    def _diskless_owner(self, downloader, owner):
        if (str(owner.state).lower() not in ('stoppedup', 'pausedup') or owner.progress != 1
                or owner.hash in self._pending_hashes() or owner.hash in self._rebuild_slots
                or owner.hash in self._schedule_entries('moved_shells_pending')):
            return False
        try:
            self._known_roots(owner)
            content = getattr(owner, 'content_path', '')
            if content and (os.path.realpath(content) != content or os.path.lexists(content + '.!qB')
                            or (os.path.lexists(content) and not os.path.isdir(content))):
                return False
            status, files = self._get_torrent_files_state(downloader, owner.hash)
            return (status == 'READY' and all(self._valid_file_evidence(f) for f in files)
                    and not self._local_files(owner, files, strict=True)[0] and self._only_sidecars(owner, files))
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    def _classify_transfer_evidence(self, torrent, file, records, local_present=False, details=None, *,
                                    downloader=None, diskless=None):
        sources = self._source_paths(torrent, file.name)
        matching = [row for row in records if str(self._field(row, 'src') or '').replace('\\', '/') in sources]
        if not matching:
            return 'LOCAL_PRESENT' if local_present else 'UNKNOWN'
        latest = max(matching, key=self._history_order)
        if self._field(latest, 'status') not in (True, 1):
            return 'TRANSFER_FAILED'
        if not self._record_ts(latest) or any(not self._record_ts(row) and not self._field(row, 'status') for row in matching):
            return 'UNKNOWN'
        if any(self._history_order(row) == self._history_order(latest)
               and (self._field(row, 'status') not in (True, 1)
                    or self._field(row, 'mode') != self._field(latest, 'mode')
                    or self._record_size(row) != self._record_size(latest)
                    or self._move_owner(row) != self._move_owner(latest)
                    or self._transfer_target_path(row) != self._transfer_target_path(latest))
               for row in matching if row is not latest):
            return 'UNKNOWN'
        expected = file.size
        size = self._record_size(latest)
        if expected <= 0 or (size and size != expected):
            return 'UNKNOWN'
        other_hash = self._field(latest, 'download_hash') or self._field(latest, 'hash')
        cross_seed = bool(other_hash and str(other_hash).lower() != torrent.hash.lower())
        if cross_seed:
            if size != expected or self._record_ts(latest) < getattr(torrent, 'added_on', 0) - 60:
                return 'UNKNOWN'
            for owner in self._ownership_torrents:
                if owner.hash.lower() != str(other_hash).lower():
                    continue
                if self._is_paused_state(owner) and self._zero_activity(owner):
                    continue
                if diskless is None or downloader is None:
                    return 'UNKNOWN'
                if owner.hash not in diskless:
                    diskless[owner.hash] = self._diskless_owner(downloader, owner)
                if not diskless[owner.hash]:
                    return 'UNKNOWN'
        if not local_present and self._field(latest, 'mode') != 'move':
            return 'UNKNOWN'
        if self._enable_spool_guard or (cross_seed and not self._add_stopped_candidate(torrent)):
            return self._receipt_state(latest, expected, details)
        return 'CONFIRMED' if size == expected else 'UNKNOWN'

    def _automatic_source(self, history):
        username = unicodedata.normalize('NFKC', str(self._field(history, 'username') or '')).casefold()
        normalized = re.sub(r'[\s_-]+', '', username)
        return normalized in {'rss', '订阅', 'rss订阅', 'subscribe', 'rank', '榜单', 'popular', 'qb种子优化', 'qb种子优化plus'}

    @staticmethod
    def _same_size_target(dest, expected):
        return bool(dest and os.path.isabs(dest) and expected > 0 and not os.path.islink(dest)
                    and os.path.isfile(dest) and os.path.getsize(dest) == expected)

    def _automatic_media(self, torrent):
        history = self._get_download_history(torrent.hash)
        return (self._field(history, 'download_hash', torrent.hash) == torrent.hash
                and self._automatic_source(history)
                and bool(self._original_identity(torrent)))

    def _classify_prior_library_evidence(self, torrent, file, records, details=None, automatic=None):
        """只认添加前 14 天内另一已离场任务的精确源文件及仍在库的目标。"""
        if details is None:
            details = {}
        try:
            sources = self._source_paths(torrent, file.name)
            matching = [row for row in records if self._field(row, 'src') in sources]
            if not matching:
                return 'UNKNOWN'
            latest = max(matching, key=self._history_order)
            stamp = self._record_ts(latest)
            old_hash = str(self._field(latest, 'download_hash') or self._field(latest, 'hash') or '').lower()
            dest = self._field(latest, 'dest') or self._field(self._item_info(latest, 'dest_fileitem'), 'path')
            if (not time.time() - self.RECENT_LIBRARY_DEDUPE_SECONDS <= stamp < self._transfer_cutoff(torrent)
                    or self._field(latest, 'status') not in (True, 1) or self._field(latest, 'mode') != 'move'
                    or file.size <= 0 or self._record_size(latest) != file.size
                    or not old_hash or old_hash == torrent.hash.lower()
                    or any(owner.hash.lower() == old_hash for owner in self._ownership_torrents)
                    or not dest or not os.path.isabs(dest) or not os.path.isfile(dest)
                    or os.path.getsize(dest) != file.size):
                return 'UNKNOWN'
            if not (self._automatic_media(torrent) if automatic is None else automatic):
                return 'UNKNOWN'
            if self._enable_spool_guard and self._receipt_state(latest, file.size, details) != 'CONFIRMED':
                return 'UNKNOWN'
            details.update(src=self._field(latest, 'src'), dest=dest, size=file.size,
                           uploaded_at=details.get('uploaded_at') or self._timestamp(self._field(latest, 'uploaded_at')) or None)
            return 'CONFIRMED'
        except Exception as error:
            logger.warning(f'历史在库核验失败 {torrent.name}: {error}')
            return 'UNKNOWN'

    def _local_files(self, torrent, files, *, strict=False):
        if not self._paths_known or not os.path.isabs(torrent.save_path):
            raise OSError('下载目录无法确认')
        present, partial = set(), set()
        for root in self._roots(torrent):
            with os.scandir(root) as entries:
                if root == '/media/downloads' and next(entries, None) is None and not os.path.ismount(root):
                    raise OSError('挂载目录为空')
            for file in files:
                name = self._alias(file.name)
                if strict and (not self._safe_relative(name) or (Path(root) / name).resolve() != Path(root) / name):
                    raise OSError('文件路径存在别名或符号链接')
                for candidate in (name, name + '.!qB'):
                    path = Path(root) / candidate
                    try:
                        info = path.lstat()
                    except FileNotFoundError:
                        continue
                    if strict and (file.index in present or info.st_size > file.size):
                        raise OSError('同一文件存在额外数据')
                    if path.is_symlink() or not path.is_file() or os.path.commonpath((root, path.resolve())) != root:
                        raise OSError('文件路径异常')
                    present.add(file.index)
                    if candidate != name:
                        partial.add(file.index)
        return present, partial

    def _completed_diagnostic(self, torrent, reason, section='rejected'):
        if self._quick_mode or getattr(self, '_metrics', None) is None or getattr(torrent, 'progress', 0) < 1:
            return
        identity = (torrent.hash, reason)
        if identity not in self._diagnosed:
            self._diagnosed.add(identity)
            self._inc_metric(section, reason, 1)

    @staticmethod
    def _pending_only(entry):
        return (bool(entry.get('unresolved')) and not entry.get('side_blocked') and not entry.get('receipt_errors')
                and all(entry.get('states', {}).get(str(index)) == 'UPLOAD_PENDING' for index in entry['unresolved']))

    @classmethod
    def _transfer_target_path(cls, record):
        dest = cls._item_info(record, 'dest_fileitem')
        return cls._field(record, 'target_path') or cls._field(dest, 'path') or cls._field(record, 'dest') or ''

    def _diskless_history(self, torrent, files, tmdb_id, deadline, *, check_targets=False):
        rows = self._query_transfer_records(torrent, files)
        if tmdb_id and time.monotonic() < deadline:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory
            if hasattr(TransferHistory, '__table__') and hasattr(TransferHistory, 'tmdbid'):
                with ScopedSession() as session:
                    query = session.query(TransferHistory).filter(TransferHistory.tmdbid == tmdb_id)
                    rows.extend(query.order_by(TransferHistory.id.desc()).limit(500).all())
                    if check_targets and time.monotonic() < deadline:
                        targets = {self._field(row, 'dest') for row in rows if self._field(row, 'dest')}
                        if targets:
                            others = session.query(TransferHistory).filter(TransferHistory.dest.in_(targets)).limit(1001).all()
                            if len(others) > 1000:
                                return {}, set()
                            rows.extend(others)
        latest, conflicts = {}, set()
        by_target = {}
        for row in sorted(rows, key=self._history_order, reverse=True):
            path = str(self._field(row, 'src') or '').replace('\\', '/')
            if not path:
                continue
            if check_targets:
                if time.monotonic() >= deadline:
                    return {}, set()
                target = self._norm_receipt_path(self._transfer_target_path(row))
                owner = by_target.setdefault(target, row)
                if target and (self._field(owner, 'src') != self._field(row, 'src')
                               or self._audit_row_identity(owner) != self._audit_row_identity(row)):
                    conflicts.update((path, self._field(owner, 'src')))
            previous = latest.setdefault(path, row)
            if previous is not row and self._record_ts(previous) == self._record_ts(row) and (
                    self._audit_row_identity(previous) != self._audit_row_identity(row)):
                conflicts.add(path)
        return latest, conflicts

    def _audit_row_identity(self, row):
        return (self._field(row, 'status'), self._field(row, 'mode'), self._transfer_target_path(row),
                self._record_size(row), self._field(row, 'tmdbid'), self._field(row, 'download_hash'),
                self._audit_media_type(self._field(row, 'type')), self._field(row, 'year'),
                self._field(row, 'seasons'), self._field(row, 'episodes'), self._field(row, 'account_id'))

    @staticmethod
    def _audit_meta(filename, audit):
        name = Path(filename or '').name
        if name not in audit['meta']:
            audit['stats']['parse_calls'] += 1
            audit['meta'][name] = MetaInfo(name)
        return audit['meta'][name]

    @staticmethod
    def _audit_media_type(value):
        raw = getattr(value, 'value', value)
        if raw in ('MOVIE', 'movie', MediaType.MOVIE.value):
            return MediaType.MOVIE.value
        if raw in ('TV', 'tv', MediaType.TV.value):
            return MediaType.TV.value
        return raw

    @staticmethod
    def _parse_number_spec(value):
        text = str(value or '')
        nums = set()
        for lo, hi in re.findall(r'(\d+)\s*[-~]\s*[A-Za-z]?(\d+)', text):
            start, end = int(lo), int(hi)
            if 0 < end - start <= 50:
                nums.update(range(start, end + 1))
        for token in re.findall(r'\d+', text):
            nums.add(int(token))
        return nums

    def _audit_index(self, latest, tmdb_id, deadline):
        index = defaultdict(list)
        for path, row in latest.items():
            if time.monotonic() >= deadline:
                return None
            if str(self._field(row, 'tmdbid')) != str(tmdb_id):
                continue
            if self._audit_media_type(self._field(row, 'type')) == MediaType.MOVIE.value:
                index['movie'].append(row)
                continue
            name = Path(path).name
            seasons = self._field(row, 'seasons')
            episodes = self._field(row, 'episodes')
            season_ids = (self._parse_number_spec(seasons) if seasons
                          else {int(x) for x in re.findall(r'(?i)S(\d+)', name)})
            episode_ids = (self._parse_number_spec(episodes) if episodes
                           else {int(x) for x in re.findall(r'(?i)E(\d+)', name)})
            if season_ids and episode_ids:
                key = frozenset(season_ids), frozenset(episode_ids)
                index[key].append(row)
        return index

    def _audit_target(self, dest, size):
        if not dest or not os.path.isabs(dest) or '..' in Path(dest).parts or size <= 0:
            return False
        # 限定媒体库挂载点，回执通过后才触碰 FUSE，包括解析符号链接。
        path = os.path.normpath(dest)
        return (any(os.path.commonpath((path, root)) == root for root in self.DISKLESS_TARGET_ROOTS)
                and os.path.realpath(path) == path and self._same_size_target(path, size))

    def _diskless_file_status(self, torrent, file, history, latest, deadline, audit):
        sources = self._source_paths(torrent, file.name)
        matching = [latest[path] for path in sources if path in latest]
        library = 'library' in audit
        if library and matching:
            return 'identity_conflict'
        tmdb_id = self._field(history, 'tmdbid')
        if self._field(history, 'download_hash') not in (None, torrent.hash):
            return 'identity_conflict'
        movie = self._audit_media_type(self._field(history, 'type')) == MediaType.MOVIE.value
        missing = 'missing_history' if movie else 'missing_episode'
        if matching:
            row = max(matching, key=self._history_order)
            row_id = self._field(row, 'tmdbid')
            if (self._record_size(row) != file.size or (tmdb_id and row_id and str(tmdb_id) != str(row_id))
                    or any(self._record_ts(other) == self._record_ts(row)
                           and self._audit_row_identity(other) != self._audit_row_identity(row) for other in matching)):
                return 'identity_conflict'
            # 精确源路径也可能被错误整理到另一集。可识别的季集必须与目标一致。
            if re.search(r'(?i)S\d+E\d+', file.name):
                source = self._audit_meta(file.name, audit)
                target = self._audit_meta(self._transfer_target_path(row), audit)
                if (not source.season_list or not source.episode_list
                        or set(source.season_list) != set(target.season_list or ())
                        or set(source.episode_list) != set(target.episode_list or ())):
                    return 'identity_conflict'
            if str(self._field(row, 'src')).replace('\\', '/') in audit['conflicts']:
                return 'identity_conflict'
            valid_candidates = [row]
            had_conflict = False
        else:
            if not tmdb_id or self._field(history, 'download_hash') != torrent.hash:
                return missing
            if audit.get('index') is None:
                audit['index'] = self._audit_index(latest, tmdb_id, deadline)
                if audit['index'] is None:
                    return 'deadline'
            if movie:
                key = 'movie'
            else:
                meta = self._audit_meta(file.name, audit)
                seasons = meta.season_list or self._audit_meta(torrent.name, audit).season_list
                if not seasons or len(seasons) != 1 or not meta.episode_list:
                    return 'missing_episode'
                key = frozenset(seasons), frozenset(meta.episode_list)
            candidates = audit['index'].get(key, [])
            valid_candidates = []
            had_conflict = False
            for row in candidates:
                if time.monotonic() >= deadline:
                    return 'deadline'
                if str(self._field(row, 'src')).replace('\\', '/') in audit['conflicts']:
                    had_conflict = True
                    continue
                if any(expected and actual and str(expected) != str(actual)
                       for field in ('year', 'type')
                       for expected, actual in ((self._audit_media_type(self._field(history, field)),
                                                 self._audit_media_type(self._field(row, field))),)):
                    had_conflict = True
                    continue
                src_path = str(self._field(row, 'src') or '')
                dest_path = str(self._transfer_target_path(row) or '')
                if library:
                    other = str(self._field(row, 'download_hash') or '').strip().lower()
                    if (not other or other == torrent.hash.lower()
                            or self._audit_media_type(self._field(row, 'type')) != self._field(history, 'type')
                            or movie and str(self._field(row, 'year')) != str(self._field(history, 'year'))
                            or not src_path.lower().endswith(self.MEDIA_EXTS)
                            or not dest_path.lower().endswith(self.MEDIA_EXTS)):
                        continue
                src_meta = self._audit_meta(src_path, audit)
                dest_meta = self._audit_meta(dest_path, audit)
                if movie:
                    if (src_meta.episode_list or src_meta.season_list
                            or dest_meta.episode_list or dest_meta.season_list
                            or library and (self._field(row, 'seasons') or self._field(row, 'episodes')
                                            or any(m.year and str(m.year) != str(self._field(history, 'year'))
                                                   for m in (src_meta, dest_meta)))):
                        had_conflict = True
                        continue
                else:
                    src_seasons = set(src_meta.season_list or ())
                    if not src_seasons and src_path:
                        parent = Path(src_path).parent
                        if parent.name and str(parent) not in ('/', '/media', '/media/downloads'):
                            src_seasons = set(self._audit_meta(parent.name, audit).season_list or ())
                        if not src_seasons and self._field(row, 'seasons'):
                            parsed = self._parse_number_spec(self._field(row, 'seasons'))
                            if len(parsed) == 1:
                                src_seasons = parsed
                    src_key = frozenset(src_seasons), frozenset(src_meta.episode_list or ())
                    dest_key = frozenset(dest_meta.season_list or ()), frozenset(dest_meta.episode_list or ())
                    if src_key != key or dest_key != key:
                        had_conflict = True
                        continue
                valid_candidates.append(row)
        if not valid_candidates:
            return 'identity_conflict' if had_conflict else missing
        for row in valid_candidates:
            if time.monotonic() >= deadline:
                return 'deadline'
            size = self._record_size(row)
            dest = self._field(row, 'dest') or self._transfer_target_path(row)
            if (self._field(row, 'status') in (True, 1) and self._field(row, 'mode') == 'move'
                    and 0 < self._record_ts(row) <= time.time()
                    and self._norm_receipt_path(dest) == self._norm_receipt_path(self._transfer_target_path(row))
                    and (not (library or self._enable_spool_guard) or self._receipt_state(row, size) == 'CONFIRMED')
                    and time.monotonic() < deadline and self._audit_target(dest, size)):
                if library:
                    audit['library'].append((self._history_order(row), self._audit_row_identity(row),
                                             self._field(row, 'src'), dest))
                return 'exact' if matching else 'cross_version'
        return 'upload_unconfirmed'

    def _audit_diskless_task(self, downloader, torrent, deadline, audit, progress):
        self._known_roots(torrent)
        status, files = self._get_torrent_files_state(downloader, torrent.hash)
        if time.monotonic() >= deadline:
            return None
        media = sorted((f for f in files if f.name.lower().endswith(self.MEDIA_EXTS)), key=lambda f: f.index)
        if status != 'READY' or not media:
            raise ValueError('文件清单不可用')
        present, _ = self._local_files(torrent, files, strict=True)
        identity = [self.DISKLESS_AUDIT_SCHEMA_VERSION, torrent.added_on,
                    list(self._session_paths(torrent)), self._shell_identity(files),
                    sorted(present), [f.index for f in media if not self._valid_file_evidence(f) or f.progress < 1]]
        if progress.get('identity') != identity:
            progress.clear()
            progress.update(identity=identity, index=0, counts={})
        start = progress['index']
        audit['stats']['resumed_files'] += start
        counts = Counter(progress['counts'])
        latest = None
        for position in range(start, len(media)):
            if time.monotonic() >= deadline:
                return None
            file = media[position]
            if not file.priority:
                result = 'unselected'
            elif not self._valid_file_evidence(file) or file.size <= 0 or file.progress < 1:
                result = 'incomplete'
            elif file.index in present:
                result = 'local_present'
            else:
                if latest is None:
                    history = self._get_download_history(torrent.hash)
                    if time.monotonic() >= deadline:
                        return None
                    latest, audit['conflicts'] = self._diskless_history(
                        torrent, files, self._field(history, 'tmdbid'), deadline)
                    audit['index'] = None
                if time.monotonic() >= deadline:
                    return None
                result = self._diskless_file_status(torrent, file, history, latest, deadline, audit)
                if result == 'deadline':
                    return None
            counts[result] += 1
            progress.update(index=position + 1, counts=counts)
        extra = len(present - {f.index for f in media})
        if extra:
            counts['local_present'] += extra
        return counts

    def _audit_diskless_completed(self, downloader, torrents):
        """只读统计。按会话和文件选择续扫，任何结果均不进入删除或恢复证据。"""
        deadline = min(self._round_deadline, time.monotonic() + self.DISKLESS_AUDIT_SECONDS)
        tasks = sorted((t for t in torrents if t.state.lower() in ('stoppedup', 'pausedup') and t.progress == 1),
                       key=lambda t: t.hash)
        name = self._current_downloader
        saved = self.get_data('diskless_audit_progress') or {}
        if not tasks:
            if saved.pop(name, None):
                self.save_data('diskless_audit_progress', saved)
            return
        table = self.get_data('diskless_audit') or {}
        prev_entry = table.get(name, {})
        cursor = prev_entry.get('cursor', 0) % len(tasks)
        raw_skips = prev_entry.get('deferred_skips', 0)
        deferred_skips = raw_skips if type(raw_skips) is int and raw_skips >= 0 else 0
        raw_last_hash = prev_entry.get('deferred_last_hash', '')
        deferred_last_hash = raw_last_hash if isinstance(raw_last_hash, str) else ''
        sessions = {t.hash: t.added_on for t in tasks}
        pending = {key: value for key, value in saved.get(name, {}).items()
                   if key in sessions and sessions[key] == value.get('added_on')}
        stats = Counter(checked=0, completed=0, deferred=0, resumed_files=0, parse_calls=0, unselected=0,
                        incomplete=0, exact_complete=0, cross_version_complete=0, identity_conflict=0,
                        missing_episode=0, missing_history=0, local_present=0, upload_unconfirmed=0, errors=0)
        audit = dict(stats=stats, meta={})
        counts = Counter()
        order = [(cursor + i) % len(tasks) for i in range(len(tasks))]
        # 连续两轮耗尽预算的超大包整体后置，先扫完常规任务再回来续扫；全部超时则清零轮转。
        normal = [i for i in order if pending.get(tasks[i].hash, {}).get('timeouts', 0) < 2]
        deferred_order = [i for i in order if pending.get(tasks[i].hash, {}).get('timeouts', 0) >= 2]
        deferred_canonical = [i for i in range(len(tasks)) if pending.get(tasks[i].hash, {}).get('timeouts', 0) >= 2]
        deferred_lead = None
        deferred_picked = 0
        if normal and deferred_canonical:
            if deferred_skips >= self.DISKLESS_DEFERRED_INTERVAL - 1:
                lead = next((i for i in deferred_canonical if tasks[i].hash > deferred_last_hash), deferred_canonical[0])
                deferred_lead = lead
                deferred_last_hash = tasks[lead].hash
                deferred_skips = 0
                deferred_picked = 1
                order = [lead] + normal + [i for i in deferred_order if i != lead]
            else:
                deferred_skips += 1
                deferred_picked = 0
                order = normal + deferred_order
        elif not deferred_canonical:
            deferred_skips = 0
            deferred_last_hash = ''
            order = normal + deferred_order
        else:
            for previous in pending.values():
                previous['timeouts'] = 0
            deferred_skips = 0
        for index in order[:self.MAX_DISKLESS_AUDITS]:
            if time.monotonic() >= deadline:
                break
            torrent = tasks[index]
            stats['checked'] += 1
            progress = pending.setdefault(torrent.hash, {})
            try:
                result = self._audit_diskless_task(downloader, torrent, deadline, audit, progress)
            except Exception as error:
                result = None
                stats['errors'] += 1
                logger.debug(f'无盘完成任务只读核验异常 {torrent.hash} ({type(error).__name__})')
            if result is None:
                stats['deferred'] += 1
                progress.update(added_on=torrent.added_on, timeouts=progress.get('timeouts', 0) + 1)
                continue
            pending.pop(torrent.hash, None)
            stats['completed'] += 1
            if index != deferred_lead:
                cursor = (index + 1) % len(tasks)
            counts.update(result)
            if result.keys() == {'exact'}:
                stats['exact_complete'] += 1
            elif result.keys() <= {'exact', 'cross_version'}:
                stats['cross_version_complete'] += 1
            else:
                stats.update(result.keys() - {'exact', 'cross_version'})
        if pending or name in saved:
            saved[name] = pending
            self.save_data('diskless_audit_progress', saved)
        table[name] = dict(stats, cursor=cursor, files=dict(counts), ts=time.time(), total=len(tasks),
                           timed_out=time.monotonic() >= deadline, deferred_skips=deferred_skips,
                           deferred_last_hash=deferred_last_hash, deferred_picked=deferred_picked,
                           deferred_pending=len(deferred_canonical))
        self.save_data('diskless_audit', table)
        self._set_metric('admission', 'diskless_audit', table[name])
        logger.info('【无盘完成任务核验】' + json.dumps(table[name], ensure_ascii=False))

    def _completed_stamp(self, torrent, files):
        if (torrent.state.lower() not in ('stoppedup', 'pausedup') or torrent.progress < 1
                or not torrent.added_on or not self._paths_known):
            return None
        identity = (torrent.state, torrent.progress, torrent.added_on, torrent.name,
                    self._file_identity(files), [file.progress for file in files])
        return hashlib.sha256(repr(identity).encode()).hexdigest()

    def _deferred_completed(self, torrent, files):
        entry = self._schedule_entries('file_upload_guard').get(torrent.hash, {})
        if (entry.get('recheck_backoff_until', 0) <= time.time() or not entry.get('recheck_stamp')
                or entry['recheck_stamp'] != self._completed_stamp(torrent, files)):
            return False
        try:
            if self._local_files(torrent, files)[0]:
                return False
        except OSError:
            return False
        self._completed_diagnostic(torrent, 'missing_transfer_history')
        self._completed_diagnostic(torrent, 'missing_history_backoff', 'admission')
        self._completed_diagnostic(torrent, 'completed_guard_blocked')
        self._protected_hashes.add(torrent.hash)
        if str(getattr(torrent, 'state', '') or '').lower() in ('stoppedup', 'pausedup') and getattr(torrent, 'progress', 0) == 1:
            self._completed_guard_protected.add(torrent.hash)
        return True

    def _upload_blocked(self, downloader_obj, torrent, refresh=False, files=None, records=None, *, read_only=False):
        torrent_hash = torrent.hash
        if read_only:
            refresh = True
            self._evidence_cache.pop(torrent_hash, None)
        if torrent_hash in self._protected_hashes:
            return True
        if not refresh and torrent_hash in self._evidence_cache:
            return self._evidence_cache[torrent_hash]['blocked']
        if files is None:
            files = self._get_torrent_files(downloader_obj, torrent_hash, force_refresh=refresh)
        if not files:
            if read_only:
                return True
            entry = self._schedule_entries('file_upload_guard').get(torrent_hash, {})
            if entry.get('added_on') == torrent.added_on and entry.pop('clean_transfer_identity', None):
                self._guard_dirty = True
                if not (self._batch_guards or self._quick_mode):
                    self._flush_guards()
            self._completed_diagnostic(torrent, 'completed_guard_blocked')
            self._protected_hashes.add(torrent_hash)
            return True
        if not refresh and records is None and self._deferred_completed(torrent, files):
            return True
        table = ((self.get_data('file_upload_guard') or {}).get(self._current_downloader, {})
                 if read_only else self._schedule_entries('file_upload_guard'))
        entry = dict(table.get(torrent_hash, {}))
        if entry.get('added_on') != getattr(torrent, 'added_on', 0):
            self._clear_guard_pause(entry)
            entry.pop('confirmed_files', None)
            rebuilt = (self.get_data('partfile_rebuilt') or {}).get(torrent_hash)
            if not isinstance(rebuilt, dict) or rebuilt.get('added_on') != getattr(torrent, 'added_on', 0):
                entry = {}
        legacy = (self.get_data('moved_files_handled') or {}).get(torrent_hash, [])
        skipped = set(entry.get('skipped', legacy.get('moved', []) if isinstance(legacy, dict) else legacy))
        wanted = {file.index for file in files if file.priority != 0}
        selected = set(entry.setdefault('initial_selected', sorted(wanted | skipped))) | skipped | wanted
        previous = entry.get('states', {})
        unresolved = set(entry.get('unresolved', []))
        reasons = dict(entry.get('unresolved_reasons', {}))
        prior_moved = dict(entry.get('prior_moved', {}))
        confirmed = dict(entry.get('confirmed_files', {}))
        receipt_errors = []
        missing_history = False
        states, missing, moved, partial, present = {}, set(), set(), set(), set()
        diskless, exact, live_cache = {}, set(), set()
        library = set()
        media = {file.index for file in files if file.index in selected and file.name.lower().endswith(self.MEDIA_EXTS)}
        blocked = backlog = side_blocked = history_unavailable = False
        try:
            present, partial = self._local_files(torrent, files)
            missing = selected - present
            try:
                if records is None:
                    records = self._get_transfer_records(torrent, files, include_old=True, force_refresh=refresh)
            except Exception as error:
                logger.warning(f'整理历史不可用，禁止清理 {torrent.name}: {error}')
                records = []
                side_blocked = backlog = history_unavailable = True
                blocked = bool(missing & media)
                if blocked:
                    logger.warning(f'缺少整理历史，推迟核验 {torrent.name}')
            indexed, prior = {}, {}
            cutoff = self._transfer_cutoff(torrent)
            oldest = time.time() - self.RECENT_LIBRARY_DEDUPE_SECONDS
            for row in records:
                path = str(self._field(row, 'src') or '').replace('\\', '/')
                stamp = self._record_ts(row)
                if not stamp or stamp >= cutoff:
                    indexed.setdefault(path, []).append(row)
                elif stamp >= oldest:
                    prior.setdefault(path, []).append(row)
            named = {path for file in files for path in self._source_paths(torrent, file.name)}
            directories = [str(Path(root) / top) + '/' for root in self._source_roots(torrent)
                           for top in self._file_tops(files)]
            for path, history in indexed.items():
                if path in named or not any(path.startswith(directory) for directory in directories):
                    continue
                latest = history[0]
                if (self._field(latest, 'status') not in (True, 1)
                        or self._enable_spool_guard and self._receipt_state(latest, self._record_size(latest)) != 'CONFIRMED'):
                    side_blocked = True
            completed_full = float(getattr(torrent, 'progress', 0)) >= 1
            completion_hint = self._first_int_attr(torrent, ['completion_on']) > 0
            boundary_neighbors = (
                wanted | skipped
                | {int(k) for k in confirmed if str(k).isdigit()}
                | {int(k) for k in prior_moved if str(k).isdigit()}
                | {int(k) for k, st in previous.items() if st == 'CONFIRMED' and str(k).isdigit()}
            )
            automatic = None
            for file in files:
                index = file.index
                exists = index in present
                sources = self._source_paths(torrent, file.name)
                matching = [row for path in sources for row in indexed.get(path, [])]
                details = {}
                evidence = self._classify_transfer_evidence(torrent, file, matching, exists, details,
                                                            downloader=downloader_obj, diskless=diskless)
                saved = confirmed.get(str(index), {})
                latest = max(matching, key=self._history_order) if matching else None
                saved_target = saved.get('target_path') or saved.get('dest')
                if (index in media and not exists and not history_unavailable and torrent.added_on
                        and (matching or str(index) not in prior_moved)
                        and saved.get('src') in sources and saved_target and saved.get('size') == file.size > 0
                        and self._timestamp(saved.get('uploaded_at')) > 0):
                    if not matching:
                        if self._enable_spool_guard:
                            probe_details = {}
                            saved_row = dict(account_id=saved.get('account_id') or self._spool_account_id,
                                             target_path=saved_target, date=saved.get('uploaded_at'))
                            recheck_state = self._receipt_state(saved_row, file.size, probe_details)
                            cached_dest = saved.get('dest') or saved_target
                            if (recheck_state == 'CONFIRMED' and self._timestamp(saved['uploaded_at']) >= cutoff
                                    and self._norm_receipt_path(cached_dest) == self._norm_receipt_path(saved_target)
                                    and self._same_size_target(cached_dest, file.size)
                                    and not any(self._field(row, 'status') not in (True, 1)
                                                and self._record_ts(row) >= self._timestamp(saved['uploaded_at'])
                                                for path in sources for row in prior.get(path, []))):
                                library.add(index)
                                live_cache.add(index)
                            if recheck_state == 'CONFIRMED' or probe_details.get('receipt_missing'):
                                evidence = 'CONFIRMED'
                            else:
                                if probe_details.get('receipt_error'):
                                    details['receipt_error'] = True
                                confirmed.pop(str(index), None)
                        else:
                            evidence = 'CONFIRMED'
                    elif (details.get('receipt_missing') and self._record_ts(latest) <= self._timestamp(saved['uploaded_at'])
                          and self._norm_receipt_path(self._transfer_target_path(latest)) == self._norm_receipt_path(saved_target)):
                        evidence = 'CONFIRMED'
                if index in media and not exists and not matching and evidence != 'CONFIRMED':
                    older = [row for path in sources for row in prior.get(path, [])]
                    if older:
                        details = {}
                        if automatic is None:
                            automatic = self._automatic_media(torrent)
                        evidence = self._classify_prior_library_evidence(torrent, file, older, details, automatic)
                        if evidence == 'CONFIRMED':
                            prior_moved[str(index)] = details
                            library.add(index)
                elif not history_unavailable:
                    prior_moved.pop(str(index), None)
                if completed_full and index in media and not exists:
                    if not matching and evidence == 'UNKNOWN':
                        missing_history = True
                        self._completed_diagnostic(torrent, 'missing_transfer_history')
                    if evidence == 'UPLOAD_PENDING':
                        self._completed_diagnostic(torrent, 'receipt_pending')
                states[str(index)] = 'LOCAL_PRESENT' if exists and evidence == 'CONFIRMED' else evidence
                if details.get('receipt_error'):
                    receipt_errors.append(index)
                    if torrent.state.lower() == 'error':
                        states[str(index)] = 'UPLOAD_PENDING'
                if evidence in ('TRANSFER_FAILED', 'UPLOAD_PENDING') or (exists and evidence == 'UNKNOWN'):
                    backlog = True
                if index in media:
                    if exists or evidence == 'TRANSFER_FAILED' or details.get('receipt_error'):
                        confirmed.pop(str(index), None)
                    elif matching and evidence == 'CONFIRMED' and details.get('uploaded_at'):
                        dest_info = self._item_info(latest, 'dest_fileitem')
                        target_path = self._transfer_target_path(latest)
                        details.update(src=self._field(latest, 'src'), size=file.size,
                                       dest=self._field(latest, 'dest') or self._field(dest_info, 'path') or target_path,
                                       target_path=target_path,
                                       account_id=self._field(latest, 'account_id') or self._field(dest_info, 'account_id') or self._spool_account_id)
                        confirmed[str(index)] = details
                    if exists:
                        unresolved.discard(index)
                        reasons.pop(str(index), None)
                        continue
                    if evidence == 'CONFIRMED':
                        if matching:
                            dest = self._field(latest, 'dest') or self._field(self._item_info(latest, 'dest_fileitem'), 'path') or ''
                            owner_hash = self._move_owner(latest) or str(self._field(latest, 'hash') or '').lower()
                            owners_clear = owner_hash == torrent_hash.lower() or not any(
                                t.hash.lower() == owner_hash and not diskless.get(t.hash) for t in self._ownership_torrents)
                            if (self._same_size_target(dest, file.size)
                                    and self._record_size(latest) == file.size
                                    and self._field(latest, 'status') in (True, 1)
                                    and self._field(latest, 'mode') == 'move'
                                    and str(self._field(latest, 'src') or '').replace('\\', '/') in sources
                                    and cutoff <= self._record_ts(latest) <= time.time()
                                    and self._norm_receipt_path(dest) == self._norm_receipt_path(self._transfer_target_path(latest))
                                    and (not self._enable_spool_guard or details.get('uploaded_at'))):
                                library.add(index)
                                if owner_hash and owners_clear:
                                    exact.add(index)
                        moved.add(index)
                        unresolved.discard(index)
                        reasons.pop(str(index), None)
                        continue
                    key = str(index)
                    reason = reasons.get(key)
                    boundary_overlap = (
                        file.priority == 0 and not completed_full and not history_unavailable
                        and index not in skipped and index not in partial
                        and str(getattr(torrent, 'state', '')).lower() != 'missingfiles'
                        and not matching and key not in prior_moved and evidence == 'UNKNOWN'
                        and reason in (None, 'progress')
                        and previous.get(key) not in ('LOCAL_PRESENT', 'CONFIRMED', 'TRANSFER_FAILED', 'UPLOAD_PENDING')
                        and self._valid_file_evidence(file) and file.size > 0
                        and 0 < file.progress < self.PIECE_BOUNDARY_OVERLAP_MAX_RATIO
                        and file.size * file.progress <= self.PIECE_BOUNDARY_OVERLAP_MAX_BYTES
                        and ((index - 1) in boundary_neighbors or (index + 1) in boundary_neighbors)
                    )
                    if previous.get(key) == 'LOCAL_PRESENT' or reason == 'local_vanished':
                        reason = 'local_vanished'
                    elif boundary_overlap:
                        reason = None
                        unresolved.discard(index)
                        reasons.pop(key, None)
                    elif file.progress > 0 or completed_full:
                        reason = 'progress'
                    elif index in skipped:
                        reason = 'skipped'
                    elif str(getattr(torrent, 'state', '')).lower() == 'missingfiles':
                        reason = 'missingfiles'
                    elif (matching or key in prior_moved or evidence != 'UNKNOWN'
                          or previous.get(key) in ('CONFIRMED', 'TRANSFER_FAILED', 'UPLOAD_PENDING')):
                        reason = 'transfer_evidence'
                    elif index in unresolved and not reason:
                        # 旧版把部分完成的整包时间戳误当成每一集都下载过。
                        if completion_hint and not completed_full and file.progress == 0 and not history_unavailable:
                            unresolved.discard(index)
                        elif not history_unavailable:
                            reason = 'legacy'
                        else:
                            blocked = True
                    if reason:
                        reasons[key] = reason
                        unresolved.add(index)
                        blocked = True
                elif (evidence in ('TRANSFER_FAILED', 'UPLOAD_PENDING')
                      or (file.name.lower().endswith(self.SUB_EXTS) and evidence != 'CONFIRMED' and (exists or completed_full or completion_hint or file.progress))
                      or (exists and not file.name.lower().endswith(self.SIDE_EXTS + self.SUB_EXTS))
                      or (evidence == 'UNKNOWN' and matching)):
                    side_blocked = True
            if (present or any(state == 'LOCAL_PRESENT' for state in previous.values())
                    or any(f.progress > 0 for f in files)
                    or any(self._first_int_attr(torrent, [f]) > 0 for f in ('downloaded', 'completed'))):
                entry['had_local_payload'] = True
            clean = (not history_unavailable and not backlog and not side_blocked and not receipt_errors
                     and not entry.get('had_local_payload') and not entry.get('local_vanished')
                     and not skipped and not prior_moved and not confirmed
                     and not partial and not present and not moved and self._zero_activity(torrent)
                     and self._unfinished_pause(torrent) and media and unresolved and unresolved <= media
                     and not any(path in indexed or path in prior for path in named)
                     and all(self._valid_file_evidence(f) and f.progress == 0 for f in files)
                     and all(reasons.get(str(i)) == 'transfer_evidence' for i in unresolved)
                     and not set(previous.values()) & {'LOCAL_PRESENT', 'UPLOAD_PENDING', 'TRANSFER_FAILED'}
                     and selected <= {f.index for f in files})
            if clean and not read_only:
                identity = self._shell_identity(files)
                if entry.get('clean_transfer_identity') == identity and torrent_hash not in self._clean_evidence_seen:
                    unresolved.clear()
                    reasons.clear()
                    blocked = False
                    entry.pop('clean_transfer_identity', None)
                else:
                    entry['clean_transfer_identity'] = identity
                self._clean_evidence_seen.add(torrent_hash)
            else:
                entry.pop('clean_transfer_identity', None)
            if selected - {file.index for file in files}:
                blocked = True
        except Exception as error:
            entry.pop('clean_transfer_identity', None)
            logger.warning(f'逐文件核验失败，保留 {torrent.name}: {error}')
            blocked = backlog = side_blocked = True
            states = previous
        self._evidence_cache[torrent_hash] = dict(blocked=blocked, moved=moved, media=media, missing=missing, library=library,
                                                 exact=exact, live_cache=live_cache,
                                                 partial=partial, backlog=backlog, side_blocked=side_blocked)
        if read_only:
            self._evidence_cache[torrent_hash].update(receipt_errors=receipt_errors, skipped=skipped, unresolved=unresolved)
            return bool(blocked or receipt_errors or skipped or unresolved)
        stamp = (self._completed_stamp(torrent, files) if blocked and missing_history and not side_blocked
                 and not present and not backlog and not receipt_errors else None)
        if stamp:
            count = entry.get('recheck_count', 0) if entry.get('recheck_stamp') == stamp else 0
            entry.update(recheck_count=min(count + 1, 3), recheck_stamp=stamp,
                         recheck_backoff_until=time.time() + (900, 3600, 21600)[min(count, 2)])
        else:
            for field in ('recheck_stamp', 'recheck_count', 'recheck_backoff_until'):
                entry.pop(field, None)
        entry.update(confirmed_files=confirmed, side_blocked=side_blocked, receipt_errors=receipt_errors,
                     added_on=getattr(torrent, 'added_on', 0), states=states, skipped=sorted(skipped),
                     unresolved=sorted(unresolved), unresolved_reasons=reasons, prior_moved=prior_moved)
        if not self._pending_only(entry):
            entry.pop('pending_since', None)
        if side_blocked:
            self._completed_diagnostic(torrent, 'sidecar_blocked')
        notify = False
        if blocked:
            paused_now = False
            self._completed_diagnostic(torrent, 'completed_guard_blocked')
            self._protected_hashes.add(torrent_hash)
            if (str(getattr(torrent, 'state', '') or '').lower() in ('stoppedup', 'pausedup')
                    and getattr(torrent, 'progress', 0) == 1
                    and not side_blocked and not backlog and not receipt_errors):
                self._completed_guard_protected.add(torrent_hash)
            if not self._quick_mode and not self._is_paused_state(torrent):
                self._clear_guard_pause(entry)
                try:
                    before = self._session(downloader_obj.qbc, torrent_hash)
                    if (before and before.added_on == entry['added_on'] and not self._is_paused_state(before)
                            and downloader_obj.stop_torrents(ids=[torrent_hash])):
                        entry.update(guard_pause_pending=True, guard_paused_at=time.time(),
                                     guard_pause_added_on=before.added_on, guard_pause_previous_state=before.state)
                        current = self._wait_for_pause(downloader_obj.qbc, before, self._round_deadline, upload=True)
                        if (current and self._is_paused_state(current) and entry['added_on']
                                and current.added_on == entry['added_on']):
                            entry.pop('guard_pause_pending', None)
                            entry.update(guard_paused=True, guard_paused_at=time.time(),
                                         guard_pause_added_on=current.added_on, guard_pause_previous_state=before.state)
                            self._record_confirmed_pauses({torrent_hash: current.added_on}, time.time())
                            paused_now = True
                        elif current and current.added_on != entry['added_on']:
                            self._clear_guard_pause(entry)
                except Exception as error:
                    logger.warning(f'保护性暂停失败 {torrent.name}: {error}')
            if (self._pending_only(entry) and time.time() - entry.setdefault('pending_since', time.time())
                    < self.UPLOAD_PENDING_ALERT_GRACE_SECONDS):
                logger.info(f'上传确认中，暂缓下载 {torrent.name}')
                entry.pop('alerted', None)
            elif not entry.get('alerted'):
                action = '已暂停并禁止重下' if paused_now else (
                    '保持暂停并禁止重下' if self._is_paused_state(torrent) else '禁止重下，暂停尚未确认')
                logger.warning(f'上传证据未闭合，{action} {torrent.name}')
                notify = True
                entry['alerted'] = True
        else:
            entry.pop('alerted', None)
        if table.get(torrent_hash) != entry:
            critical = any(table.get(torrent_hash, {}).get(field, []) != entry.get(field, [])
                           for field in ('guard_paused', 'guard_pause_pending', 'skipped', 'guard_pause_added_on'))
            table[torrent_hash] = entry
            self._guard_dirty = True
            if critical:
                self._save_guard_ownership(torrent_hash)
            elif not (self._batch_guards or self._quick_mode):
                self._flush_guards()
        if notify:
            self._send('error', '上传证据未闭合，已保护下载任务', self._name(torrent.name))
        if media and moved >= media and not blocked and self._unfinished_pause(torrent):
            self._evidence_cache[torrent_hash]['moved_identity'] = self._recheck_identity(torrent, files)
        return blocked

    def _wait_for_pause(self, qbc, torrent, deadline=math.inf, *, upload=False):
        if time.monotonic() >= deadline:
            return None
        current = self._session(qbc, torrent.hash)
        delays = self.UPLOAD_GUARD_PAUSE_CONFIRM_DELAYS if upload else self.GUARD_PAUSE_CONFIRM_DELAYS
        for delay in delays:
            if (not current or current.added_on != torrent.added_on or self._is_paused_state(current)
                    or time.monotonic() + delay >= deadline or upload and delay > self._upload_pause_budget):
                break
            if upload:
                self._upload_pause_budget -= delay
            time.sleep(delay)
            if time.monotonic() >= deadline:
                return None
            current = self._session(qbc, torrent.hash)
        return current if time.monotonic() < deadline else None

    def _wait_for_pauses(self, qbc, targets, deadline=math.inf):
        confirmed = {}
        reasons = {}
        remaining = dict(targets)
        if not remaining:
            return confirmed, reasons

        def mark_deadline():
            for h in list(remaining):
                if reasons.get(h) in (None, 'pause_state_delayed'):
                    reasons[h] = 'pause_deadline'
            remaining.clear()

        def poll():
            for h, torrent in list(remaining.items()):
                if time.monotonic() >= deadline:
                    mark_deadline()
                    return False
                try:
                    live = self._session(qbc, h)
                except Exception:
                    reasons[h] = 'pause_query_error'
                    continue
                if live is None:
                    reasons[h] = 'pause_session_missing'
                    remaining.pop(h, None)
                elif live.added_on != torrent.added_on:
                    reasons[h] = 'pause_session_changed'
                    remaining.pop(h, None)
                elif getattr(live, 'progress', 0) >= 1:
                    reasons[h] = 'pause_completed'
                    remaining.pop(h, None)
                elif self._unfinished_pause(live):
                    confirmed[h] = live
                    reasons.pop(h, None)
                    remaining.pop(h, None)
                else:
                    reasons[h] = 'pause_state_delayed'
            return True

        if time.monotonic() >= deadline:
            mark_deadline()
            return confirmed, reasons
        if not poll():
            return confirmed, reasons
        for delay in self.THRESHOLD_PAUSE_CONFIRM_DELAYS:
            if not remaining:
                break
            if time.monotonic() + delay >= deadline:
                mark_deadline()
                break
            time.sleep(delay)
            if time.monotonic() >= deadline:
                mark_deadline()
                break
            if not poll():
                break
        return confirmed, reasons

    @staticmethod
    def _clear_guard_pause(entry):
        for key in ('guard_paused', 'guard_pause_pending', 'guard_paused_at', 'guard_pause_added_on', 'guard_pause_previous_state'):
            entry.pop(key, None)

    def _recheck_upload_guard_paused(self, downloader_obj, torrents):
        entries = self._schedule_entries('file_upload_guard')
        pending = self._pending_hashes()
        now = time.time()
        for torrent in torrents:
            key = torrent.hash
            entry = entries.get(key, {})
            pending_pause = (entry.get('guard_pause_pending') is True
                             and now - float(entry.get('guard_paused_at') or 0) <= self.GUARD_PAUSE_PENDING_TTL)
            if ((entry.get('guard_paused') is not True and not pending_pause) or key in pending
                    or entry.get('guard_pause_added_on') != getattr(torrent, 'added_on', None)):
                continue
            if torrent.state.lower().startswith('checking') or torrent.state.lower() == 'allocating':
                self._protected_hashes.add(key)
                continue
            try:
                if torrent.state.lower() in ('stoppeddl', 'pauseddl') and torrent.progress < 1:
                    self._confirm_escaped_pause(torrent)
                    if pending_pause:
                        self._record_confirmed_pauses({key: torrent.added_on}, now)
                    if self._upload_blocked(downloader_obj, torrent, refresh=True):
                        if pending_pause:
                            latest = entries.get(key, {})
                            if latest.get('guard_pause_added_on') == torrent.added_on:
                                latest.pop('guard_pause_pending', None)
                                latest['guard_paused'] = True
                                self._save_guard_ownership(key)
                        self._protected_hashes.add(key)
                        continue
                    guard = self._evidence_cache[key]
                    if guard['media'] and guard['moved'] >= guard['media']:
                        self._queue_moved_shell(torrent, 'guard')
                    else:
                        self._recovering_hashes.add(key)
                        if guard['moved'] and not self._skip_moved_files_verified(downloader_obj, torrent, guard['moved'], fresh=True):
                            continue
                        if self._enable_download_threshold:
                            paused = set(self._threshold_paused_hashes() or ())
                            self._save_threshold_paused(paused | {key}, torrents)
                            owners = self.get_data('threshold_paused_owners') or {}
                            if (owners.get(self._current_downloader, {}).get(key) != torrent.added_on
                                    or key not in self._threshold_paused_hashes()):
                                raise RuntimeError('阈值暂停归属未保存')
                        elif not self._start_guarded(downloader_obj, torrent):
                            self._protected_hashes.add(key)
                            continue
                # 重新取出刚核验的状态。用户已自行启动时也要释放旧归属。
                latest = entries.get(key, {})
                if latest.get('guard_pause_added_on') == torrent.added_on:
                    self._clear_guard_pause(latest)
                    self._save_guard_ownership(key)
            except Exception as error:
                self._protected_hashes.add(key)
                logger.warning(f'上传保护复核失败 {torrent.name}: {error}')

    def _remember_skipped(self, torrent_hash, indexes):
        entry = self._schedule_entries('file_upload_guard')[torrent_hash]
        skipped = sorted(set(entry['skipped']) | set(indexes))
        if skipped != entry['skipped']:
            entry['skipped'] = skipped
            self._save_guard_ownership(torrent_hash)

    RECENT_LIBRARY_DEDUPE_SECONDS = 14 * 24 * 3600

    def _clean_already_in_library_new_torrents(self, downloader_obj, torrents) -> int:
        removed = 0
        for torrent in torrents:
            if time.monotonic() >= self._cleanup_deadline:
                break
            if (getattr(torrent, 'progress', 0) >= 0.01 or self._get_exclude_reason(torrent)
                    or self._is_paused_state(torrent) or self._upload_blocked(downloader_obj, torrent)):
                continue
            guard = self._evidence_cache[torrent.hash]
            if (guard['media'] and guard['library'] == guard['media'] and not guard['backlog']
                    and not guard['partial'] and not guard['side_blocked'] and self._automatic_media(torrent)
                    and self._delete_torrent(downloader_obj, torrent, torrents, '【前置防重】', record_only=True,
                                             deadline=self._cleanup_deadline)):
                removed += 1
        return removed

    @classmethod
    def _shell_identity(cls, files):
        # 用 JSON 可稳定往返的清单指纹，防止读回后整数键和元组改变类型。
        return hashlib.sha256(repr(sorted(cls._file_identity(files).items())).encode()).hexdigest()

    def _queue_moved_shell(self, torrent, origin):
        key = torrent.hash
        files = self._files_cache.get(key, ('UNKNOWN', []))[1]
        if not files or not torrent.added_on:
            raise ValueError('缺少移走残壳的会话或文件清单')
        pending = self._schedule_entries('moved_shells_pending')
        previous = pending.get(key)
        now = time.time()
        entry = dict(added_on=torrent.added_on, origin=origin, first_seen=now, next_review=now,
                     file_identity=self._shell_identity(files))
        if previous and previous.get('added_on') == torrent.added_on:
            if previous.get('file_identity') != entry['file_identity']:
                raise ValueError('移走残壳的清单已改变')
            entry.update(previous)
            if origin == 'guard':
                entry['origin'] = origin
        pending[key] = entry
        try:
            self._save_schedule_entries('moved_shells_pending')
            saved = (self.get_data('moved_shells_pending') or {}).get(self._current_downloader, {}).get(key)
            if saved != entry:
                raise RuntimeError('移走残壳归属无法回读')
        except Exception:
            if previous is None:
                pending.pop(key, None)
            else:
                pending[key] = previous
            raise

    def _review_moved_shells(self, downloader_obj, torrents):
        if self._quick_mode or not self._enable_moved_clean:
            return 0
        pending = self._schedule_entries('moved_shells_pending')
        now = time.time()
        due = []
        for t in torrents:
            entry = pending.get(t.hash)
            if not entry or entry.get('added_on') != t.added_on or not self._unfinished_pause(t):
                continue
            if entry.get('next_review', 0) <= now and t.hash not in self._reviewed_shells:
                due.append((entry.get('next_review', 0), t.hash, t))
        for _, key, torrent in sorted(due, key=lambda item: item[:2]):
            if len(self._reviewed_shells) >= self.MAX_MOVED_SHELL_REVIEWS or time.monotonic() >= self._round_deadline:
                break
            self._reviewed_shells.add(key)
            entry = pending[key]
            entry['next_review'] = now + 600
            if (key in self._pending_hashes() | self._protected_hashes or self._get_exclude_reason(torrent)
                    or self._read_upload_guards().get(key, {}).get('guard_paused')):
                continue
            try:
                files = self._get_torrent_files(downloader_obj, key, force_refresh=True)
                if not files or entry['file_identity'] != self._shell_identity(files):
                    continue
                if self._upload_blocked(downloader_obj, torrent, refresh=True, files=files):
                    continue
                guard = self._evidence_cache[key]
                if not guard['media'] or (guard['media'] - guard['moved']):
                    if guard['backlog'] or guard['side_blocked']:
                        continue
                    if entry['origin'] == 'guard':
                        # 本地有效载荷重新出现，先交回上传保护，再由下轮决定是否恢复。
                        saved = self._schedule_entries('file_upload_guard')[key]
                        saved.update(guard_paused=True, guard_pause_added_on=torrent.added_on, guard_paused_at=now)
                        self._save_guard_ownership(key)
                    del pending[key]
                    continue
                self._moved_shells[key] = torrent
            except Exception as error:
                logger.warning(f'移走残壳复核失败 {key} ({type(error).__name__})')
        if due:
            self._save_schedule_entries('moved_shells_pending')
        return self._clean_moved_shells(downloader_obj) if self._moved_shells else 0

    def _all_moved_before_selection(self, torrent):
        """只复用本轮同一会话和文件清单的移走证据，清理时仍须独立核验。"""
        key = torrent.hash
        evidence = self._evidence_cache.get(key, {})
        media = evidence.get('media')
        if (not media or not media <= evidence.get('moved', set()) or not media <= evidence.get('missing', set())
                or evidence.get('blocked') or evidence.get('backlog') or evidence.get('side_blocked')
                or evidence.get('partial') or not self._unfinished_pause(torrent)):
            return False
        status, files = self._files_cache.get(key, (None, []))
        guard = self._schedule_entries('file_upload_guard').get(key, {})
        if (status != 'READY' or not files or not self._valid_epoch(torrent.added_on)
                or guard.get('added_on') != torrent.added_on or guard.get('receipt_errors')
                or guard.get('unresolved') or guard.get('side_blocked')
                or guard.get('guard_paused') or guard.get('guard_pause_pending')
                or any(guard.get('states', {}).get(str(i)) != 'CONFIRMED' for i in media)
                or not all(self._valid_file_evidence(f) for f in files)
                or evidence.get('moved_identity') != self._recheck_identity(torrent, files)):
            return False
        try:
            # 仅检查本任务的文件，其他任务的同目录文件由删壳前的 _only_sidecars 拦截。
            present, _ = self._local_files(torrent, files)
            return not (present & evidence['missing'])
        except OSError:
            return False

    def _verified_moved_shell(self, torrent, files):
        if self._zero_activity(torrent):
            return self._unstarted_moved_shell(torrent, files)
        pending = self._schedule_entries('moved_shells_pending').get(torrent.hash)
        if not pending or pending.get('origin') != 'guard' or not self._shell_evidence_valid(torrent, files):
            return False
        guard = self._evidence_cache[torrent.hash]
        entry = self._read_upload_guards()[torrent.hash]
        return (not entry.get('guard_paused')
                and any(self._valid_counter(getattr(torrent, f, None)) and getattr(torrent, f) > 0
                        for f in ('time_active', 'progress', 'downloaded', 'completed'))
                and all(f.priority or f.index in entry.get('skipped', []) for f in files if f.index in guard['media'])
                and guard['media'] <= guard['exact'] | guard['live_cache'])

    def _shell_evidence_valid(self, torrent, files):
        guard = self._evidence_cache.get(torrent.hash)
        media = {f.index for f in files if f.name.lower().endswith(self.MEDIA_EXTS)}
        entry = self._read_upload_guards().get(torrent.hash, {})
        pending = self._schedule_entries('moved_shells_pending').get(torrent.hash)
        if (not guard or not media or not guard['library'] == guard['moved'] == guard['media'] == media
                or any(guard[k] for k in ('blocked', 'partial', 'side_blocked', 'backlog'))
                or entry.get('added_on') != torrent.added_on or entry.get('guard_pause_pending')
                or entry.get('receipt_errors') or entry.get('unresolved') or not self._unfinished_pause(torrent)
                or not all(self._valid_file_evidence(f) for f in files)
                or self._get_exclude_reason(torrent) or torrent.hash in self._pending_hashes() | self._protected_hashes
                or not self._only_sidecars(torrent, files)):
            return False
        if pending and (pending.get('added_on') != torrent.added_on
                        or pending.get('file_identity') != self._shell_identity(files)):
            return False
        return True

    def _unstarted_moved_shell(self, torrent, files):
        if not self._is_add_stopped_new(torrent) or not self._shell_evidence_valid(torrent, files):
            return False
        guard = self._evidence_cache[torrent.hash]
        entry = self._read_upload_guards()[torrent.hash]
        media = guard['media']
        if (entry.get('skipped') or entry.get('guard_paused')
                or getattr(torrent, 'dlspeed', 0) or getattr(torrent, 'upspeed', 0)
                or not all(f.priority and f.progress == 0 for f in files if f.index in media)):
            return False
        history = self._get_download_history(torrent.hash)
        if self._field(history, 'download_hash') != torrent.hash or not self._automatic_source(history):
            return False
        if media == guard['exact'] and not entry.get('prior_moved'):
            return True
        prior = {int(index) for index in entry.get('prior_moved', {}) if str(index).isdigit()}
        return media <= guard['exact'] | guard['live_cache'] | prior and self._automatic_media(torrent)

    def _clean_moved_shells(self, downloader_obj):
        removed = 0
        for torrent in list(self._moved_shells.values()):
            if time.monotonic() >= self._round_deadline:
                break
            key = torrent.hash
            files = self._get_torrent_files(downloader_obj, key)
            if (self._enable_moved_clean and self._verified_moved_shell(torrent, files)
                    and self._delete_torrent(downloader_obj, torrent, self._ownership_torrents,
                                             '【已移走在库壳】', require_unstarted_moved=True,
                                             deadline=self._round_deadline)):
                removed += 1
                self._events['moved'].append(f'• {self._name(torrent.name)} 全部在库，已移除下载记录')
            elif self._backoff_entries().get(key, {}).get('added_on', torrent.added_on) == torrent.added_on:
                self._defer_new(torrent, 'all_moved')
        self._moved_shells.clear()
        return removed

    @classmethod
    def _file_identity(cls, files):
        return {cls._file_index(f, i): (f.name, f.size, f.priority != 0) for i, f in enumerate(files)}

    def _skip_moved_files_verified(self, downloader_obj, torrent, moved_indexes, *, fresh=False, deadline=math.inf):
        self._last_skip_reason = None

        def expired():
            if time.monotonic() >= deadline:
                self._last_skip_reason = 'deadline'
                return True
            return False

        key = torrent.hash
        try:
            if expired():
                return False
            original = self._file_identity(self._get_torrent_files(downloader_obj, key))
            if expired():
                return False
            files = self._get_torrent_files(downloader_obj, key, force_refresh=True)
            if expired():
                return False
            if not set(moved_indexes) <= original.keys() or self._file_identity(files) != original:
                raise ValueError('文件身份或选择已变化')
            to_skip = sorted(f.index for f in files if f.index in moved_indexes and f.priority)
            if to_skip:
                if not fresh and (self._upload_blocked(downloader_obj, torrent, refresh=True, files=files)
                                  or moved_indexes != self._evidence_cache[key]['moved']):
                    raise ValueError('整理证据已变化')
                if expired():
                    return False
                live = self._session(downloader_obj.qbc, key)
                if expired():
                    return False
                if (not live or not live.added_on or live.added_on != getattr(torrent, 'added_on', None)
                        or self._session_paths(live) != self._session_paths(torrent) or live.name != torrent.name
                        or self._quick_mode and not self._unfinished_pause(live)
                        or self._file_identity(self._get_torrent_files(downloader_obj, key, force_refresh=True)) != original):
                    raise ValueError('跳过前会话或文件选择已变化')
                if expired():
                    return False
                self._invalidate_transfer_records(key)
                if downloader_obj.qbc.torrents_file_priority(torrent_hash=key, file_ids=to_skip, priority=0) is False:
                    raise RuntimeError('qB 未接受优先级调整')
                if expired():
                    return False
                for index in to_skip:
                    name, size, _ = original[index]
                    original[index] = (name, size, False)
                if expired():
                    return False
                files = self._get_torrent_files(downloader_obj, key, force_refresh=True)
                if self._file_identity(files) != original:
                    raise ValueError('文件跳过回读不一致')
            if expired():
                return False
            self._remember_skipped(key, moved_indexes)
            if expired():
                return False
            if self._is_paused_state(torrent) and self._unfinished_pause(torrent):
                self._save_moved_sync(torrent, files, moved_indexes)
            return not expired()
        except Exception as error:
            if expired():
                return False
            self._protected_hashes.add(key)
            logger.warning(f'无法跳过已移走文件 {torrent.name}: {error}')
            return False
        finally:
            self._occupied_cache.pop(key, None)

    def _moved_sync_identity(self, torrent, files, moved):
        return dict(added_on=torrent.added_on, paths=list(self._session_paths(torrent)),
                    files=self._shell_identity(files), moved=sorted(moved))

    def _save_moved_sync(self, torrent, files, moved):
        table = self._schedule_entries('moved_synced_state')
        identity = self._moved_sync_identity(torrent, files, moved)
        if table.get(torrent.hash) != identity:
            table[torrent.hash] = identity
            self._save_schedule_entries('moved_synced_state')

    def _sync_moved_files(self, downloader_obj, torrents):
        if time.monotonic() >= self._cleanup_deadline:
            return
        prefix = '【功能8-已整理移走】'
        reasons = self._refresh_qb_error_reasons(downloader_obj, self._current_downloader)
        for torrent in sorted(torrents, key=lambda item: item.state.lower() not in ('error', 'missingfiles')):
            if time.monotonic() >= self._cleanup_deadline:
                break
            if (torrent.hash in self._pending_hashes() or getattr(torrent, 'progress', 0) >= 1
                    or self._upload_blocked(downloader_obj, torrent)):
                continue
            guard = self._evidence_cache[torrent.hash]
            moved = guard['moved']
            if not moved or moved == guard['media']:
                continue
            if not self._skip_moved_files_verified(downloader_obj, torrent, moved, deadline=self._cleanup_deadline):
                continue
            files = self._get_torrent_files(downloader_obj, torrent.hash)
            errored = torrent.state.lower() in ('error', 'missingfiles')
            if not errored:
                if self._is_paused_state(torrent):
                    self._admission_metric('paused_recheck_avoided')
                    continue
                synced = self._schedule_entries('moved_synced_state').get(torrent.hash)
                if synced == self._moved_sync_identity(torrent, files, moved):
                    continue
                if not synced and not moved.difference(self._recovery_entry(torrent.hash).get('moved', [])):
                    self._save_moved_sync(torrent, files, moved)
                    continue
            reason = self._error_for_torrent(downloader_obj, torrent, reasons) if errored else {}
            if self._recover_torrent(downloader_obj, torrent, files, reason, moved, prefix, errored, deadline=self._cleanup_deadline):
                self._save_moved_sync(torrent, files, moved)
                self._events['synced'].append(f'• {self._name(torrent.name)} 已跳过 {len(moved)} 个移走文件并启动校验')

    def _remaining_episodes(self, downloader_obj, torrent, *, deadline=None):
        deadline = math.inf if deadline is None else deadline
        if time.monotonic() >= deadline:
            return None, None
        guard = self._evidence_cache[torrent.hash]
        seasons = set(getattr(MetaInfo(torrent.name), 'season_list', None) or ())
        if time.monotonic() >= deadline:
            return None, None
        remaining = set()
        files = self._get_torrent_files(downloader_obj, torrent.hash)
        if time.monotonic() >= deadline:
            return None, None
        if not files or any(getattr(f, 'identity_known', False) is not True for f in files):
            return True, None
        selected = guard['media'] - guard['moved']
        for file in files:
            if time.monotonic() >= deadline:
                return None, None
            if not file.priority or file.index not in selected:
                continue
            stem = Path(file.name).stem
            parsed = self._meta_cache.get(stem)
            if parsed is None:
                meta = MetaInfo(stem)
                if time.monotonic() >= deadline:
                    return None, None
                parsed = (frozenset(getattr(meta, 'season_list', None) or ()),
                          frozenset(getattr(meta, 'episode_list', None) or ()))
                if len(self._meta_cache) < 512:
                    self._meta_cache[stem] = parsed
            pairs = self._episode_pairs(SimpleNamespace(season_list=parsed[0], episode_list=parsed[1]), seasons)
            if time.monotonic() >= deadline:
                return None, None
            if not pairs or seasons and any(season not in seasons for season, _ in pairs):
                return True, None
            remaining.update(pairs)
        return bool(guard['moved']), remaining

    def _only_sidecars(self, torrent, files):
        known = {file.name for file in files if file.name.lower().endswith(self.SUB_EXTS)}
        try:
            for root in self._roots(torrent):
                for top in self._file_tops(files):
                    base = Path(root) / top
                    if base.is_symlink() or os.path.lexists(str(base) + '.!qB'):
                        return False
                    if not base.exists():
                        continue
                    stack = [base]
                    while stack:
                        path = stack.pop()
                        if path.is_symlink():
                            return False
                        if path.is_dir():
                            stack.extend(path.iterdir())
                        elif not path.is_file() or (not path.name.lower().endswith(self.SIDE_EXTS)
                                                    and str(path.relative_to(root)) not in known):
                            return False
            return True
        except OSError:
            return False

    def _clean_moved_torrents(self, downloader_obj, torrents, downloader_name):
        if not self._enable_moved_clean:
            return 0
        removed = 0
        for torrent in torrents:
            if time.monotonic() >= self._cleanup_deadline:
                break
            completed = self._first_int_attr(torrent, ['completion_on'])
            if (getattr(torrent, 'progress', 0) < 1 or not completed
                    or time.time() - completed < self._moved_clean_delay_minutes * 60
                    or self._get_exclude_reason(torrent) or torrent.hash in self._pending_hashes()):
                continue
            guard = self._evidence_cache.get(torrent.hash)
            if guard and guard['media'] - guard['missing']:
                continue
            files = self._get_torrent_files(downloader_obj, torrent.hash)
            try:
                present, _ = self._local_files(torrent, files)
                if any(f.index in present and self._alias(f.name).lower().endswith(self.MEDIA_EXTS) for f in files):
                    continue
            except OSError:
                continue
            if self._upload_blocked(downloader_obj, torrent, refresh=True):
                continue
            guard = self._evidence_cache[torrent.hash]
            files = self._get_torrent_files(downloader_obj, torrent.hash)
            if (not guard['media'] or guard['media'] != guard['moved'] or guard['partial']
                    or guard['side_blocked'] or not self._only_sidecars(torrent, files)):
                if guard['media'] and guard['media'] == guard['moved'] and not guard['partial']:
                    self._completed_diagnostic(torrent, 'sidecar_blocked')
                continue
            if self._delete_torrent(downloader_obj, torrent, torrents, '【已整理移走】', record_only=True,
                                    deadline=self._cleanup_deadline):
                removed += 1
                self._events['moved'].append(f'• {self._name(torrent.name)} 已逐文件确认整理，保留附属文件')
        return removed

    def _clean_diskless_completed_shells(self, downloader_obj, torrents, downloader_name):
        stats = Counter(checked=0, removed=0, exact_removed=0, cross_version_removed=0,
                        skipped=0, toctou_aborted=0, timed_out=0, errors=0, deferred_skipped=0)
        phase_ms = dict.fromkeys(('files', 'local', 'history', 'status', 'toctou', 'delete'), 0.0)

        def report(last_hash, deferred):
            summary = dict(stats, last_hash=last_hash, cross_version=self._diskless_shell_clean_cross_version,
                           deferred_active=len(deferred), earliest_retry_ts=min(
                               (e['until'] for e in deferred.values()), default=0),
                           phase_ms={k: round(v, 2) for k, v in phase_ms.items()})
            self._set_metric('admission', 'diskless_shell_clean', summary)
            logger.info('【无盘完成空壳清理】' + json.dumps(summary, ensure_ascii=False))
            return stats['removed']

        if not self._enable_diskless_shell_clean or not self._paths_known:
            return report('', {})
        deadline = min(self._cleanup_deadline, time.monotonic() + self.DISKLESS_SHELL_CLEAN_SECONDS)
        now = time.time()
        name = downloader_name or self._current_downloader
        pending = {h.lower() for h in self._pending_hashes() if isinstance(h, str)}
        initial_completed = {}
        tasks = []
        delay = self._moved_clean_delay_minutes * 60

        def protected(key):
            return (key in self._removed_hashes or key in self._external_gone_hashes
                    or key in self._protected_hashes and key not in self._completed_guard_protected)

        for torrent in torrents:
            key = torrent.hash
            completed = self._first_int_attr(torrent, ['completion_on'])
            if (str(getattr(torrent, 'state', '') or '').lower() not in ('stoppedup', 'pausedup')
                    or getattr(torrent, 'progress', 0) != 1 or completed <= 0 or now - completed < delay
                    or self._get_exclude_reason(torrent) or protected(key) or key.lower() in pending):
                continue
            initial_completed[key] = completed
            tasks.append(torrent)

        state_table = self.get_data('diskless_shell_clean_state')
        if not isinstance(state_table, dict):
            state_table = {}
        state = state_table.get(name)
        if not isinstance(state, dict):
            state = {}
        last_hash = state.get('last_hash') if isinstance(state.get('last_hash'), str) else ''
        raw_deferred = state.get('deferred')
        if not isinstance(raw_deferred, dict):
            raw_deferred = {}
        deferred = {}
        available = []
        for task in tasks:
            entry = raw_deferred.get(task.hash)
            if (isinstance(entry, dict) and entry.get('added_on') == task.added_on
                    and self._valid_epoch(entry.get('until')) and entry['until'] > now):
                deferred[task.hash] = entry
                stats['deferred_skipped'] += 1
            else:
                available.append(task)
        if not available:
            last_hash = last_hash if tasks else ''
            if name in state_table or deferred:
                state_table[name] = dict(last_hash=last_hash, ts=now, deferred=deferred)
                self.save_data('diskless_shell_clean_state', state_table)
            return report(last_hash, deferred)

        available.sort(key=lambda t: t.hash)
        start_idx = next((i for i, t in enumerate(available) if t.hash > last_hash), 0)
        rotated = available[start_idx:] + available[:start_idx]
        new_last_hash = last_hash
        self._receipts_cache = None
        allowed_statuses = {'exact', 'cross_version'} if self._diskless_shell_clean_cross_version else {'exact'}
        audit = dict(stats=Counter(), meta={})

        class ShellDeadline(Exception):
            pass

        def timed(phase, function, *args, **kwargs):
            begin = time.monotonic()
            if begin >= deadline:
                raise ShellDeadline
            try:
                result = function(*args, **kwargs)
            finally:
                end = time.monotonic()
                phase_ms[phase] += (end - begin) * 1000
            if end >= deadline:
                raise ShellDeadline
            return result

        def media_files(files):
            media = sorted((f for f in files if f.name.lower().endswith(self.MEDIA_EXTS)), key=lambda f: f.index)
            if any(not f.priority or not self._valid_file_evidence(f) or f.size <= 0 or f.progress != 1 for f in media):
                return []
            return media

        def local_clear(phase, task, files):
            present, partial = timed(phase, self._local_files, task, files, strict=True)
            return not present and not partial and timed(phase, self._only_sidecars, task, files)

        def verify_and_remove(task):
            key = task.hash
            stamp, title, paths = task.added_on, task.name, self._session_paths(task)
            timed('files', self._known_roots, task)
            known, files = timed('files', self._files_ready_known, downloader_obj, key,
                                 force_refresh=True, bypass_gone=True)
            media = media_files(files) if known else []
            if not media or not local_clear('local', task, files):
                return 'skipped'
            identity, length = self._shell_identity(files), len(files)
            history = timed('history', self._get_download_history, key)
            latest, audit['conflicts'] = timed('history', self._diskless_history, task, files,
                                               self._field(history, 'tmdbid'), deadline)
            audit['index'] = None
            statuses = set()
            for file in media:
                status = timed('status', self._diskless_file_status, task, file, history, latest, deadline, audit)
                if status == 'deadline':
                    raise ShellDeadline
                statuses.add(status)
            if not statuses <= allowed_statuses:
                return 'skipped'

            # 临删按清单、本地文件、待处理表、qB 会话依次核验。会话后只做内存判断。
            known, fresh = timed('toctou', self._files_ready_known, downloader_obj, key,
                                 force_refresh=True, bypass_gone=True)
            if (not known or len(fresh) != length or not media_files(fresh)
                    or self._shell_identity(fresh) != identity or not local_clear('toctou', task, fresh)):
                return 'toctou_aborted'
            for table in ('replacement_blocked', 'replacement_submitted'):
                self._schedule_tables.pop(table, None)
            fresh_pending = {h.lower() for h in timed('toctou', self._pending_hashes) if isinstance(h, str)}
            current = timed('toctou', self._session, downloader_obj.qbc, key)
            current_completed = self._first_int_attr(current, ['completion_on'])
            if (current is None or current.hash != key or current.added_on != stamp or current.name != title
                    or self._session_paths(current) != paths
                    or str(getattr(current, 'state', '') or '').lower() not in ('stoppedup', 'pausedup')
                    or getattr(current, 'progress', 0) != 1 or current_completed != initial_completed[key]
                    or current_completed <= 0 or time.time() - current_completed < delay
                    or self._get_exclude_reason(current) or protected(key) or key.lower() in fresh_pending):
                return 'toctou_aborted'
            delete_begin = time.monotonic()
            if delete_begin >= deadline:
                raise ShellDeadline
            try:
                removed = self._remove_verified_torrent(
                    downloader_obj, current, '【无盘完成空壳清理】', delete_files=False)
            finally:
                phase_ms['delete'] += (time.monotonic() - delete_begin) * 1000
            if not removed:
                if time.monotonic() >= deadline:
                    raise ShellDeadline
                return 'skipped'
            stats['removed'] += 1
            return 'cross_version_removed' if 'cross_version' in statuses else 'exact_removed'

        def preserve_head_timeout(task):
            streak = state.get('timeout_streak')
            if (state.get('timeout_hash') == task.hash and state.get('timeout_added_on') == task.added_on
                    and type(streak) is int and streak > 0):
                return dict(timeout_hash=task.hash, timeout_added_on=task.added_on, timeout_streak=streak)
            return {}

        timeout = {}
        for task_index, torrent in enumerate(rotated[:self.MAX_DISKLESS_SHELL_CLEAN_PER_RUN]):
            first_task_start = time.monotonic()
            if first_task_start >= deadline:
                stats['timed_out'] += 1
                if task_index == 0:
                    timeout = preserve_head_timeout(torrent)
                break
            first_task_full_budget = (deadline - first_task_start) >= (self.DISKLESS_SHELL_CLEAN_SECONDS - 0.1)
            stats['checked'] += 1
            key = torrent.hash
            try:
                result = verify_and_remove(torrent)
            except ShellDeadline:
                result = 'timed_out'
            except Exception as error:
                if time.monotonic() >= deadline:
                    result = 'timed_out'
                else:
                    result = 'errors'
                    logger.debug(f'无盘完成空壳清理异常 {key} ({type(error).__name__})')
            stats[result] += 1
            if result != 'timed_out':
                new_last_hash = key
                continue
            if task_index == 0 and first_task_full_budget:
                streak = state.get('timeout_streak')
                if (state.get('timeout_hash') != key or state.get('timeout_added_on') != torrent.added_on
                        or type(streak) is not int or streak < 0):
                    streak = 0
                if streak + 1 >= self.DISKLESS_SHELL_TIMEOUT_DEFER_STREAK:
                    deferred[key] = dict(until=time.time() + self.DISKLESS_SHELL_TIMEOUT_DEFER_SECONDS,
                                         added_on=torrent.added_on)
                    new_last_hash = key
                else:
                    timeout = dict(timeout_hash=key, timeout_added_on=torrent.added_on, timeout_streak=streak + 1)
            elif task_index == 0:
                timeout = preserve_head_timeout(torrent)
            break
        state_table[name] = dict(last_hash=new_last_hash, ts=time.time(), deferred=deferred, **timeout)
        self.save_data('diskless_shell_clean_state', state_table)
        if stats['removed']:
            self._events['moved'].append(f"• 无盘完成空壳清理：移除 {stats['removed']} 条记录（仅删记录，保留附属文件）")
        return report(new_last_hash, deferred)

    # ---------------- 重复种子去重 ----------------
    @classmethod
    def _session_paths(cls, torrent):
        return tuple(cls._field(torrent, field) or '' for field in
                     ('save_path', 'download_path', 'temp_path', 'content_path'))

    def _known_roots(self, torrent):
        paths = self._session_paths(torrent)
        if (not self._paths_known or not paths[0] or not torrent.hash.strip()
                or type(torrent.added_on) not in (int, float) or not 0 < torrent.added_on <= time.time()
                or any(path and (not os.path.isabs(path) or '..' in Path(path).parts or '\x00' in path)
                       for path in (*paths, self._temp_path))):
            raise ValueError('无效会话或下载路径')
        roots = self._roots(torrent)
        content = paths[-1]
        if not roots or (content and not any(os.path.commonpath((root, os.path.realpath(content))) == root
                                             for root in roots)):
            raise ValueError('内容路径不在下载目录内')
        return roots

    @staticmethod
    def _valid_file_evidence(file):
        progress = getattr(file, 'progress', None)
        return (getattr(file, 'identity_known', True) and file.size >= 0
                and getattr(file, 'progress_known', True) and type(progress) in (int, float)
                and math.isfinite(progress) and 0 <= progress <= 1)

    def _read_upload_guards(self):
        guards = self._schedule_tables.get('file_upload_guard')
        if guards is None:
            guards = self.get_data('file_upload_guard') or {}
        return guards.get(self._current_downloader, {})

    def _unstarted_guard(self, torrent):
        """返回当前会话可继续核验的保护记录，None 表示已有独立的保护或活动证据。"""
        key = torrent.hash
        entries = self._read_upload_guards()
        blocked, entry = self._candidate_guard(torrent, entries, self._pending_hashes())
        if (blocked or not self._add_stopped_candidate(torrent)
                or any(type(self._field(torrent, field)) not in (int, float)
                       for field in ('progress', 'time_active', 'downloaded', 'completed', 'completion_on'))
                or getattr(torrent, 'dlspeed', 0) or getattr(torrent, 'upspeed', 0)
                or self._get_exclude_reason(torrent) or self._probe_owned(torrent)
                or key in self._recovering_hashes or key in self._rebuild_slots or key in self._handled_this_run
                or key in (self.get_data('moved_files_handled') or {})
                or key in (self.get_data('partfile_rebuilt') or {})
                or (self.get_data('recovery_state_v2') or {}).get(self._current_downloader, {}).get(key)
                or self._schedule_entries('probe_pause_pending').get(key, {}).get('added_on') == torrent.added_on
                or entries.get(key) and entries[key] != entry
                or any(entry.get(field) for field in ('guard_paused', 'guard_pause_pending', 'skipped',
                                                       'receipt_errors', 'side_blocked', 'progress',
                                                       'local_vanished', 'missingfiles', 'pending_since'))
                or any(state not in ('UNKNOWN', 'LOCAL_PRESENT', 'CONFIRMED')
                       for state in entry.get('states', {}).values())
                or any(reason != 'transfer_evidence' for reason in entry.get('unresolved_reasons', {}).values())
                or any(str(index) not in entry.get('unresolved_reasons', {}) for index in entry.get('unresolved', ()))):
            return None
        return entry

    def _eligible_unstarted_duplicate(self, candidate, keeper):
        return (self._add_stopped_candidate(candidate) and self._dedupe_allowed(candidate, keeper)
                and candidate.hash.lower() != keeper.hash.lower() and bool(candidate.name.strip())
                and candidate.name.strip() == keeper.name.strip()
                and os.path.normpath(candidate.save_path) == os.path.normpath(keeper.save_path)
                and self._known_roots(candidate) <= self._known_roots(keeper))

    def _unstarted_move_peer(self, downloader_obj, owner, keeper, identity):
        """只认当前快照里唯一的同组未启动副本，删除前还会重新读取其原始文件进度。"""
        peers = [t for t in self._ownership_torrents if t.hash.lower() == owner]
        if len(peers) != 1 or not self._eligible_unstarted_duplicate(peers[0], keeper):
            return False
        status, files = self._get_torrent_files_state(downloader_obj, peers[0].hash)
        return (status == 'READY' and len(files) == len(identity)
                and all(self._valid_file_evidence(f) and f.progress == 0 and f.index in identity
                        and (f.name, f.size) == identity[f.index][:2] for f in files))

    @classmethod
    def _move_owner(cls, row):
        return str(cls._field(row, 'download_hash') or '').strip().lower()

    def _shared_move(self, duplicate, keeper, file, row, saved, prior, selection_changed, unstarted_owners=()):
        """回执只能确认目标写入成功，下载归属以最新精确源路径的实际记录为准。"""
        source = self._field(row, 'src')
        owner = self._move_owner(row)
        stamp = self._record_ts(row)
        target = self._transfer_target_path(row)
        dest = self._item_info(row, 'dest_fileitem')
        account = self._field(row, 'account_id') or self._field(dest, 'account_id') or self._spool_account_id
        targets = {self._norm_receipt_path(path) for path in
                   (target, self._field(row, 'dest'), self._field(dest, 'path')) if path}
        if (not owner or not 0 < stamp <= time.time()
                or source not in self._source_paths(keeper, file.name)
                or self._field(row, 'status') not in (True, 1) or self._field(row, 'mode') != 'move'
                or self._record_size(row) != file.size or file.size <= 0 or not target
                or len(targets) != 1 or '' in targets or '..' in Path(target).parts
                or self._field(dest, 'account_id') and str(self._field(dest, 'account_id')) != str(account)):
            return False
        details = {}
        # 目录监控按源路径反查时可能取到后来添加的零活动副本。只认主种本会话已核实跳过的文件。
        misbound = selection_changed and owner in unstarted_owners
        if owner == keeper.hash.lower() or misbound:
            if (stamp < keeper.added_on or prior and stamp >= duplicate.added_on or not account
                    or self._receipt_state(row, file.size, details) != 'CONFIRMED'):
                return False
        elif prior and owner != duplicate.hash.lower():
            # 既往在库记录必须对两个会话各自成立，不能借用一方的识别结果。
            for task in (duplicate, keeper):
                if self._classify_prior_library_evidence(task, file, [row], details) != 'CONFIRMED':
                    return False
            if selection_changed and self._receipt_state(row, file.size, details) != 'CONFIRMED':
                return False
        else:
            return False
        identity = (owner, source, self._norm_receipt_path(target), str(account))
        if not saved:
            return identity
        if misbound and (not saved.get('account_id') or not saved.get('dest') or not saved.get('target_path')
                         or not saved.get('uploaded_at') or 'download_hash' in saved and not saved['download_hash']):
            return False
        saved_target = saved.get('target_path') or saved.get('dest')
        if (saved.get('src') != source or saved.get('size') != file.size
                or self._norm_receipt_path(saved_target) != self._norm_receipt_path(target)
                or saved.get('dest') and saved['dest'] != (self._field(row, 'dest') or target)
                or saved.get('account_id') and str(saved['account_id']) != str(account)
                or saved.get('download_hash') and saved['download_hash'].lower() != owner
                or (not prior or saved.get('uploaded_at')) and
                self._timestamp(saved.get('uploaded_at')) != details.get('uploaded_at')):
            return False
        return identity

    def _unstarted_duplicate_evidence(self, downloader_obj, duplicate, keeper, files, keeper_files):
        """两次独立读取 qB 文件、精确整理历史与回执。此处绝不接管暂停或写入保护记录。"""
        try:
            if (not self._eligible_unstarted_duplicate(duplicate, keeper)
                    or keeper.hash in self._pending_hashes() | self._removed_hashes | self._external_gone_hashes):
                return 'BLOCKED', 'session'
            if (not files or not keeper_files or not 0 <= keeper.progress <= 1
                    or any(not self._valid_file_evidence(f) or f.progress != 0 for f in files)
                    or any(not self._valid_file_evidence(f) for f in keeper_files)):
                return 'BLOCKED', 'file_progress'
            identity = self._file_identity(files)
            retained = self._file_identity(keeper_files)
            if (identity.keys() != retained.keys() or len(identity) != len(files) or len(retained) != len(keeper_files)
                    or any(identity[i][:2] != retained[i][:2] for i in identity)
                    or len({self._alias(f.name) for f in files}) != len(files)):
                return 'BLOCKED', 'file_identity'
            entries = self._read_upload_guards()
            entry = entries.get(duplicate.hash, {})
            main = entries.get(keeper.hash, {})
            changed = {i for i in identity if identity[i] != retained[i]}
            if changed and (main.get('added_on') != keeper.added_on or not changed <= set(main.get('skipped', ()))
                            or any(not identity[i][2] or retained[i][2] for i in changed)):
                return 'BLOCKED', 'selection'
            unstarted_owners = set()
            activity = (self._field(keeper, field) for field in ('progress', 'downloaded', 'completed'))
            if changed and any(type(value) in (int, float) and math.isfinite(value) and value > 0 for value in activity):
                unstarted_owners.add(duplicate.hash.lower())
            states = entry.get('states', {})
            reasons = entry.get('unresolved_reasons', {})
            confirmed = entry.get('confirmed_files', {})
            prior = entry.get('prior_moved', {})
            if (not (states.keys() | reasons.keys() | confirmed.keys() | prior.keys()) <= set(map(str, identity))
                    or not set(entry.get('initial_selected', ())) <= {i for i in identity if identity[i][2]}
                    or (confirmed.keys() | reasons.keys()) & prior.keys()):
                return 'BLOCKED', 'guard_identity'

            present, _ = self._local_files(duplicate, files, strict=True)
            keeper_present, _ = self._local_files(keeper, keeper_files, strict=True)
            main_files = {f.index: f for f in keeper_files}
            rows = self._get_transfer_records(duplicate, files, include_old=True, force_refresh=True)
            by_source = defaultdict(list)
            # 按 hash 命中的每一行都必须是精确源路径的最新有效记录，包括目录外及被覆盖的旧记录。
            unverified = {id(row) for row in rows if self._move_owner(row) == duplicate.hash.lower()}
            bound_to_duplicate = bool(unverified)
            oldest = min(keeper.added_on, duplicate.added_on, time.time() - self.RECENT_LIBRARY_DEDUPE_SECONDS)
            for row in rows:
                stamp = self._record_ts(row)
                if stamp and stamp < oldest:
                    continue
                by_source[self._field(row, 'src')].append(row)
            shared = False
            for file in files:
                index = file.index
                key = str(index)
                local = index in present
                state = states.get(key, 'UNKNOWN')
                if state == 'LOCAL_PRESENT' and not local:
                    return 'BLOCKED', 'local_vanished'
                if local and (index not in keeper_present or not main_files[index].priority
                              or main_files[index].progress <= 0):
                    return 'BLOCKED', 'local_owner'
                matching = [row for path in self._source_paths(duplicate, file.name) for row in by_source[path]]
                required = (key in reasons or key in confirmed or key in prior or state == 'CONFIRMED'
                            or index in changed)
                if not matching and not required:
                    shared |= local
                    continue
                if local or not matching or any(not self._record_ts(row) for row in matching):
                    return 'BLOCKED', 'conflicting_history'
                latest = max(map(self._history_order, matching))
                latest_rows = [row for row in matching if self._history_order(row) == latest]
                if index in changed and unstarted_owners:
                    for row in latest_rows:
                        owner = self._move_owner(row)
                        if (owner and owner != keeper.hash.lower() and owner not in unstarted_owners
                                and self._unstarted_move_peer(downloader_obj, owner, keeper, identity)):
                            unstarted_owners.add(owner)
                saved = prior.get(key) if key in prior else confirmed.get(key)
                # 同时间、同 ID 的重复查询结果可以合并，来源或目标相互矛盾时拒绝。
                moves = {self._shared_move(duplicate, keeper, file, row, saved, key in prior, index in changed,
                                           unstarted_owners) for row in latest_rows}
                if ((key in confirmed or key in prior) and not saved) or len(moves) != 1 or False in moves:
                    return 'BLOCKED', 'unverified_move'
                unverified.difference_update(map(id, latest_rows))
                shared = True
            if unverified:
                return 'BLOCKED', 'duplicate_history'
            if bound_to_duplicate:
                return 'SHARED', 'misbound_owner'
            return ('SHARED', 'keeper_verified') if shared else ('CLEAN', 'no_history')
        except Exception as error:
            logger.warning(f'未启动重复记录证据读取失败 {duplicate.hash} ({type(error).__name__})')
            return 'BLOCKED', 'unavailable'

    @classmethod
    def _dedupe_path(cls, torrent):
        path = (getattr(torrent, 'content_path', '') or '').replace('\\', '/')
        return cls._alias(os.path.normpath(path)) if path and os.path.isabs(path) else ''

    def _dedupe_torrents(self, downloader_obj, torrents):
        """普通组照常处理。未启动积压按下载器分别轮转，给两类组各留出处理机会。"""
        prefix = "【功能9-重复种子】"
        excluded = self._removed_hashes | self._external_gone_hashes | self._metadata_hashes | self._pending_hashes()
        groups = defaultdict(list)
        for torrent in torrents:
            if time.monotonic() >= self._cleanup_deadline:
                break
            progress = getattr(torrent, 'progress', None)
            if (torrent.hash in excluded or not torrent.name or not os.path.isabs(torrent.save_path or '')
                    or type(progress) not in (int, float) or not 0 <= progress <= 1):
                continue
            groups[(os.path.normpath(torrent.save_path.replace('\\', '/')), torrent.name.strip())].append(torrent)
        if not hasattr(self, '_dedupe_cursors'):
            self._dedupe_cursors = {}
            self._dedupe_batches = {}
        batches = self._dedupe_batches.setdefault(self._current_downloader, {})
        queues = {True: [], False: []}
        repeated = {}
        for key, named in groups.items():
            if time.monotonic() >= self._cleanup_deadline:
                break
            if len(named) < 2:
                continue
            count = sum(self._add_stopped_candidate(t) for t in named)
            if count:
                paths = Counter(self._dedupe_path(t) for t in named)
                repeated[key] = {path for path, n in paths.items() if path and n > 1}
                queues[count < len(named)].append(key)
            else:
                self._dedupe_file_groups(downloader_obj, named, prefix)
        for key in batches.keys() - set(queues[True]) - set(queues[False]):
            if time.monotonic() >= self._cleanup_deadline:
                break
            del batches[key]
        def order(key):
            return not repeated[key], key

        for mixed, keys in queues.items():
            if time.monotonic() >= self._cleanup_deadline:
                break
            keys.sort(key=order)
            cursor = self._dedupe_cursors.get((self._current_downloader, mixed))
            if cursor:
                split = next((i for i, key in enumerate(keys) if order(key) > cursor), 0)
                queues[mixed] = keys[split:] + keys[:split]
        slots = min(self.MAX_ADD_STOPPED_DEDUPE_GROUPS - self._dedupe_groups,
                    (self.MAX_ADD_STOPPED_DEDUPE_MEMBERS - self._dedupe_members) // 2)
        if slots <= 0:
            return
        mixed_slots = min(len(queues[True]), max(slots - min(2, len(queues[False])), 0))
        chosen = queues[True][:mixed_slots] + queues[False][:slots - mixed_slots]
        batching = self._batch_guards
        self._batch_guards = True
        try:
            for position, key in enumerate(chosen):
                if time.monotonic() >= self._cleanup_deadline:
                    break
                # 后续每组至少留下两个名额，超大组的先前主种也占用本批名额。
                limit = self.MAX_ADD_STOPPED_DEDUPE_MEMBERS - self._dedupe_members - 2 * (len(chosen) - position - 1)
                named = groups[key]
                if len(named) > limit:
                    named = self._dedupe_batch(downloader_obj, named, batches.setdefault(key, {}), limit, repeated[key])
                else:
                    batches.pop(key, None)
                self._dedupe_groups += 1
                self._dedupe_members += len(named)
                self._dedupe_cursors[(self._current_downloader, position < mixed_slots)] = order(key)
                self._dedupe_file_groups(downloader_obj, named, prefix)
        finally:
            self._batch_guards = batching
            self._flush_guards()
            self._flush_backoff()

    def _keeper_rank(self, torrent):
        guards = self._schedule_entries('file_upload_guard')
        unstarted = self._add_stopped_candidate(torrent)
        return (torrent.progress, bool(self._get_exclude_reason(torrent)), not unstarted,
                not (torrent.hash in self._protected_hashes or guards.get(torrent.hash, {}).get('guard_paused')),
                self._first_int_attr(torrent, ['seeding_time']), self._first_int_attr(torrent, ['downloaded', 'completed']),
                (-self._first_int_attr(torrent, ['added_on']), torrent.hash) if unstarted else ())

    def _dedupe_batch(self, downloader_obj, named, batch, limit, repeated=()):
        """游标只跨过实际读过的成员。不同文件签名各自保留主种，并在新批次重读其清单。"""
        sessions = {(t.hash, getattr(t, 'added_on', None)): t for t in named}
        seen = batch.setdefault('seen', set())
        keepers = batch.setdefault('keepers', {})
        if seen.issuperset(sessions):
            seen.clear()
            keepers.clear()
        selected = {}
        ordered = sorted(named, key=self._keeper_rank, reverse=True)
        if repeated:
            ordered.sort(key=lambda t: (self._dedupe_path(t) not in repeated,
                                        self._dedupe_path(t) if self._dedupe_path(t) in repeated else ''))
        for torrent in ordered:
            if time.monotonic() >= self._cleanup_deadline:
                break
            session = torrent.hash, getattr(torrent, 'added_on', None)
            if session in seen:
                continue
            if len(selected) >= limit or (len(selected) == limit - 1 and
                                          any(ref not in selected for ref in keepers.values())):
                break
            selected[session] = torrent
            seen.add(session)
            signature = self._files_signature(downloader_obj, torrent)
            if signature is None:
                continue
            ref = keepers.get(signature)
            if ref in sessions:
                selected[ref] = sessions[ref]
                if self._files_signature(downloader_obj, sessions[ref]) == signature:
                    continue
            keepers[signature] = session
        return list(selected.values())

    def _dedupe_file_groups(self, downloader_obj, named, prefix):
        by_files = defaultdict(list)
        for torrent in named:
            if time.monotonic() >= self._cleanup_deadline:
                break
            by_files[self._files_signature(downloader_obj, torrent)].append(torrent)
        for signature, members in by_files.items():
            if time.monotonic() >= self._cleanup_deadline:
                break
            if signature is not None and len(members) > 1:
                self._dedupe_same_files(downloader_obj, members, prefix)

    def _files_signature(self, downloader_obj, torrent):
        """种子内文件的（路径，大小）集合，用于判断同名种子是否真的是同一份内容"""
        try:
            files = self._get_torrent_files(downloader_obj, torrent.hash)
        except Exception:
            return None
        if not files:
            return None
        return tuple(sorted((str(getattr(f, 'name', '')), int(getattr(f, 'size', 0) or 0)) for f in files))

    def _dedupe_allowed(self, torrent, keeper=None):
        if self._add_stopped_candidate(torrent):
            guard = self._unstarted_guard(torrent)
            if guard is None or (keeper is None and self._has_guard_history(guard)):
                return False
            history = self._get_download_history(torrent.hash)
            return self._field(history, 'download_hash') == torrent.hash and self._automatic_source(history)
        blocked, _ = self._candidate_guard(torrent, self._schedule_entries('file_upload_guard'), self._pending_hashes())
        if (blocked or self._get_exclude_reason(torrent) or torrent.hash in self._recovering_hashes
                or torrent.state.lower() in ('uploading', 'stalledup', 'queuedup', 'forcedup')
                or self._probe_owned(torrent)):
            return False
        return bool(self._alive([torrent]))

    def _dedupe_same_files(self, downloader_obj, members, prefix):
        guards = self._schedule_entries('file_upload_guard')
        members.sort(key=self._keeper_rank, reverse=True)
        keeper = members[0]
        keeper_protected = (keeper.hash in self._protected_hashes or guards.get(keeper.hash, {}).get('guard_paused'))
        ready, bound_owners = [], []
        for dup in members[1:]:
            if time.monotonic() >= self._cleanup_deadline:
                break
            if dup.hash == keeper.hash:
                continue
            unstarted = self._add_stopped_candidate(dup)
            if not unstarted and (keeper_protected or not self._dedupe_allowed(dup)):
                continue
            # 已完成且仍在积极做种（uploading/stalledUP/queuedUP/forcedUP）的辅种保留；
            # 若已停止（stoppedUP/pausedUP/error）且同目录同文件已有 keeper，删除多余种子记录避免多 owner 死锁
            dup_state = (getattr(dup, 'state', '') or '').lower()
            if getattr(dup, 'progress', 0) >= 1 and not any(k in dup_state for k in ('stopped', 'paused', 'error', 'missing')):
                continue
            if unstarted:
                status, reason = self._unstarted_duplicate_evidence(
                    downloader_obj, dup, keeper, self._get_torrent_files(downloader_obj, dup.hash),
                    self._get_torrent_files(downloader_obj, keeper.hash))
                if status == 'BLOCKED':
                    logger.debug(f'{prefix}保留未启动记录 {dup.hash} ({reason})')
                    continue
                if reason == 'misbound_owner':
                    bound_owners.append(dup)
                    continue
            elif self._upload_blocked(downloader_obj, dup) or self._evidence_cache[dup.hash]['side_blocked']:
                continue
            ready.append(dup)
        # 其余副本在删除前还要从实时快照复核错绑对象，故最后才删除被引用的副本。
        for dup in ready + bound_owners:
            if time.monotonic() >= self._cleanup_deadline:
                break
            if not self._delete_torrent(downloader_obj, dup, members, prefix, record_only=True, duplicate_of=keeper,
                                        deadline=self._cleanup_deadline):
                if bound_owners and self._add_stopped_candidate(dup):
                    # 本轮未确认副本离场，保留被引用对象供下轮重试。
                    break
                continue
            logger.info(f"{prefix}同目录同名重复，删除种子记录（保留文件）: {dup.name} "
                        f"[{dup.hash[:8]} 进度{getattr(dup, 'progress', 0) * 100:.0f}%]，保留 [{keeper.hash[:8]} 进度{getattr(keeper, 'progress', 0) * 100:.0f}%]")
            self._events['deleted'].append(
                f"• {self._name(dup.name)}\n  {StringUtils.str_filesize(getattr(dup, 'size', 0))} · 进度 {getattr(dup, 'progress', 0) * 100:.0f}%\n"
                f"  原因：同目录同名重复种子，保留进度 {getattr(keeper, 'progress', 0) * 100:.0f}% 的那个（文件保留）")

    # ---------------- qB 报错原因 ----------------
    ERROR_REASON_TEXT = {
        'nospace': '写入失败：磁盘空间不足（No space left on device）',
        'missing': '文件不存在（No such file or directory）',
        'io': '读写出错（I/O error）',
        'other': '其它错误',
    }

    @staticmethod
    def _parse_qb_file_error(message):
        name = re.search(r'Torrent\s*[:：]\s*[“"]([^\r\n]+?)[”"](?=\s*(?:[.,;，。；]?\s*'
                         r'(?:(?:文件|原因|错误|File|Reason|Error)\s*[:：]|(?:part)?file_\w+)|$))', message, re.I)
        if not name or re.search(r'(?:文件|原因|File|Reason)\s*[:：]', name.group(1), re.I):
            return None
        tail = message[name.end():]
        source = re.search(r'(?:文件|File)\s*[:：]\s*[“"](.+?)[”"](?=\s*[.,;，。；]?\s*(?:原因|错误|Reason|Error)\s*[:：])', tail, re.I)
        tail = tail[source.end():] if source else tail
        reason = re.search(r'(?:原因|Reason)\s*[:：]\s*(.*)', tail, re.I)
        if not reason:
            reason = re.search(r'((?:part)?file_\w+\b.*)|(?:错误|Error)\s*[:：]\s*(.*)', tail, re.I)
        if not reason:
            return None
        detail = next((value for value in reason.groups() if value), '').strip(' “”。"')
        if not detail:
            return None
        operation = re.search(r'\b((?:part)?file_\w+)\s*(?:\((.*?)\))?\s*(?:(?:error|错误)\s*[:：])?', detail, re.I)
        error = (detail[operation.end():] if operation else detail).strip(' “”。"')
        op = operation.group(1).lower() if operation else ''
        if re.search(r'no space left|disk full|enospc|磁盘空间不足|设备上没有空间|没有剩余空间', error, re.I):
            category = 'nospace'
        elif re.search(r'no such file|not found|file too short|文件过短|文件不存在|没有那个文件|找不到指定', error, re.I):
            category = 'missing'
        elif op.startswith('partfile_') or re.search(r'bad file descriptor|input/output error|i/o error|读写错误|输入/输出错误|错误的文件描述符', error, re.I):
            category = 'io'
        else:
            category = 'other'
        return {'name': name.group(1), 'op': op, 'category': category, 'err': error,
                'file': source.group(1) if source else (operation.group(2) or '') if operation else ''}

    def _refresh_qb_error_reasons(self, downloader_obj, downloader_name) -> dict:
        reasons = self._qb_error_reasons.setdefault(downloader_name, {})
        cursor = self._qb_log_last_id.get(downloader_name, -1)
        try:
            def load(last_id):
                return list(downloader_obj.qbc.log_main(normal=False, info=False, warning=True,
                                                        critical=True, last_known_id=last_id))
            entries = load(cursor)
            if cursor >= 0 and not entries:
                entries = load(-1)
            latest = max((int(self._field(entry, 'id', -1)) for entry in entries), default=-1)
            if latest < cursor:
                reasons.clear()
                cursor = -1
            for entry in entries:
                if cursor >= 0 and int(self._field(entry, 'id', -1)) <= cursor:
                    continue
                parsed = self._parse_qb_file_error(str(self._field(entry, 'message', '')))
                if parsed:
                    parsed['ts'] = self._timestamp(self._field(entry, 'timestamp'))
                    reasons[parsed['name']] = parsed
            self._qb_log_last_id[downloader_name] = latest
        except Exception as error:
            now = time.time()
            if now - self._qb_log_warned.get(downloader_name, -math.inf) >= 900:
                logger.warning(f'读取 qB 错误日志失败 {downloader_name}: {error}')
                self._qb_log_warned[downloader_name] = now
            return {}
        return reasons

    def _error_for_torrent(self, downloader_obj, torrent, reasons):
        reason = reasons.get(torrent.name, {})
        if not reason or (reason.get('ts') and reason['ts'] < getattr(torrent, 'added_on', 0) - 60):
            return {}
        same = [item for item in self._ownership_torrents if item.name == torrent.name]
        if len(same) < 2:
            return reason
        path = reason.get('file')
        if not path or not os.path.isabs(path):
            return {}
        path = self._alias(os.path.realpath(path))
        owners = []
        for item in same:
            files = self._get_torrent_files(downloader_obj, item.hash)
            if not files:
                return {}
            for root in self._roots(item):
                relative = os.path.relpath(path, root)
                if (relative in {self._alias(file.name) for file in files} or
                        (self._safe_relative(relative) and item.hash.casefold() in relative.casefold())):
                    owners.append(item.hash)
        return reason if set(owners) == {torrent.hash} else {}

    PARTFILE_REBUILD_COOLDOWN = 6 * 3600
    PARTFILE_BACKUP_DIR = Path('/config/plugins/QbOptimizerPlus')

    @staticmethod
    def _recent_partfile_error(reason):
        stamp = reason.get('ts') or 0
        return (reason.get('op') in ('partfile_read', 'partfile_write') and stamp > 0
                and 0 <= time.time() - stamp < 3600 and reason.get('category') != 'nospace'
                and not re.search(r'permission|denied|read.only|not permitted|not mounted|mount|no such file|'
                                  r'no such device|stale file handle|权限|挂载|只读|没有那个文件|文件不存在',
                                  reason.get('err', ''), re.I))

    @staticmethod
    def _valid_torrent_hash(payload, torrent_hash):
        if not isinstance(payload, (bytes, bytearray)) or not payload.startswith(b'd'):
            return False
        raw = bytes(payload)
        def read_string(offset):
            split = raw.index(b':', offset)
            value = raw[offset:split]
            if not re.fullmatch(rb'0|[1-9][0-9]*', value):
                raise ValueError
            end = split + 1 + int(value)
            if end > len(raw):
                raise ValueError
            return raw[split + 1:end], end

        def scan(offset, depth):
            if depth > 100:
                raise ValueError
            marker = raw[offset:offset + 1]
            if marker == b'i':
                end = raw.index(b'e', offset)
                if not re.fullmatch(rb'0|-?[1-9][0-9]*', raw[offset + 1:end]):
                    raise ValueError
                return end + 1, None
            if marker not in (b'd', b'l'):
                return read_string(offset)[1], None
            offset += 1
            fields = {}
            while raw[offset:offset + 1] != b'e':
                if marker == b'd':
                    key, offset = read_string(offset)
                    if key in fields:
                        raise ValueError
                    start = offset
                    offset, _ = scan(offset, depth + 1)
                    fields[key] = (start, offset)
                else:
                    offset, _ = scan(offset, depth + 1)
            return offset + 1, fields
        try:
            end, fields = scan(0, 0)
            start, stop = fields[b'info']
            if end != len(raw) or raw[start:start + 1] != b'd':
                return False
            info = raw[start:stop]
            _, keys = scan(start, 1)
            version = keys.get(b'meta version')
            v2 = version and raw[version[0]:version[1]] == b'i2e'
            if len(torrent_hash) == 64:
                return bool(v2 and hashlib.sha256(info).hexdigest() == torrent_hash.lower())
            return bool(keys and (not version or v2 and b'pieces' in keys)
                        and hashlib.sha1(info).hexdigest() == torrent_hash.lower())
        except (ValueError, KeyError, IndexError, OverflowError, TypeError):
            return False

    def _recovery_entry(self, torrent_hash):
        table = self.get_data('recovery_state_v2') or {}
        entries = table.setdefault(self._current_downloader, {})
        if torrent_hash not in entries:
            moved = (self.get_data('moved_files_handled') or {}).get(torrent_hash) or {}
            rebuilt = (self.get_data('partfile_rebuilt') or {}).get(torrent_hash) or 0
            rebuilt_ts = rebuilt.get('ts', 0) if isinstance(rebuilt, dict) else rebuilt
            last = moved.get('recheck_ts', 0) if isinstance(moved, dict) else 0
            entries[torrent_hash] = {'attempts': 0, 'recheck_ts': max(last or 0, rebuilt_ts or 0),
                                     'rebuilt_ts': rebuilt_ts, 'moved': moved.get('moved', []) if isinstance(moved, dict) else moved}
            self.save_data('recovery_state_v2', table)
        return entries[torrent_hash]

    def _record_recheck(self, torrent_hash, moved, rebuilt=False, errored=True):
        self._rechecked_this_run.add(torrent_hash)
        self._occupied_cache.pop(torrent_hash, None)
        self._handled_this_run.add(torrent_hash)
        if torrent_hash not in self._rebuild_slots:
            self._recovery_count += 1
        entry = self._recovery_entry(torrent_hash)
        entry['attempts'] += 1
        entry['recheck_ts'] = time.time()
        entry['moved'] = sorted(moved)
        entry['moved_errors'] = entry.get('moved_errors', 0) + 1 if moved and errored else 0
        if rebuilt:
            entry['rebuilt_ts'] = time.time()
        table = self.get_data('recovery_state_v2') or {}
        table.setdefault(self._current_downloader, {})[torrent_hash] = entry
        self.save_data('recovery_state_v2', table)

    def _recover_torrent(self, downloader_obj, torrent, files, reason, moved, prefix, errored=True, *, deadline=math.inf):
        if time.monotonic() >= deadline:
            return False
        torrent_hash = torrent.hash
        self._refresh_spool()
        if (torrent_hash in self._handled_this_run | self._pending_hashes() or not files
                or self._recovery_count >= self.MAX_RECHECK_PER_RUN or self._spool_frozen
                or torrent.state.lower().startswith('checking') or self._upload_blocked(downloader_obj, torrent, refresh=True)
                or moved != self._evidence_cache[torrent_hash]['moved']):
            return False
        files = self._get_torrent_files(downloader_obj, torrent_hash)
        entry = self._recovery_entry(torrent_hash)
        rebuild = (errored and self._recent_partfile_error(reason) and getattr(torrent, 'progress', 0) < 1
                   and (not entry.get('rebuilt_ts') or time.time() - entry['rebuilt_ts'] >= self.PARTFILE_REBUILD_COOLDOWN))
        interval = self.MOVED_RECHECK_INTERVAL
        if errored and moved:
            interval *= (1, 2, 4, 6)[max(0, min(3, entry.get('moved_errors', 0) - 1))]
        if (not rebuild or entry.get('rebuilt_ts')) and entry['recheck_ts'] and time.time() - entry['recheck_ts'] < interval:
            return False
        if time.monotonic() >= deadline:
            return False
        self._handled_this_run.add(torrent_hash)
        if rebuild:
            skip = sorted(moved | {file.index for file in files if file.priority == 0})
            return self._rebuild_corrupt_partfile_torrent(downloader_obj, torrent, files, skip, prefix, deadline=deadline)
        try:
            snapshot = None
            if (self._enable_moved_clean and self._paths_known and getattr(torrent, 'seq_dl', False)
                    and not self._get_exclude_reason(torrent)):
                info = self._remaining_download_info(downloader_obj, torrent)
                if self._safe_recheck_info(self._evidence_cache.get(torrent_hash), files, info, torrent_hash):
                    snapshot = (self._recheck_identity(torrent, files), info)
            if time.monotonic() >= deadline:
                return False
            if downloader_obj.qbc.torrents_recheck(torrent_hashes=torrent_hash) is False:
                return False
            if snapshot:
                self._recheck_snapshots[torrent_hash] = snapshot
            self._invalidate_transfer_records(torrent_hash)
            self._record_recheck(torrent_hash, moved, errored=errored)
            if errored and torrent_hash not in set(self._threshold_paused_hashes() or []):
                if time.monotonic() >= deadline:
                    return False
                self._start_guarded(downloader_obj, torrent, deadline=deadline)
            return True
        except Exception as error:
            logger.warning(f'{prefix}校验恢复失败 {torrent.name}: {error}')
            return False

    def _threshold_paused_hashes(self):
        stored = self.get_data('threshold_paused')
        legacy = self.get_data('paused_by_plugin')
        if isinstance(legacy, dict):
            stored = sorted(set(stored or ()) | set(legacy))
            self.save_data('threshold_paused', stored)
            self.del_data('paused_by_plugin')
        owners = self.get_data('threshold_paused_owners') or {}
        scoped = owners.get(self._current_downloader, {})
        known = {h for entries in owners.values() for h in entries}
        added = {t.hash: getattr(t, 'added_on', 0) for t in self._ownership_torrents}
        return [h for h in stored or () if h not in known or
                h in scoped and scoped[h] == added.get(h, scoped[h])]

    def _save_threshold_paused(self, paused, torrents):
        """旧列表供原调用方读取，新增归属按下载器及本次添加时间隔离。"""
        owners = self.get_data('threshold_paused_owners') or {}
        previous = owners.get(self._current_downloader, {})
        added = {t.hash: getattr(t, 'added_on', 0) for t in torrents}
        owners[self._current_downloader] = {h: added.get(h, previous.get(h)) for h in paused
                                            if h in added or h in previous}
        if self.save_data('threshold_paused_owners', owners) is False:
            raise RuntimeError('保存下载器暂停归属失败')
        other = {h for name, entries in owners.items() if name != self._current_downloader for h in entries}
        if self.save_data('threshold_paused', sorted(other | paused)) is False:
            raise RuntimeError('保存暂停列表失败')

    @staticmethod
    def _atomic_write(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _partfile_leases(torrent_hash, metadata):
        save_path = Path(metadata['save_path'])
        root = Path('/media/downloads')
        locations = {save_path: metadata['tops']}
        if metadata.get('temp_path'):
            locations[Path(metadata['temp_path'])] = metadata['tops']
        if root in save_path.parents:
            locations[root] = [save_path.relative_to(root).parts[0]]
        return {path / '.qbp-inflight' / f'{torrent_hash}.json': tops
                for path, tops in locations.items()}

    @classmethod
    def _wait_for_session(cls, qbc, torrent_hash, present, *, deadline=math.inf):
        until = min(deadline, time.monotonic() + 5)
        while time.monotonic() < until:
            matched = bool(cls._session(qbc, torrent_hash)) == present
            if time.monotonic() >= deadline:
                return False
            if matched:
                return True
            time.sleep(min(0.25, max(0, until - time.monotonic())))
        if time.monotonic() >= deadline:
            return False
        raise TimeoutError(f'qB 会话状态未确认: {torrent_hash}')

    def _renew_leases(self, torrent_hash, metadata):
        if not re.fullmatch(r'[0-9a-fA-F]{40}|[0-9a-fA-F]{64}', torrent_hash):
            raise ValueError('非法种子哈希')
        leases = self._partfile_leases(torrent_hash, metadata)
        for path, tops in leases.items():
            if not path.parent.parent.is_dir() or path.parent.is_symlink() or not tops:
                raise OSError('下载目录不可见，保留待恢复会话')
            self._atomic_write(path, json.dumps({'hash': torrent_hash, 'tops': tops, 'ts': time.time()}).encode())
        return leases

    def _finish_partfile_rebuild(self, downloader_obj, torrent_hash, pending, *, deadline=math.inf):
        if time.monotonic() >= deadline:
            return False
        self._invalidate_transfer_records(torrent_hash)
        metadata = pending[torrent_hash]
        qbc = downloader_obj.qbc
        leases = self._renew_leases(torrent_hash, metadata)
        if time.monotonic() >= deadline:
            return False
        self._refresh_spool()
        if self._recovery_count >= self.MAX_RECHECK_PER_RUN or self._spool_frozen:
            return False
        if time.monotonic() >= deadline:
            return False
        backup = self.PARTFILE_BACKUP_DIR / f'rebuild_{torrent_hash}.torrent'
        raw_bytes = backup.read_bytes()
        if not self._valid_torrent_hash(raw_bytes, torrent_hash):
            raise ValueError('备份 infohash 不符，保留原任务')
        if metadata.get('files'):
            original = SimpleNamespace(hash=torrent_hash, name=metadata['name'], save_path=metadata['save_path'],
                                       added_on=metadata['orig_added_on'], completion_on=metadata['completion_on'])
            original_files = [SimpleNamespace(**file) for file in metadata['files']]
            if self._upload_blocked(downloader_obj, original, refresh=True, files=original_files):
                return False
        if time.monotonic() >= deadline:
            return False
        if metadata['phase'] == 'remove_old':
            current = self._session(qbc, torrent_hash)
            if current:
                if (metadata.get('added_on') and self._field(current, 'added_on') != metadata['added_on']
                        or self._field(current, 'save_path') != metadata['save_path']):
                    raise ValueError('原任务已更换，停止自动重建')
                if not metadata.get('files') and self._upload_blocked(downloader_obj, current, refresh=True):
                    return False
                if time.monotonic() >= deadline:
                    return False
                if qbc.torrents_delete(delete_files=False, torrent_hashes=torrent_hash) is False:
                    raise RuntimeError('qB 未接受重建请求')
                self._rebuild_slots.add(torrent_hash)
                self._recovery_count += 1
            if not self._wait_for_session(qbc, torrent_hash, False, deadline=deadline):
                return False
            updated = dict(metadata, phase='add_new')
            if self.save_data('partfile_pending', {**pending, torrent_hash: updated}) is False:
                return False
            metadata = pending[torrent_hash] = updated
        if time.monotonic() >= deadline:
            return False
        if not self._session(qbc, torrent_hash):
            add_kwargs = {
                'torrent_files': raw_bytes,
                'save_path': metadata['save_path'],
                'category': metadata['category'] or None,
                'tags': metadata['tags'] or None,
                'is_paused': True,
                'is_stopped': True,
                'use_auto_torrent_management': False,
                'is_sequential_download': metadata['seq_dl'],
            }
            if time.monotonic() >= deadline:
                return False
            if qbc.torrents_add(**add_kwargs) is False:
                raise RuntimeError('qB 未接受会话恢复')
            if torrent_hash not in self._rebuild_slots:
                self._rebuild_slots.add(torrent_hash)
                self._recovery_count += 1
            if not self._wait_for_session(qbc, torrent_hash, True, deadline=deadline):
                return False
        if time.monotonic() >= deadline:
            return False
        session = self._session(qbc, torrent_hash)
        if not session or session.save_path != metadata['save_path']:
            raise RuntimeError('重建会话路径异常')
        if time.monotonic() >= deadline:
            return False
        files = self._get_torrent_files(downloader_obj, torrent_hash, force_refresh=True)
        current = {str(self._file_index(file, index)): file.name for index, file in enumerate(files)}
        if current.keys() != metadata['file_renames'].keys():
            raise RuntimeError('重建种子文件索引未就绪')
        for index, old_path in metadata['file_renames'].items():
            if time.monotonic() >= deadline:
                return False
            if not self._safe_relative(old_path):
                raise ValueError('重建路径异常')
            if current[index] != old_path:
                target = Path(metadata['save_path']) / old_path
                source = Path(metadata['save_path']) / current[index]
                if source.exists() and target.exists() and not source.samefile(target):
                    raise RuntimeError(f'恢复文件名有冲突: {source.name} → {target.name}')
                if time.monotonic() >= deadline:
                    return False
                if qbc.torrents_rename_file(torrent_hash=torrent_hash, old_path=current[index], new_path=old_path) is False:
                    raise RuntimeError('qB 未接受文件名恢复')
        skip_indexes = metadata['skip_indexes']
        if skip_indexes:
            if time.monotonic() >= deadline:
                return False
            if qbc.torrents_file_priority(torrent_hash=torrent_hash, file_ids=skip_indexes, priority=0) is False:
                raise RuntimeError('qB 未接受文件跳过请求')
        if skip_indexes or current != metadata['file_renames']:
            if time.monotonic() >= deadline:
                return False
            restored = self._get_torrent_files(downloader_obj, torrent_hash, force_refresh=True)
            if ({str(file.index): file.name for file in restored} != metadata['file_renames']
                    or not set(skip_indexes) <= {file.index for file in restored if file.priority == 0}):
                raise RuntimeError('重建后文件路径或跳过索引未确认')
        if time.monotonic() >= deadline:
            return False
        self._files_cache.pop(torrent_hash, None)
        paused = set(self._threshold_paused_hashes() or ())
        paused.add(torrent_hash)
        self._save_threshold_paused(paused, [session])
        if not metadata.get('files'):
            if self._upload_blocked(downloader_obj, session, refresh=True):
                return False
        if time.monotonic() >= deadline:
            return False
        if self._spool_blocked():
            return False
        if time.monotonic() >= deadline:
            return False
        if qbc.torrents_recheck(torrent_hashes=torrent_hash) is False:
            raise RuntimeError('qB 未接受校验')
        if time.monotonic() >= deadline:
            return False
        self._record_recheck(torrent_hash, metadata.get('moved', []), rebuilt=True)
        rebuilt = dict(self.get_data('partfile_rebuilt') or {})
        rebuilt[torrent_hash] = {'ts': time.time(), 'orig_added_on': metadata['orig_added_on'],
                                 'added_on': getattr(session, 'added_on', 0)}
        if time.monotonic() >= deadline:
            return False
        if self.save_data('partfile_rebuilt', rebuilt) is False:
            return False
        rest = {key: value for key, value in pending.items() if key != torrent_hash}
        if time.monotonic() >= deadline or self.save_data('partfile_pending', rest) is False:
            return False
        pending.pop(torrent_hash)
        for path in (*leases, backup):
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                logger.warning(f"重建已完成，清理占位文件失败: {path}: {error}")
        return True

    def _recover_partfile_pending(self, downloader_obj, downloader_name, *, deadline=math.inf):
        pending = dict(self.get_data('partfile_pending') or {})
        blocked = set()
        dirty = False
        for torrent_hash, metadata in list(pending.items()):
            if metadata['downloader'] != downloader_name:
                continue
            blocked.add(torrent_hash)
            try:
                if time.monotonic() >= deadline:
                    continue
                if self._finish_partfile_rebuild(downloader_obj, torrent_hash, pending, deadline=deadline):
                    logger.info(f"已补偿恢复中断的 partfile 会话: {torrent_hash}")
            except Exception as error:
                if time.monotonic() >= deadline:
                    continue
                metadata = pending[torrent_hash]
                fails = int(metadata.get('fail_count', 0) or 0) + 1
                metadata['fail_count'] = fails
                pending[torrent_hash] = metadata
                dirty = True
                logger.warning(f"partfile 会话仍待恢复 (第{fails}次): {torrent_hash}: {error}")
                if fails == 3:
                    self._send('error', "⚠️ partfile 重建恢复连续失败",
                               f"下载器: {downloader_name}\nHash: {torrent_hash}\n错误: {error}")
        if dirty:
            self.save_data('partfile_pending', pending)
        return blocked

    def _rebuild_corrupt_partfile_torrent(self, downloader_obj, torrent, files, skip_indexes: list, prefix: str,
                                          *, deadline=math.inf) -> bool:
        if time.monotonic() >= deadline:
            return False
        torrent_hash = torrent.hash
        save_path = getattr(torrent, 'save_path', '') or ''
        if (not re.fullmatch(r'[0-9a-fA-F]{40}|[0-9a-fA-F]{64}', torrent_hash) or not os.path.isdir(save_path)
                or not files or self._recovery_count >= self.MAX_RECHECK_PER_RUN or self._spool_blocked()
                or self._upload_blocked(downloader_obj, torrent, refresh=True)):
            return False
        try:
            pending = dict(self.get_data('partfile_pending') or {})
            if torrent_hash in pending:
                return False
            rebuilt = (self.get_data('partfile_rebuilt') or {}).get(torrent_hash, 0)
            last_ts = rebuilt.get('ts', 0) if isinstance(rebuilt, dict) else rebuilt
            if last_ts and time.time() - float(last_ts) < self.PARTFILE_REBUILD_COOLDOWN:
                return False
            if time.monotonic() >= deadline:
                return False
            raw_bytes = downloader_obj.qbc.torrents_export(torrent_hash=torrent_hash)
            if not self._valid_torrent_hash(raw_bytes, torrent_hash):
                logger.warning(f'{prefix}导出种子的 infohash 不符，已取消重建 {torrent.name}')
                return False
            if time.monotonic() >= deadline:
                return False
            self._atomic_write(self.PARTFILE_BACKUP_DIR / f'rebuild_{torrent_hash}.torrent', raw_bytes)
            added_on = getattr(torrent, 'added_on', 0) or 0
            old_added_on = (rebuilt.get('orig_added_on', 0) if isinstance(rebuilt, dict)
                            and rebuilt.get('added_on', added_on) == added_on else 0)
            pending[torrent_hash] = {
                'downloader': self._current_downloader, 'phase': 'remove_old', 'save_path': save_path,
                'temp_path': self._temp_path, 'name': torrent.name, 'added_on': added_on,
                'completion_on': getattr(torrent, 'completion_on', 0),
                'files': [vars(file) for file in files],
                'moved': sorted(self._evidence_cache[torrent_hash]['moved']),
                'category': getattr(torrent, 'category', '') or '', 'tags': getattr(torrent, 'tags', '') or '',
                'seq_dl': bool(getattr(torrent, 'seq_dl', False)),
                'orig_added_on': min(filter(None, (old_added_on, added_on)), default=0),
                'skip_indexes': sorted(set(skip_indexes)), 'tops': sorted(self._file_tops(files)),
                'file_renames': {str(self._file_index(file, index)): file.name for index, file in enumerate(files)},
            }
            if self.save_data('partfile_pending', pending) is False:
                return False
            if not self._finish_partfile_rebuild(downloader_obj, torrent_hash, pending, deadline=deadline):
                return False
            try:
                setattr(torrent, 'state', 'checkingDL')
            except Exception:
                pass
            dl_key = getattr(self, '_current_downloader', '') or 'default'
            (self._qb_error_reasons.get(dl_key) or {}).pop(torrent.name, None)
            logger.info(f"{prefix}检测到 qB partfile 句柄损坏，已无损重建会话并启动重新校验: {torrent.name}")
            self._events['synced'].append(
                f"• {self._name(torrent.name)}\n  已重建会话并启动重新校验，校验后按空间预算恢复下载")
            return True
        except Exception as e:
            logger.error(f"{prefix}partfile 重建中断: {torrent.name}, 错误: {e}")
            return False

    def _handle_error_torrents(self, downloader_obj, torrents, downloader_name):
        if not self._enable_error_handle or time.monotonic() >= self._cleanup_deadline:
            return 0, []
        prefix = '【功能7-错误种子】'
        now = time.time()
        records = dict(self.get_data('error_torrents') or {})
        reasons = self._refresh_qb_error_reasons(downloader_obj, downloader_name)
        free = self._get_free_space_gb(downloader_obj)
        removed, failed = 0, []
        for torrent in torrents:
            if time.monotonic() >= self._cleanup_deadline:
                break
            torrent_hash = torrent.hash
            state = torrent.state.lower()
            if state.startswith('checking') or torrent_hash in self._handled_this_run | self._pending_hashes():
                continue
            if state not in ('error', 'missingfiles'):
                records.pop(torrent_hash, None)
                continue
            record = records.setdefault(torrent_hash, {'first': now})
            record.setdefault('first', now)
            if self._upload_blocked(downloader_obj, torrent):
                continue
            guard = self._evidence_cache[torrent_hash]
            moved = guard['moved']
            if moved and (not self._enable_moved_clean or moved == guard['media']):
                continue
            reason = self._error_for_torrent(downloader_obj, torrent, reasons)
            record['reason'] = reason.get('category', '')
            entry = self._recovery_entry(torrent_hash)
            if entry['attempts'] >= 3 and not record.get('notified'):
                self._send('error', '下载任务多次校验仍报错', self._name(torrent.name))
                record['notified'] = True
            if (not self._disk_capacity(free) or self._spool_blocked()
                    or record['reason'] == 'nospace'):
                continue
            if (not moved and self._error_timeout_hours > 0 and now - record['first'] >= self._error_timeout_hours * 3600
                    and getattr(torrent, 'progress', 0) < 1 and not self._get_exclude_reason(torrent)
                    and not self._recent_partfile_error(reason) and removed + len(failed) < self._max_zero_seed_process):
                deleted, failure = self._replace_torrent(downloader_obj, torrent, torrents, '持续报错', prefix)
                if deleted:
                    removed += 1
                    records.pop(torrent_hash, None)
                if failure and failure.get('status') != 'pending':
                    failed.append(failure)
                continue
            files = self._get_torrent_files(downloader_obj, torrent_hash)
            self._recover_torrent(downloader_obj, torrent, files, reason, moved, prefix, deadline=self._cleanup_deadline)
        self._save_error_records(records)
        return removed, failed

    def _save_error_records(self, records: dict):
        try:
            self.save_data('error_torrents', records)
        except Exception as e:
            logger.debug(f"【功能7-错误种子】保存记录失败: {e}")

    def _fetch_qb_server_state(self, qb_client) -> dict:
        """增量拉取 qB maindata 的 server_state，避免每次传 rid=0 让 qB 序列化返回全量种子列表"""
        key = id(qb_client)
        rid = self._maindata_rid.get(key, 0)
        cached = dict(self._maindata_state.get(key) or {})
        response = qb_client._request(http_method='POST', api_namespace='sync',
                                       api_method='maindata', data={'rid': rid})
        try:
            response_data = response.json()
        except Exception:
            response_data = json.loads(response.text)
        if not isinstance(response_data, dict):
            return cached
        if response_data.get('full_update'):
            cached = {}
        cached.update(response_data.get('server_state') or {})
        if 'rid' in response_data:
            self._maindata_rid[key] = int(response_data['rid'])
        self._maindata_state[key] = cached
        return cached

    def _get_free_space_gb(self, downloader_obj) -> Optional[float]:
        try:
            state = self._fetch_qb_server_state(downloader_obj.qbc)
            free = state.get('free_space_on_disk')
            return float(free) / 1024 ** 3 if self._valid_counter(free) else None
        except Exception:
            return None

    def _check_system_status_once(self, qb_client, check_disk_space=True):
        """
        单次检查系统状态
        :param qb_client: qBittorrent客户端实例
        :param check_disk_space: 是否检测磁盘空间（默认True，如果前面已检测过可设为False）
        """
        try:
            server_state = self._fetch_qb_server_state(qb_client)
            if not server_state:
                return None
            
            # 获取各项指标
            free_space_gb = server_state.get('free_space_on_disk', 0) / (1024**3) if check_disk_space else 0  # 转换为GB
            write_cache_overload = float(server_state.get('write_cache_overload', 0))  # 百分比，确保是数值
            queued_io_jobs = int(server_state.get('queued_io_jobs', 0))  # I/O任务数，确保是整数
            dl_speed = float(server_state.get('dl_info_speed', 0) or 0)
            
            # 判断是否需要限制速度（如果已检测过磁盘空间，则不将其作为限速条件）
            disk_space_insufficient = (free_space_gb < self._disk_space_threshold) if check_disk_space else False
            io_cache_high = write_cache_overload > self._io_cache_threshold
            io_queue_high = queued_io_jobs > self._io_queue_threshold
            should_limit = disk_space_insufficient or io_cache_high or io_queue_high
            
            return {
                'free_space_gb': free_space_gb,
                'write_cache_overload': write_cache_overload,
                'queued_io_jobs': queued_io_jobs,
                'disk_space_insufficient': disk_space_insufficient,
                'io_cache_high': io_cache_high,
                'io_queue_high': io_queue_high,
                'should_limit': should_limit,
                'dl_speed': dl_speed,
            }
            
        except Exception as e:
            logger.debug(f"【功能4-磁盘监控】单次检查异常: {str(e)}")
            return None

    def _continuous_monitor_system(self, qb_client, monitor_duration=30, monitor_interval=3, check_disk_space=True, fast_idle=False):
        """
        持续监测系统状态，确保决策稳定性
        :param qb_client: qBittorrent客户端实例
        :param monitor_duration: 监测时长（秒）
        :param monitor_interval: 监测间隔（秒）
        :param check_disk_space: 是否检测磁盘空间（默认True，如果前面已检测过可设为False）
        :param fast_idle: 当前未限速且首次采样负载远低于阈值一半时，直接快返不再阻塞等待
        """
        # 计算监测次数
        monitor_count = max(1, monitor_duration // monitor_interval)
        actual_duration = monitor_count * monitor_interval
        
        logger.info(f"【功能4-磁盘监控】开始持续监测 {actual_duration} 秒，每 {monitor_interval} 秒检查一次，共 {monitor_count} 次")
        if not check_disk_space:
            logger.info(f"【功能4-磁盘监控】跳过磁盘空间检测（已在优化前检测），仅监测I/O状态")
        
        monitor_results = []
        
        for i in range(monitor_count):
            logger.debug(f"【功能4-磁盘监控】第 {i+1}/{monitor_count} 次检查")
            
            # 单次检查
            result = self._check_system_status_once(qb_client, check_disk_space=check_disk_space)
            if result:
                monitor_results.append(result)
                if check_disk_space:
                    logger.debug(f"【功能4-磁盘监控】第 {i+1} 次检查结果: 磁盘{result['free_space_gb']:.1f}GB, I/O缓存{result['write_cache_overload']:.1f}%, I/O队列{result['queued_io_jobs']}, 需要限速: {result['should_limit']}")
                else:
                    logger.debug(f"【功能4-磁盘监控】第 {i+1} 次检查结果: I/O缓存{result['write_cache_overload']:.1f}%, I/O队列{result['queued_io_jobs']}, 需要限速: {result['should_limit']}")
                if (fast_idle and i == 0 and not result['should_limit']
                        and result['write_cache_overload'] < self._io_cache_threshold * 0.5
                        and result['queued_io_jobs'] < self._io_queue_threshold * 0.5):
                    logger.info(f"【功能4-磁盘监控】首次采样I/O负载极低（缓存{result['write_cache_overload']:.1f}%，队列{result['queued_io_jobs']}），跳过持续等待")
                    break
            else:
                logger.warning(f"【功能4-磁盘监控】第 {i+1} 次检查失败")
            
            # 如果不是最后一次检查，等待指定间隔
            if i < monitor_count - 1:
                time.sleep(monitor_interval)
        
        if not monitor_results:
            logger.error(f"【功能4-磁盘监控】所有监测都失败，无法做出决策")
            return None, None, None
        
        # 计算平均值用于显示
        avg_free_space = sum(r['free_space_gb'] for r in monitor_results) / len(monitor_results) if check_disk_space else 0
        avg_cache_overload = sum(r['write_cache_overload'] for r in monitor_results) / len(monitor_results)
        avg_io_jobs = sum(r['queued_io_jobs'] for r in monitor_results) / len(monitor_results)
        
        logger.info(f"【功能4-磁盘监控】持续监测完成，共 {len(monitor_results)} 次有效检查")
        logger.info(f"【功能4-磁盘监控】平均状态:")
        if check_disk_space:
            logger.info(f"  - 磁盘剩余空间: {avg_free_space:.2f}GB (阈值: {self._disk_space_threshold}GB)")
        logger.info(f"  - 写入缓存过载: {avg_cache_overload:.1f}% (阈值: {self._io_cache_threshold}%)")
        logger.info(f"  - 队列I/O任务: {avg_io_jobs:.0f} (阈值: {self._io_queue_threshold})")
        
        # 决策规则：使用平均值与阈值对比（如果已检测过磁盘空间，则不将其作为限速条件）
        disk_space_insufficient_avg = (avg_free_space < self._disk_space_threshold) if check_disk_space else False
        io_cache_high_avg = avg_cache_overload > self._io_cache_threshold
        io_queue_high_avg = avg_io_jobs > self._io_queue_threshold
        final_should_limit = disk_space_insufficient_avg or io_cache_high_avg or io_queue_high_avg

        logger.info(
            f"【功能4-磁盘监控】最终决策: {'需要限速' if final_should_limit else '无需限速'}"
        )
        
        # 准备通知消息的数据
        notification_data = {
            'monitor_count': len(monitor_results),
            'avg_free_space': avg_free_space,
            'avg_cache_overload': avg_cache_overload,
            'avg_io_jobs': avg_io_jobs,
            'disk_issues': sum(1 for r in monitor_results if r['disk_space_insufficient']) if check_disk_space else 0,
            'cache_issues': sum(1 for r in monitor_results if r['io_cache_high']),
            'queue_issues': sum(1 for r in monitor_results if r['io_queue_high']),
            'avg_dl_speed': sum(r.get('dl_speed', 0) for r in monitor_results) / len(monitor_results),
        }
        
        return final_should_limit, notification_data, monitor_results

    # I/O 自适应限速：过载时按当前速度的比例降速，恢复后逐步提速，避免一刀切降到极低速度白白浪费带宽
    IO_LIMIT_FACTOR = 0.6
    IO_LIMIT_MIN_KBPS = 5 * 1024
    IO_LIMIT_STEP_UP = 2.0
    IO_LIMIT_RELEASE_KBPS = 200 * 1024
    # 连续几轮过载才开始降速（短暂的写盘高峰几分钟内会自行消化）
    IO_LIMIT_CONFIRM_RUNS = 2
    # 降速后 I/O 指标至少下降这么多才算有效，否则说明压力不是下载写入造成的
    IO_LIMIT_EFFECTIVE_RATIO = 0.7
    # 降速无效而解除后，这段时间内不再因 I/O 降速
    IO_LIMIT_BLOCK_SECONDS = 3600

    @staticmethod
    def _meta_q_text(meta: dict, data: dict) -> str:
        return f"{meta.get('q') or 0:.0f} → {data['avg_io_jobs']:.0f}，写入缓存 {meta.get('cache') or 0:.0f}% → {data['avg_cache_overload']:.0f}%"

    @staticmethod
    def _fmt_kbps(kbps: float) -> str:
        return f"{kbps / 1024:.1f}MB/s" if kbps >= 1024 else f"{kbps:.0f}KB/s"

    def _monitor_disk_and_io(self, downloader_obj, downloader_name, torrents=None):
        """
        I/O 监控（自适应限速）：持续监测写入缓存和 I/O 队列，
        连续2轮过载才把下载限速设为当前实际速度的60%（不低于5MB/s）；
        降速后压力明显下降但仍过载则继续下调，压力没下降说明不是下载写入造成的，直接解除并1小时内不再降速；
        校验期间仅队列过载时观察一轮，写缓存过载仍按连续次数降速。恢复后逐步解除。
        只管理本功能设置的限速；磁盘空间不足或手动设置的限速不干预。
        """
        prefix = "【功能4-IO监控】"
        if not self._enable_disk_monitor:
            logger.info(f"{prefix}功能已禁用，跳过")
            return False
        qb_client = getattr(downloader_obj, 'qbc', None)
        if not qb_client:
            return False
        try:
            current_limit = float((downloader_obj.get_speed_limit() or (0, 0))[0] or 0)
        except Exception as e:
            logger.warning(f"{prefix}获取当前限速失败: {e}")
            return False
        try:
            state = dict(self.get_data('io_limit') or {})
        except Exception:
            state = {}
        io_limit = state.get(downloader_name)
        try:
            meta_all = dict(self.get_data('io_meta') or {})
        except Exception:
            meta_all = {}
        meta = dict(meta_all.get(downloader_name) or {})

        def save_state():
            meta_all[downloader_name] = meta
            try:
                self.save_data('io_limit', state)
                self.save_data('io_meta', meta_all)
            except Exception as e:
                logger.debug(f"{prefix}保存限速记录失败: {e}")

        if io_limit and abs(current_limit - io_limit) > 1:
            logger.info(f"{prefix}限速已被其它来源改为 {self._fmt_kbps(current_limit)}，不再由I/O监控管理")
            state.pop(downloader_name, None)
            save_state()
            io_limit = None
        if not io_limit and current_limit > 0:
            logger.info(f"{prefix}当前已有其它限速 {self._fmt_kbps(current_limit)}（磁盘空间不足或手动设置），I/O监控不干预")
            return False

        should_limit, data, _ = self._continuous_monitor_system(
            qb_client, self._monitor_duration, self._monitor_interval, check_disk_space=False, fast_idle=not bool(io_limit))
        if should_limit is None:
            return False
        avg_speed_kbps = (data.get('avg_dl_speed') or 0) / 1024
        load = (f"写入缓存 平均 {data['avg_cache_overload']:.0f}%（阈值 {self._io_cache_threshold}%）\n"
                f"I/O 队列 平均 {data['avg_io_jobs']:.0f}（阈值 {self._io_queue_threshold}）")

        now = time.time()
        queue_only = False
        if should_limit:
            checking = [t for t in (torrents or []) if 'checking' in (getattr(t, 'state', '') or '').lower()]
            if not checking:
                try:
                    checking = list(qb_client.torrents_info(status_filter='checking') or [])
                except Exception:
                    checking = []
            queue_only = bool(checking or self._rechecked_this_run) and data['avg_cache_overload'] <= self._io_cache_threshold
            if queue_only and not meta.get('checking_observed'):
                meta['checking_observed'] = True
                save_state()
                logger.info(f"{prefix}校验期间仅队列过载，观察一轮并保留限速")
                return False
        if (not should_limit or not queue_only) and meta.pop('checking_observed', None):
            save_state()

        if should_limit and not io_limit:
            if now < meta.get('block_until', 0):
                logger.info(f"{prefix}I/O过载，但上次降速无效（压力不是来自下载写入），"
                            f"{int((meta['block_until'] - now) / 60)}分钟内不再降速")
                return False
            meta['strikes'] = meta.get('strikes', 0) + 1
            if meta['strikes'] < self.IO_LIMIT_CONFIRM_RUNS:
                logger.info(f"{prefix}I/O过载（连续第{meta['strikes']}轮），"
                            f"连续{self.IO_LIMIT_CONFIRM_RUNS}轮过载才降速，短暂的写盘高峰通常几分钟内自行消化")
                save_state()
                return False

        if should_limit and not queue_only and io_limit and meta.get('q') is not None:
            effective = (data['avg_io_jobs'] < meta['q'] * self.IO_LIMIT_EFFECTIVE_RATIO
                         or data['avg_cache_overload'] < meta.get('cache', 0) * self.IO_LIMIT_EFFECTIVE_RATIO)
            if not effective:
                meta_prev = dict(meta)
                if not self._set_download_speed_limit(downloader_obj, 0):
                    return False
                state.pop(downloader_name, None)
                meta.update({'strikes': 0, 'q': None, 'cache': None, 'block_until': now + self.IO_LIMIT_BLOCK_SECONDS})
                save_state()
                logger.info(f"{prefix}降速到 {self._fmt_kbps(io_limit)} 后I/O压力没有明显下降"
                            f"（队列 {self._meta_q_text(meta_prev, data)}），压力不是来自下载写入（多为校验、整理搬运或做种读取），"
                            f"解除限速，{self.IO_LIMIT_BLOCK_SECONDS // 60}分钟内不再因I/O降速")
                self._send('limit', f"✅ {self._notify_prefix}｜降速无效，已解除限速",
                           f"{load}\nI/O 压力不是下载写入造成的，限速 {self._fmt_kbps(io_limit)} → 不限速")
                return True

        if should_limit:
            base = min(io_limit, max(avg_speed_kbps, self.IO_LIMIT_MIN_KBPS)) if io_limit else max(avg_speed_kbps, self.IO_LIMIT_MIN_KBPS)
            target = max(int(base * self.IO_LIMIT_FACTOR), self.IO_LIMIT_MIN_KBPS)
            if io_limit and target >= io_limit:
                logger.info(f"{prefix}I/O仍过载，已在最低限速 {self._fmt_kbps(io_limit)}，保持")
                return True
            if not self._set_download_speed_limit(downloader_obj, target * 1024):
                return False
            state[downloader_name] = target
            meta.update({'strikes': 0, 'q': data['avg_io_jobs'], 'cache': data['avg_cache_overload']})
            save_state()
            logger.warning(f"{prefix}I/O过载，下载限速 {self._fmt_kbps(io_limit) if io_limit else '不限速'} → {self._fmt_kbps(target)}"
                           f"（当前实际速度约 {self._fmt_kbps(avg_speed_kbps)}）")
            if not io_limit:
                self._send('limit', f"🐢 {self._notify_prefix}｜磁盘 I/O 压力过高，已降速",
                           f"{load}\n下载限速 {self._fmt_kbps(target)}（原速度约 {self._fmt_kbps(avg_speed_kbps)}）\n"
                           f"I/O 恢复后每轮逐步提速，直到解除")
            return True

        if meta.get('strikes'):
            meta['strikes'] = 0
            save_state()
        if not io_limit:
            logger.info(f"{prefix}I/O正常，无需限速")
            return False
        light_load = (data['avg_cache_overload'] < self._io_cache_threshold * 0.5
                      and data['avg_io_jobs'] < self._io_queue_threshold * 0.5)
        target = int(io_limit * self.IO_LIMIT_STEP_UP)
        # 负载已明显降低（低于阈值一半）直接解除，否则每轮翻倍提速，尽快回到满速
        if target >= self.IO_LIMIT_RELEASE_KBPS or light_load:
            if not self._set_download_speed_limit(downloader_obj, 0):
                return False
            state.pop(downloader_name, None)
            meta.update({'q': None, 'cache': None})
            save_state()
            logger.info(f"{prefix}I/O已恢复，解除限速（原 {self._fmt_kbps(io_limit)}）")
            self._send('limit', f"✅ {self._notify_prefix}｜磁盘 I/O 已恢复，已解除限速",
                       f"{load}\n下载限速 {self._fmt_kbps(io_limit)} → 不限速")
            return True
        if not self._set_download_speed_limit(downloader_obj, target * 1024):
            return False
        state[downloader_name] = target
        save_state()
        logger.info(f"{prefix}I/O正常，逐步提速 {self._fmt_kbps(io_limit)} → {self._fmt_kbps(target)}")
        return True

    def _set_download_speed_limit(self, downloader_obj, speed_limit_bytes):
        """
        设置下载器速度限制
        """
        try:
            if self._spool_blocked():
                return False
            speed_limit_kbps = int(speed_limit_bytes / 1024)  # 转换为KB/s
            logger.info(f"【功能4-磁盘监控】设置下载速度限制: {speed_limit_bytes} bytes/s ({speed_limit_kbps}KB/s)")
            
            # 获取当前的上传速度限制
            try:
                current_download_limit, current_upload_limit = downloader_obj.get_speed_limit()
                logger.debug(f"【功能4-磁盘监控】当前速度限制 - 下载: {current_download_limit}KB/s, 上传: {current_upload_limit}KB/s")
            except Exception as e:
                logger.warning(f"【功能4-磁盘监控】获取当前速度限制失败: {str(e)}")
                current_download_limit, current_upload_limit = 0, 0
            
            # 使用下载器的set_speed_limit方法设置速度限制
            success = downloader_obj.set_speed_limit(
                download_limit=speed_limit_kbps,
                upload_limit=current_upload_limit
            )
            
            if success:
                logger.info(f"【功能4-磁盘监控】下载速度限制设置成功: {speed_limit_kbps}KB/s")
                return True
            else:
                logger.error(f"【功能4-磁盘监控】下载速度限制设置失败")
                return False
                
        except Exception as e:
            logger.error(f"【功能4-磁盘监控】设置下载速度限制失败: {str(e)}")
            import traceback
            logger.error(f"【功能4-磁盘监控】设置速度限制异常详情: {traceback.format_exc()}")
            return False

    def _refresh_spool(self, *, read_only=False, own_reservation=0):
        if not self._enable_spool_guard and not self._quick_mode:
            return self._spool_admit_bytes if read_only else None
        states = self.get_data('spool_backpressure_state') or {}
        state = dict(states.get(self._current_downloader, {}))
        before = dict(state)
        frozen = state.get('frozen', False)
        raw_available = 0
        try:
            sample = json.loads(Path(self._spool_status_file).read_text(encoding='utf-8'))
            stamp = self._timestamp(sample['sampled_at'])
            age = time.time() - stamp
            maximum = int(sample['max_bytes'])
            used = int(sample.get('current_used', sample.get('used_bytes', sample.get('current_used_bytes'))))
            rejected = sample['admission_rejected']
            last = state.get('sampled_at', 0)
            if (not 0 <= age <= 60 or stamp < last or maximum <= 0 or used < 0 or type(rejected) is not bool
                    or sample.get('complete', True) is not True):
                raise ValueError('采样过期、回退或字段不完整')
            rejects = int(sample.get('rejected_total', sample.get('rejection_count', 0)))
            reject_ts = self._timestamp(sample.get('last_rejected_at') or sample.get('last_enospc_at'))
            new_reject = (rejects != state.get('rejects', rejects) or reject_ts > state.get('reject_ts', 0))
            if (rejects < 0 or state.get('had_counter') and not any(key in sample for key in ('rejected_total', 'rejection_count'))
                    or state.get('reject_ts', 0) and reject_ts < state['reject_ts']):
                raise ValueError('缺失拒写计数或拒写时间回退')
            pressure = (used / maximum >= self._spool_stop_ratio or rejected or new_reject
                        or sample.get('frozen') or sample.get('guard_frozen'))
            if pressure:
                frozen = True
                state['low_samples'] = 0
            elif frozen and stamp > last:
                state['low_samples'] = state.get('low_samples', 0) + 1 if used / maximum <= 0.75 else 0
                if state['low_samples'] >= 2:
                    frozen = False
                    state['thawing'] = True
                    if not read_only:
                        self._spool_thaw_slots = 2
            elif frozen and used / maximum > 0.75:
                state['low_samples'] = 0
            state.update(sampled_at=stamp, rejects=rejects, reject_ts=reject_ts,
                         had_counter='rejected_total' in sample or 'rejection_count' in sample)
            margin = (age + self._spool_schedule_seconds) * self._spool_max_write_mbps * 1024 ** 2
            in_flight = max(int(sample.get('in_flight_completing', 0)), getattr(self, '_completing_bytes', 0))
            raw_available = (maximum * self._spool_stop_ratio - used - in_flight - margin
                             - (self._spool_reserved - own_reservation))
        except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError) as error:
            if not frozen:
                logger.warning(f'上传水位不可用，冻结下载: {error}')
            frozen = True
            state['low_samples'] = 0
        if read_only:
            return 0 if frozen or state.get('thawing') else raw_available
        self._spool_admit_bytes = 0 if frozen else max(0, raw_available)
        states[self._current_downloader] = state
        state['frozen'] = self._spool_frozen = bool(frozen)
        if state.get('thawing') and self._spool_thaw_slots is None:
            self._spool_thaw_slots = 2
        if state != before:
            self.save_data('spool_backpressure_state', states)

    def _spool_blocked(self):
        self._refresh_spool()
        return self._spool_frozen or self._spool_admit_bytes <= 0

    def _start_guarded(self, downloader_obj, torrent, weight=None, metadata=False, *,
                       disk_available=None, occupied=None, paused_by_plugin=None, probing=False, deadline=math.inf,
                       sunk_recovery=False, block_escaped_reclaim=False, escaped_new_quota_blocked=False):
        key = torrent.hash
        self._last_start_escaped_new = False
        self._last_start_status = 'rejected'
        self._last_start_reason = 'guard'
        self._last_start_detail = None
        self._last_start_key = key
        if time.monotonic() >= deadline:
            self._last_start_reason = 'deadline'
            return False
        try:
            if self._zombie_resume_suppressed(torrent, downloader_obj, deadline=deadline):
                self._last_start_detail = 'zombie_suppressed'
                return False
            return self._try_start(downloader_obj, torrent, weight, metadata, disk_available, occupied,
                                   paused_by_plugin, probing, deadline, sunk_recovery=sunk_recovery,
                                   block_escaped_reclaim=block_escaped_reclaim,
                                   escaped_new_quota_blocked=escaped_new_quota_blocked)
        except Exception:
            if time.monotonic() < deadline:
                raise
            return False
        finally:
            if self._last_start_status == 'rejected' and time.monotonic() >= deadline:
                self._last_start_reason = 'deadline'
                self._last_start_detail = None

    def _try_start(self, downloader_obj, torrent, weight, metadata, disk_available, occupied,
                   paused_by_plugin, probing, deadline, *, sunk_recovery=False, block_escaped_reclaim=False,
                   escaped_new_quota_blocked=False):
        key = torrent.hash
        if not self._quick_mode:
            self._inc_metric('admission', 'attempts', 1)
        if self._uncertain_start or key in self._attempted_starts:
            return False
        self._attempted_starts.add(key)
        if self._hard_cooling(torrent):
            self._last_start_detail = 'slow_hard_cooldown'
            return False
        if self._trial_cooling(torrent):
            self._last_start_detail = 'slow_trial_cooldown'
            return False
        if key in self._pending_hashes():
            self._last_start_detail = 'pending'
            return False
        if (self._emergency_low_disk or key in self._protected_hashes | self._external_gone_hashes
                or key in self._removed_hashes):
            self._last_start_detail = 'protected'
            return False
        if self._spool_blocked() or self._spool_thaw_slots == 0:
            self._last_start_detail = 'spool'
            return False
        probe_owned = self._probe_owned(torrent)
        recovering = self._quick_mode and key in self._quick_guard_checks
        new_start = not recovering and not metadata and key not in (paused_by_plugin or ()) and (
            probe_owned or self._is_add_stopped_new(torrent))
        fallback = self._quick_mode and key in (paused_by_plugin or ())
        def admission_cost(task):
            zero_payload = self._is_zero_payload_start(task)
            meta_exempt = zero_payload and self._zero_payload_meta_exempt(task)
            zero_payload_paused = key in (paused_by_plugin or ()) and zero_payload and not meta_exempt
            zero_payload_guard = recovering and zero_payload and not meta_exempt
            counted = new_start or zero_payload_paused or zero_payload_guard
            return counted or metadata or (fallback and not meta_exempt), counted

        if admission_cost(torrent)[0] and not self._admission_slots():
            self._last_start_reason = 'quota'
            return False
        if self._quick_mode:
            if time.monotonic() >= deadline:
                self._last_start_reason = 'deadline'
                return False
            try:
                current = self._session(downloader_obj.qbc, key)
            except Exception:
                current = None
            if time.monotonic() >= deadline:
                return False
            if not current or current.added_on != torrent.added_on or not self._unfinished_pause(current):
                self._last_start_detail = 'session_changed'
                return False
            if (current.save_path != torrent.save_path or current.name != torrent.name
                    or self._schedule_paths(current) != self._schedule_paths(torrent)
                    or self._get_exclude_reason(current)
                    or fallback and self._threshold_owners().get(key) != current.added_on
                    or not (fallback or recovering or self._probe_owned(current) or self._is_add_stopped_new(current))):
                self._last_start_detail = 'owner_changed'
                return False
            if time.monotonic() >= deadline:
                self._last_start_reason = 'deadline'
                return False
            torrent = current
            self._checked_new.add(key)
        if not isinstance(occupied, _PathIndex):
            owners = self._occupied_paths(downloader_obj, self._ownership_torrents, deadline=deadline)
            if owners is None:
                return False
            owners.update(occupied or ())
        else:
            owners = occupied
        if not metadata:
            # 超预算季包在预筛已查询历史。启动时重新取 qB 快照并复核本地文件、目标和回执。
            prefetched = self._window_records.pop(key, None)
            if prefetched is not None:
                identity, records = prefetched
                files = self._get_torrent_files(downloader_obj, key, force_refresh=True)
                if time.monotonic() >= deadline:
                    return False
                if not files or self._file_identity(files) != identity:
                    self._protected_hashes.add(key)
                    return False
                # 持久化模型需重新查询，非 ORM 适配器仅提供本次核验的内存快照。
                from app.db.models.transferhistory import TransferHistory
                if hasattr(TransferHistory, '__table__'):
                    records = None
                blocked = self._upload_blocked(downloader_obj, torrent, refresh=True, files=files, records=records)
            else:
                blocked = self._upload_blocked(downloader_obj, torrent, refresh=True)
            if time.monotonic() >= deadline:
                return False
            if blocked:
                self._last_start_detail = 'upload_blocked' if self._files_cache.get(key, (None, ()))[1] else 'files'
                return False
            guard = self._evidence_cache[key]
            if fallback and (guard['side_blocked'] or guard['backlog'] or not guard['media']):
                return False
            if recovering and (guard['side_blocked'] or not self._quick_guard_checks[key] <= guard['moved']):
                return False
            if guard['media'] and guard['moved'] >= guard['media']:
                self._moved_shells[key] = torrent
                self._last_start_reason = 'all_moved'
                if self._quick_mode:
                    if time.monotonic() >= deadline:
                        return False
                    if not sunk_recovery:
                        self._defer_new(torrent, 'all_moved')
                    self._queue_moved_shell(torrent, 'quick')
                return False
            if self._quick_mode and guard['moved']:
                if time.monotonic() >= deadline:
                    self._last_start_reason = 'deadline'
                    return False
                if self._path_conflict(self._schedule_paths(torrent), owners, key):
                    self._last_start_reason = 'path_conflict'
                    return False
            if guard['moved'] and not self._skip_moved_files_verified(
                    downloader_obj, torrent, guard['moved'], fresh=True, deadline=deadline):
                self._last_start_reason = self._last_skip_reason or 'priority'
                return False
            info = self._remaining_download_info(downloader_obj, torrent)
            if time.monotonic() >= deadline:
                return False
            if not info or not math.isfinite(info[0]) or info[0] <= 0:
                self._last_start_reason = 'all_moved' if guard['moved'] else 'no_demand'
                return False
            if fallback:
                files = self._get_torrent_files(downloader_obj, key)
                if (info[3] is None or not files or any(not getattr(f, 'identity_known', True) for f in files)
                        or any(not self._valid_file_evidence(f) or f.size <= 0 or f.index in guard['moved']
                               for f in files if f.priority)):
                    self._last_start_reason = 'files'
                    return False
            weight = info[0] if probing else self._effective_download_weight(
                downloader_obj, torrent, info, paused_by_plugin or set())
            if not self._running_file_evidence_known(key, info):
                self._last_start_reason = 'files'
                return False
            escaped = self._schedule_entries('meta_escaped_reclaim').get(key, {})
            if escaped.get('added_on') == torrent.added_on and self._sunk_bytes(torrent) < self.SUNK_MIN_BYTES:
                if block_escaped_reclaim or escaped_new_quota_blocked:
                    self._last_start_reason = 'disk_recovery'
                    self._last_start_detail = 'escaped_reclaim_blocked' if block_escaped_reclaim else 'high_sunk_new_cap'
                    return False
                self._last_start_escaped_new = True
        if time.monotonic() >= deadline:
            return False
        if (disk_available is None or disk_available == math.inf) and not self._quick_mode:
            disk_available = self._standalone_available_bytes(downloader_obj, exclude_hash=key)
        if disk_available is not None and (not self._valid_epoch(disk_available)
                                           or (weight or 0) > min(disk_available, self._spool_admit_bytes)):
            self._last_start_reason = 'budget'
            return False
        paths = self._schedule_paths(torrent) if metadata or probing else self._main_paths(torrent)
        if ((not paths and not metadata) or
                (self._path_conflict(paths, owners, key) and
                 (metadata or probing or not self._resume_path_clear(
                     downloader_obj, torrent, paths, owners, paused_by_plugin, final=True)))):
            self._last_start_reason = 'path_conflict'
            return False
        if probing and self._spool_thaw_slots is not None:
            return False
        if time.monotonic() >= deadline:
            self._last_start_reason = 'deadline'
            return False
        if self._quick_mode and (self._spool_blocked() or self._spool_thaw_slots is not None
                                 or weight > self._spool_admit_bytes):
            self._last_start_detail = 'spool'
            return False
        if time.monotonic() >= deadline:
            return False
        if self._quick_mode or (not metadata and not probing and self._episode_paths(torrent)):
            try:
                live = self._session(downloader_obj.qbc, key)
            except Exception:
                live = None
            if (not live or live.added_on != torrent.added_on or not self._unfinished_pause(live)
                    or self._session_paths(live) != self._session_paths(torrent) or live.name != torrent.name
                    or self._get_exclude_reason(live)):
                self._last_start_detail = 'session_changed'
                return False
            torrent = live
        if time.monotonic() >= deadline:
            return False
        if not metadata and self._replacement_resume_hold(torrent, paused_by_plugin):
            self._last_start_reason = 'replacement_resume_hold'
            return False
        if fallback and (self._threshold_owners().get(key) != torrent.added_on or time.monotonic() >= deadline):
            return False
        if time.monotonic() >= deadline:
            return False
        if self._quick_mode:
            fresh_free = self._get_free_space_gb(downloader_obj)
            fresh_disk = self._disk_capacity(fresh_free) - self._quick_headroom - self._quick_running_base - self._spool_reserved
            if (time.monotonic() >= deadline or self._spool_blocked()
                    or (weight or 0) > min(fresh_disk, self._spool_admit_bytes - self._quick_spool_base)):
                self._last_start_reason = 'budget'
                return False
        if time.monotonic() >= deadline:
            return False
        # 文件、回执与实时磁盘核验可能跨过 300 秒边界。
        admission, counted = admission_cost(torrent)
        if admission and not self._record_admission():
            self._last_start_reason = 'quota'
            return False
        if time.monotonic() >= deadline:
            if admission:
                self._record_admission(cancel=True)
            return False
        try:
            accepted = downloader_obj.start_torrents(ids=[key])
        except Exception as error:
            logger.warning(f'启动结果未知，回查 qB {key[:10]} ({type(error).__name__})')
            accepted = False
        if not accepted or fallback:
            try:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                current = self._session(downloader_obj.qbc, key)
                if time.monotonic() >= deadline:
                    raise TimeoutError
                same_session = (current and current.added_on == torrent.added_on
                                and self._session_paths(current) == self._session_paths(torrent))
                if (metadata and same_session and self._qb_stop_on_metadata
                        and self._first_int_attr(current, ['size']) > 0 and self._is_zero_payload_start(current)):
                    accepted = True
                elif not accepted and metadata and same_session and current.state.lower() in ('metadl', 'forcedmetadl'):
                    accepted = True
                elif not accepted and same_session and self._is_paused_state(current):
                    if admission:
                        self._record_admission(cancel=True)
                    self._last_start_reason = 'start_failed'
                    return False
                if accepted and fallback and same_session and self._is_paused_state(current):
                    # qB 异步启动通常需数十至数百毫秒切换状态，短轮询确认避免误判 uncertain。
                    for delay in self.QUICK_START_CONFIRM_DELAYS:
                        if time.monotonic() + delay >= deadline:
                            break
                        time.sleep(delay)
                        if time.monotonic() >= deadline:
                            raise TimeoutError
                        current = self._session(downloader_obj.qbc, key)
                        if time.monotonic() >= deadline:
                            raise TimeoutError
                        same_session = (current and current.added_on == torrent.added_on
                                        and self._session_paths(current) == self._session_paths(torrent))
                        if not same_session or not self._is_paused_state(current):
                            break
                if fallback:
                    accepted = bool(same_session and self._is_downloading_state(current))
            except Exception as error:
                accepted = False
                logger.warning(f'启动回查失败 {key[:10]} ({type(error).__name__})')
        if not accepted:
            self._last_start_status = self._last_start_reason = 'uncertain'
            self._uncertain_start = True
        else:
            self._last_start_status = self._last_start_reason = 'started'
            if not self._quick_mode:
                self._inc_metric('admission', 'started', 1)
            self._forget_backoff(key)
        if metadata and admission and (accepted or self._uncertain_start):
            self._schedule_entries('meta_admitted')[key] = dict(added_on=torrent.added_on, ts=self._last_admission_ts)
            self._save_schedule_entries('meta_admitted')
        if accepted and not metadata:
            if self._schedule_entries('meta_admitted').pop(key, None) is not None:
                self._save_schedule_entries('meta_admitted')
            if not probing:
                self._clear_escaped_reclaim_on_start(torrent)
                if (self._enable_download_threshold and self._enable_spool_guard and key in (paused_by_plugin or ())
                        and self._threshold_owners().get(key) == torrent.added_on):
                    spool = self.get_data('spool_paused') or {}
                    tracked = set(spool.get(self._current_downloader, ()))
                    if key in tracked:
                        tracked.remove(key)
                        spool[self._current_downloader] = sorted(tracked)
                        self.save_data('spool_paused', spool)
        if self._spool_thaw_slots is not None:
            self._spool_thaw_slots -= 1
        self._started_paths.update(paths)
        self._occupied_cache.pop(key, None)
        if occupied is not None:
            occupied.update(paths)
        if counted:
            self._new_starts += 1
        self._spool_reserved += weight or 0
        self._start_reservations[key] = (torrent.added_on, weight or 0)
        if accepted and not probing and not metadata and self._zombie_clean_active():
            self._record_zombie_plugin_resume(torrent)
        if accepted and key in (paused_by_plugin or ()):
            try:
                self._track_threshold_resume(torrent)
            except Exception as error:
                logger.warning(f'已启动任务，恢复采样基线保存失败 {key} ({type(error).__name__})')
            if self._fresh_fast_track and not probing and not metadata:
                try:
                    self._track_slow_trial_resume(torrent)
                except Exception as error:
                    logger.warning(f'已启动任务，试跑基线保存失败 {key} ({type(error).__name__})')
        if probe_owned and accepted:
            self._schedule_entries('probe_paused').pop(key, None)
            self._probe_ownership_dirty = True
        return bool(accepted)

    def _apply_spool_guard(self, downloader_obj, torrents):
        if not self._enable_spool_guard:
            return
        self._completing_bytes = 0
        running = [item for item in torrents if self._is_downloading_state(item) and item.progress < 1]
        for torrent in running:
            if torrent.state.lower() in ('metadl', 'forcedmetadl'):
                continue
            files = self._ensure_fresh_files(downloader_obj, torrent)
            self._completing_bytes += sum(file.size for file in files if file.priority and 0.85 <= file.progress < 1)
        blocked = self._spool_blocked()
        paused = set(self._threshold_paused_hashes() or [])
        table = self.get_data('spool_paused') or {}
        tracked = set(table.get(self._current_downloader, [])) & {item.hash for item in torrents if item.progress < 1}
        by_downloader = self.get_data('threshold_paused_owners') or {}
        if self._current_downloader in by_downloader:
            owners = by_downloader[self._current_downloader]
            tracked.intersection_update(item.hash for item in torrents if owners.get(item.hash) == item.added_on)
        if self._fresh_fast_track and tracked:
            trials = self._schedule_entries('slow_trial_state')
            confirmed = {item.hash: item.added_on for item in torrents
                         if item.hash in tracked and self._unfinished_pause(item)
                         and by_downloader.get(self._current_downloader, {}).get(item.hash) == item.added_on
                         and not self._valid_epoch(trials.get(item.hash, {}).get('paused_at'))}
            self._record_confirmed_pauses(confirmed, time.time())
        if self._spool_frozen:
            pending = self._pending_hashes()
            for item in running:
                if item.hash in pending or item.state.lower() not in self.ACTIVE_DOWNLOAD_STATES:
                    continue
                if downloader_obj.stop_torrents(ids=[item.hash]):
                    tracked.add(item.hash)
                    paused.add(item.hash)
            self._protected_hashes.update(tracked)
        elif blocked:
            for item in torrents:
                if item.hash in tracked and item.state.lower() in self.ACTIVE_DOWNLOAD_STATES:
                    tracked.discard(item.hash)
                    paused.discard(item.hash)
        else:
            for item in torrents:
                state = item.state.lower()
                if item.hash not in tracked or state.startswith('checking') or state == 'allocating':
                    continue
                if not self._is_paused_state(item):
                    tracked.discard(item.hash)
                    paused.discard(item.hash)
                elif not self._enable_download_threshold and self._start_guarded(downloader_obj, item):
                    tracked.discard(item.hash)
                    paused.discard(item.hash)
            if not tracked and self._spool_thaw_slots is not None:
                states = self.get_data('spool_backpressure_state') or {}
                states[self._current_downloader]['thawing'] = False
                self.save_data('spool_backpressure_state', states)
        table[self._current_downloader] = sorted(tracked)
        self.save_data('spool_paused', table)
        self._save_threshold_paused(paused, torrents)

    def _cancel_escaped_pending(self, torrent):
        pending = self._schedule_entries('threshold_pause_pending')
        entry = pending.get(torrent.hash, {})
        if entry.get('meta_escaped') and entry.get('added_on') == torrent.added_on:
            pending.pop(torrent.hash)
            self._save_schedule_entries('threshold_pause_pending')

    def _clear_escaped_reclaim_on_start(self, torrent):
        escaped = self._schedule_entries('meta_escaped_reclaim')
        if escaped.get(torrent.hash, {}).get('added_on') == torrent.added_on:
            escaped.pop(torrent.hash)
            self._save_schedule_entries('meta_escaped_reclaim')
        self._escaped_meta_hashes.discard(torrent.hash)
        self._cancel_escaped_pending(torrent)

    def _confirm_escaped_pause(self, torrent, *, marked=False):
        key = torrent.hash
        escaped = self._schedule_entries('meta_escaped_reclaim')
        if not marked and escaped.get(key, {}).get('added_on') != torrent.added_on:
            return
        escaped[key] = dict(added_on=torrent.added_on, paused=True)
        self._save_schedule_entries('meta_escaped_reclaim')
        self._cancel_escaped_pending(torrent)
        waiting = self._schedule_entries('metadata_wait')
        if key in waiting and waiting[key].get('added_on', torrent.added_on) == torrent.added_on:
            waiting.pop(key)
            self._save_schedule_entries('metadata_wait')
        self._metadata_hashes.discard(key)

    def _collect_escaped_metadata(self, torrents):
        waiting = self._schedule_entries('metadata_wait')
        if not waiting and not self._metadata_hashes:
            return
        escaped = self._schedule_entries('meta_escaped_reclaim')
        changed = False
        for task in torrents:
            key = task.hash
            if (task.state.lower() not in self.ACTIVE_DOWNLOAD_STATES
                    or key not in waiting and key not in self._metadata_hashes
                    or waiting.get(key, {}).get('added_on', task.added_on) != task.added_on):
                continue
            self._metadata_hashes.discard(key)
            self._escaped_meta_hashes.add(key)
            escaped[key] = dict(added_on=task.added_on, paused=False)
            waiting.pop(key, None)
            changed = True
        if changed:
            self._save_schedule_entries('meta_escaped_reclaim')
            self._save_schedule_entries('metadata_wait')

    def _release_active_escaped_ownership(self, torrents):
        escaped = self._schedule_entries('meta_escaped_reclaim')
        if not escaped:
            return
        active = [t for t in torrents if t.hash in escaped and escaped[t.hash].get('added_on') == t.added_on
                  and t.state.lower() in self.ACTIVE_DOWNLOAD_STATES]
        if not active:
            return
        name = self._current_downloader
        guards = self._schedule_entries('file_upload_guard')
        owners = self.get_data('threshold_paused_owners') or {}
        scoped = owners.get(name, {})
        paused = set(self._threshold_paused_hashes() or ())
        spool = self.get_data('spool_paused') or {}
        tracked = set(spool.get(name, ()))
        released = set()
        escaped_dirty = False
        for task in active:
            key = task.hash
            guard = guards.get(key, {})
            confirmed = escaped[key].get('paused') or key in paused or scoped.get(key) == task.added_on
            if (guard.get('guard_paused') and guard.get('guard_pause_added_on') == task.added_on
                    and guard.get('added_on') == task.added_on):
                self._clear_guard_pause(guard)
                self._save_guard_ownership(key)
                confirmed = True
            if key in paused or scoped.get(key) == task.added_on:
                released.add(key)
            if key in paused or name not in owners or scoped.get(key) == task.added_on:
                tracked.discard(key)
            if confirmed:
                self._cancel_escaped_pending(task)
            if escaped[key].get('paused') is not False:
                escaped[key]['paused'] = False
                escaped_dirty = True
            self._escaped_meta_hashes.add(key)
        if released:
            self._save_threshold_paused(paused - released, torrents)
        if tracked != set(spool.get(name, ())):
            spool[name] = sorted(tracked)
            self.save_data('spool_paused', spool)
        if escaped_dirty:
            self._save_schedule_entries('meta_escaped_reclaim')

    def _pause_metadata(self, downloader_obj, task, entry, *, deferred=False):
        if deferred and entry.get('deferred_pause_added_on') == task.added_on and entry.get('paused'):
            return True
        try:
            stopped = downloader_obj.stop_torrents(ids=[task.hash])
        except Exception as error:
            logger.warning(f'暂停磁力失败 {task.name}: {error}')
            return False
        if stopped:
            now = time.time()
            entry['active_elapsed'] = entry.get('active_elapsed', 0) + max(0, now - entry.pop('since', now))
            entry['paused'] = True
            if deferred:
                entry['deferred_pause_added_on'] = task.added_on
                self._deferred_magnets[task.hash] = task.added_on
        return stopped

    def _start_metadata_batch(self, downloader_obj, candidates, waiting, active_count, max_starts=None):
        started = 0
        for task in candidates:
            if (active_count >= 2 or self._uncertain_start or time.monotonic() >= self._round_deadline
                    or max_starts is not None and started >= max_starts):
                break
            key = task.hash
            if not self._start_guarded(downloader_obj, task, metadata=True, deadline=self._round_deadline):
                if not self._uncertain_start:
                    continue
            now = time.time()
            if key not in waiting:
                self._new_starts += 1
            entry = waiting.setdefault(key, dict(first=now, attempts=0))
            entry.update(paused=False, since=now, added_on=task.added_on,
                         plugin_started_added_on=task.added_on, stop_on_meta=self._qb_stop_on_metadata)
            entry.pop('deferred_pause_added_on', None)
            if self._uncertain_start:
                entry['uncertain_start'] = True
                break
            entry.pop('uncertain_start', None)
            active_count += 1
            started += 1
        self._metadata_starts += started
        return started

    def _run_deferred_metadata_starts(self, downloader_obj, torrents, *, block_auto_payload=False, max_meta_starts=None):
        """第二阶段只停正在获取元数据的磁力，或启动第一阶段选定的同会话任务。"""
        if block_auto_payload and self._qb_stop_on_metadata:
            return 0
        if not block_auto_payload and not self._deferred_metadata_start:
            return 0
        waiting = self._schedule_entries('metadata_wait')
        active_count = 0
        pending = self._pending_hashes()
        present = {}
        for task in torrents:
            key = task.hash
            if task.state.lower() in ('metadl', 'forcedmetadl'):
                active_count += 1
                if block_auto_payload and key not in pending and key not in self._protected_hashes:
                    now = time.time()
                    entry = waiting.setdefault(key, dict(first=now, attempts=0, since=now, added_on=task.added_on))
                    if entry.get('added_on', task.added_on) == task.added_on:
                        self._metadata_hashes.add(key)
                        self._pause_metadata(downloader_obj, task, entry, deferred=True)
            elif (self._unfinished_pause(task) and self._deferred_magnets.get(key) == task.added_on
                  and key not in pending and key not in self._protected_hashes
                  and self._first_int_attr(task, ['size']) <= 0):
                present[key] = task
        started = 0
        if not block_auto_payload and not self._emergency_low_disk and not self._spool_blocked():
            candidates = [present[key] for key in self._deferred_magnets if key in present]
            started = self._start_metadata_batch(downloader_obj, candidates, waiting, active_count, max_meta_starts)
            self._deferred_metadata_start = False
        self._save_schedule_entries('metadata_wait')
        return started

    def _schedule_metadata(self, downloader_obj, torrents, *, defer_if_sunk=False):
        now = time.time()
        free_gb = self._get_free_space_gb(downloader_obj)
        valid_free = self._valid_counter(free_gb)
        low_disk = self._emergency_low_disk or not valid_free or not self._disk_capacity(free_gb)
        frozen = self._spool_blocked()
        self._collect_escaped_metadata(torrents)
        self._release_active_escaped_ownership(torrents)
        waiting = self._schedule_entries('metadata_wait')
        paused = set(self._threshold_paused_hashes() or ())
        original_paused = paused.copy()
        spool = set((self.get_data('spool_paused') or {}).get(self._current_downloader, ()))
        owners = self._threshold_owners() if spool else {}
        pending = self._pending_hashes()
        active, queued, fresh = [], [], []
        for torrent in torrents:
            key = torrent.hash
            state = torrent.state.lower()
            entry = waiting.get(key)
            if entry is not None and entry.get('added_on', torrent.added_on) != torrent.added_on:
                waiting.pop(key)
                paused.discard(key)
                entry = None
            if entry is not None:
                self._metadata_hashes.add(key)
            if key in pending or key in self._protected_hashes:
                continue
            if state in ('metadl', 'forcedmetadl'):
                active.append(torrent)
            elif state.startswith('checking') or state == 'allocating':
                continue
            elif state not in ('stoppeddl', 'pauseddl'):
                if waiting.pop(key, None) is not None:
                    self._metadata_hashes.discard(key)
                    paused.discard(key)
                continue
            elif entry is not None:
                if (entry.get('attempts', 0) >= 6 and now - entry.get('first', now) >= 86400
                        and not entry.get('exhausted') and entry.get('paused')):
                    entry.update(exhausted=True, until=now + 86400)
                has_size = self._first_int_attr(torrent, ['size']) > 0
                auto_stopped_ready = (has_size and entry.get('plugin_started_added_on') == torrent.added_on
                                      and entry.get('stop_on_meta') and self._is_zero_payload_start(torrent))
                spool_paused_ready = (has_size and not frozen and key in spool and key in paused
                                      and owners.get(key) == torrent.added_on)
                if (auto_stopped_ready or spool_paused_ready
                        or entry.get('paused') and (now >= entry.get('until', 0) or has_size)):
                    queued.append(torrent)
            elif self._first_int_attr(torrent, ['size']) <= 0 and (key in paused or self._is_add_stopped_new(torrent)):
                (queued if key in paused else fresh).append(torrent)
            else:
                continue
            self._metadata_hashes.add(key)

        running = []
        for torrent in active:
            entry = waiting.setdefault(torrent.hash, dict(first=now, attempts=0))
            entry.update(added_on=torrent.added_on, paused=False)
            entry.pop('uncertain_start', None)
            entry.pop('deferred_pause_added_on', None)
            entry.setdefault('since', now)
            if not entry.get('exhausted') and now - entry.get('alert', entry.get('first', now)) >= 86400:
                self._send('error', '等待种子元数据已超过 24 小时', self._name(torrent.name))
                entry['alert'] = now
            run_elapsed = entry.get('active_elapsed', 0) + max(0, now - entry['since'])
            expired = run_elapsed >= 900
            if expired or len(running) >= 2 or frozen or low_disk:
                if self._pause_metadata(downloader_obj, torrent, entry):
                    if expired and not (low_disk or frozen):
                        attempts = entry.get('attempts', 0)
                        entry['active_elapsed'] = 0
                        entry['until'] = now + (1800, 3600, 7200, 21600)[min(attempts, 3)]
                        entry['attempts'] = attempts + 1
                        if attempts + 1 >= 6 and now - entry.get('first', now) >= 86400:
                            entry.update(exhausted=True, until=now + 86400)
                    continue
            running.append(torrent)

        # 就绪任务先移交，随后用本轮完整归属计算保守上界。
        queued.sort(key=lambda item: waiting.get(item.hash, {}).get('until', 0))
        candidates = [group[i] for i in range(self.MAX_METADATA_CHECKS) for group in (queued, fresh) if i < len(group)]
        magnets = []
        for torrent in candidates[:self.MAX_METADATA_CHECKS]:
            key = torrent.hash
            entry = waiting.get(key)
            if entry is None and len(running) >= 2 and key not in paused:
                continue
            self._get_torrent_files(downloader_obj, key)
            status, _ = self._files_cache[key]
            if status == 'READY':
                if self._enable_download_threshold:
                    if entry is not None:
                        paused.add(key)
                        if not self._is_zero_payload_start(torrent):
                            self._confirm_escaped_pause(torrent, marked=True)
                elif low_disk or frozen or not self._start_guarded(downloader_obj, torrent, paused_by_plugin=paused):
                    continue
                else:
                    paused.discard(key)
                waiting.pop(key, None)
                self._metadata_hashes.discard(key)
            elif (status == 'NO_METADATA' and not low_disk and not frozen
                  and (entry is None or now >= entry.get('until', 0))):
                magnets.append(torrent)
        if paused != original_paused:
            self._save_threshold_paused(paused, torrents)

        defer_auto_payload = False
        if defer_if_sunk and valid_free and self._enable_download_threshold and not self._qb_stop_on_metadata:
            preview_paused = paused | {t.hash for t in torrents if self._unfinished_pause(t)
                                       and t.hash in waiting and waiting[t.hash].get('paused')
                                       and waiting[t.hash].get('added_on', t.added_on) == t.added_on}
            upper, _, _ = self._owned_paused_sunk_inventory(torrents, paused_hashes=preview_paused, upper_bound=True)
            defer_auto_payload = self._disk_recovery_state(free_gb, upper)['mode'] != 'normal'
        self._deferred_metadata_start = defer_auto_payload
        if defer_auto_payload:
            for torrent in running:
                self._pause_metadata(downloader_obj, torrent, waiting[torrent.hash], deferred=True)
            self._deferred_magnets.update((t.hash, t.added_on) for t in magnets)
        else:
            self._start_metadata_batch(downloader_obj, magnets, waiting, len(running))
        exhausted = sum(1 for t in torrents if getattr(t, 'size', None) == 0
                        and waiting.get(t.hash, {}).get('exhausted')
                        and now - waiting[t.hash].get('first', now) >= 48 * 3600)
        self._inc_metric('admission', 'exhausted_magnets_48h', exhausted)
        self._save_schedule_entries('metadata_wait')

    def _recheck_threshold_pause_pending(self, torrents):
        pending = self._schedule_entries('threshold_pause_pending')
        if not pending:
            return set()
        tasks = {t.hash: t for t in torrents}
        switches = self.get_data('threshold_switch') or {}
        now = time.time()
        promoted, stale = set(), set()
        for key, entry in pending.items():
            task = tasks.get(key)
            if (not self._valid_epoch(entry.get('ts')) or not 0 <= now - entry['ts'] < self.THRESHOLD_PAUSE_PENDING_TTL
                    or task and task.added_on != entry['added_on']):
                stale.add(key)
            elif task and self._unfinished_pause(task):
                promoted.add(key)
                switches[key] = dict(entry, action='pause', downloader=self._current_downloader)
        if promoted:
            managed = set(self._threshold_paused_hashes() or ()) | promoted
            self._save_threshold_paused(managed, torrents)
            if self.save_data('threshold_switch', switches) is False:
                raise RuntimeError('暂停请求的切换记录保存失败')
            for key in promoted:
                self._confirm_escaped_pause(tasks[key], marked=bool(pending[key].get('meta_escaped')))
                self._replacement_resume_hold(tasks[key], managed, switch=switches[key])
                # 异步确认缺少发出请求时的实时暂停读数，仅按原有两次低产规则累计。
                self._track_threshold_pause(tasks[key], switches[key]['ts'])
                if pending[key].get('trial_failed'):
                    credit_updates = {}
                    if self._finish_slow_trial_pause(tasks[key], now, credit_updates, confirmed=True) and key in credit_updates:
                        scoped_credit = self._schedule_entries('wait_credit_meta')
                        scoped_credit[key] = dict(credit_updates[key], added_on=tasks[key].added_on)
                        self._save_schedule_entries('wait_credit_meta')
                        legacy_credit = self.get_data('wait_credit') or {}
                        legacy_credit[key] = credit_updates[key]
                        self.save_data('wait_credit', legacy_credit)
            self._record_confirmed_pauses({key: tasks[key].added_on for key in promoted}, now)
        if promoted or stale:
            for key in promoted | stale:
                pending.pop(key, None)
            self._save_schedule_entries('threshold_pause_pending')
        return promoted

    def _manage_download_threshold(self, downloader_obj, torrents, downloader_name):
        """
        下载阈值控制：在“剩余空间 - 最小阈值”的预算内，选出总下载速度最大的一组种子同时下载
        （0/1背包：重量=剩余需下载大小，价值=平滑下载速度），其余暂停；空间富余时按同一规则恢复。
        恢复插件暂停的任务，按轮限量接管 qB 添加即停止且从未运行的 MoviePilot 新种。
        """
        prefix = "【功能5-下载阈值控制】"
        self._phase('admission')
        # 仅在进入正式调度时交回同会话暂停新种的临时预留，后续由背包和启动守卫接管。
        for task in torrents:
            key = task.hash.lower()
            if self._replacement_priority.get(key) != task.added_on or not self._unfinished_pause(task):
                continue
            start = self._start_reservations.get(key)
            if start and start[0] == task.added_on and start[1] <= self._spool_reserved:
                self._spool_reserved -= self._start_reservations.pop(key)[1]
        if not self._enable_download_threshold or self._spool_blocked():
            self._set_metric('admission', 'zero_budget_reason', 'spool' if self._enable_download_threshold else 'disabled')
            self._skip_probe('disabled' if not self._enable_download_threshold else 'spool_frozen')
            self._moved_removed += self._finish_moved_shells(downloader_obj)
            logger.info(f"{prefix}功能已禁用，跳过")
            return False
        self._recheck_threshold_pause_pending(torrents)
        try:
            stored = self._threshold_paused_hashes()
        except Exception:
            stored = []
        paused_by_plugin = set(stored or [])
        try:
            speed_ema = self._session_speeds(torrents)
            wait_credit = self._session_wait_credit(torrents)
            oversize_notified = set(self.get_data('oversize_notified') or [])
        except Exception:
            speed_ema, wait_credit, oversize_notified = {}, {}, set()
        try:
            return self._manage_download_threshold_core(downloader_obj, torrents, paused_by_plugin, speed_ema,
                                                        wait_credit, oversize_notified, prefix)
        except Exception as e:
            self._skip_probe('exception')
            logger.error(f"{prefix}执行异常: {e}")
            import traceback
            logger.error(f"{prefix}异常详情: {traceback.format_exc()}")
            return False
        finally:
            try:
                self._flush_sunk_resident()
                self._save_threshold_paused(paused_by_plugin, torrents)
                if self._probe_ownership_dirty:
                    self._save_schedule_entries('probe_paused')
                # 试速初值仅持久化在按下载器和添加时间隔离的记录中。
                initial = self._schedule_entries('probe_speed_meta')
                self._save_schedule_entries('speed_ema_meta')
                legacy = self.get_data('speed_ema') or {}
                legacy.update({h: speed for h, speed in speed_ema.items() if h not in initial})
                self.save_data('speed_ema', legacy)
                scoped_credit = self._schedule_entries('wait_credit_meta')
                for task in torrents:
                    if task.hash in wait_credit:
                        scoped_credit[task.hash] = dict(wait_credit[task.hash], added_on=task.added_on)
                self._save_schedule_entries('wait_credit_meta')
                legacy_credit = self.get_data('wait_credit') or {}
                legacy_credit.update(wait_credit)
                self.save_data('wait_credit', legacy_credit)
                self.save_data('oversize_notified', sorted(oversize_notified))
            except Exception as e:
                logger.debug(f"{prefix}保存记录失败: {e}")
            self._moved_removed += self._finish_moved_shells(downloader_obj)

    def _finish_moved_shells(self, downloader_obj):
        try:
            return self._clean_moved_shells(downloader_obj)
        finally:
            self._flush_backoff()
            self._flush_guards()

    # 正在下载的种子在选择时的加权，避免为了微小收益来回暂停/恢复
    RUNNING_BONUS = 1.2
    # 正在下载的种子额外加分（MB/s），避免两个都没速度的种子每轮互换；等待补偿约半小时后才会超过它，实现轮换试速
    RUNNING_MARGIN = 0.5
    # 同一种子暂停/恢复后的冷却时间
    SWITCH_COOLDOWN = 1800
    # 被暂停的种子每等待1小时增加的价值（相当于MB/s），保证慢种子最终也能轮到并下载完
    WAIT_CREDIT_PER_HOUR = 1.0
    # 等待补偿封顶与运行期间每小时衰减量，避免慢种子恢复一次后永久压制高速新种子
    MAX_WAIT_CREDIT = 6.0
    WAIT_CREDIT_DECAY_PER_HOUR = 2.0
    # 跨挂载点移动整理（如 /media/downloads -> FUSE spool）会产生单文件瞬时双倍占盘，对即将完成的任务预留缓冲上限
    MAX_MOVE_HEADROOM_BYTES = 25 * 1024 ** 3
    # 从未测到速度的种子（新添加的）按此速度估计，让新种子有机会试速，测到真实速度后以实测为准
    UNKNOWN_SPEED_PRIOR = 1.0
    # 平滑速度不超过此值（MB/s）且无人做种的视为死种
    DEAD_SPEED_MBPS = 0.01

    @staticmethod
    def _as_torrent_obj(item):
        """仅将纯 dict 包装为 SimpleNamespace，保留 TorrentDictionary 等带 state_enum 的子类对象。"""
        return SimpleNamespace(**item) if type(item) is dict else item

    @staticmethod
    def _is_downloading_state(torrent) -> bool:
        state_lower = (getattr(torrent, 'state', '') or '').lower()
        if any(k in state_lower for k in ('stopped', 'paused')):
            return False
        try:
            if torrent.state_enum.is_downloading:
                return True
        except Exception:
            pass
        return (state_lower.startswith('checking') or state_lower in
                ('downloading', 'stalleddl', 'metadl', 'forcedmetadl', 'queueddl', 'forceddl', 'allocating'))

    @staticmethod
    def _is_uploading_state(torrent) -> bool:
        state_lower = (getattr(torrent, 'state', '') or '').lower()
        try:
            return bool(torrent.state_enum.is_uploading)
        except Exception:
            pass
        return state_lower in ('uploading', 'stalledup', 'forcedup', 'queuedup', 'checkingup')

    @classmethod
    def _zero_activity(cls, torrent):
        """缺失、非法或非零的任一计数都不能作为未启动的证据。"""
        try:
            for field in ('progress', 'time_active', 'downloaded', 'completed'):
                if Decimal(str(cls._field(torrent, field))) != 0:
                    return False
            completed_at = Decimal(str(cls._field(torrent, 'completion_on', 0)))
            return completed_at.is_finite() and completed_at <= 0
        except (InvalidOperation, ValueError):
            return False

    def _add_stopped_candidate(self, torrent):
        return (self._qb_add_stopped and self._enable_download_threshold
                and str(self._field(torrent, 'state')).lower() in ('stoppeddl', 'pauseddl')
                and self._zero_activity(torrent))

    @staticmethod
    def _mp_tagged(torrent):
        return any(tag.strip().casefold() == 'moviepilot'
                   for tag in (getattr(torrent, 'tags', '') or '').split(','))

    def _cache_mp_sources(self, torrents):
        hashes = [t.hash for t in torrents if t.hash and t.hash not in self._mp_sources
                  and self._add_stopped_candidate(t) and not self._mp_tagged(t) and not self._probe_owned(t)]
        if not hashes:
            return
        self._mp_sources.update(dict.fromkeys(hashes, False))
        try:
            from app.db.downloadhistory_oper import DownloadHistoryOper
            histories = DownloadHistoryOper().get_by_hashes(hashes)
            for key in hashes:
                self._mp_sources[key] = self._field(histories.get(key), 'download_hash') == key
        except Exception as error:
            logger.warning(f"批量核验下载历史失败，保留无标签暂停任务 ({type(error).__name__})")

    def _is_add_stopped_new(self, torrent) -> bool:
        if not self._add_stopped_candidate(torrent) or not self._field(torrent, 'hash'):
            return False
        if self._mp_tagged(torrent):
            return True
        key = torrent.hash
        if key not in self._mp_sources:
            self._mp_sources[key] = self._field(self._get_download_history(key), 'download_hash') == key
        return self._mp_sources[key]

    def _never_started(self, torrent, paused_by_plugin=None) -> bool:
        """首次试速需要有明确的暂停归属，且所有活动计数都为零。"""
        if paused_by_plugin is None:
            paused_by_plugin = set(self._threshold_paused_hashes() or ())
        return (self._is_paused_state(torrent) and self._zero_activity(torrent)
                and (torrent.hash in paused_by_plugin or self._is_add_stopped_new(torrent)))

    @staticmethod
    def _is_paused_state(torrent) -> bool:
        state_lower = (getattr(torrent, 'state', '') or '').lower()
        return any(k in state_lower for k in ('stopped', 'paused'))

    def _remaining_download_bytes(self, downloader_obj, torrent) -> Optional[float]:
        info = self._remaining_download_info(downloader_obj, torrent)
        return info[0] if info else None

    def _remaining_download_info(self, downloader_obj, torrent) -> Optional[Tuple[float, float, int, int, float]]:
        """返回剩余字节、最大单文件剩余字节、未完成数、已完成驻留数和最大冲刺文件体积。"""
        try:
            files = self._get_torrent_files(downloader_obj, torrent.hash)
        except Exception as e:
            logger.debug(f"【功能5-下载阈值控制】获取文件列表失败 {torrent.name}: {e}")
            files = []
        return self._download_file_info(torrent, files)

    def _download_file_info(self, torrent, files):
        if not files:
            return None
        try:
            present, _ = self._local_files(torrent, files)
        except OSError:
            present = None
        remaining, largest, count = 0.0, 0.0, 0
        completed_on_disk, largest_completing = 0, 0.0
        for file in files:
            if getattr(file, 'priority', 0) == 0:
                continue
            if not self._valid_counter(file.size):
                return None
            fsize = float(file.size)
            progress = float(getattr(file, 'progress', 0) or 0)
            media = file.name.lower().endswith(self.MEDIA_EXTS)
            if progress >= 1.0:
                if media and present is not None and file.index in present:
                    completed_on_disk += 1
                continue
            left = fsize * (1 - progress)
            remaining += left
            if media:
                largest = max(largest, fsize)
                count += 1
            if progress >= 0.85:
                largest_completing = max(largest_completing, fsize)
        return remaining, largest, count, completed_on_disk if present is not None else None, largest_completing

    def _effective_download_weight(self, downloader_obj, torrent, info, paused_by_plugin):
        remaining = info[0]
        state = torrent.state.lower()
        new = self._probe_owned(torrent) or self._is_add_stopped_new(torrent)
        if new and torrent.hash not in self._evidence_cache:
            return remaining
        recovering = self._quick_mode and torrent.hash in self._quick_guard_checks
        eligible = state in self.ACTIVE_DOWNLOAD_STATES or (
            state in ('stoppeddl', 'pauseddl') and (new or recovering or torrent.hash in paused_by_plugin))
        if (not eligible or not self._can_discount_sequential(torrent, info) or self._spool_blocked()
                or self._upload_blocked(downloader_obj, torrent)):
            return remaining
        return self._cached_download_weight(torrent, info, self._get_torrent_files(downloader_obj, torrent.hash))

    def _can_discount_sequential(self, torrent, info):
        _, largest, count, resident, _ = info
        return (self._enable_moved_clean and getattr(torrent, 'seq_dl', False) and count > 1
                and largest > 0 and resident is not None and resident < 2)

    def _cached_download_weight(self, torrent, info, files):
        evidence = self._evidence_cache.get(torrent.hash) or self._evidence_cache.get(torrent.hash.lower())
        if (not self._can_discount_sequential(torrent, info) or self._spool_frozen
                or torrent.hash in self._protected_hashes or not evidence
                or any(evidence.get(k) for k in ('backlog', 'blocked', 'side_blocked', 'receipt_errors',
                                                  'unresolved', 'guard_paused', 'guard_pause_pending'))):
            return info[0]
        return self._sequential_weight(info, files)

    def _sequential_weight(self, info, files):
        attachments = sum(f.size * (1 - f.progress) for f in files
                          if f.priority and f.progress < 1 and not f.name.lower().endswith(self.MEDIA_EXTS))
        return min(info[0], info[1] * 3 + attachments)

    def _schedule_paths(self, torrent):
        """先用 qB 内容路径排重，拿到文件列表后再补齐所有下载根目录下的顶层路径。"""
        status, files = self._files_cache.get(torrent.hash, ('UNKNOWN', []))
        return self._ownership(torrent, status, files, set())[1]

    def _episode_paths(self, torrent):
        """仅在主轮对清单唯一媒体与内容叶子完全一致的任务使用文件级占位。"""
        content = getattr(torrent, 'content_path', '') or ''
        status, files = self._files_cache.get(torrent.hash, ('UNKNOWN', []))
        if (self._quick_mode or status != 'READY' or not content.lower().endswith(self.MEDIA_EXTS)
                or torrent.hash in self._rechecked_this_run | self._rebuild_slots
                or not all(self._valid_file_evidence(f) for f in files)):
            return set()
        media = [f for f in files if f.name.lower().endswith(self.MEDIA_EXTS)]
        if len(media) != 1 or '/' not in media[0].name or not media[0].priority or media[0].size <= 0:
            return set()
        try:
            roots = self._known_roots(torrent)
            if (content not in {os.path.join(root, media[0].name) for root in roots}
                    or any(path and os.path.normpath(path) not in roots
                           for path in (*self._session_paths(torrent)[:3], self._temp_path))):
                return set()
            names = {f.name for f in files}
            if (len({unicodedata.normalize('NFC', name).casefold() for name in names}) != len(files)
                    or any(not self._safe_relative(n) or n != os.path.normpath(n) or n != self._alias(n)
                           for n in names)):
                return set()
            paths = {os.path.join(root, name) for root in roots for name in names}
            self._local_files(torrent, files, strict=True)
            for path in paths:
                for candidate in (path, path + '.!qB'):
                    try:
                        if os.lstat(candidate).st_nlink > 1:
                            return set()
                    except FileNotFoundError:
                        pass
            return paths
        except (ValueError, OSError):
            return set()

    def _main_paths(self, torrent):
        return self._episode_paths(torrent) or self._schedule_paths(torrent)

    def _absent_owner_paths(self, torrent, roots, paths, *, pending=None, partfiles=None):
        if pending is None:
            pending = self._pending_hashes()
        if partfiles is None:
            partfiles = set(self.get_data('partfile_pending') or ())
        if (not roots or not paths or not self._paths_known or torrent.hash in pending
                or torrent.hash in partfiles):
            return False
        try:
            for root in roots:
                with os.scandir(root) as items:
                    if next(items, None) is None:
                        return False
            for path in paths | {getattr(torrent, 'content_path', '')}:
                if not path or not any(os.path.commonpath((root, path)) == root for root in roots):
                    return False
                for parent in Path(path).parents:
                    if str(parent) in roots:
                        break
                    try:
                        if stat.S_ISLNK(os.lstat(parent).st_mode):
                            return False
                    except FileNotFoundError:
                        continue
                for candidate in (self._alias(path), self._alias(path) + '.!qB'):
                    try:
                        os.lstat(candidate)
                        return False
                    except FileNotFoundError:
                        continue
            return True
        except (OSError, ValueError):
            return False

    @staticmethod
    def _path_has_payload(path):
        """判断路径或其 .!qB 伴生文件是否存在有效本地项；非符号链接的空目录视为无本地载荷。"""
        if os.path.lexists(path + '.!qB'):
            return True
        if not os.path.lexists(path):
            return False
        if os.path.islink(path) or not os.path.isdir(path):
            return True
        try:
            with os.scandir(path) as entries:
                return next(entries, None) is not None
        except OSError:
            return True

    def _plan_path_preflights(self, torrents, pending, exclude_hash=None):
        """按顶层目录整组轮转预规划未启动单集预检，避免吃光主轮配额、饿死大目录或尾部成员反锁同目录。"""
        remaining = min(self.MAX_PATH_PREFLIGHTS - len(self._path_preflights),
                        self.MAX_ADD_STOPPED_CHECKS - len(self._path_preflights | self._checked_new))
        if self._quick_mode or remaining <= 0:
            return set()
        groups = defaultdict(list)
        exists_cache = {}
        for torrent in torrents:
            key = torrent.hash
            if (key == exclude_hash or key in self._removed_hashes or key in self._external_gone_hashes
                    or key in self._files_cache or key in pending):
                continue
            state = torrent.state.lower()
            if (state in ('metadl', 'forcedmetadl')
                    or (state in ('pauseddl', 'stoppeddl') and self._first_int_attr(torrent, ['size']) <= 0
                        and not getattr(torrent, 'downloaded', 0) and not getattr(torrent, 'completed', 0)
                        and not getattr(torrent, 'progress', 0))):
                continue
            if not (self._is_add_stopped_new(torrent) and not self._probe_owned(torrent)):
                continue
            content = getattr(torrent, 'content_path', '') or ''
            if not content.lower().endswith(self.MEDIA_EXTS):
                continue
            roots = self._roots(torrent)
            if not roots or os.path.dirname(content) in roots:
                continue
            paths = self._schedule_paths(torrent)
            if os.path.isabs(content):
                for root in roots:
                    relative = os.path.relpath(os.path.realpath(content), root)
                    if self._safe_relative(relative):
                        top = self._alias(Path(relative).parts[0])
                        paths.update(os.path.join(path, top) for path in roots)
            if not any(exists_cache.setdefault(p, self._path_has_payload(p)) for p in paths):
                continue
            top_key = (os.path.dirname(content),)
            if os.path.isabs(content):
                dirs = set()
                for root in roots:
                    relative = os.path.relpath(os.path.realpath(content), root)
                    if self._safe_relative(relative):
                        dirs.add(os.path.join(root, self._alias(Path(relative).parts[0])))
                if dirs:
                    top_key = tuple(sorted(dirs))
            groups[top_key].append(key)
        fittable = sorted(((top_key, hashes) for top_key, hashes in groups.items() if len(hashes) <= self.MAX_PATH_PREFLIGHTS),
                          key=lambda item: item[0])
        if not fittable:
            return set()
        cursors = self.get_data('path_preflight_cursor') or {}
        offset = cursors.get(self._current_downloader, 0) % len(fittable)
        rotated = fittable[offset:] + fittable[:offset]
        allowed = set()
        next_step = None
        for idx, (_, hashes) in enumerate(rotated):
            if len(hashes) <= remaining:
                allowed.update(hashes)
                remaining -= len(hashes)
            elif next_step is None:
                next_step = idx
        if allowed:
            step = len(fittable) if next_step is None else next_step
            cursors[self._current_downloader] = (offset + step) % len(fittable)
            self.save_data('path_preflight_cursor', cursors)
        return allowed

    def _owner_paths(self, downloader_obj, torrent, *, pending=None, partfiles=None, allow_path_preflight=None):
        state = torrent.state.lower()
        if state in ('metadl', 'forcedmetadl'):
            return self._schedule_paths(torrent)
        if (state in ('pauseddl', 'stoppeddl') and self._first_int_attr(torrent, ['size']) <= 0
                and not getattr(torrent, 'downloaded', 0) and not getattr(torrent, 'completed', 0)
                and not getattr(torrent, 'progress', 0)):
            return set()
        fresh = self._is_add_stopped_new(torrent) and not self._probe_owned(torrent)
        if (self._quick_mode or fresh) and torrent.hash not in self._files_cache:
            # 快轮的其他会话、主轮已有本地数据的新种都按顶层目录占位，避免批量读取候选文件。
            content = getattr(torrent, 'content_path', '') or ''
            paths = self._schedule_paths(torrent)
            roots = self._roots(torrent)
            if content and os.path.isabs(content):
                for root in roots:
                    relative = os.path.relpath(os.path.realpath(content), root)
                    if self._safe_relative(relative):
                        top = self._alias(Path(relative).parts[0])
                        paths.update(os.path.join(path, top) for path in roots)
            if fresh and not any(self._path_has_payload(p) for p in paths):
                return set()
            if (fresh and not self._quick_mode and content.lower().endswith(self.MEDIA_EXTS)
                    and os.path.dirname(content) not in roots and torrent.hash not in (pending or ())
                    and (allow_path_preflight is None or torrent.hash in allow_path_preflight)
                    and len(self._path_preflights) < self.MAX_PATH_PREFLIGHTS
                    and len(self._path_preflights | self._checked_new) < self.MAX_ADD_STOPPED_CHECKS):
                self._path_preflights.add(torrent.hash)
                self._get_torrent_files(downloader_obj, torrent.hash)
                exact = self._episode_paths(torrent)
                if exact:
                    return exact if any(os.path.lexists(p) or os.path.lexists(p + '.!qB') for p in exact) else set()
            if (self._quick_mode and state in ('stoppedup', 'pausedup') and float(torrent.progress or 0) >= 1
                    and self._absent_owner_paths(torrent, roots, paths, pending=pending, partfiles=partfiles)):
                self._completed_diagnostic(torrent, 'completed_shell_released', 'admission')
                return set()
            return paths or roots
        active = (state.startswith('checking') or torrent.hash in self._rechecked_this_run
                  or state in ('downloading', 'queueddl', 'stalleddl', 'forceddl', 'allocating'))
        if not active and state in ('pauseddl', 'stoppeddl'):
            # 新种和试速暂停任务先按内容路径占位，避免重复种有本地文件时批量拉取文件列表。
            content = getattr(torrent, 'content_path', '')
            if self._probe_owned(torrent) or fresh:
                exact = self._episode_paths(torrent) if torrent.hash not in (pending or ()) else set()
                paths = exact or self._schedule_paths(torrent)
                top = self._alias(os.path.basename(content) if content else getattr(torrent, 'name', ''))
                if not exact and self._safe_relative(top):
                    paths.update(os.path.join(root, top) for root in self._roots(torrent))
                if (any(getattr(torrent, field, 0) for field in ('downloaded', 'completed', 'progress'))
                        or any(os.path.lexists(p) or os.path.lexists(p + '.!qB') for p in paths)):
                    return paths or self._roots(torrent)
                return set()
        self._get_torrent_files(downloader_obj, torrent.hash)
        status, files = self._files_cache[torrent.hash]
        if status == 'GONE':
            return set()
        paths = (self._schedule_paths(torrent) if torrent.hash in (pending or ()) or torrent.hash in (partfiles or ())
                 else self._main_paths(torrent))
        if active or status == 'UNKNOWN':
            return paths or self._roots(torrent)
        if status == 'NO_METADATA':
            return paths
        try:
            if not self._local_files(torrent, files)[0]:
                if state in ('stoppedup', 'pausedup'):
                    self._completed_diagnostic(torrent, 'completed_shell_released', 'admission')
                return set()
        except OSError:
            pass
        return paths or self._roots(torrent)

    def _occupied_paths(self, downloader_obj, torrents, exclude_hash=None, *, deadline=math.inf):
        if time.monotonic() >= deadline:
            return None
        occupied = _PathIndex(self._started_paths)
        pending = self._pending_hashes()
        partfiles = set(self.get_data('partfile_pending') or ())
        allowed_preflights = self._plan_path_preflights(torrents, pending, exclude_hash)
        for torrent in torrents:
            if time.monotonic() >= deadline:
                return None
            key = torrent.hash
            if key == exclude_hash or key in self._removed_hashes or key in self._external_gone_hashes:
                continue
            signature = (torrent.state, getattr(torrent, 'added_on', None), self._session_paths(torrent),
                         self._temp_path, self._paths_known, self._quick_mode, self._qb_add_stopped,
                         self._enable_download_threshold, torrent.name, getattr(torrent, 'size', None),
                         self._mp_tagged(torrent), self._mp_sources.get(key),
                         tuple(getattr(torrent, field, None) for field in
                               ('progress', 'downloaded', 'completed', 'time_active', 'completion_on')),
                         self._probe_owned(torrent), key in pending, key in partfiles, key in self._rechecked_this_run)
            cached = self._occupied_cache.get(key)
            if cached is None or cached[0] != signature:
                cached = self._occupied_cache[key] = (
                    signature, self._owner_paths(downloader_obj, torrent, pending=pending, partfiles=partfiles,
                                                 allow_path_preflight=allowed_preflights))
            occupied.update(cached[1], key)
            if cached[1] and self._first_int_attr(torrent, ['progress']) >= 1:
                self._completed_owners[key] = torrent
            else:
                self._completed_owners.pop(key, None)
            if self._quick_mode and key not in self._files_cache:
                self._conservative_paths.update(cached[1], key)
        return occupied if time.monotonic() < deadline else None

    @staticmethod
    def _path_index(occupied):
        return occupied if isinstance(occupied, _PathIndex) else _PathIndex(occupied or ())

    def _path_conflict(self, paths, occupied, key):
        if self._started_paths.conflicts(paths):
            return True
        index = self._path_index(occupied)
        if not index.conflicts(paths, key):
            return False
        if self._completed_owners and not self._quick_mode:
            for owner in index.conflict_owners(paths, key) & self._completed_owners.keys():
                self._completed_diagnostic(self._completed_owners[owner], 'completed_owner_conflict', 'admission')
        return True

    def _resume_owner_safe(self, downloader_obj, owner, roots, local, *, final):
        guard = self._unstarted_guard(owner)
        if (guard is None or not self._known_roots(owner) <= roots or guard.get('confirmed_files')
                or guard.get('prior_moved') or guard.get('unresolved') or guard.get('unresolved_reasons')
                or any(state == 'CONFIRMED' for state in guard.get('states', {}).values())):
            return False
        recorded = {int(i) for i, state in guard.get('states', {}).items() if state == 'LOCAL_PRESENT'}
        if not recorded and not self._is_add_stopped_new(owner):
            return False
        if final or owner.hash not in self._files_cache:
            if self._resume_owner_reads >= self.MAX_RESUME_OWNER_READS:
                return False
            self._resume_owner_reads += 1
        if final:
            status, files = self._get_torrent_files_state(downloader_obj, owner.hash)
            previous = self._files_cache.get(owner.hash)
            if status != 'READY' or (previous and self._file_identity(previous[1]) != self._file_identity(files)):
                return False
        else:
            files = self._get_torrent_files(downloader_obj, owner.hash)
        if not files or any(not self._valid_file_evidence(f) or f.progress != 0 for f in files):
            return False
        present, _ = self._local_files(owner, files, strict=True)
        return (recorded <= present and
                all((self._alias(f.name), f.size) in local for f in files if f.index in present))

    def _resume_path_clear(self, downloader_obj, torrent, paths, occupied, paused_by_plugin, *, final=False):
        """只对本次主轮恢复核验冲突方。完整索引继续保护新种、试速和其他任务。"""
        key = torrent.hash
        if (self._quick_mode or key not in (paused_by_plugin or ())
                or self._started_paths.conflicts(paths) or self._probe_owned(torrent)
                or self._episode_paths(torrent)):
            return False
        try:
            conflicts = occupied.conflict_owners(paths, key)
            if not conflicts or None in conflicts:
                return False
            # 多个候选同时进入背包时，已通过初筛的任务也要留足最终复核名额。
            reads = len(conflicts)
            if not final:
                reads += self._resume_reserved_reads + len(conflicts - self._files_cache.keys())
            if self._resume_owner_reads + reads > self.MAX_RESUME_OWNER_READS:
                return False
            owners = {t.hash: t for t in self._ownership_torrents}
            if not conflicts <= owners.keys():
                return False
            if final:
                rows = downloader_obj.qbc.torrents_info()
                snapshot = [self._as_torrent_obj(t) for t in rows]
                live = {t.hash: t for t in snapshot}
                if len(snapshot) != len(live) or key not in live or not conflicts <= live.keys():
                    return False
                for before in [torrent, *(owners[h] for h in conflicts)]:
                    after = live[before.hash]
                    if (before.added_on != after.added_on or before.state != after.state
                            or before.name != after.name or self._session_paths(before) != self._session_paths(after)
                            or self._get_exclude_reason(after)):
                        return False
                torrent = live[key]
                # 窗口期新出现的写入方也必须继续阻塞，且所有原冲突方仍须逐个复核。
                latest = self._occupied_paths(downloader_obj, snapshot, deadline=self._round_deadline)
                if latest is None or latest.conflict_owners(paths, key) - conflicts:
                    return False
                owners = live
            if not self._unfinished_pause(torrent) or not any(
                    getattr(torrent, field, 0) > 0 for field in ('progress', 'downloaded', 'completed')):
                return False
            roots = self._known_roots(torrent)
            files = self._get_torrent_files(downloader_obj, key)
            if not files or any(not self._valid_file_evidence(f) for f in files):
                return False
            present, _ = self._local_files(torrent, files, strict=True)
            local = {(self._alias(f.name), f.size) for f in files
                     if f.priority and f.size > 0 and f.progress > 0 and f.index in present}
            if not local:
                return False
            if not all(self._resume_owner_safe(downloader_obj, owners[h], roots, local, final=final)
                       for h in conflicts):
                return False
            if not final:
                self._resume_reserved_reads += len(conflicts)
            return True
        except Exception as error:
            logger.debug(f'共享路径恢复核验失败 {key} ({type(error).__name__})')
            return False

    def _candidate_guard(self, torrent, guards, pending, *, scan_snapshot=None):
        def entries(table):
            if scan_snapshot is not None:
                return scan_snapshot[table].get(self._current_downloader, {})
            return self._schedule_entries(table)

        key = torrent.hash
        entry = guards.get(key, {})
        if entry.get('added_on') != torrent.added_on:
            entry = {}
        now = time.time()
        probe = entries('probe_pause_pending').get(key, {})
        hard = entries('slow_hard_cooldown').get(key, {})
        guard_session = entry.get('guard_pause_added_on', torrent.added_on) == torrent.added_on
        guard_pending = (entry.get('guard_pause_pending') and
                         0 <= now - self._timestamp(entry.get('guard_paused_at')) < self.GUARD_PAUSE_PENDING_TTL)
        in_pending = (
            key in pending
            or (isinstance(key, str) and (
                key.lower() in pending
                or any(isinstance(item, str) and item.lower() == key.lower() for item in pending)
            ))
        )
        blocked = (in_pending or key in self._protected_hashes or key in self._removed_hashes
                   or hard.get('added_on') == torrent.added_on and hard.get('until', 0) > now
                   or entries('moved_shells_pending').get(key, {}).get('added_on') == torrent.added_on
                   or key in self._external_gone_hashes or key in self._metadata_hashes
                   or key in self._rechecked_this_run or key in self._moved_shells
                   or (guard_session and (entry.get('guard_paused') or guard_pending))
                   or (probe.get('added_on') == torrent.added_on and
                       0 <= now - self._timestamp(probe.get('ts')) < self.GUARD_PAUSE_PENDING_TTL))
        return blocked, entry

    @staticmethod
    def _has_guard_history(entry):
        return (entry.get('had_local_payload') or entry.get('unresolved') or entry.get('unresolved_reasons')
                or entry.get('prior_moved') or entry.get('confirmed_files')
                or entry.get('skipped') or any(state != 'UNKNOWN' for state in entry.get('states', {}).values()))

    def _backoff_entries(self):
        if self._backoff_table is None:
            self._backoff_table = self.get_data('add_stopped_backoff') or {}
        return self._backoff_table.setdefault(self._current_downloader, {})

    def _flush_backoff(self):
        if self._backoff_dirty:
            if self.save_data('add_stopped_backoff', self._backoff_table) is False:
                raise RuntimeError('保存首次接管退避失败')
            self._backoff_dirty = False

    def _forget_backoff(self, key):
        if self._backoff_entries().pop(key, None) is not None:
            self._backoff_dirty = True
            self._flush_backoff()

    def _defer_new(self, torrent, reason):
        identity = (torrent.hash, torrent.added_on, reason)
        if identity not in self._rejections_seen:
            self._rejections_seen.add(identity)
            if not self._quick_mode:
                self._inc_metric('rejected', reason, 1)
                if reason == 'guard' and getattr(self, '_last_start_key', None) == torrent.hash and self._last_start_detail:
                    self._inc_metric('rejected', self._last_start_detail, 1)
        if reason in ('budget', 'quota', 'deadline', 'path_group_dup', 'guard_paused', 'disk_recovery'):
            return
        entry = dict(until=time.time() + 600, added_on=torrent.added_on, reason=reason)
        if reason == 'path_conflict':
            entry['paths'] = sorted(self._main_paths(torrent))
        self._backoff_entries()[torrent.hash] = entry
        self._backoff_dirty = True

    def _thaw_path_backoff(self, torrents, occupied, *, main=False, downloader_obj=None):
        entries = self._backoff_entries()
        if not entries or not self._paths_known:
            return
        now = time.time()
        for torrent in torrents:
            entry = entries.get(torrent.hash)
            if (not entry or entry.get('reason') != 'path_conflict' or entry.get('until', 0) <= now
                    or not torrent.added_on or entry.get('added_on') != torrent.added_on):
                continue
            exact = self._episode_paths(torrent) if main else set()
            if (main and downloader_obj is not None and not exact and torrent.hash not in self._files_cache
                    and len(self._path_preflights) < self.MAX_PATH_PREFLIGHTS
                    and len(self._path_preflights | self._checked_new) < self.MAX_ADD_STOPPED_CHECKS):
                content = getattr(torrent, 'content_path', '') or ''
                roots = self._roots(torrent)
                if (content.lower().endswith(self.MEDIA_EXTS) and roots and os.path.dirname(content) not in roots
                        and not self._path_conflict({content}, occupied, torrent.hash)):
                    self._path_preflights.add(torrent.hash)
                    self._get_torrent_files(downloader_obj, torrent.hash)
                    exact = self._episode_paths(torrent)
            paths = exact or self._schedule_paths(torrent)
            # 文件深查可能额外发现其他顶层目录。快照只有 content_path 时仍须检查这些目录。
            if not exact:
                paths.update(entry.get('paths', ()))
            if paths and not self._path_conflict(paths, occupied, torrent.hash):
                del entries[torrent.hash]
                self._backoff_dirty = True

    def _deferred(self, torrent):
        entry = self._backoff_entries().get(torrent.hash)
        if (entry and entry.get('reason') == 'guard' and not self._quick_mode
                and self._read_upload_guards().get(torrent.hash, {}).get('clean_transfer_identity')):
            return False
        return bool(entry and entry.get('reason') not in ('budget', 'quota', 'deadline') and entry.get('added_on') == torrent.added_on
                    and entry.get('until', 0) > time.time())

    def _oversize_pack_records(self, torrent):
        top = self._content_directory(torrent)
        if not top or torrent.hash in self._history_checks or len(self._history_checks) >= self.MAX_ADD_STOPPED_CHECKS:
            return None
        self._history_checks.add(torrent.hash)
        try:
            paths = tuple(path + '/' for path in self._source_paths(torrent, top))
            records = self._get_transfer_records(torrent, include_old=True)
            oldest = time.time() - self.RECENT_LIBRARY_DEDUPE_SECONDS
            if any(str(self._field(row, 'src') or '').startswith(paths) and self._record_ts(row) >= oldest
                   for row in records):
                return records
        except Exception as error:
            logger.warning(f'季包历史查询失败 {torrent.name}: {error}')
            self._defer_new(torrent, 'history')
        return None

    def _backlog_mode(self, count):
        name = self._current_downloader
        modes = self.get_data('backlog_drain_state') or {}
        active = count >= self.BACKLOG_DRAIN_ENTER or (
            modes.get(name, False) and count > self.BACKLOG_DRAIN_EXIT)
        if modes.get(name) != active:
            modes[name] = active
            self.save_data('backlog_drain_state', modes)
        counters = self.get_data('slow_fair_counter') or {}
        self._fair_round = (counters.get(name, 0) + 1) if active else 0
        if counters.get(name, 0) != self._fair_round:
            counters[name] = self._fair_round
            self.save_data('slow_fair_counter', counters)
        logger.info(f'【下载调度】{name} 高积压快清{"开启" if active else "关闭"}，待调度 {count} 个')
        return active

    @classmethod
    def _valid_counter(cls, value):
        return type(value) in (int, float) and (value == 0 or cls._valid_epoch(value))

    def _session_wait_credit(self, torrents):
        meta = self._schedule_entries('wait_credit_meta')
        scoped = {h for entries in self._schedule_tables['wait_credit_meta'].values() for h in entries}
        legacy = self.get_data('wait_credit') or {}
        shared = {h for name, hashes in (self.get_data('downloader_hashes') or {}).items()
                  if name != self._current_downloader for h in hashes}
        credit = {}
        for task in torrents:
            key = task.hash
            entry = meta.get(key, {})
            if key not in scoped and key not in shared:
                entry = legacy.get(key, {})
            if (entry.get('added_on', task.added_on) == task.added_on and self._valid_counter(entry.get('credit'))
                    and self._valid_epoch(entry.get('ts')) and task.added_on <= entry['ts'] <= time.time()):
                credit[key] = dict(credit=entry['credit'], ts=entry['ts'])
        return credit

    def _session_speeds(self, torrents):
        """同一 hash 有分下载器记录后，旧版平铺表仅作兼容输出。"""
        speeds = {}
        meta = self._schedule_entries('speed_ema_meta')
        scoped = {h for entries in self._schedule_tables['speed_ema_meta'].values() for h in entries}
        legacy = self.get_data('speed_ema') or {}
        shared = {h for name, hashes in (self.get_data('downloader_hashes') or {}).items()
                  if name != self._current_downloader for h in hashes}
        now = time.time()
        for torrent in torrents:
            key = torrent.hash
            if (key not in scoped and key not in shared and self._valid_counter(legacy.get(key))
                    and not self._probe_sample('probe_speed_meta', torrent)):
                meta[key] = dict(added_on=torrent.added_on, ts=now, ema=legacy[key], legacy=True)
            entry = meta.get(key, {})
            if (entry.get('added_on') == torrent.added_on and self._valid_counter(entry.get('ema'))
                    and self._valid_counter(entry.get('ts')) and entry['ts'] <= now):
                speeds[key] = entry['ema']
        return speeds

    def _effective_schedule_speed(self, torrent, speed_ema, switch, now):
        raw = speed_ema.get(torrent.hash)
        if not self._valid_counter(raw):
            return None
        entry = self._schedule_entries('speed_ema_meta').get(torrent.hash)
        if not entry:
            return raw
        stamp = entry.get('ts')
        if (entry.get('added_on') != torrent.added_on or not self._valid_counter(stamp)
                or stamp > now or not self._valid_counter(entry.get('ema'))):
            return None
        resumed = (switch.get('action') == 'resume' and self._valid_counter(switch.get('ts'))
                   and stamp <= switch['ts'] <= now)
        if not self._is_paused_state(torrent) and not resumed:
            return raw
        floor = min(raw, self.UNKNOWN_SPEED_PRIOR)
        return floor + (raw - floor) * 2 ** (-(now - stamp) / self.PAUSED_EMA_HALF_LIFE)

    def _is_hot_for_selection(self, torrent, ema, current=None):
        speed = self._probe_sample('probe_speed_meta', torrent).get('speed')
        active = self._active_speed(torrent)
        if speed == 0 or active == 0 or self._valid_counter(ema) and ema == 0:
            return False
        if ema is None:
            ema = active
        if self._valid_counter(ema):
            return ema >= 3 or (self._valid_counter(current) and current >= 3)
        if speed is not None:
            return speed >= 2
        tracker = self._probe_sample('probed_seeders', torrent)
        return tracker.get('source') == 'tracker' and tracker['seeders'] >= 3

    def _probe_sample(self, table, torrent):
        entry = self._schedule_entries(table).get(torrent.hash)
        if (entry and entry.get('added_on') == torrent.added_on
                and self._valid_counter(entry.get('ts'))
                and self._valid_counter(entry.get('speed' if table == 'probe_speed_meta' else 'seeders'))
                and 0 <= time.time() - entry['ts'] < self.PROBE_CACHE_TTL):
            return entry
        return {}

    def _schedule_seeders(self, torrent):
        cached = self._probe_sample('probed_seeders', torrent)
        return max(0, self._get_seeder_count(torrent), cached.get('seeders', 0))

    @staticmethod
    def _seeder_bonus(seeders):
        return min(math.log1p(max(0, seeders)) * 0.8, 4.0)

    def _candidate_size(self, torrent):
        if self._probe_owned(torrent):
            return self._first_int_attr(torrent, ['amount_left', 'size'])
        return self._first_int_attr(torrent, ['size', 'amount_left'])

    def _hot_candidate(self, torrent):
        speed = self._probe_sample('probe_speed_meta', torrent).get('speed')
        if speed == 0 or self._active_speed(torrent) == 0:
            return False
        cached = self._probe_sample('probed_seeders', torrent)
        if speed is not None and speed > 0:
            return True
        if cached.get('source') == 'tracker' and cached.get('seeders') == 0:
            return False
        return (cached.get('seeders', 0) > 0 or (self._probe_owned(torrent) and self._schedule_seeders(torrent) > 0)
                or self._first_int_attr(torrent, ['num_seeds', 'connected_seeds']) > 0)

    def _fresh_age_hours(self, torrent):
        if not self._fresh_fast_track or self._new_first_hours <= 0:
            return None
        added = getattr(torrent, 'added_on', None)
        if not self._valid_epoch(added):
            return None
        age = time.time() - added
        return age / 3600 if 0 <= age < self._new_first_hours * 3600 else None

    def _is_confirmed_old_task(self, torrent, now=None) -> bool:
        if not self._fresh_fast_track:
            return False
        added = getattr(torrent, 'added_on', None)
        if not self._valid_epoch(added):
            return False
        now = time.time() if now is None else now
        age = now - added
        min_age = max(0.0, float(self._new_first_hours or 0)) * 3600.0
        threshold = min_age if min_age > 0 else 86400.0
        return age >= threshold

    def _fresh_ok(self, torrent):
        """新种且无负面证据。允许从未汇报 tracker 的新种（KSA 276 个新种全部 uncontacted）。"""
        if (self._fresh_age_hours(torrent) is None or torrent.hash in self._confirmed_dead
                or self._hard_cooling(torrent) or self._trial_cooling(torrent)):
            return False
        if self._probe_sample('probe_speed_meta', torrent).get('speed') == 0 or self._active_speed(torrent) == 0:
            return False
        tracker = self._probe_sample('probed_seeders', torrent)
        if tracker.get('source') == 'tracker' and tracker.get('seeders') == 0:
            return False
        slow = self._schedule_entries('slow_backlog_state').get(torrent.hash, {})
        if slow.get('added_on') == torrent.added_on and slow.get('confirmed_slow'):
            return False
        retry = self._schedule_entries('fresh_slow_state').get(torrent.hash, {})
        return not (retry.get('added_on') == torrent.added_on
                    and (retry.get('until', 0) > time.time() or retry.get('count', 0) > self.FRESH_SLOW_MAX_TRIES))

    def _zombie_sunk(self, task, *, remaining=None, is_slow=None):
        """Z 类：confirmed_slow + 低进度 + 大剩余 + 不在动。只降级、排队尾，绝不删除。"""
        progress = getattr(task, 'progress', 0)
        if not self._fresh_fast_track or not (self._valid_counter(progress) and 0 < progress < self.ZOMBIE_PROGRESS):
            return False
        if is_slow is None:
            slow = self._schedule_entries('slow_backlog_state').get(task.hash, {})
            is_slow = slow.get('added_on') == task.added_on and bool(slow.get('confirmed_slow'))
        if not is_slow:
            return False
        rem = self._paused_remaining_bytes(task) if remaining is None else remaining
        return rem > self.FINISHER_LEFT_BYTES and (self._active_speed(task) or 0) < 1.0

    def _fresh_bonus(self, torrent):
        age = self._fresh_age_hours(torrent)
        if age is None or not self._fresh_ok(torrent):
            return 0.0
        window = self._new_first_hours
        peak = min(self.FRESH_PEAK_HOURS, window)
        if age <= peak or window <= peak:
            return self.FRESH_BONUS_MAX
        return round(self.FRESH_BONUS_MAX * max(0.0, (window - age) / (window - peak)), 3)

    def _fresh_gate(self, free_gb, recovery):
        return (self._fresh_fast_track and self._new_first_hours > 0
                and self._valid_counter(free_gb) and free_gb >= recovery['floor_gb'] + self.FRESH_FAST_TRACK_MARGIN_GB
                and not self._emergency_low_disk and not self._spool_blocked() and self._spool_thaw_slots is None)

    def _backlog_order(self, candidates, budget, quota, alerts, *, reserve_checks=0):
        cutoff = time.time() - self._new_first_hours * 3600

        def rank(torrent):
            key = torrent.hash
            size = self._candidate_size(torrent)
            if size > budget:
                return (3, alerts.get(key, {}).get('ts') or 0, key)
            cached = self._probe_sample('probed_seeders', torrent)
            speed = self._probe_sample('probe_speed_meta', torrent).get('speed', 0)
            if speed <= 0 and cached.get('source') == 'tracker' and cached.get('seeders') == 0:
                return (2, size, key)
            seeds = self._schedule_seeders(torrent)
            if self._hot_candidate(torrent):
                return (0, -speed - self._seeder_bonus(seeds), size, key)
            fresh = self._new_first_hours > 0 and torrent.added_on >= cutoff
            fresh_ft = self._fresh_fast_track and fresh and size <= self.FRESH_LANE_MAX_BYTES and self._fresh_ok(torrent)
            return (1, (not fresh_ft) and size > self.PROBE_BACKLOG_MAX_ITEM_BYTES, not fresh,
                    -torrent.added_on if fresh else 0, key)

        ranks = {t.hash: rank(t) for t in candidates}
        ordered = sorted(candidates, key=lambda t: ranks[t.hash])
        # 只在窗口确实拥挤时给最早入队的普通候选留位，同龄任务沿用稳定顺序。
        if len(ordered) > quota and quota > 2:
            split = quota - 2
            hot_size = 0
            for position, t in enumerate(ordered[:quota], 1):
                if ranks[t.hash][0] != 0:
                    break
                hot_size += self._candidate_size(t)
                if hot_size <= budget:
                    split = max(split, position)
            waiting = [t for t in ordered[split:] if ranks[t.hash][0] == 1 and not self._deferred(t)
                       and t.hash not in self._checked_new and t.hash not in self._attempted_starts]
            oldest = sorted(waiting, key=lambda t: (t.added_on, t.hash))[:2]
            reserved = {t.hash for t in oldest}
            ordered = ordered[:split] + oldest + [t for t in ordered[split:] if t.hash not in reserved]
        now = time.time()
        waiting = sorted((item for item in ordered if ranks[item.hash][0] == 1
                          and 0 < item.added_on <= now - 86400 and not self._deferred(item)
                          and item.hash not in self._checked_new | self._attempted_starts),
                         key=lambda item: (item.added_on, item.hash))
        if waiting and quota:
            overdue = now - waiting[0].added_on >= 172800
            priority = waiting[:min(quota, 2 if overdue else 1)]
            if overdue or reserve_checks or any(item not in ordered[:quota] for item in priority):
                ordered = priority + [item for item in ordered if item not in priority]
        return ordered

    def _new_window(self, downloader_obj, candidates, wait_credit, occupied, budget, quota, backlog_drain=False,
                    *, probe_reserve_checks=0, probe_hashes=(), priority_sunk_hashes=frozenset()):
        try:
            return self._select_window(downloader_obj, candidates, wait_credit, occupied, budget, quota,
                                       backlog_drain, probe_reserve_checks, probe_hashes, priority_sunk_hashes)
        finally:
            self._flush_backoff()

    def _pack_window(self, candidates, budget, quota, reserve_checks, excluded, guards, pending,
                     priority_sunk_hashes=frozenset()):
        limit = min(self.MAX_PACK_PREFLIGHTS - len(self._pack_preflights), quota,
                    self.MAX_ADD_STOPPED_CHECKS - len(self._checked_new | self._path_preflights) - reserve_checks)
        if limit <= 0:
            return candidates
        packs = sorted((t for t in candidates if self._sequential_pack(t) and self._candidate_size(t) > budget
                        and not self._deferred(t) and t.hash not in excluded
                        and t.hash not in self._checked_new | self._attempted_starts
                        and not self._get_exclude_reason(t)
                        and not self._candidate_guard(t, guards, pending)[0]),
                       key=lambda t: t.hash)
        if not packs:
            return candidates
        sunk_packs = [t for t in packs if t.hash in priority_sunk_hashes]
        plain_packs = [t for t in packs if t.hash not in priority_sunk_hashes]
        batch = []
        name = self._current_downloader
        if sunk_packs:
            cursors = self._pack_window_sunk_cursors = getattr(self, '_pack_window_sunk_cursors', {})
            offset = cursors.get(name, 0) % len(sunk_packs)
            batch.extend((sunk_packs[offset:] + sunk_packs[:offset])[:limit])
            cursors[name] = (offset + len(batch)) % len(sunk_packs)
        if plain_packs and len(batch) < limit:
            cursors = self.get_data('pack_window_cursor') or {}
            offset = cursors.get(name, 0) % len(plain_packs)
            plain = (plain_packs[offset:] + plain_packs[:offset])[:limit - len(batch)]
            batch.extend(plain)
            cursors[name] = (offset + len(plain)) % len(plain_packs)
            self.save_data('pack_window_cursor', cursors)
        batch_keys = {t.hash for t in batch}
        self._pack_preflights.update(batch_keys)
        # 保留预算内优先热种与队首长等待项，将超预算顺序季包插在其后、普通候选之前。
        now = time.time()
        head_old = {t.hash for t in candidates[:2] if t.hash not in batch_keys
                    and 0 < getattr(t, 'added_on', 0) <= now - 86400 and self._candidate_size(t) <= budget}
        front = [t for t in candidates if t.hash not in batch_keys
                 and (t.hash in head_old or (self._candidate_size(t) <= budget and self._hot_candidate(t)))]
        front_keys = {t.hash for t in front}
        rest = [t for t in candidates if t.hash not in batch_keys and t.hash not in front_keys]
        return front + batch + rest

    def _select_window(self, downloader_obj, candidates, wait_credit, occupied, budget, quota,
                       backlog_drain, probe_reserve_checks, probe_hashes, priority_sunk_hashes=frozenset()):
        selected, oversize, measured = [], [], set()
        checks = 0
        if budget <= 0 or quota <= 0:
            return selected, oversize, measured, checks
        occupied = self._path_index(occupied)
        self._thaw_path_backoff(candidates, occupied, main=True, downloader_obj=downloader_obj)
        claimed = _PathIndex()
        signatures = set()
        pending = self._pending_hashes()
        guards = self._schedule_entries('file_upload_guard')
        legacy = self.get_data('moved_files_handled') or {}
        alerts = (self.get_data('oversize_state') or {}).get(self._current_downloader, {})
        if backlog_drain:
            candidates = self._backlog_order(candidates, budget, quota, alerts, reserve_checks=probe_reserve_checks)
        else:
            candidates.sort(key=lambda t: (-(wait_credit.get(t.hash) or {}).get('credit', 0),
                                           alerts.get(t.hash, {}).get('ts') or 0,
                                           self._first_int_attr(t, ['added_on']), t.hash))
        candidates = self._pack_window(candidates, budget, quota, probe_reserve_checks, probe_hashes, guards, pending,
                                       priority_sunk_hashes)
        if priority_sunk_hashes:
            candidates.sort(key=lambda t: t.hash not in priority_sunk_hashes)
        if self._replacement_priority:
            candidates.sort(key=lambda t: self._replacement_priority.get(t.hash.lower()) != t.added_on)
        for torrent in candidates:
            if time.monotonic() >= self._round_deadline:
                break
            key = torrent.hash
            if (key in probe_hashes or key in self._checked_new or key in self._attempted_starts
                    or self._deferred(torrent)):
                continue
            blocked, entry = self._candidate_guard(torrent, guards, pending)
            if blocked or self._get_exclude_reason(torrent):
                self._defer_new(torrent, 'guard_paused')
                continue
            paths = frozenset(self._main_paths(torrent))
            if paths and (paths in signatures or self._started_paths.conflicts(paths)):
                self._defer_new(torrent, 'path_group_dup')
                continue
            if self._path_conflict(paths, occupied, key):
                self._defer_new(torrent, 'path_conflict')
                continue
            if claimed.conflicts(paths):
                self._defer_new(torrent, 'path_group_dup')
                continue
            check_limit = self.MAX_ADD_STOPPED_CHECKS - probe_reserve_checks
            if backlog_drain and not probe_hashes and self._hot_candidate(torrent):
                check_limit = self.MAX_ADD_STOPPED_CHECKS
            if (len(self._checked_new) >= check_limit or
                    key not in self._path_preflights and len(self._checked_new | self._path_preflights) >= check_limit):
                continue
            size = self._candidate_size(torrent)
            if size <= budget and len(selected) >= quota:
                continue
            history = (self._has_guard_history(entry) or key in legacy or key in self._recovering_hashes
                       or key in self._pack_preflights)
            if (backlog_drain and size > budget and not history and len(oversize) >= self.MAX_ADD_STOPPED_CHECKS
                    and (len(self._history_checks) >= self.MAX_ADD_STOPPED_CHECKS or not self._content_directory(torrent))):
                continue
            if paths:
                signatures.add(paths)
            records = None
            if size > budget and not history:
                records = self._oversize_pack_records(torrent)
                if not records:
                    if not self._deferred(torrent):
                        oversize.append((torrent, size))
                    continue
            if len(selected) >= quota:
                continue
            self._checked_new.add(key)
            checks += 1
            if history or records:
                files = self._get_torrent_files(downloader_obj, key, force_refresh=True)
                if not files:
                    if entry.pop('clean_transfer_identity', None):
                        self._guard_dirty = True
                    self._defer_new(torrent, 'files')
                    continue
                if records is None or self._file_tops(files) != {self._content_directory(torrent)}:
                    try:
                        records = self._get_transfer_records(torrent, files, include_old=True)
                    except Exception as error:
                        logger.warning(f'季包历史查询失败 {torrent.name}: {error}')
                        if entry.pop('clean_transfer_identity', None):
                            self._guard_dirty = True
                        self._defer_new(torrent, 'history')
                        continue
                if self._upload_blocked(downloader_obj, torrent, refresh=True, files=files, records=records):
                    self._defer_new(torrent, 'guard')
                    continue
                guard = self._evidence_cache[key]
                if guard['media'] and guard['moved'] >= guard['media']:
                    self._moved_shells[key] = torrent
                    continue
                if guard['moved'] and not self._skip_moved_files_verified(downloader_obj, torrent, guard['moved'], fresh=True):
                    self._defer_new(torrent, 'priority')
                    continue
                self._window_records[key] = (self._file_identity(self._get_torrent_files(downloader_obj, key)), records)
            if key in self._pack_preflights:
                info = self._remaining_download_info(downloader_obj, torrent)
                remaining = self._effective_download_weight(downloader_obj, torrent, info, set()) if info else None
            else:
                remaining = self._remaining_download_bytes(downloader_obj, torrent)
            paths = self._main_paths(torrent)
            if not remaining or not math.isfinite(remaining) or not paths or (
                    claimed.conflicts(paths) or self._path_conflict(paths, occupied, key)):
                self._defer_new(torrent, 'path_conflict' if paths and remaining else 'files')
                continue
            if remaining > budget:
                oversize.append((torrent, remaining))
                continue
            measured.add(key)
            selected.append(torrent)
            claimed.update(paths)
        oversize.sort(key=lambda pair: alerts.get(pair[0].hash, {}).get('ts') or 0)
        return selected, oversize[:self.MAX_ADD_STOPPED_CHECKS], measured, checks

    def _oversize_alerts(self, oversize, measured, notified, now):
        table = self.get_data('oversize_state') or {}
        entries = table.setdefault(self._current_downloader, {})
        active = {item.hash for item, _ in oversize}
        alerts = []
        for torrent, remaining in oversize:
            key = torrent.hash
            entry = entries.get(key, {})
            if entry.get('added_on', torrent.added_on) != torrent.added_on:
                entry = {}
            last = entry.get('last_alert_at', entry.get('ts'))
            if last is None or now - last >= 86400:
                alerts.append((torrent, remaining))
                last = now
                logger.warning(f'下载需求超过预算 {torrent.name}，剩余 {StringUtils.str_filesize(remaining)}')
            entries[key] = dict(added_on=torrent.added_on, normal=0, ts=now, last_alert_at=last)
            notified.add(key)
        for key in (set(measured) & notified) - active:
            entry = entries.setdefault(key, {'ts': now})
            entry.setdefault('last_alert_at', entry.get('ts'))
            entry['normal'] = entry.get('normal', 0) + 1
            if entry['normal'] >= 2:
                entry.pop('ts', None)
                notified.discard(key)
        self.save_data('oversize_state', table)
        return alerts

    @staticmethod
    def _knapsack_select(items: List[Tuple[str, float, float]], budget_bytes: float, *,
                         new_hashes=frozenset(), available=0, cap_hashes=frozenset(), cap_available=None) -> set:
        """
        0/1背包：items 为 (hash, 重量字节, 价值)，返回总重量不超过预算时价值最大的 hash 集合。
        重量按单位向上取整，保证选中集合的真实总大小不会超出预算。
        """
        if budget_bytes <= 0 or not items:
            return set()
        unit = max(256 * 1024 ** 2, budget_bytes / 4000)
        capacity = int(budget_bytes // unit)
        # 滚动额度和本轮新增上限独立。只在某个上限会生效时扩展对应维度。
        available = max(0, available)
        cap_limited = cap_available is not None and sum(h in cap_hashes for h, _, _ in items) > cap_available
        if cap_limited and cap_available <= 0:
            items = [item for item in items if item[0] not in cap_hashes]
            cap_limited = False
        limited = sum(key in new_hashes for key, _, _ in items) > available
        if limited:
            items = sorted(items, key=lambda item: item[0] in new_hashes)
        if cap_limited:
            # 每个 (n, m) 存储最多 n 次滚动扣费和 m 个新坑的最优方案。
            n_max = available if limited else 0
            best = {(n, m): [0.0] * (capacity + 1) for n in range(n_max + 1) for m in range(cap_available + 1)}
            take = {state: [0] * (capacity + 1) for state in best}
            for i, (key, weight, value) in enumerate(items):
                w = max(1, math.ceil(weight / unit))
                if w > capacity or value <= 0:
                    continue
                cost, cap_cost = int(limited and key in new_hashes), int(key in cap_hashes)
                bit = 1 << i
                for n in range(n_max, cost - 1, -1):
                    for m in range(cap_available, cap_cost - 1, -1):
                        prev = (n - cost, m - cap_cost)
                        previous, current = best[prev], best[n, m]
                        prior_mask, current_mask = take[prev], take[n, m]
                        for c in range(capacity, w - 1, -1):
                            candidate = previous[c - w] + value
                            if candidate > current[c]:
                                current[c] = candidate
                                current_mask[c] = prior_mask[c - w] | bit
            mask = take[n_max, cap_available][capacity]
        else:
            best = [[0.0] * (capacity + 1)]
            take = [[0] * (capacity + 1)]
            for i, (key, weight, value) in enumerate(items):
                w = max(1, math.ceil(weight / unit))
                if w > capacity or value <= 0:
                    continue
                cost = int(limited and key in new_hashes)
                if cost and len(best) == 1:
                    best.extend(best[0].copy() for _ in range(available))
                    take.extend(take[0].copy() for _ in range(available))
                bit = 1 << i
                for n in range(len(best) - 1, cost - 1, -1):
                    previous, current = best[n - cost], best[n]
                    for c in range(capacity, w - 1, -1):
                        candidate = previous[c - w] + value
                        if candidate > current[c]:
                            current[c] = candidate
                            take[n][c] = take[n - cost][c - w] | bit
            mask = take[-1][capacity]
        chosen = {item[0] for i, item in enumerate(items) if mask & (1 << i)}
        available -= len(chosen & new_hashes)
        if cap_available is not None:
            cap_available -= len(chosen & cap_hashes)
        remaining = budget_bytes - sum(weight for key, weight, value in items if key in chosen)
        candidates = sorted((item for item in items if item[0] not in chosen and item[2] > 0),
                            key=lambda item: item[2] / max(1, item[1]), reverse=True)
        for torrent_hash, weight, value in candidates:
            if (weight <= remaining and (torrent_hash not in new_hashes or available > 0)
                    and (cap_available is None or torrent_hash not in cap_hashes or cap_available > 0)):
                chosen.add(torrent_hash)
                remaining -= weight
                available -= int(torrent_hash in new_hashes)
                if cap_available is not None:
                    cap_available -= int(torrent_hash in cap_hashes)
        return chosen

    def _plan_group(self, group, limit, chosen, new_hashes, slots, start_paths, can_resume, *,
                    cap_hashes=frozenset(), cap_slots=None):
        """仅对求解所得任务核实冲突方并预留最终复核次数。冲突或解冻额满后用余量再选。"""
        claimed = _PathIndex()
        for key in chosen & start_paths.keys():
            claimed.update(start_paths[key])
        thaw = self._spool_thaw_slots
        if thaw is not None:
            thaw -= len(chosen & start_paths.keys())
        eligible = [i for i in group if i[0] not in chosen and i[1] <= limit]
        while eligible and limit > 0:
            available = max(0, slots - len(chosen & new_hashes))
            eligible = [i for i in eligible if i[1] <= limit and (i[0] not in start_paths or
                        ((thaw is None or thaw > 0) and not claimed.conflicts(start_paths[i[0]])))]
            cap_available = None if cap_slots is None else max(0, cap_slots - len(chosen & cap_hashes))
            picks = self._knapsack_select(eligible, limit, new_hashes=new_hashes, available=available,
                                          cap_hashes=cap_hashes, cap_available=cap_available)
            if not picks:
                break
            rejected = False
            for key, weight, _ in sorted((i for i in eligible if i[0] in picks), key=lambda i: -i[2]):
                if key in start_paths:
                    paths = start_paths[key]
                    if (thaw is not None and thaw <= 0) or claimed.conflicts(paths) or (can_resume and not can_resume(key)):
                        rejected = True
                        continue
                    claimed.update(paths)
                    if thaw is not None:
                        thaw -= 1
                chosen.add(key)
                limit -= weight
            if not rejected:
                break
            eligible = [i for i in eligible if i[0] not in picks]

    def _sample_slow(self, torrent, current):
        entries = self._schedule_entries('slow_backlog_state')
        entry = entries.get(torrent.hash, {})
        if entry.get('added_on') != torrent.added_on:
            entry = dict(added_on=torrent.added_on, slow_streak=0, fast_streak=0, confirmed_slow=False)
        if current is not None and self._first_int_attr(torrent, ['time_active']) >= self.SLOW_MIN_ACTIVE_SECONDS:
            entry['slow_streak'] = entry.get('slow_streak', 0) + 1 if current < self.SLOW_DRAIN_SPEED_MBPS else 0
            entry['fast_streak'] = entry.get('fast_streak', 0) + 1 if current >= self.SLOW_RECOVER_SPEED_MBPS else 0
            if entry['slow_streak'] >= self.SLOW_ENTER_ROUNDS:
                entry['confirmed_slow'] = True
            elif entry['fast_streak'] >= self.SLOW_EXIT_ROUNDS:
                entry['confirmed_slow'] = False
            entries[torrent.hash] = entry
        return entry.get('confirmed_slow', False)

    @staticmethod
    def _clear_low(entry):
        for name in ('low_since', 'low_last', 'low_samples', 'low_start_bytes', 'low_last_bytes', 'low_resume_ts'):
            entry.pop(name, None)

    def _sample_low_throughput(self, torrent, valid, switch, now):
        entry = self._schedule_entries('slow_backlog_state').get(torrent.hash)
        if not entry or entry.get('added_on') != torrent.added_on:
            return False
        speed = getattr(torrent, 'dlspeed', None)
        downloaded = getattr(torrent, 'downloaded', None)
        active = getattr(torrent, 'time_active', None)
        resumed = switch.get('ts', 0) if switch.get('action') == 'resume' else 0
        limit = self.LOW_THROUGHPUT_MBPS * 1024 ** 2
        if (not valid or not all(self._valid_counter(v) for v in (speed, downloaded, active, resumed))
                or active < self.SLOW_MIN_ACTIVE_SECONDS or speed >= limit
                or downloaded < entry.get('low_last_bytes', 0)):
            self._clear_low(entry)
            return False
        if (entry.get('low_resume_ts') != resumed or not 0 <= now - entry.get('low_last', now) <= 450):
            self._clear_low(entry)
        if 'low_since' not in entry:
            entry.update(low_since=now, low_start_bytes=downloaded, low_samples=0, low_resume_ts=resumed)
        elapsed = now - entry['low_since']
        delta = downloaded - entry['low_start_bytes']
        if elapsed > 0 and delta >= limit * elapsed:
            self._clear_low(entry)
            return False
        if now != entry.get('low_last'):
            entry['low_samples'] += 1
        entry.update(low_last=now, low_last_bytes=downloaded)
        # 全零样本仍由 stalled 规则处理，保留试速保护和首次连种观察期。
        return (entry['low_samples'] >= 3 and elapsed >= 600 and now - max(resumed, torrent.added_on) >= 600
                and (speed > 0 or delta > 0))

    @staticmethod
    def _clear_stalled(entry):
        for field in ('stalled_since', 'stalled_samples', 'stalled_last', 'stalled_snapshot', 'stalled_connected'):
            entry.pop(field, None)

    def _sample_stalled(self, torrent, valid, switch, sample, now) -> bool:
        entries = self._schedule_entries('slow_backlog_state')
        entry = entries.get(torrent.hash, {})
        if entry.get('added_on') != torrent.added_on:
            entries.pop(torrent.hash, None)
            entry = dict(added_on=torrent.added_on, slow_streak=0, fast_streak=0, confirmed_slow=False)

        def counter(field):
            value = getattr(torrent, field, None)
            if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                return value
            return None

        # 使用 qB 原始字段，缺失、非法和未知做种数均不得替代为零。
        if sample.get('speed', 0) > 0:
            # 首次正式采样会移除试速记录，保留其有效截止时间。
            entry['positive_until'] = sample['ts'] + self.PROBE_CACHE_TTL
        active = counter('time_active')
        progress = counter('progress')
        seeds = counter('num_seeds')
        complete = counter('num_complete')
        if (not valid or counter('dlspeed') != 0 or active is None or active < 600
                or progress is None or progress > 1 or seeds is None or complete is None
                or entry.get('positive_until', 0) > now):
            self._clear_stalled(entry)
            if entry.get('positive_until', 0) > now:
                entries[torrent.hash] = entry
            return False

        availability = getattr(torrent, 'availability', 0)
        downloaded = counter('downloaded')
        primary = (torrent.state == 'stalledDL' and seeds == complete == 0
                   and type(availability) in (int, float) and math.isfinite(availability) and availability < 1
                   and self._probe_sample('probed_seeders', torrent).get('seeders', 0) <= 0)
        if not primary and not (active >= self.SLOW_MIN_ACTIVE_SECONDS and downloaded is not None
                                and (torrent.state == 'stalledDL'
                                     or (torrent.state == 'downloading' and entry.get('confirmed_slow', False)))):
            self._clear_stalled(entry)
            return False

        snapshot = [progress, downloaded, counter('completed'), counter('amount_left'), primary]
        resumed = switch.get('ts', 0) if switch.get('action') == 'resume' else 0
        if ('stalled_snapshot' not in entry or resumed > entry.get('stalled_since', now)
                or now < entry.get('stalled_last', now)):
            self._clear_stalled(entry)
            entry['stalled_snapshot'] = snapshot
        elif entry['stalled_snapshot'] != snapshot:
            self._clear_stalled(entry)
            return False
        entry.setdefault('stalled_since', now)
        if entry.get('stalled_last') != now:
            entry['stalled_samples'] = entry.get('stalled_samples', 0) + 1
            entry['stalled_last'] = now
        if seeds > 0:
            entry.setdefault('stalled_connected', now)
        entries[torrent.hash] = entry
        fast_stall = (
            self._fresh_fast_track and self._is_confirmed_old_task(torrent, now)
            and torrent.state == 'stalledDL' and seeds == 0 and entry['stalled_samples'] >= 2
            and now - entry['stalled_since'] >= 600 and now - max(resumed, torrent.added_on) >= 600
            and entry.get('stalled_connected') != now
            and ((primary and active >= 600)
                 or (entry.get('confirmed_slow') is True and active >= self.SLOW_MIN_ACTIVE_SECONDS))
        )
        if fast_stall:
            return True
        return (entry['stalled_samples'] >= 3 and now - entry['stalled_since'] >= 600
                and now - max(resumed, torrent.added_on) >= 600 and entry.get('stalled_connected') != now)

    def _low_replacement(self, low, chosen, items, info, spare, excluded, hot, new_hashes,
                         reserve_slots, start_paths, can_resume, *,
                         sunk=frozenset(), recovery_mode='normal', block_new=False, max_new_slots=None,
                         recovery_new_hashes=None, admit_new_hashes=None):
        """保留基准计划中其余任务与试速预留，只比较释放一个运行任务前后的增量。"""
        if not self.MAX_LOW_THROUGHPUT_YIELDS or not low or self._spool_thaw_slots is not None:
            return None
        slots = self._admission_slots() - reserve_slots
        cap_slots = None if max_new_slots is None else max(0, max_new_slots - reserve_slots)
        recovery_new_hashes = new_hashes if recovery_new_hashes is None else recovery_new_hashes
        admit_new_hashes = new_hashes if admit_new_hashes is None else admit_new_hashes
        options = sorted((i for i in items if i[0] in hot and i[0] in start_paths and i[0] not in chosen | excluded
                          and (not block_new or i[0] not in recovery_new_hashes)
                          and i[1] > spare and i[0] not in self._attempted_starts
                          and self._is_hot_for_selection(info[i[0]][0], self._active_speed(info[i[0]][0]))),
                         key=lambda i: (-i[2], i[0]))
        for release in sorted(low & chosen, key=lambda h: (-info[h][4], h)):
            trial = chosen - {release}
            capacity = spare + info[release][4]
            for option in options:
                if recovery_mode != 'normal' and release in sunk and option[0] in recovery_new_hashes:
                    continue
                if option[1] <= capacity:
                    self._plan_group([option], capacity, trial, admit_new_hashes, slots, start_paths, can_resume,
                                     cap_hashes=recovery_new_hashes, cap_slots=cap_slots)
                    if option[0] in trial:
                        return release, option[0]
        return None

    def _low_session_valid(self, downloader, torrent, substitute):
        replacement = self._session(downloader.qbc, substitute.hash)
        if (not replacement or replacement.added_on != substitute.added_on
                or self._session_paths(replacement) != self._session_paths(substitute)
                or not self._unfinished_pause(replacement) or self._get_exclude_reason(replacement)
                or self._candidate_guard(replacement, self._read_upload_guards(), self._pending_hashes())[0]):
            return False
        live = self._session(downloader.qbc, torrent.hash)
        if (not live or live.added_on != torrent.added_on or live.state not in ('downloading', 'stalledDL', 'forcedDL')
                or self._session_paths(live) != self._session_paths(torrent) or self._get_exclude_reason(live)
                or live.hash in self._recovering_hashes | self._protected_hashes | self._pending_hashes()
                or not all(self._valid_counter(getattr(live, field, None))
                           for field in ('dlspeed', 'downloaded', 'progress', 'time_active'))
                or live.progress >= 1 or live.time_active < self.SLOW_MIN_ACTIVE_SECONDS):
            return False
        sample = self._schedule_entries('slow_backlog_state')[torrent.hash]
        limit = self.LOW_THROUGHPUT_MBPS * 1024 ** 2
        if (live.dlspeed >= limit or live.downloaded < sample['low_last_bytes']
                or live.downloaded - sample['low_start_bytes'] >= limit * (time.time() - sample['low_since'])):
            return False
        status, files = self._get_torrent_files_state(downloader, live.hash)
        previous = self._files_cache.get(live.hash, ('UNKNOWN', []))[1]
        if (status != 'READY' or self._file_identity(files) != self._file_identity(previous)
                or any(not self._valid_file_evidence(f) or f.priority and .85 <= f.progress < 1 for f in files)):
            return False
        if self._upload_blocked(downloader, live, refresh=True, files=files):
            return False
        guard = self._evidence_cache[live.hash]
        return not guard['backlog'] and not guard['side_blocked'] and time.monotonic() < self._round_deadline

    def _probe_allowed(self):
        return (time.monotonic() < self._round_deadline and not self._uncertain_start
                and not self._emergency_low_disk and not self._spool_blocked() and self._spool_thaw_slots is None)

    PROBE_RESERVE_MIN_BYTES = 15 * 1024 ** 3

    def _probe_reservation(self, candidates, budget, remaining, slots, weights, excluded):
        reserved = set()
        size = checks = 0
        slots = min(4, slots, self.PROBE_BACKLOG_PER_RUN - self._lightweight_starts)
        if (budget < self.PROBE_RESERVE_MIN_BYTES or not candidates or remaining <= 0 or slots <= 0
                or not self._probe_allowed()):
            return reserved, size, checks
        limit = min(remaining, self.PROBE_BACKLOG_BUDGET_BYTES, self._spool_admit_bytes)
        for torrent in candidates:
            key = torrent.hash
            if key in excluded or key in reserved or self._deferred(torrent) or key in self._protected_hashes:
                continue
            cost = weights.get(key, self._candidate_size(torrent))
            unchecked = key not in self._checked_new | self._path_preflights
            if (not 0 < cost <= limit - size or (unchecked and
                    len(self._checked_new | self._path_preflights) + checks >= self.MAX_ADD_STOPPED_CHECKS)):
                continue
            reserved.add(key)
            checks += int(unchecked)
            size += cost
            if len(reserved) == slots or size == limit:
                break
        return reserved, size, checks

    def _has_actionable_priority(self, fresh_lane, new_hashes, finisher, block_new, chosen, hard_unstartable,
                                 slow, dead, blocked, recent, start_paths, pool_weights, remaining,
                                 has_slot, can_resume, *, probes=(), priority_started=frozenset(),
                                 attempted=frozenset(), deferred_check=None) -> bool:
        if probes or priority_started:
            return True
        fresh_or_new = fresh_lane | (set() if block_new else new_hashes)
        # 已选中的收尾任务可能同时处于慢档或普通切换冷却。
        if (chosen & (fresh_or_new | finisher) & start_paths.keys()) - hard_unstartable - dead:
            return True
        unavailable = chosen | hard_unstartable | dead | recent | attempted
        new_unpicked = fresh_or_new - unavailable - slow - blocked
        fin_unpicked = finisher - unavailable
        claimed_now = _PathIndex()
        for key in chosen & start_paths.keys():
            claimed_now.update(start_paths[key])
        return any(
            key in start_paths and key in pool_weights and 0 < pool_weights[key] <= remaining
            and has_slot(key) and not claimed_now.conflicts(start_paths[key])
            and (not can_resume or can_resume(key)) and (deferred_check is None or not deferred_check(key))
            for key in new_unpicked | fin_unpicked)

    def _plan_old_large(self, pool_items, slow_probe_old, cooling, probes, remaining, chosen,
                        admit_new_hashes, slots, start_paths, can_resume, recovery_new_hashes, cap_slots):
        """逐个核实老大包，只有空盘时才允许从冷却任务中补位。"""
        candidates = sorted((item for item in pool_items if item[0] in slow_probe_old and item[0] not in chosen),
                            key=lambda item: (-item[2], item[0]))
        for cooled in (False, True):
            if cooled and (chosen or probes):
                break
            for candidate in candidates:
                if len(chosen & slow_probe_old) >= self.SLOW_OLD_LARGE_MAX_PER_RUN:
                    return
                if (candidate[0] in cooling) == cooled:
                    self._plan_group([candidate], remaining(), chosen, admit_new_hashes, slots, start_paths,
                                     can_resume, cap_hashes=recovery_new_hashes, cap_slots=cap_slots)

    def _drain_select(self, items, budget, forced, slow, blocked, wait_credit, switch_ts, probe_candidates,
                      new_hashes, waiting_slow, *, hot=(), sprint_weight=0, long_wait=(), dead=frozenset(),
                      start_paths=None, can_resume=None, sunk=frozenset(), active_slow=frozenset(),
                      recovery_mode='normal', block_new=False, max_new_slots=None,
                      recovery_new_hashes=None, admit_new_hashes=None,
                      fresh_lane=frozenset(), finisher=frozenset(), zombie=frozenset(),
                      slow_probe_old=frozenset(), unstartable=frozenset()):
        """按冲刺/冷却、公平轮转、实测热种、试速、普通任务和慢速软配额分配。"""
        weights = {key: weight for key, weight, _ in items}
        chosen = set(forced)
        start_paths = start_paths or {}
        by_key = {item[0]: item for item in items}
        non_sprint_budget = max(0, budget - sprint_weight)
        if not self._fresh_fast_track:
            slow_probe_old = frozenset()
        idle = set()
        recent = {key for key in blocked if time.time() - switch_ts.get(key, {}).get('ts', 0) < 300}
        slots = self._admission_slots()
        reserve = reserve_slots = 0
        recovery_new_hashes = new_hashes if recovery_new_hashes is None else recovery_new_hashes
        admit_new_hashes = new_hashes if admit_new_hashes is None else admit_new_hashes

        def remaining():
            return max(0, budget - sum(weights[h] for h in chosen) - reserve)

        def select(group, limit):
            cap_slots = None if max_new_slots is None else max(0, max_new_slots - reserve_slots)
            self._plan_group([i for i in group if i[0] not in recent], limit, chosen, admit_new_hashes,
                             slots - reserve_slots, start_paths, can_resume,
                             cap_hashes=recovery_new_hashes, cap_slots=cap_slots)

        if recovery_mode != 'normal':
            pool_items = [i for i in items if i[0] not in recovery_new_hashes or i[0] in forced] if block_new else items
            pool_weights = {i[0]: i[1] for i in pool_items}
            eff_long_wait = () if block_new else long_wait
            eff_probe_candidates = [] if block_new else probe_candidates
            sunk_normal = [i for i in pool_items if i[0] in sunk and i[0] not in slow | chosen | dead]
            if finisher:
                fin = [i for i in pool_items if i[0] in finisher and i[0] not in chosen | dead]
                for cooling in (False, True):
                    select([i for i in fin if (i[0] in blocked) == cooling], remaining())
            for cooling in (False, True):
                select([i for i in sunk_normal if i[0] in hot and (i[0] in blocked) == cooling], remaining())
            if fresh_lane:
                select([i for i in pool_items if i[0] in fresh_lane and i[0] not in slow | dead | blocked], remaining())
            for cooling in (False, True):
                select([i for i in sunk_normal if i[0] not in hot and (i[0] in blocked) == cooling], remaining())
            sunk_slow = [i for i in pool_items if i[0] in (sunk & slow & active_slow)
                         and i[0] not in chosen | dead | slow_probe_old]
            sunk_slow_groups = (([i for i in sunk_slow if i[0] not in zombie], [i for i in sunk_slow if i[0] in zombie])
                                if zombie else (sunk_slow,))
            for group in sunk_slow_groups:
                lim = max(0, min(remaining(), non_sprint_budget * self.SUNK_SLOW_BUDGET_SHARE
                                 - sum(weights[h] for h in chosen & slow)))
                if lim > 0:
                    select([i for i in group if i[0] not in blocked], lim)
            if block_new and not any(key not in chosen and key not in recent and weight <= remaining()
                                     for key, weight, _ in sunk_normal):
                for group in sunk_slow_groups:
                    for cooling in (False, True):
                        select([i for i in group if (i[0] in blocked) == cooling], remaining())
        else:
            pool_items = items
            pool_weights = weights
            eff_long_wait = long_wait
            eff_probe_candidates = probe_candidates
            if finisher:
                fin = [i for i in pool_items if i[0] in finisher and i[0] not in chosen | dead]
                for cooling in (False, True):
                    select([i for i in fin if (i[0] in blocked) == cooling], remaining())
            if fresh_lane:
                norm_fast = [i for i in pool_items if i[0] not in slow | chosen | dead]
                for cooling in (False, True):
                    select([i for i in norm_fast if i[0] in hot and (i[0] in blocked) == cooling], remaining())
                select([i for i in norm_fast if i[0] in fresh_lane and i[0] not in blocked], remaining())

        def has_slot(key):
            return ((key not in admit_new_hashes or len(chosen & admit_new_hashes) < slots)
                    and (max_new_slots is None or key not in recovery_new_hashes
                         or len(chosen & recovery_new_hashes) < max_new_slots))

        competition = any(h in pool_weights and h not in chosen | blocked | slow | dead
                          and pool_weights[h] <= remaining() and has_slot(h) for h in hot)
        large_quota = non_sprint_budget * self.SLOW_BUDGET_SHARE
        for key in eff_long_wait:
            if (key in new_hashes and key in pool_weights and key not in blocked | slow | dead
                    and has_slot(key) and pool_weights[key] <= remaining()):
                large = competition and pool_weights[key] >= self.LARGE_TASK_BYTES
                if large and pool_weights[key] > large_quota:
                    continue
                select([by_key[key]], remaining())
                if large and key in chosen:
                    large_quota -= pool_weights[key]
        if self._fair_round % self.SLOW_FAIR_INTERVAL == 0:
            available = max(0, min(remaining(), non_sprint_budget * self.SLOW_BUDGET_SHARE
                                   - sum(weights[h] for h in chosen & slow)) if competition else remaining())
            waiting = [h for h in waiting_slow - chosen - blocked - dead - slow_probe_old
                       if h in pool_weights and pool_weights[h] <= available]

            def fair_order(h):
                credit = wait_credit[h]['credit']
                if self._fresh_fast_track:
                    credit = min(credit, self.SLOW_BACKLOG_MAX_WAIT_CREDIT)
                return -credit, switch_ts.get(h, {}).get('ts', 0), h

            for oldest in sorted(waiting, key=fair_order):
                select([by_key[oldest]], available)
                if oldest in chosen:
                    logger.info(f'【下载调度】慢速公平轮转 {oldest}')
                    break
        normal = [item for item in pool_items if item[0] not in slow | chosen | dead]
        for cooling in (False, True):
            select([i for i in normal if i[0] in hot and (i[0] in blocked) == cooling], remaining())
        # 先复用窗口末端已核验的候选，给正式下载保留原有队首顺序。
        window = [t for t in eff_probe_candidates if t.hash in pool_weights]
        outside = [t for t in eff_probe_candidates if t.hash not in pool_weights and t.hash not in self._checked_new]
        probe_slots = slots - len(chosen & admit_new_hashes)
        if max_new_slots is not None:
            probe_slots = min(probe_slots, max_new_slots - len(chosen & recovery_new_hashes))
        split = max(0, probe_slots - 4)
        probes, reserve, checks = self._probe_reservation(
            window[split:] + outside + window[:split], budget, remaining(), probe_slots,
            pool_weights, chosen | set(hot) | slow | blocked | dead)
        reserve_slots = len(probes)
        ordinary = [i for i in normal if i[0] not in probes]
        for cooling in (False, True):
            select([i for i in ordinary if (i[0] in blocked) == cooling], remaining())
        slow_items = [i for i in pool_items if i[0] in slow and i[0] not in chosen | dead | slow_probe_old]
        slow_groups = (([i for i in slow_items if i[0] not in zombie], [i for i in slow_items if i[0] in zombie])
                       if zombie else (slow_items,))
        for group in slow_groups:
            quota = max(0, min(remaining(), non_sprint_budget * self.SLOW_BUDGET_SHARE
                               - sum(weights[h] for h in chosen & slow)))
            if quota > 0:
                select([i for i in group if i[0] not in blocked], quota)
        if all(key in chosen or weight > budget for key, weight, _ in ordinary):
            for group in slow_groups:
                for cooling in (False, True):
                    select([i for i in group if (i[0] in blocked) == cooling], remaining())
        if recent and not chosen and not probes:
            recent, idle = set(), recent
            select([item for item in pool_items if item[0] in idle - dead - slow_probe_old], remaining())
        # 非慢档死种只可在正常任务与试速都已安置时捡余量。
        if dead and not probes and all(h in chosen or w > budget for h, w, _ in ordinary):
            select([item for item in pool_items if item[0] in dead - slow], remaining())
        if slow_probe_old and not self._has_actionable_priority(
                fresh_lane, new_hashes, finisher, block_new, chosen, unstartable, slow, dead, blocked,
                recent | idle, start_paths, pool_weights, remaining(), has_slot, can_resume, probes=probes):
            cap_slots = None if max_new_slots is None else max(0, max_new_slots - reserve_slots)
            self._plan_old_large(pool_items, slow_probe_old, blocked | idle | recent, probes, remaining, chosen,
                                 admit_new_hashes, slots - reserve_slots, start_paths, can_resume,
                                 recovery_new_hashes, cap_slots)
        return dict(chosen=chosen, probe_hashes=probes, probe_reserve_bytes=reserve,
                    probe_reserve_slots=reserve_slots, probe_reserve_checks=checks)

    def _recheck_identity(self, torrent, files):
        return (torrent.added_on, torrent.name, self._session_paths(torrent),
                self._roots(torrent), self._file_identity(files))

    def _safe_recheck_info(self, guard, files, info, key=None):
        if (not guard or not files or not info or info[0] <= 0 or info[1] <= 0 or info[2] <= 1
                or info[3] not in (0, 1) or guard['blocked'] or guard['backlog'] or guard['side_blocked']
                or self._spool_blocked() or self._spool_thaw_slots is not None
                or self._schedule_entries('file_upload_guard').get(key, {}).get('receipt_errors')
                or key in self._rebuild_slots | self._pending_hashes() | self._protected_hashes):
            return False
        skipped = {f.index for f in files if f.priority == 0}
        return (guard['moved'] <= skipped and all(getattr(f, 'identity_known', True) for f in files)
                and all(self._valid_file_evidence(f) and f.size > 0 for f in files if f.priority))

    def _owner_reservations(self, downloader_obj, actionable, capacity):
        reservations = {}
        rebuilds = self._rebuild_slots.copy()
        replacements = set()
        for table, keys in ((self.get_data('partfile_pending') or {}, rebuilds),
                            (self._replacement_pending(), replacements)):
            for key, entry in table.items():
                if entry.get('downloader') == self._current_downloader:
                    keys.add(key)
                    if entry.get('new_hash'):
                        keys.add(entry['new_hash'])
        for owner in self._ownership_torrents:
            key = owner.hash
            state = owner.state.lower()
            rechecking = key in self._rechecked_this_run
            if (key in actionable and not state.startswith('checking') and not rechecking
                    or key in reservations or key in self._removed_hashes or key in self._external_gone_hashes
                    or state in ('metadl', 'forcedmetadl')
                    or not self._is_downloading_state(owner) and not (rechecking and state in ('error', 'missingfiles'))):
                continue
            if key in rebuilds:
                source = 'partfile'
            elif key in replacements:
                source = 'replacement'
            elif key in self._protected_hashes:
                source = 'protected'
            elif rechecking:
                source = 'recheck'
            else:
                source = 'other'
            snapshot = self._recheck_snapshots.get(key)
            files = self._ensure_fresh_files(downloader_obj, owner)
            info = self._remaining_download_info(downloader_obj, owner) if files else None
            known = self._running_file_evidence_known(key, info)
            weight = info[0] if known else max(0, capacity)
            discounted = False
            if (known and source == 'recheck' and snapshot and self._enable_moved_clean
                    and state in ('checkingdl', 'checkingresumedata', 'downloading', 'stalleddl', 'queueddl', 'forceddl')
                    and getattr(owner, 'seq_dl', False) and not self._get_exclude_reason(owner)
                    and self._recheck_identity(owner, files) == snapshot[0]
                    and not self._upload_blocked(downloader_obj, owner, refresh=True, files=files)
                    and self._safe_recheck_info(self._evidence_cache.get(key), files, info, key)):
                discounted = True
                # 校验中 qB 可能把已下载进度临时置零。只沿用发起前核实过的同一选择集。
                weight = self._sequential_weight(snapshot[1], files)
            if source == 'recheck':
                self._admission_metric('recheck_seq_reservations' if discounted else 'recheck_full_reservations')
            elif state.startswith('checking') and not rechecking:
                self._admission_metric('cross_round_checking_bytes', weight)
            reservations[key] = dict(source=source, state=owner.state, weight=weight, known=known)
        return reservations

    def _manage_download_threshold_core(self, downloader_obj, torrents, paused_by_plugin: set, speed_ema: dict,
                                        wait_credit: dict, oversize_notified: set, prefix: str) -> bool:
        if getattr(self, '_metrics', None) is not None:
            admission = self._metrics.setdefault('admission', {})
            for field in ('started', 'new_starts', 'fresh_starts', 'fresh_lane_started',
                          'recovery_new_started', 'ordinary_resume_started'):
                admission.setdefault(field, 0)
        paused_by_plugin.update(self._recheck_threshold_pause_pending(torrents))
        self._observe_zombie_sources(torrents)
        try:
            self._skip_probe('disk_unknown')
            server_state = self._fetch_qb_server_state(downloader_obj.qbc)
        except Exception as e:
            logger.error(f"{prefix}获取磁盘空间失败: {e}")
            return False
        available = server_state.get('free_space_on_disk')
        if not self._valid_counter(available) or not self._valid_epoch(self._min_disk_space_threshold):
            logger.warning(f"{prefix}未获取到磁盘剩余空间，跳过")
            return False
        free_bytes = float(available)
        disk_budget_bytes = free_bytes - max(self.MIN_DISK_FLOOR_GB, self._min_disk_space_threshold) * 1024 ** 3
        actionable = {t.hash for t in torrents if t.hash not in self._metadata_hashes
                      and not t.state.lower().startswith('checking')}
        owner_reservations = self._owner_reservations(downloader_obj, actionable, disk_budget_bytes)
        owner_totals = Counter()
        for reservation in owner_reservations.values():
            owner_totals[reservation['source']] += reservation['weight']
        disk_budget_bytes -= sum(owner_totals.values())
        running, paused, new = [], [], []
        all_moved_skipped = 0
        trial_cooling_count = 0
        trial_failures = set()
        zombie_suppressed = 0
        ultra_slow_waiting = set()
        owners = self._threshold_owners() if self._fresh_fast_track else {}
        trial_dirty = False
        for torrent in torrents:
            if (torrent.hash in owner_reservations or float(getattr(torrent, 'progress', 0)) >= 1.0
                    or torrent.hash in self._metadata_hashes
                    or torrent.state.lower() in ('metadl', 'forcedmetadl')):
                continue
            if self._is_paused_state(torrent):
                if self._zombie_resume_suppressed(torrent, downloader_obj, deadline=self._round_deadline):
                    wait_credit[torrent.hash] = dict(credit=0.0, ts=time.time())
                    zombie_suppressed += 1
                    continue
                if self._hard_cooling(torrent):
                    continue
                if self._trial_cooling(torrent):
                    trial_cooling_count += 1
                    continue
                if self._probe_owned(torrent):
                    paused_by_plugin.discard(torrent.hash)
                    new.append(torrent)
                elif torrent.hash in paused_by_plugin:
                    if (self._backoff_entries().get(torrent.hash, {}).get('reason') == 'all_moved'
                            and self._deferred(torrent)):
                        continue
                    if self._all_moved_before_selection(torrent):
                        self._moved_shells[torrent.hash] = torrent
                        all_moved_skipped += 1
                        continue
                    paused.append(torrent)
                elif self._is_add_stopped_new(torrent):
                    new.append(torrent)
            elif self._is_downloading_state(torrent):
                running.append(torrent)

        if all_moved_skipped:
            self._inc_metric('admission', 'attempts', 0)
        running_weights = {}
        running_info = {}
        for torrent in running:
            key = torrent.hash
            files = self._ensure_fresh_files(downloader_obj, torrent)
            rinfo = self._remaining_download_info(downloader_obj, torrent) if files else None
            if not self._running_file_evidence_known(key, rinfo):
                self._refresh_weight_unknown = True
                continue
            running_info[key] = rinfo
            running_weights[key] = self._effective_download_weight(downloader_obj, torrent, rinfo, paused_by_plugin)
        unknown = self._refresh_weight_unknown or any(not item['known'] for item in owner_reservations.values())
        accounted = {h.lower(): entry['weight'] for h, entry in owner_reservations.items()}
        accounted.update({h.lower(): weight for h, weight in running_weights.items()})
        sessions = {t.hash.lower(): t.added_on for t in self._ownership_torrents}
        sessions.update({t.hash.lower(): t.added_on for t in running})
        disk_extra, spool_extra, overlap, unreflected = self._reconcile_round_reservations(accounted, sessions)
        disk_budget_bytes -= disk_extra
        raw_budget_bytes = 0 if self._emergency_low_disk else max(0, disk_budget_bytes)
        spool_budget = (0 if not math.isfinite(spool_extra)
                        else max(0, self._spool_admit_bytes + overlap - sum(owner_totals.values()) - spool_extra))
        if self._enable_spool_guard:
            raw_budget_bytes = min(raw_budget_bytes, spool_budget)

        backlog_drain = self._backlog_mode(len(new) + len(paused))
        cooling_dead = self._confirmed_dead & self._replacement_cooling_hashes(running, include_timeout=False) if backlog_drain else set()
        running_hashes = {t.hash for t in running}
        # 全局下载限速（如磁盘/IO监控触发）时速度失真，不更新平滑速度，沿用之前的记录
        try:
            # 只有极低的限速（如磁盘不足时的保护限速）才会让速度失真；I/O 自适应限速下速度仍有参考价值
            speed_limit = downloader_obj.get_speed_limit()[0]
            download_limited = self._valid_counter(speed_limit) and 0 < speed_limit <= 1024
        except Exception:
            speed_limit = None
            download_limited = False
        if download_limited:
            logger.info(f"{prefix}下载器处于全局限速状态，本轮沿用之前记录的平均速度")
        now = time.time()
        occupied = self._occupied_paths(downloader_obj, self._ownership_torrents or running)
        if occupied is None:
            inventory_tasks = self._ownership_torrents or torrents
            owned_paused_sunk_bytes, _, _ = self._owned_paused_sunk_inventory(
                inventory_tasks, paused_hashes=paused_by_plugin, ignore_resident_cache=True)
            if self._disk_recovery_state(free_bytes / 1024 ** 3, owned_paused_sunk_bytes)['mode'] != 'normal':
                self._run_deferred_metadata_starts(downloader_obj, inventory_tasks, block_auto_payload=True)
            self._skip_probe('deadline')
            return False
        for torrent in new:
            record = wait_credit.setdefault(torrent.hash, {'credit': 0.0, 'ts': now})
            elapsed = max(0, now - record.get('ts', now)) / 3600
            record['credit'] = min(self.MAX_WAIT_CREDIT, record['credit'] + elapsed * self.WAIT_CREDIT_PER_HOUR)
            record['ts'] = now
        quota = self._admission_slots()
        if self._spool_thaw_slots is not None:
            quota = min(quota, self._spool_thaw_slots)
        self._phase('window')
        inventory_tasks = self._ownership_torrents or torrents
        owned_paused_sunk_bytes, _, _ = self._owned_paused_sunk_inventory(
            inventory_tasks, paused_hashes=paused_by_plugin, ignore_resident_cache=True)
        prelim = self._disk_recovery_state(free_bytes / 1024 ** 3, owned_paused_sunk_bytes)
        prelim_mode = prelim['mode']
        priority_sunk_hashes = {t.hash for t in new
                                if (prelim_mode != 'normal' or self._fresh_fast_track)
                                and self._sunk_bytes(t, ignore_resident_cache=True) >= self.SUNK_MIN_BYTES
                                and not self._zombie_sunk(t)}
        probe_candidates = (self._lightweight_candidates(new, speed_ema, downloader_obj, occupied, raw_budget_bytes)
                            if backlog_drain and quota and raw_budget_bytes >= self.PROBE_RESERVE_MIN_BYTES
                            and self._probe_allowed() else [])
        _, _, initial_checks = self._probe_reservation(
            probe_candidates, raw_budget_bytes, raw_budget_bytes,
            min(quota, self.HIGH_SUNK_MAX_NEW_PER_RUN) if prelim['high_sunk'] else quota, {}, priority_sunk_hashes)
        window, oversize, measured, checks_used = self._new_window(
            downloader_obj, new, wait_credit, occupied, raw_budget_bytes, quota, backlog_drain,
            probe_reserve_checks=initial_checks, priority_sunk_hashes=priority_sunk_hashes)
        if getattr(self, '_metrics', None) is not None:
            self._update_metric('admission', waiting=len(new), window=len(window), oversize=len(oversize),
                                               running=len(running), paused=len(paused), quota=quota)
            self._inc_metric('rejected', 'oversize', len(oversize))
        self._phase('select')
        if new:
            logger.info(f"{prefix}添加即停止待调度 {len(new)} 个，本轮候选 {len(window)} 个，首次接管上限 {quota} 个")
        items = []
        info = {}
        completing = {}
        dead_hashes = set()
        try:
            switch_ts = dict(self.get_data('threshold_switch') or {})
        except Exception:
            switch_ts = {}
        stalled = set()
        fast_primary_stalled = set()
        cooling_stalled = set()
        guarded = set()
        pending = self._pending_hashes()
        guards = self._schedule_entries('file_upload_guard')
        slow = set()
        hot = set()
        initial = self._schedule_entries('probe_speed_meta')
        slow_entries = self._schedule_entries('slow_backlog_state')
        had_initial = len(initial)
        had_slow = bool(slow_entries)
        start_paths = {}
        owner_checks = set()
        low_throughput = set()
        active_slow = set()
        fresh_slow, finisher_hashes, zombie_hashes = set(), set(), set()
        slow_finishers_demoted = 0
        new_hashes = {torrent.hash for torrent in new}
        ema_meta = self._schedule_entries('speed_ema_meta')
        misses = self._miss_tables()
        holds = self._schedule_entries('replacement_resume_hold')
        unstartable_guard = set()
        escaped_table = self._schedule_entries('meta_escaped_reclaim')
        escaped_reclaim = set()
        for task in running + paused:
            if escaped_table.get(task.hash, {}).get('added_on') != task.added_on:
                continue
            if task.hash in running_hashes:
                paused_by_plugin.discard(task.hash)
                if escaped_table[task.hash].get('paused') is not False:
                    escaped_table[task.hash]['paused'] = False
                    self._save_schedule_entries('meta_escaped_reclaim')
            if (self._files_cache.get(task.hash, (None,))[0] == 'READY' and task.hash in self._evidence_cache
                    and self._sunk_bytes(task) >= self.SUNK_MIN_BYTES):
                if task.hash in running_hashes:
                    self._clear_escaped_reclaim_on_start(task)
            else:
                escaped_reclaim.add(task.hash)
        sunk_hashes = set()
        for torrent in running + paused + window:
            key = torrent.hash
            miss = self._get_replacement_miss(key, scan_snapshot=misses)
            if (key in holds or key in paused_by_plugin and miss) and self._replacement_resume_hold(
                    torrent, paused_by_plugin, miss=miss, switch=switch_ts.get(key, {})):
                self._inc_metric('rejected', 'replacement_resume_hold', 1)
                continue
            rinfo = running_info.get(key) if key in running_hashes else self._remaining_download_info(downloader_obj, torrent)
            if not rinfo or rinfo[0] <= 0:
                continue
            remaining, largest_file, files_left, completed_on_disk, largest_completing = rinfo
            sunk_b = self._sunk_bytes(torrent)
            if sunk_b >= self.SUNK_MIN_BYTES:
                sunk_hashes.add(key)
            is_running = torrent.hash in running_hashes
            if not is_running:
                paths = self._main_paths(torrent)
                conflict = self._path_conflict(paths, occupied, key)
                if not paths or self._spool_thaw_slots == 0 or (conflict and key not in paused_by_plugin):
                    measured.discard(torrent.hash)
                    continue
                start_paths[key] = paths
                if conflict:
                    owner_checks.add(key)
            if is_running and largest_completing > 0:
                completing[torrent.hash] = largest_completing
            state = torrent.state.lower()
            keep_reason = self._get_exclude_reason(torrent)
            sampling = (is_running and state in ('downloading', 'stalleddl', 'forceddl') and not download_limited)
            sample = self._probe_sample('probe_speed_meta', torrent)
            raw_speed = getattr(torrent, 'dlspeed', None)
            current = raw_speed / 1024 ** 2 if self._valid_counter(raw_speed) else None
            sampling = sampling and current is not None
            switch = switch_ts.get(key, {})
            formal = self._effective_schedule_speed(torrent, speed_ema, switch, now)
            previous = sample.get('speed') if formal is None else formal
            speed = self.UNKNOWN_SPEED_PRIOR if previous is None else previous
            if sampling:
                speed = current if previous is None else 0.6 * current + 0.4 * previous
                speed_ema[key] = round(speed, 3)
                active = self._active_speed(torrent)
                active = current if active is None else 0.6 * current + 0.4 * active
                ema_meta[key] = dict(added_on=torrent.added_on, ts=now, ema=speed_ema[key], active_ema=active)
                formal = speed
                initial.pop(key, None)
            eligible = (not keep_reason and torrent.hash not in self._protected_hashes
                        and torrent.hash not in self._recovering_hashes)
            weight = (running_weights[key] if is_running else
                      self._effective_download_weight(downloader_obj, torrent, rinfo, paused_by_plugin))
            evidence = self._evidence_cache.get(torrent.hash, {})
            upload_blocked = evidence.get('blocked') or evidence.get('backlog') or evidence.get('side_blocked')
            stall_valid = eligible and sampling and not upload_blocked
            valid = stall_valid and not largest_completing
            confirmed = self._sample_slow(torrent, current if valid else None)
            if confirmed and eligible:
                slow.add(torrent.hash)
            if (self._fresh_fast_track and is_running and eligible and sampling
                    and self._fresh_age_hours(torrent) is not None
                    and self._first_int_attr(torrent, ['time_active']) >= self.FRESH_PROBATION_SECONDS
                    and (getattr(torrent, 'progress', 0) or 0) < self.FINISHER_PROGRESS
                    and speed < self.FRESH_SLOW_MBPS):
                entries = self._schedule_entries('fresh_slow_state')
                prev = entries.get(key, {})
                same_session = prev.get('added_on') == torrent.added_on
                exhausted = same_session and prev.get('count', 0) > self.FRESH_SLOW_MAX_TRIES
                retry_grace = (same_session and prev.get('count', 0) >= 1 and (
                    (switch.get('action') == 'resume' and self._valid_epoch(switch.get('ts'))
                     and 0 <= now - switch['ts'] < self.FRESH_PROBATION_SECONDS)
                    or (self._valid_epoch(prev.get('until'))
                        and 0 <= now - prev['until'] < self.FRESH_PROBATION_SECONDS)
                ))
                if not exhausted and not retry_grace and (key not in slow or same_session):
                    slow.add(key)
                    fresh_slow.add(key)
                    if not (same_session and prev.get('until', 0) > now):
                        count = prev.get('count', 0) + 1 if same_session else 1
                        entries[key] = dict(added_on=torrent.added_on, count=count,
                                            until=now + self.FRESH_SLOW_RETRY_SECONDS)
                        if count <= self.FRESH_SLOW_MAX_TRIES and slow_entries.get(key, {}).get('added_on') == torrent.added_on:
                            slow_entries[key]['confirmed_slow'] = False
                            slow_entries[key]['slow_streak'] = 0
            blocked_guard, _ = self._candidate_guard(torrent, guards, pending)
            if not eligible or upload_blocked or blocked_guard:
                guarded.add(torrent.hash)
            if key in self._protected_hashes or upload_blocked or blocked_guard:
                unstartable_guard.add(key)
            if is_running:
                self._sample_hard_cooldown(torrent, stall_valid and not blocked_guard and
                                           self._is_explicit_zero_speed_limit(speed_limit), current, now)
                if self._fresh_fast_track:
                    trial_valid = stall_valid and not blocked_guard and self._is_explicit_zero_speed_limit(speed_limit)
                    trial_dirty |= self._sample_slow_trial(torrent, trial_valid, current, now)
                    if (trial_valid and self._is_confirmed_old_task(torrent, now)
                            and state in ('downloading', 'stalleddl') and not largest_completing
                            and remaining > self.FINISHER_LEFT_BYTES and torrent.progress < self.FINISHER_PROGRESS
                            and key not in self._rechecked_this_run | self._rebuild_slots
                            and self._slow_trial_failure_eligible(
                                torrent, self._schedule_entries('slow_trial_state').get(key, {}), now)):
                        trial_failures.add(key)
            if self._sample_low_throughput(torrent, backlog_drain and valid and not blocked_guard,
                                           switch, now) and (weight >= self.LARGE_TASK_BYTES or confirmed):
                low_throughput.add(key)
            if self._sample_stalled(torrent, backlog_drain and stall_valid and not blocked_guard,
                                    switch_ts.get(torrent.hash, {}), sample, now):
                stalled.add(torrent.hash)
                # 复用本次已校验的 primary 判定，只影响本轮让位和回退保护。
                if (self._fresh_fast_track and self._is_confirmed_old_task(torrent, now)
                        and slow_entries[key]['stalled_snapshot'][-1]):
                    fast_primary_stalled.add(key)
            elif (torrent.hash in cooling_dead and valid and not blocked_guard and state == 'stalleddl'
                  and torrent.progress == 0 and not torrent.dlspeed and not getattr(torrent, 'num_seeds', 0)
                  and not getattr(torrent, 'num_complete', 0) and not sample.get('speed')):
                cooling_stalled.add(torrent.hash)
            seeders = self._schedule_seeders(torrent)
            if self._is_hot_for_selection(torrent, formal, current if sampling else None):
                hot.add(torrent.hash)
            tracker = self._probe_sample('probed_seeders', torrent)
            if (speed > 0.05 or any(self._valid_counter(getattr(torrent, f, None)) and getattr(torrent, f) > 0
                                    for f in ('num_seeds', 'connected_seeds'))
                    or (tracker.get('source') == 'tracker' and tracker['seeders'] > 0)):
                active_slow.add(key)
            # 死种：无人做种、测过速度且几乎为0。它们不累积等待补偿、也不享受下载中加分，
            # 否则等久了价值会超过真正在下的种子，把快种子挤成暂停、空间预算被死种占满
            # qB 自己排队的种子速度本来就是0、tracker 也没汇报，不能据此判成死种
            queued = 'queued' in (getattr(torrent, 'state', '') or '').lower()
            dead = (not queued and state not in ('metadl', 'checkingdl', 'checkingresumedata', 'allocating')
                    and seeders <= 0 and (formal is not None or bool(sample)) and speed <= self.DEAD_SPEED_MBPS
                    and self._first_int_attr(torrent, ['time_active']) >= self._seed_check_grace_minutes * 60)
            # 等待补偿：暂停期间按小时累积（带上限），恢复后按有效采样时间衰减，防止慢种恢复后永久压制快种
            record = wait_credit.get(torrent.hash) or {'credit': 0.0, 'ts': now}
            credit_since = record.get('ts', now)
            recent = self._schedule_entries('slow_hard_cooldown').get(key, {})
            if is_running and recent.get('added_on') == torrent.added_on and self._valid_epoch(recent.get('resumed_at')):
                credit_since = max(credit_since, recent['resumed_at'])
            if self._fresh_fast_track:
                trial = self._schedule_entries('slow_trial_state').get(key, {})
                if trial.get('added_on') == torrent.added_on and self._valid_epoch(trial.get('until')):
                    credit_since = max(credit_since, trial['until'])
            dt_hours = max(now - credit_since, 0) / 3600
            limited_slow = backlog_drain and torrent.hash in slow
            active_ema = self._active_speed(torrent) if self._fresh_fast_track and not is_running and key in slow else None
            ultra_slow_paused = (not dead and active_ema is not None and active_ema < self.SLOW_TRIAL_FAIL_MBPS
                                 and self._first_int_attr(torrent, ['time_active']) >= self.SLOW_MIN_ACTIVE_SECONDS)
            bonus = self._seeder_bonus(seeders)
            if formal is not None:
                bonus *= 0.25
            sunk_bonus = 0.0
            if prelim_mode != 'normal' and not dead and key in sunk_hashes:
                ratio = sunk_b / max(sunk_b + remaining, 1)
                scale = min(sunk_b / (5 * 1024 ** 3), 1.0)
                efficiency = min(sunk_b / max(remaining, 1024 ** 3), 4.0) / 4.0
                sunk_bonus = round(self.SUNK_BONUS_MAX * (0.4 * scale + 0.3 * ratio + 0.3 * efficiency), 3)
                if key in slow:
                    sunk_bonus = min(sunk_bonus, 2.0)
            progress = getattr(torrent, 'progress', 0) or 0
            lane_bonus = 0.0
            if self._fresh_fast_track and not dead:
                if key in sunk_hashes and self._zombie_sunk(torrent, remaining=remaining, is_slow=(key in slow)):
                    sunk_bonus = 0.0
                    zombie_hashes.add(key)
                elif key in sunk_hashes and (weight <= self.FINISHER_LEFT_BYTES
                                             or (progress >= self.FINISHER_PROGRESS and weight <= self.FRESH_MAX_ITEM_BYTES)):
                    if self._finisher_viable(torrent, current=current if sampling else None, confirmed_slow=key in slow):
                        lane_bonus = self.FINISHER_BONUS
                        finisher_hashes.add(key)
                    else:
                        slow_finishers_demoted += 1
                elif key not in slow:
                    lane_bonus = self._fresh_bonus(torrent)
            if (ultra_slow_paused and key not in finisher_hashes
                    and self._ultra_slow_waiting(torrent, owners, switch, now)):
                ultra_slow_waiting.add(key)
            elif dead:
                record['credit'] = 0.0
            elif ultra_slow_paused:
                record['credit'] = min(record['credit'], self.SLOW_BACKLOG_MAX_WAIT_CREDIT)
            elif not is_running:
                record['credit'] = min(self.MAX_WAIT_CREDIT, record['credit'] + self.WAIT_CREDIT_PER_HOUR * dt_hours)
            elif sampling:
                record['credit'] = max(0.0, record['credit'] - self.WAIT_CREDIT_DECAY_PER_HOUR * dt_hours)
            record['ts'] = now
            wait_credit[torrent.hash] = {'credit': round(record['credit'], 3), 'ts': now}
            # 没有速度数据的种子给一个很小的价值，让剩余预算可以分给它们去试速度
            credit = min(record['credit'], self.SLOW_BACKLOG_MAX_WAIT_CREDIT) if limited_slow else record['credit']
            if key in ultra_slow_waiting:
                credit = 0.0
            value = speed + credit + bonus + sunk_bonus + lane_bonus + 0.0001
            if is_running and not dead:
                if limited_slow:
                    value = value * self.SLOW_RUNNING_BONUS + self.SLOW_RUNNING_MARGIN
                else:
                    value = value * self.RUNNING_BONUS + self.RUNNING_MARGIN
            if dead:
                dead_hashes.add(torrent.hash)
            if weight > raw_budget_bytes > 0:
                oversize.append((torrent, remaining))
            items.append((torrent.hash, weight, value))
            info[torrent.hash] = (torrent, remaining, speed, is_running, weight, keep_reason)

        hard_entries = self._schedule_entries('slow_hard_cooldown')
        if hard_entries:
            for task in self._ownership_torrents or torrents:
                if (task.hash not in info or not info[task.hash][3]) and task.hash in hard_entries:
                    self._sample_hard_cooldown(task, False, None, now)
            self._save_schedule_entries('slow_hard_cooldown')
        if self._fresh_fast_track:
            self._cleanup_slow_trials(inventory_tasks, info, trial_dirty)
        for key in slow_entries.keys() - info.keys():
            # 本轮被保护、进入恢复、文件未知或已完成的任务不能延续之前的连续样本。
            self._clear_stalled(slow_entries[key])
            self._clear_low(slow_entries[key])
        if slow_entries or had_slow:
            self._save_schedule_entries('slow_backlog_state')
        if len(initial) != had_initial:
            self._save_schedule_entries('probe_speed_meta')
        if fresh_slow:
            self._save_schedule_entries('fresh_slow_state')
        # 预留即将完成文件的跨挂载 move 瞬时双倍占盘缓冲（仅压缩放行新任务的预算上限，已高进度在跑的本身已在 move_headroom 保护内）
        move_headroom = min(sum(sorted(completing.values(), reverse=True)[:3]), self.MAX_MOVE_HEADROOM_BYTES)
        disk_admit = max(0, disk_budget_bytes - move_headroom)
        admit_budget = min(disk_admit, spool_budget) if self._enable_spool_guard else disk_admit
        if unknown:
            admit_budget = 0
        items = [(torrent_hash, info[torrent_hash][4], value + (1000 if info[torrent_hash][5] else 0))
                 for torrent_hash, weight, value in items]
        sprint_items = [item for item in items if item[0] in completing]
        original_sprint = ({key for key, _, _ in sprint_items} if sum(item[1] for item in sprint_items) <= raw_budget_bytes
                           else self._knapsack_select(sprint_items, raw_budget_bytes))
        hard_candidates = stalled & (slow | original_sprint | fast_primary_stalled)
        soft_candidates = (stalled - hard_candidates) | cooling_stalled
        cooling = {key for key, switch in switch_ts.items() if key in info and now - switch.get('ts', 0) < self.SWITCH_COOLDOWN
                   and (not switch.get('yield_pause') or (switch.get('downloader') == self._current_downloader
                                                          and switch.get('added_on') == info[key][0].added_on))}
        blocked = {key for key in cooling - running_hashes if switch_ts[key].get('action') == 'pause'}
        yield_cooling = {key for key in blocked if switch_ts[key].get('yield_pause')}
        resumed = sorted((key for key in cooling & running_hashes if switch_ts[key].get('action') == 'resume'),
                         key=lambda key: -switch_ts[key].get('ts', 0))
        fresh_slow_entries = self._schedule_entries('fresh_slow_state') if self._fresh_fast_track else {}
        fresh_slow_cooling = {
            key for key in info
            if not info[key][5] and key not in completing
            and fresh_slow_entries.get(key, {}).get('added_on') == info[key][0].added_on
            and fresh_slow_entries[key].get('until', 0) > now
        } if self._fresh_fast_track else set()
        if yield_cooling or fresh_slow_cooling:
            items = [item for item in items if item[0] not in yield_cooling and item[0] not in fresh_slow_cooling]
        verified_resumes = {}

        def can_resume(key):
            if key not in owner_checks:
                return True
            if key not in verified_resumes:
                verified_resumes[key] = self._resume_path_clear(
                    downloader_obj, info[key][0], start_paths[key], occupied, paused_by_plugin)
            return verified_resumes[key]

        owned_paused_sunk_bytes, all_paused_sunk_bytes, _ = self._owned_paused_sunk_inventory(
            inventory_tasks, paused_hashes=paused_by_plugin, conservative_unverified_probe=True)
        for task in running + paused:
            if (task.hash in escaped_reclaim and self._files_cache.get(task.hash, (None,))[0] == 'READY'
                    and task.hash in self._evidence_cache and self._sunk_bytes(task) >= self.SUNK_MIN_BYTES):
                if task.hash in running_hashes:
                    self._clear_escaped_reclaim_on_start(task)
                escaped_reclaim.discard(task.hash)
        active_escaped_reclaim = running_hashes & escaped_reclaim
        zero_paused = {t.hash for t in paused if self._is_zero_payload_start(t)}
        recovery_new_hashes = (new_hashes - sunk_hashes) | zero_paused | escaped_reclaim
        admit_new_hashes = new_hashes | {t.hash for t in paused if self._zero_payload_needs_admission(t, paused_by_plugin)}
        healthy_active_sunk = sum(
            1 for h in running_hashes & sunk_hashes if h in info and h not in dead_hashes | stalled | escaped_reclaim)
        admit_cap = max(0, min(admit_budget, raw_budget_bytes))
        resumable_sunk = sum(
            1 for h in (sunk_hashes - running_hashes)
            if h in info and h not in dead_hashes | unstartable_guard | yield_cooling | recovery_new_hashes
            and (h not in new_hashes or self._admission_slots() > 0)
            and 0 < info[h][4] <= admit_cap and can_resume(h)
        )
        recovery = self._disk_recovery_state(
            free_bytes / 1024 ** 3, owned_paused_sunk_bytes,
            resumable_sunk=resumable_sunk, active_sunk=healthy_active_sunk)
        recovery_mode = recovery['mode']
        effective_block_new = recovery['block_new']
        high_sunk_new_cap = self.HIGH_SUNK_MAX_NEW_PER_RUN if recovery['high_sunk'] and not effective_block_new else None
        new_started_this_round = 0 if self._qb_stop_on_metadata else self._metadata_starts
        max_new_slots = None if high_sunk_new_cap is None else max(0, high_sunk_new_cap - new_started_this_round)
        disk_recovery = dict(mode=recovery_mode, block_new=effective_block_new, high_sunk=recovery['high_sunk'],
                             owned_paused_sunk_gb=round(owned_paused_sunk_bytes / 1024 ** 3, 3),
                             all_paused_sunk_gb=round(all_paused_sunk_bytes / 1024 ** 3, 3),
                             resumable_sunk=resumable_sunk, active_sunk=healthy_active_sunk)
        self._set_metric('admission', 'disk_recovery', disk_recovery)
        self._inc_metric('admission', 'new_start_bytes', 0)
        self._inc_metric('probe', 'probe_start_bytes', 0)
        fresh_lane, fresh_keep = set(), set()
        fresh_started = 0
        fresh_gate = not unknown and self._fresh_gate(free_bytes / 1024 ** 3, recovery)
        free_gb = free_bytes / 1024 ** 3
        fresh_share = 0.75 if free_gb >= 80 else 0.65 if free_gb >= 50 else 0.50
        lane_limit = min(self.FRESH_LANE_MAX_BYTES, max(0, admit_cap) * fresh_share)
        running_fresh = set()
        if self._fresh_fast_track and self._new_first_hours > 0:
            running_fresh = {
                h for h in running_hashes if h in info
                and h not in slow | stalled | dead_hashes | guarded | escaped_reclaim | fresh_slow_cooling
                and self._fresh_age_hours(info[h][0]) is not None
            }
            fresh_keep_cands = [
                h for h in running_fresh
                if h in hot or (self._active_speed(info[h][0]) or 0) >= self.FRESH_KEEP_MBPS
            ]
            keep_used = 0
            for h in sorted(fresh_keep_cands, key=lambda h: (-info[h][2], h)):
                w = info[h][4]
                if keep_used + w <= lane_limit or (not fresh_keep and w <= max(0, admit_cap)):
                    fresh_keep.add(h)
                    keep_used += w
        if fresh_gate:
            def _fresh_pool_key(h):
                age = self._fresh_age_hours(info[h][0])
                return (h not in hot, -self._probe_sample('probe_speed_meta', info[h][0]).get('speed', 0),
                        age is None or age > self.FRESH_PEAK_HOURS, -info[h][0].added_on, h)

            item_cap = max(self.FRESH_MAX_ITEM_BYTES, lane_limit)
            pool = sorted(
                (h for h in recovery_new_hashes - escaped_reclaim
                 if h in info and h in start_paths
                 and h not in slow | dead_hashes | stalled | guarded | unstartable_guard | blocked | fresh_slow_cooling
                 and escaped_table.get(h, {}).get('added_on') != info[h][0].added_on
                 and 0 < info[h][4] <= item_cap and self._fresh_ok(info[h][0])),
                key=_fresh_pool_key)
            used = sum(info[h][4] for h in running_fresh)
            for h in pool:
                if len(fresh_lane) >= self.FRESH_MAX_NEW_PER_RUN:
                    break
                if used + info[h][4] <= lane_limit:
                    fresh_lane.add(h)
                    used += info[h][4]
            if not fresh_lane and not running_fresh:
                first = next((h for h in pool if info[h][4] <= max(0, admit_cap)), None)
                if first:
                    fresh_lane.add(first)
            recovery_new_hashes = recovery_new_hashes - fresh_lane

        slow_probe_old = set()
        hard_unstartable = (running_hashes | guarded | unstartable_guard | pending | self._protected_hashes
                            | self._recovering_hashes | yield_cooling | fresh_slow_cooling | dead_hashes)
        if self._fresh_fast_track:
            for key in slow - running_hashes - finisher_hashes - fresh_lane - hot - dead_hashes - guarded - unstartable_guard:
                task = info[key][0]
                if info[key][4] > self.LARGE_TASK_BYTES and self._is_confirmed_old_task(task, now):
                    active_ema = self._active_speed(task)
                    if active_ema is not None and active_ema < self.SLOW_TRIAL_FAIL_MBPS:
                        slow_probe_old.add(key)
            # 等待中的老大包仍须隔离，不能回流到普通背包或补位池。
            waiting_large = slow_probe_old & ultra_slow_waiting
            if waiting_large:
                slow_probe_old -= waiting_large
                items = [item for item in items if item[0] not in waiting_large]
                hard_unstartable.update(waiting_large)

        def protect_magnets():
            self._run_deferred_metadata_starts(downloader_obj, inventory_tasks, block_auto_payload=True)

        def resume_magnets():
            nonlocal new_started_this_round
            if not effective_block_new and self._deferred_metadata_start and not unknown:
                left = None if high_sunk_new_cap is None else max(0, high_sunk_new_cap - new_started_this_round)
                new_started_this_round += self._run_deferred_metadata_starts(
                    downloader_obj, inventory_tasks, max_meta_starts=left)

        def _on_main_sunk_started(task, used_bytes):
            nonlocal effective_block_new, new_started_this_round, fresh_started
            if not self._last_start_escaped_new and self._sunk_bytes(task) >= self.SUNK_MIN_BYTES:
                disk_recovery['active_sunk'] += 1
                if recovery_mode == 'tight' and not effective_block_new:
                    effective_block_new = disk_recovery['block_new'] = True
                    protect_magnets()
            if task.hash in fresh_lane:
                fresh_started += 1
                self._inc_metric('admission', 'fresh_starts', 1)
                self._inc_metric('admission', 'fresh_lane_started', 1)
            elif task.hash in recovery_new_hashes or self._last_start_escaped_new:
                new_started_this_round += 1
                self._inc_metric('admission', 'new_start_bytes', used_bytes)
                self._inc_metric('admission', 'recovery_new_started', 1)
            else:
                self._inc_metric('admission', 'ordinary_resume_started', 1)

        if effective_block_new or (unknown and recovery_mode != 'normal'):
            protect_magnets()
        elif not unknown:
            for key in active_escaped_reclaim:
                if key in info:
                    self._cancel_escaped_pending(info[key][0])

        def release_running_escapes(retained):
            if not effective_block_new and not unknown:
                for key in active_escaped_reclaim & retained:
                    if key in info:
                        self._clear_escaped_reclaim_on_start(info[key][0])

        if backlog_drain:
            oldest = sorted((item for item in window if 0 < item.added_on <= now - 86400
                             and item.hash not in dead_hashes), key=lambda item: (item.added_on, item.hash))
            fair_slots = 2 if oldest and oldest[0].added_on <= now - 172800 else 1
            long_wait = [item.hash for item in oldest[:fair_slots]]

        replacements = {h for h in start_paths if h in info and h not in hard_unstartable | blocked
                        and self._replacement_priority.get(h.lower()) == info[h][0].added_on}
        if effective_block_new:
            replacements -= recovery_new_hashes
        # 冲刺种子使用原始预算，其他种子使用扣除缓冲后的预算。
        for pass_idx, yielding in enumerate((hard_candidates, set())):
            sprint = original_sprint - yielding
            if effective_block_new:
                sprint -= active_escaped_reclaim
            sprint_weight = sum(info[key][4] for key in sprint)
            budget_bytes = min(admit_budget, raw_budget_bytes - sprint_weight)
            stalled = yielding.copy()
            if soft_candidates and any(key not in running_hashes and key not in slow and not info[key][5]
                                       and key not in pending and key not in self._protected_hashes
                                       and key not in self._recovering_hashes and 0 < weight <= budget_bytes
                                       for key, weight, _ in items):
                stalled.update(soft_candidates)
            candidates = [item for item in items if item[0] not in yielding] if yielding else items
            forced = sprint | {key for key, weight, _ in candidates
                               if weight <= 0 and key not in fresh_slow_cooling and (info[key][3] or budget_bytes > 0)}
            if replacements:
                self._plan_group([i for i in candidates if i[0] in replacements], budget_bytes,
                                 forced, admit_new_hashes, quota, start_paths, can_resume,
                                 cap_hashes=recovery_new_hashes, cap_slots=max_new_slots)
            forced_weight = sum(info[h][4] for h in forced - sprint)
            for key in resumed:
                if key not in stalled and key not in forced and key not in fresh_slow_cooling and forced_weight + info[key][4] <= budget_bytes:
                    forced.add(key)
                    forced_weight += info[key][4]
            small_finisher_reserve = 0
            if fresh_keep and finisher_hashes:
                excluded = (forced | fresh_keep | stalled | yielding | dead_hashes | guarded
                            | unstartable_guard | blocked | yield_cooling | fresh_slow_cooling)
                raw_reserve = sum(
                    info[h][4] for h in finisher_hashes - excluded
                    if 0 < info[h][4] <= min(self.FINISHER_LEFT_BYTES, budget_bytes)
                    and (info[h][3] or can_resume(h))
                )
                small_finisher_reserve = min(raw_reserve, self.FINISHER_RESERVE_MAX_BYTES)
            fresh_keep_budget = max(0, budget_bytes - small_finisher_reserve)
            for key in sorted(fresh_keep - stalled - yielding, key=lambda h: (-info[h][2], h)):
                if key not in forced and forced_weight + info[key][4] <= fresh_keep_budget:
                    forced.add(key)
                    forced_weight += info[key][4]
            if pass_idx == 1 and fast_primary_stalled:
                fallback_keep = (hard_candidates & fast_primary_stalled & running_hashes) - forced - fresh_slow_cooling
                for key in sorted(fallback_keep, key=lambda h: (-info[h][2], h)):
                    if forced_weight + info[key][4] <= budget_bytes:
                        forced.add(key)
                        forced_weight += info[key][4]
            if effective_block_new:
                forced -= recovery_new_hashes
                forced_weight = sum(info[h][4] for h in forced - sprint)
            if not backlog_drain:
                break
            selected_slow = slow | stalled
            waiting_slow = ((selected_slow & active_slow) - running_hashes - yielding - yield_cooling
                            - dead_hashes - guarded - ultra_slow_waiting)
            plan = self._drain_select(candidates, budget_bytes + sprint_weight, forced, selected_slow, blocked,
                                      wait_credit, switch_ts, probe_candidates, new_hashes, waiting_slow,
                                      hot=hot - stalled, sprint_weight=sprint_weight, long_wait=long_wait,
                                      dead=dead_hashes, start_paths=start_paths, can_resume=can_resume,
                                      sunk=sunk_hashes, active_slow=active_slow - stalled,
                                      recovery_mode=recovery_mode, block_new=effective_block_new,
                                      max_new_slots=max_new_slots, recovery_new_hashes=recovery_new_hashes,
                                      admit_new_hashes=admit_new_hashes, fresh_lane=fresh_lane,
                                      finisher=finisher_hashes, zombie=zombie_hashes,
                                      slow_probe_old=slow_probe_old, unstartable=hard_unstartable)
            if not yielding or plan['chosen'] - running_hashes - selected_slow - dead_hashes - guarded - blocked:
                break
        slow.update(stalled)
        if self._fresh_fast_track:
            fresh_metrics = dict(
                gate=fresh_gate, lane=len(fresh_lane), keep=len(fresh_keep), kept_fresh=len(fresh_keep & forced),
                slow=len(fresh_slow), finishers=len(finisher_hashes), zombies=len(zombie_hashes),
                finisher_reserve_bytes=round(small_finisher_reserve), slow_finishers_demoted=slow_finishers_demoted,
                all_moved_skipped=all_moved_skipped, slow_trial_failed=0, slow_probe_old=len(slow_probe_old),
                trial_cooling=trial_cooling_count, ultra_slow_waiting=len(ultra_slow_waiting), trial_early_capped=0,
                zombie_suppressed=zombie_suppressed)
            self._set_metric('admission', 'fresh', fresh_metrics)
        elif all_moved_skipped:
            self._inc_metric('admission', 'all_moved_skipped', all_moved_skipped)
        if getattr(self, '_metrics', None) is not None:
            reason = 'none'
            if budget_bytes <= 0:
                if self._emergency_low_disk or free_bytes <= self._min_disk_space_threshold * 1024 ** 3:
                    reason = 'disk_threshold'
                elif any(not row['known'] for row in owner_reservations.values()):
                    reason = 'unknown_owner'
                elif disk_budget_bytes <= 0:
                    reason = 'owner_' + owner_totals.most_common(1)[0][0] if owner_totals else 'started'
                elif disk_admit <= 0:
                    reason = 'move_headroom'
                else:
                    reason = 'sprint' if sprint_weight else 'spool'
            owners = sorted(owner_reservations.items(), key=lambda pair: -pair[1]['weight'])
            self._update_metric(
                'admission',
                stalled_yield=len(stalled), free_bytes=free_bytes, threshold_bytes=self._min_disk_space_threshold * 1024 ** 3,
                owner_bytes=dict(owner_totals), owner_reserved_bytes=sum(owner_totals.values()),
                owner_reservations=[dict(hash=key[:10], **row) for key, row in owners[:8]],
                spool_reserved_bytes=self._spool_reserved, spool_overlap_bytes=overlap, unreflected_bytes=unreflected,
                spool_admit_bytes=self._spool_admit_bytes if math.isfinite(self._spool_admit_bytes) else None,
                raw_budget_bytes=raw_budget_bytes, move_headroom_bytes=move_headroom, sprint_bytes=sprint_weight,
                budget_bytes=max(0, budget_bytes), zero_budget_reason=reason,
                disk_recovery=disk_recovery)
        logger.info(f"{prefix}慢速确认 {len(slow)} 个，慢速软配额 "
                    f"{StringUtils.str_filesize(max(0, budget_bytes) * self.SLOW_BUDGET_SHARE) if backlog_drain else '关闭'}")
        total_running = sum(info[h][4] for h in info if info[h][3])
        logger.info(f"{prefix}剩余空间 {StringUtils.str_filesize(free_bytes)}，最小阈值 {self._min_disk_space_threshold}GB，"
                    f"可用预算 {StringUtils.str_filesize(max(budget_bytes, 0))}"
                    f"{f'（已预留跨挂载整理缓冲 {StringUtils.str_filesize(move_headroom)}）' if move_headroom else ''}；"
                    f"下载中{len(running)}个（还需{StringUtils.str_filesize(total_running)}），插件暂停{len(paused)}个")
        logger.info(f"{prefix}超预算 {len(oversize)} 个")
        measured.update(info)

        def report_budget():
            if raw_budget_bytes <= 0:
                return
            valid = {h for h in measured if h not in self._protected_hashes and h not in self._moved_shells
                     and self._backoff_entries().get(h, {}).get('until', 0) <= now}
            new_oversize = self._oversize_alerts(oversize, valid, oversize_notified, now)
            if new_oversize:
                self._send('oversize', f"📦 {self._notify_prefix}｜{len(new_oversize)} 个种子超出可用空间",
                           f"💾 剩余 {StringUtils.str_filesize(free_bytes)} − 阈值 {self._min_disk_space_threshold}G = 预算 {StringUtils.str_filesize(max(budget_bytes, 0))}\n"
                           + self._section("当前空间下无法下载完成", [
                               f"• {self._name(t.name)}\n  还需 {StringUtils.str_filesize(r)} · 进度 {getattr(t, 'progress', 0) * 100:.0f}%"
                               for t, r in new_oversize])
                           + "\n建议清理磁盘空间；要优先下载的种子可打上 keep 标签")

        if unknown and total_running <= raw_budget_bytes and not self._emergency_low_disk:
            self._skip_probe('weight_unknown')
            return False
        if not items and not backlog_drain and not (running_hashes & fresh_slow_cooling):
            resume_magnets()
            self._skip_probe('weight_unknown' if unknown else 'budget' if budget_bytes <= 0 else 'quota' if not quota else 'empty')
            report_budget()
            return False

        if (not trial_failures and not backlog_drain and total_running - sprint_weight <= budget_bytes and not paused and not window
                and completing.keys() <= sprint and not (effective_block_new and running_hashes & recovery_new_hashes)
                and not (running_hashes & fresh_slow_cooling)):
            release_running_escapes(running_hashes)
            resume_magnets()
            self._skip_probe('weight_unknown' if unknown else 'no_waiting')
            report_budget()
            logger.info(f"{prefix}下载中种子总需求在预算内，无需调整")
            return False

        keep_hashes = {h for h in info if info[h][5]}
        for h in keep_hashes:
            logger.info(f"{prefix}优先排程（{info[h][5]}）: {info[h][0].name}，还需{StringUtils.str_filesize(info[h][1])}")
        if forced_weight > budget_bytes:
            logger.warning(f"{prefix}保持下载的种子共需{StringUtils.str_filesize(forced_weight)}，已超过可用预算，其它种子将全部暂停")

        probe_hashes = set()
        reserve_bytes = reserve_slots = reserve_checks = 0
        recent_pauses = {h for h in blocked if now - switch_ts[h].get('ts', 0) < 300}
        if backlog_drain:
            chosen = plan['chosen']
            probe_hashes = plan['probe_hashes']
            reserve_bytes = plan['probe_reserve_bytes']
            reserve_slots = plan['probe_reserve_slots']
            reserve_checks = plan['probe_reserve_checks']
        else:
            chosen = forced.copy()
            eligible_items = [i for i in items if i[0] not in recovery_new_hashes] if effective_block_new else items
            pool_items = [i for i in eligible_items if i[0] not in slow_probe_old] if slow_probe_old else eligible_items
            if recovery_mode != 'normal':
                sunk_pool = [i for i in pool_items if i[0] in sunk_hashes and i[0] not in dead_hashes]
                rest_pool = [i for i in pool_items if i[0] not in sunk_hashes or i[0] in dead_hashes]
                if finisher_hashes or fresh_lane or zombie_hashes:
                    groups = (
                        [i for i in pool_items if i[0] in finisher_hashes and i[0] not in dead_hashes],
                        [i for i in sunk_pool if i[0] not in finisher_hashes | zombie_hashes],
                        [i for i in rest_pool if i[0] in fresh_lane],
                        [i for i in sunk_pool if i[0] in zombie_hashes],
                        [i for i in rest_pool if i[0] not in fresh_lane],
                    )
                else:
                    groups = (sunk_pool, rest_pool)
                for group in groups:
                    for cooling in (False, True):
                        leftover = budget_bytes - sum(info[h][4] for h in chosen - sprint)
                        if leftover <= 0:
                            break
                        if cooling and not blocked:
                            continue
                        before_step = chosen.copy()
                        self._plan_group([i for i in group if (i[0] in blocked) == cooling], leftover,
                                         chosen, admit_new_hashes, quota, start_paths, can_resume,
                                         cap_hashes=recovery_new_hashes, cap_slots=max_new_slots)
                        if cooling:
                            refill = chosen - before_step
                            if refill:
                                logger.info(f"{prefix}预算还剩{StringUtils.str_filesize(max(leftover, 0))}，"
                                            f"{len(refill)}个暂停冷却中的种子提前恢复")
            elif finisher_hashes or fresh_lane or zombie_hashes:
                groups = (
                    [i for i in pool_items if i[0] in finisher_hashes and i[0] not in dead_hashes],
                    [i for i in pool_items if i[0] in fresh_lane and i[0] not in finisher_hashes],
                    [i for i in pool_items if i[0] not in finisher_hashes | fresh_lane | zombie_hashes],
                    [i for i in pool_items if i[0] in zombie_hashes and i[0] not in finisher_hashes],
                )
                for cooling in (False, True):
                    if cooling and not blocked:
                        continue
                    before_refill = chosen.copy()
                    for group in groups:
                        leftover = budget_bytes - sum(info[h][4] for h in chosen - sprint)
                        if leftover <= 0:
                            break
                        self._plan_group([i for i in group if (i[0] in blocked) == cooling], leftover,
                                         chosen, admit_new_hashes, quota, start_paths, can_resume,
                                         cap_hashes=recovery_new_hashes, cap_slots=max_new_slots)
                    if cooling:
                        refill = chosen - before_refill
                        if refill:
                            leftover = budget_bytes - sum(info[h][4] for h in chosen - sprint)
                            logger.info(f"{prefix}预算还剩{StringUtils.str_filesize(max(leftover, 0))}，"
                                        f"{len(refill)}个暂停冷却中的种子提前恢复")
            else:
                self._plan_group([i for i in pool_items if i[0] not in blocked], budget_bytes - forced_weight,
                                 chosen, admit_new_hashes, quota, start_paths, can_resume,
                                 cap_hashes=recovery_new_hashes, cap_slots=max_new_slots)
                # 暂停冷却只用来防止来回互换，选完还有空余时允许回填。
                leftover = budget_bytes - sum(info[h][4] for h in chosen - sprint)
                before_refill = chosen.copy()
                if blocked:
                    self._plan_group([i for i in pool_items if i[0] in blocked], leftover, chosen,
                                     admit_new_hashes, quota, start_paths, can_resume,
                                     cap_hashes=recovery_new_hashes, cap_slots=max_new_slots)
                refill = chosen - before_refill
                if refill:
                    logger.info(f"{prefix}预算还剩{StringUtils.str_filesize(max(leftover, 0))}，"
                                f"{len(refill)}个暂停冷却中的种子提前恢复")
            if slow_probe_old:
                def remaining_budget():
                    return budget_bytes - sum(info[h][4] for h in chosen - sprint)

                def has_slot(h):
                    return ((h not in admit_new_hashes or len(chosen & admit_new_hashes) < quota)
                            and (max_new_slots is None or h not in recovery_new_hashes
                                 or len(chosen & recovery_new_hashes) < max_new_slots))

                if not self._has_actionable_priority(
                        fresh_lane, new_hashes, finisher_hashes, effective_block_new, chosen, hard_unstartable,
                        slow, dead_hashes, blocked, recent_pauses, start_paths, {h: w for h, w, _ in eligible_items},
                        remaining_budget(), has_slot, can_resume):
                    self._plan_old_large(eligible_items, slow_probe_old, blocked | recent_pauses, probe_hashes,
                                         remaining_budget, chosen, admit_new_hashes, quota, start_paths, can_resume,
                                         recovery_new_hashes, max_new_slots)
        spare = budget_bytes - sum(info[h][4] for h in chosen - sprint) - reserve_bytes
        swap = self._low_replacement(low_throughput - stalled - sprint, chosen, items, info, spare,
                                     slow | dead_hashes | guarded | blocked | probe_hashes, hot, new_hashes,
                                     reserve_slots, start_paths, can_resume,
                                     sunk=sunk_hashes, recovery_mode=recovery_mode, block_new=effective_block_new,
                                     max_new_slots=max_new_slots, recovery_new_hashes=recovery_new_hashes,
                                     admit_new_hashes=admit_new_hashes)
        if swap:
            release, substitute = swap
            chosen = (chosen - {release}) | {substitute}
            yielding = yielding | {release}
        prio_all = fresh_lane | (set() if effective_block_new else new_hashes) | finisher_hashes
        if (swap and slow_probe_old and substitute in prio_all
                and substitute in start_paths and substitute not in hard_unstartable):
            chosen -= slow_probe_old
        planned_chosen = set(chosen)
        chosen -= trial_failures
        to_pause = [h for h in info if info[h][3] and h not in chosen]
        to_resume = [] if unknown else [h for h in info if not info[h][3] and h in chosen]
        if swap:
            to_pause.sort(key=lambda h: h == release)
            to_resume.sort(key=lambda h: h != substitute)
        if recovery_mode == 'tight' and not effective_block_new:
            to_resume.sort(key=lambda h: h not in sunk_hashes or h in recovery_new_hashes)
        if replacements:
            to_resume.sort(key=lambda h: h not in replacements)
        chosen_size = sum(info[h][4] for h in chosen - sprint)
        chosen_speed = sum(info[h][2] for h in chosen)
        logger.info(f"{prefix}最优组合: {len(chosen)}个种子，保持运行 {len(chosen & running_hashes)} 个"
                    f"（其中优先排程 {len(keep_hashes & chosen & running_hashes)} 个），需{StringUtils.str_filesize(chosen_size)}，"
                    f"预计总速度{chosen_speed:.2f}MB/s；暂停{len(to_pause)}个，恢复{len(to_resume)}个")

        if getattr(self, '_metrics', None) is not None:
            self._inc_metric('admission', 'chosen', len(chosen))
            self._update_metric('probe', reserve_bytes=reserve_bytes, reserve_slots=reserve_slots,
                                          reserve_checks=reserve_checks)
        if (to_pause and not self._emergency_low_disk and not self._spool_frozen
                and budget_bytes > 0 and total_running - sprint_weight <= budget_bytes
                and time.monotonic() >= self._round_deadline - self.MIN_REBALANCE_COMMIT_SECONDS):
            if recovery_mode == 'tight':
                protect_magnets()
            logger.info(f'{prefix}剩余时间不足，保留当前运行集合，跳过暂停和恢复')
            self._skip_probe('deadline')
            return False
        self._phase('pause')
        paused_names, resumed_names = [], []
        pause_failed = False
        yield_paused = False
        confirmed_paused = {}
        active_trial_failures = set()
        trial_changed_hashes = set()
        if trial_failures:
            canceled_trials = set()
            for torrent_hash in list(trial_failures):
                if torrent_hash not in to_pause:
                    continue
                torrent = info[torrent_hash][0]
                if time.monotonic() >= self._round_deadline:
                    pause_failed = True
                    self._inc_metric('rejected', 'pause_deadline', 1)
                    break
                if not self._slow_trial_still_failed(downloader_obj, torrent):
                    reason = getattr(self, '_last_trial_changed_reason', None) or 'unknown'
                    trial_changed_hashes.add(torrent_hash)
                    self._inc_metric('rejected', 'trial_changed', 1)
                    logger.info(f'{prefix}取消主动停跑: {torrent.name} ({reason})')
                    if torrent_hash in planned_chosen:
                        canceled_trials.add(torrent_hash)
                    continue
                active_trial_failures.add(torrent_hash)
            if canceled_trials:
                chosen |= canceled_trials
                to_pause = [h for h in to_pause if h not in canceled_trials]
                chosen_size = sum(info[h][4] for h in chosen - sprint)
                while to_resume and chosen_size > budget_bytes:
                    drop = to_resume.pop()
                    chosen.discard(drop)
                    chosen_size = sum(info[h][4] for h in chosen - sprint)
                chosen_speed = sum(info[h][2] for h in chosen)

        def _pause_and_confirm_batch(batch_hashes):
            sent_targets = {}
            sent_requests = {}
            sent_misses = {}
            batch_failed = False
            metric_reasons = Counter()
            for torrent_hash in batch_hashes:
                torrent, remaining, speed = info[torrent_hash][:3]
                if time.monotonic() >= self._round_deadline:
                    batch_failed = True
                    metric_reasons['pause_deadline'] += 1
                    break
                request = dict(ts=time.time(), added_on=torrent.added_on, yield_pause=torrent_hash in yielding)
                if torrent_hash in active_escaped_reclaim:
                    request['meta_escaped'] = True
                miss = self._get_replacement_miss(torrent_hash, scan_snapshot=misses)
                if ((torrent_hash in stalled or torrent_hash in self._confirmed_dead)
                        and self._verified_empty_search(torrent, miss)):
                    request.update(verified_miss_ts=miss['ts'],
                                   pause_snapshot={k: getattr(torrent, k, None) for k in self.RESUME_COUNTERS})
                try:
                    if torrent_hash in active_trial_failures:
                        request['trial_failed'] = True
                        self._attempted_starts.add(torrent_hash)
                    stopped = downloader_obj.stop_torrents(ids=[torrent_hash])
                except Exception as e:
                    batch_failed = True
                    metric_reasons['pause_stop_error'] += 1
                    logger.error(f"{prefix}暂停异常: {torrent.name}, 错误: {e}")
                    continue
                if not stopped:
                    batch_failed = True
                    metric_reasons['pause_stop_rejected'] += 1
                    logger.warning(f"{prefix}暂停失败: {torrent.name}")
                    continue
                sent_targets[torrent_hash] = torrent
                sent_requests[torrent_hash] = request
                sent_misses[torrent_hash] = miss
            if sent_targets:
                batch_confirmed, batch_reasons = self._wait_for_pauses(
                    downloader_obj.qbc, sent_targets, self._round_deadline)
                pending_pauses = None
                for torrent_hash in sent_targets:
                    torrent, remaining, speed = info[torrent_hash][:3]
                    request = sent_requests[torrent_hash]
                    miss = sent_misses[torrent_hash]
                    live = batch_confirmed.get(torrent_hash)
                    if live is not None:
                        confirmed_paused[torrent_hash] = (copy(live), time.time())
                        if request.get('meta_escaped'):
                            self._confirm_escaped_pause(live, marked=True)
                        paused_by_plugin.add(torrent_hash)
                        switch = switch_ts[torrent_hash] = dict(ts=request['ts'], action='pause')
                        if request['yield_pause'] or 'verified_miss_ts' in request:
                            switch.update(request, downloader=self._current_downloader)
                            if not request['yield_pause']:
                                switch.pop('yield_pause')
                            self._replacement_resume_hold(live, paused_by_plugin, miss=miss, switch=switch)
                        paused_names.append(f"• {self._name(torrent.name)}\n  平均 {speed:.2f}MB/s，比其它种子慢，先让出空间 · 还需 {StringUtils.str_filesize(remaining)}")
                        logger.info(f"{prefix}暂停: {torrent.name}（平均{speed:.2f}MB/s，剩余{StringUtils.str_filesize(remaining)}）")
                    else:
                        batch_failed = True
                        metric_reasons[batch_reasons.get(torrent_hash, 'pause_state_delayed')] += 1
                        if pending_pauses is None:
                            pending_pauses = self._schedule_entries('threshold_pause_pending')
                        previous = pending_pauses.get(torrent_hash, {})
                        if previous.get('added_on') != request['added_on']:
                            pending_pauses[torrent_hash] = request
                        else:
                            if request.get('meta_escaped') and not previous.get('meta_escaped'):
                                previous['meta_escaped'] = True
                            if request.get('trial_failed') and not previous.get('trial_failed'):
                                previous['trial_failed'] = True
                if pending_pauses is not None:
                    self._save_schedule_entries('threshold_pause_pending')
            if metric_reasons:
                for reason_key, count in metric_reasons.items():
                    self._inc_metric('rejected', reason_key, count)
            return batch_failed

        base_pauses = [h for h in to_pause if not (swap and h == release)]
        if base_pauses:
            pause_failed = _pause_and_confirm_batch(base_pauses) or pause_failed
        if swap and release in to_pause and not pause_failed:
            try:
                valid_low = self._low_session_valid(downloader_obj, info[release][0], info[substitute][0])
            except Exception as e:
                pause_failed = True
                self._inc_metric('rejected', 'pause_stop_error', 1)
                logger.error(f"{prefix}暂停异常: {info[release][0].name}, 错误: {e}")
                valid_low = None
            if valid_low is False:
                # 暂停前自检不通过且尚未发停种指令：仅撤销本次微速让位，不连坐基准计划恢复与试速。
                chosen = (chosen | {release}) - {substitute}
                yielding = yielding - {release}
                to_resume = [h for h in to_resume if h != substitute]
                chosen_size = sum(info[h][4] for h in chosen - sprint)
                chosen_speed = sum(info[h][2] for h in chosen)
                swap = None
            elif valid_low:
                if _pause_and_confirm_batch([release]):
                    pause_failed = True
                else:
                    yield_paused = release in confirmed_paused
        # 为尚未执行的背包选择保留空间，真实核验后的增量只能占用剩余预算。
        self._phase('resume')
        spare = 0 if unknown else max(0, budget_bytes - chosen_size - reserve_bytes)
        refill_needed = False

        def cap_full():
            return high_sunk_new_cap is not None and new_started_this_round >= high_sunk_new_cap

        def start_main(task, available):
            if task.hash in recovery_new_hashes and (effective_block_new or cap_full()):
                self._last_start_status = 'rejected'
                self._last_start_reason = 'disk_recovery'
                self._last_start_detail = 'escaped_reclaim_blocked' if effective_block_new else 'high_sunk_new_cap'
                return False
            reserved = self._spool_reserved
            if not self._start_guarded(downloader_obj, task, disk_available=available, occupied=occupied,
                                       paused_by_plugin=paused_by_plugin, deadline=self._round_deadline,
                                       block_escaped_reclaim=effective_block_new, escaped_new_quota_blocked=cap_full()):
                return False
            _on_main_sunk_started(task, self._spool_reserved - reserved)
            return True

        priority_started_this_round = set()
        for torrent_hash in ([] if pause_failed else to_resume):
            if time.monotonic() >= self._round_deadline:
                break
            torrent, remaining, speed = info[torrent_hash][:3]
            waited_credit = (wait_credit.get(torrent_hash) or {}).get('credit', 0)
            if self._fresh_fast_track and torrent_hash in slow and backlog_drain:
                waited_credit = min(waited_credit, self.SLOW_BACKLOG_MAX_WAIT_CREDIT)
            if torrent_hash in fresh_lane:
                speed_text = "新种快车道，首次开始下载"
            elif not self._probe_owned(torrent) and self._never_started(torrent, paused_by_plugin):
                speed_text = "新种子，首次开始下载"
            elif torrent_hash in speed_ema:
                speed_text = f"上次平均 {speed:.2f}MB/s"
                if waited_credit >= max(speed, 0.5):
                    speed_text += f"，已等待约 {waited_credit / self.WAIT_CREDIT_PER_HOUR:.1f} 小时，轮到它"
            else:
                speed_text = f"之前没测到速度，先下载测速（按 {self.UNKNOWN_SPEED_PRIOR:g}MB/s 估算）"

            try:
                planned = info[torrent_hash][4]
                before = self._spool_reserved
                if start_main(torrent, planned + spare):
                    if torrent_hash in prio_all and torrent_hash not in running_hashes:
                        priority_started_this_round.add(torrent_hash)
                    spare += planned - (self._spool_reserved - before)
                    paused_by_plugin.discard(torrent_hash)
                    switch_ts[torrent_hash] = {'ts': now, 'action': 'resume'}
                    if swap and yield_paused and torrent_hash == substitute:
                        self._inc_metric('admission', 'low_throughput_yield', 1)
                    resumed_names.append(f"• {self._name(torrent.name)}\n  {speed_text} · 还需 {StringUtils.str_filesize(remaining)}")
                    logger.info(f"{prefix}恢复: {torrent.name}（{speed_text}，剩余{StringUtils.str_filesize(remaining)}）")
                else:
                    if torrent_hash not in paused_by_plugin and self._last_start_reason != 'disk_recovery':
                        self._defer_new(torrent, self._last_start_reason)
                    if self._last_start_status == 'uncertain':
                        break
                    spare += planned
                    chosen.discard(torrent_hash)
                    chosen_size -= planned
                    chosen_speed -= speed
                    if swap and torrent_hash == substitute:
                        # 替补明确未启动，按原计划可用量重新走上传、路径和会话保护。
                        old = self._session(downloader_obj.qbc, release)
                        if (old and old.added_on == info[release][0].added_on and self._unfinished_pause(old)
                                and self._session_paths(old) == self._session_paths(info[release][0])
                                and not self._get_exclude_reason(old)):
                            before = self._spool_reserved
                            if start_main(old, spare):
                                spare -= self._spool_reserved - before
                                paused_by_plugin.discard(release)
                                switch_ts[release] = dict(action='resume', ts=time.time())
                                chosen.add(release)
                                chosen_size += self._spool_reserved - before
                                chosen_speed += info[release][2]
                                paused_names.pop()
                                logger.info(f'{prefix}替补未启动，已恢复原任务 {release}')
                            elif self._uncertain_start:
                                break
                    refill_needed = True
                    logger.warning(f"{prefix}恢复失败: {torrent.name} ({self._last_start_detail or self._last_start_reason})")
            except Exception as e:
                logger.error(f"{prefix}恢复异常: {torrent.name}, 错误: {e}")
                break

        for key, (live, paused_at) in confirmed_paused.items():
            if key in paused_by_plugin and switch_ts.get(key, {}).get('action') == 'pause':
                self._track_threshold_pause(live, paused_at, confirmed=True)
                if self._fresh_fast_track and self._finish_slow_trial_pause(
                        live, paused_at, wait_credit, confirmed=True, guarded=key in guarded or key in trial_changed_hashes):
                    fresh_metrics['slow_trial_failed'] += 1

        self._phase('refill')
        item_map = {h: (w, v) for h, w, v in items}
        available_sunk = (sunk_hashes - running_hashes - dead_hashes - unstartable_guard - blocked
                          - recovery_new_hashes - self._attempted_starts)
        if not self._admission_slots():
            available_sunk -= new_hashes
        if (recovery_mode != 'normal' and refill_needed and not pause_failed and not unknown
                and not self._uncertain_start and self._spool_thaw_slots != 0 and spare > 0
                and time.monotonic() < self._round_deadline):
            sunk_refill = sorted(
                (h for h in available_sunk - chosen
                 if h in item_map and (h not in slow or h in active_slow) and 0 < info[h][4] <= spare and can_resume(h)),
                key=lambda h: (-item_map[h][1] / max(item_map[h][0], 1), -item_map[h][1], h),
            )

            def refill_has_slot(h):
                return ((h not in admit_new_hashes or self._admission_slots() > reserve_slots)
                        and (h not in recovery_new_hashes or not (effective_block_new or cap_full())))

            for key in sunk_refill:
                if (spare <= 0 or self._uncertain_start or self._spool_thaw_slots == 0
                        or time.monotonic() >= self._round_deadline):
                    break
                if info[key][4] > spare:
                    continue
                if key in slow_probe_old:
                    if len((chosen - running_hashes) & slow_probe_old) >= self.SLOW_OLD_LARGE_MAX_PER_RUN:
                        continue
                    if self._has_actionable_priority(
                            fresh_lane, new_hashes, finisher_hashes, effective_block_new, chosen, hard_unstartable,
                            slow, dead_hashes, blocked, recent_pauses, start_paths, {h: w for h, w, _ in items},
                            spare, refill_has_slot, can_resume, probes=probe_hashes,
                            priority_started=priority_started_this_round, attempted=self._attempted_starts,
                            deferred_check=lambda h: h in info and self._deferred(info[h][0])):
                        continue
                torrent = info[key][0]
                before = self._spool_reserved
                if start_main(torrent, spare):
                    used_bytes = self._spool_reserved - before
                    spare -= used_bytes
                    chosen_size += used_bytes
                    chosen_speed += info[key][2]
                    paused_by_plugin.discard(key)
                    switch_ts[key] = {'ts': now, 'action': 'resume'}
                    chosen.add(key)
                    resumed_names.append(f"• {self._name(torrent.name)}\n  沉没盘优先恢复 · 还需 {StringUtils.str_filesize(info[key][1])}")
        has_unplaced_sunk = False
        if effective_block_new:
            ready = []
            extra_windows = 0
            refill_needed = False
        else:
            ready = [t for t in window if t.hash in info and t.hash not in chosen | probe_hashes
                     and t.hash not in self._attempted_starts and info[t.hash][4] <= spare]
            has_unplaced_sunk = (
                recovery_mode == 'soft'
                and any(
                    h in item_map and (h not in slow or h in active_slow) and 0 < info[h][4] <= spare and can_resume(h)
                    for h in available_sunk - chosen - self._attempted_starts
                )
            )
            # 正常补窗只用正式下载剩余的预算和名额；小预算优先沿用原有轻量试速。
            extra_windows = (self.MAX_EXTRA_WINDOWS if not unknown and not pause_failed and not refill_needed
                             and not has_unplaced_sunk
                             and raw_budget_bytes >= self.PROBE_RESERVE_MIN_BYTES
                             and (not probe_hashes or spare + reserve_bytes > self.PROBE_BACKLOG_BUDGET_BYTES)
                             and any(t.hash not in self._checked_new | probe_hashes for t in new) else 0)
            if not refill_needed:
                ready = []
        while ((refill_needed or extra_windows > 0) and not effective_block_new and not has_unplaced_sunk
               and not self._uncertain_start
               and spare > 0 and self._spool_thaw_slots != 0
               and time.monotonic() < self._round_deadline
               and (ready or len(self._checked_new | self._path_preflights) < self.MAX_ADD_STOPPED_CHECKS - reserve_checks)
               and self._admission_slots() > reserve_slots):
            slots = self._admission_slots() - reserve_slots
            if self._spool_thaw_slots is not None:
                slots = min(slots, self._spool_thaw_slots)
            if ready:
                extra, ready = ready[:slots], ready[slots:]
            else:
                if (high_sunk_new_cap is not None and new_started_this_round + reserve_slots >= high_sunk_new_cap
                        and not (priority_sunk_hashes - self._checked_new - probe_hashes)):
                    break
                extra_windows -= 1
                extra, _, measured_extra, used = self._new_window(
                    downloader_obj, new, wait_credit, occupied, spare, slots, backlog_drain,
                    probe_reserve_checks=reserve_checks, probe_hashes=probe_hashes,
                    priority_sunk_hashes=priority_sunk_hashes)
                measured.update(measured_extra)
                checks_used += used
            if not extra:
                break
            for torrent in extra:
                if spare <= 0 or self._uncertain_start or time.monotonic() >= self._round_deadline or effective_block_new:
                    break
                if self._sunk_bytes(torrent) >= self.SUNK_MIN_BYTES:
                    sunk_hashes.add(torrent.hash)
                    recovery_new_hashes.discard(torrent.hash)
                if (high_sunk_new_cap is not None and torrent.hash in recovery_new_hashes
                        and new_started_this_round + reserve_slots >= high_sunk_new_cap):
                    continue
                before = self._spool_reserved
                if start_main(torrent, spare):
                    used_bytes = self._spool_reserved - before
                    spare -= used_bytes
                    chosen_size += used_bytes
                    chosen_speed += speed_ema.get(torrent.hash, self.UNKNOWN_SPEED_PRIOR)
                    switch_ts[torrent.hash] = {'ts': now, 'action': 'resume'}
                    resumed_names.append(f"• {self._name(torrent.name)}\n  新种子，首次开始下载")
                    chosen.add(torrent.hash)
                elif self._last_start_reason != 'disk_recovery':
                    self._defer_new(torrent, self._last_start_reason)

        try:
            self.save_data('threshold_switch', switch_ts)
        except Exception:
            pass

        # 试速放在调度动作之后，且失败不影响已完成的暂停/恢复；紧急低盘或无可用预算时不试速
        release_running_escapes(chosen)
        if not pause_failed and not self._uncertain_start:
            resume_magnets()
        probe_new_left = None if high_sunk_new_cap is None else max(0, high_sunk_new_cap - new_started_this_round)
        self._phase('probe')
        probed_names = []
        spare += reserve_bytes
        if unknown:
            self._skip_probe('weight_unknown')
        elif pause_failed:
            self._inc_metric('rejected', 'pause_failed', len(to_pause) - len(paused_names))
            self._skip_probe('pause_failed')
        elif self._uncertain_start:
            self._skip_probe('uncertain')
        elif effective_block_new or probe_new_left == 0:
            fresh_probe = ([t for t in new if t.hash not in chosen and t.hash not in escaped_reclaim
                            and escaped_table.get(t.hash, {}).get('added_on') != t.added_on and self._fresh_ok(t)]
                           if fresh_gate and backlog_drain and spare > 0 and self._probe_allowed() else [])
            if not fresh_probe:
                self._skip_probe('disk_recovery')
            else:
                try:
                    probed_names = self._probe_new_torrents(
                        downloader_obj, fresh_probe, speed_ema, paused_by_plugin, prefix,
                        min(spare, max(0, self._spool_admit_bytes), self.PROBE_BACKLOG_BUDGET_BYTES), occupied,
                        lightweight=True, deadline=self._round_deadline, preferred=probe_hashes,
                        max_starts=self.FRESH_MAX_PROBES_PER_RUN)
                except Exception as e:
                    self._skip_probe('exception')
                    logger.warning(f"{prefix}新种快车道试速失败 ({type(e).__name__})")
                    probed_names = []
        elif spare <= 0 or (not backlog_drain and spare < 5 * 1024 ** 3):
            self._skip_probe('budget')
        elif not self._probe_allowed():
            self._skip_probe('deadline' if time.monotonic() >= self._round_deadline else 'disk_or_spool')
        else:
            try:
                if backlog_drain:
                    # 小预算不做预留，等正式下载确定后再按真实余量解析站点。两阶段共用 _probe_hosts。
                    candidates = [t for t in new if t.hash not in chosen]
                    probe_budget = min(spare, max(0, self._spool_admit_bytes), self.PROBE_BACKLOG_BUDGET_BYTES)
                else:
                    candidates = [info[h][0] for h in info if not info[h][3] and h not in chosen
                                  and not self._probe_owned(info[h][0])]
                    probe_budget = spare
                probed_names = self._probe_new_torrents(
                    downloader_obj, candidates, speed_ema, paused_by_plugin, prefix, probe_budget, occupied,
                    lightweight=backlog_drain, deadline=self._round_deadline, preferred=probe_hashes,
                    max_starts=probe_new_left)
            except Exception as e:
                self._skip_probe('exception')
                logger.warning(f"{prefix}新种子试速失败 ({type(e).__name__})")
                probed_names = []

        self._phase('finalize')
        if getattr(self, '_metrics', None) is not None:
            self._inc_metric('admission', 'checked', len(self._checked_new | self._path_preflights))
            self._inc_metric('admission', 'new_starts', self._new_starts)
        report_budget()
        chosen.update(self._promoted_probes)
        chosen_speed += sum(speed_ema.get(h, 0) for h in self._promoted_probes)
        if paused_names or resumed_names or probed_names:
            title = f"⚖️ {self._notify_prefix}｜下载调度：暂停 {len(paused_names)} · 恢复 {len(resumed_names)}"
            if self._notify_compact:
                body = (f"💾 剩余 {StringUtils.str_filesize(free_bytes)} · 下载 {len(chosen)} 个 · 约 {chosen_speed:.0f}MB/s"
                        + (f" · 🔍 试速 {len(probed_names)} 个" if probed_names else ""))
            else:
                body = (f"💾 剩余 {StringUtils.str_filesize(free_bytes)}｜预算 {StringUtils.str_filesize(max(budget_bytes, 0))}\n"
                        f"⬇️ 保持下载 {len(chosen)} 个 · 需 {StringUtils.str_filesize(chosen_size)} · 约 {chosen_speed:.1f}MB/s"
                        + (f"（含 keep {len(keep_hashes)} 个）" if keep_hashes else "") + "\n"
                        + self._section("⏸ 暂停", paused_names)
                        + self._section("▶️ 恢复", resumed_names)
                        + self._section("🔍 新种子试速", probed_names))
            self._send('threshold', title, body)
        return bool(paused_names or resumed_names or self._promoted_probes)

    PROBE_NEW_PER_RUN = 10
    PROBE_MIN_SECONDS = 20

    MAX_PROBE_CHECKS = 25
    PROBE_RETRY_SECONDS = 600

    def _recheck_probe_paused(self, torrents):
        pending = self._schedule_entries('probe_pause_pending')
        if not pending:
            return
        now = time.time()
        light, ordinary = {}, set()
        for torrent in torrents:
            entry = pending.get(torrent.hash)
            if (not entry or entry.get('added_on') != torrent.added_on or not self._unfinished_pause(torrent)
                    or not 0 <= now - entry['ts'] < self.GUARD_PAUSE_PENDING_TTL):
                continue
            if entry.get('lightweight', True):
                light[torrent.hash] = dict(added_on=torrent.added_on, ts=now)
            else:
                ordinary.add(torrent.hash)
        self._record_confirmed_pauses({h: pending[h]['added_on'] for h in light.keys() | ordinary}, now)
        if light:
            self._schedule_entries('probe_paused').update(light)
            self._save_schedule_entries('probe_paused')
        if ordinary:
            self._save_threshold_paused(set(self._threshold_paused_hashes() or ()) | ordinary, torrents)
        pending.clear()
        self._save_schedule_entries('probe_pause_pending')

    def _probe_sessions(self, qbc, hashes):
        result = {}
        try:
            for row in qbc.torrents_info(torrent_hashes=hashes):
                torrent = self._as_torrent_obj(row)
                if torrent.hash in hashes:
                    result[torrent.hash] = torrent
        except Exception:
            pass
        for key in hashes:
            if key in result:
                continue
            try:
                result[key] = self._session(qbc, key)
            except Exception as error:
                logger.warning(f'试速回查失败 {key[:10]} ({type(error).__name__})')
        return result

    @staticmethod
    def _probe_state(torrent, stamp):
        if not torrent:
            return 'missing'
        if getattr(torrent, 'added_on', None) != stamp:
            return 'readded'
        progress = getattr(torrent, 'progress', None)
        if not isinstance(progress, (float, int)) or not 0 <= progress <= 1:
            return 'other_state'
        if progress == 1:
            return 'completed'
        state = str(getattr(torrent, 'state', '')).lower()
        if state in ('pauseddl', 'stoppeddl'):
            return 'paused'
        if state in ('downloading', 'forceddl', 'queueddl', 'stalleddl'):
            return 'running'
        return 'other_state'

    def _confirm_probes(self, qbc, started, deadline, counts):
        remaining = list(started)
        confirmed, completed = set(), set()
        begin = time.monotonic()
        attempts = 0
        states = dict.fromkeys(remaining, 'missing')
        for delay in (0, *self.GUARD_PAUSE_CONFIRM_DELAYS, 0.5, 1.0):
            if not remaining:
                break
            if delay:
                now = time.monotonic()
                wait = min(delay, begin + 2.5 - now)
                if wait <= 0 or now + wait >= deadline:
                    break
                time.sleep(wait)
            attempts += 1
            sessions = self._probe_sessions(qbc, remaining)
            retry = []
            for key in remaining:
                state = states[key] = self._probe_state(sessions.get(key), started[key])
                if state in ('missing', 'paused'):
                    retry.append(key)
                    continue
                if state == 'running':
                    confirmed.add(key)
                elif state == 'completed':
                    completed.add(key)
                if attempts > 1 and state in ('running', 'completed'):
                    counts['confirmed_after_retry'] += 1
                if attempts > 1 or state != 'running':
                    self._log_probe_state(key, state, attempts, begin)
            remaining = retry
        for key in remaining:
            self._log_probe_state(key, states[key], attempts, begin)
        for key in started.keys() - confirmed - completed:
            counts['pre_force_' + states[key]] += 1
        counts['completed'] += len(completed)
        return [key for key in started if key in confirmed], completed

    @staticmethod
    def _log_probe_state(key, state, attempts, begin):
        elapsed = round((time.monotonic() - begin) * 1000)
        logger.info(f'【试速会话】hash={key[:10]} state={state} attempts={attempts} elapsed_ms={elapsed}')

    @staticmethod
    def _tracker_host(url):
        try:
            return (urlparse(str(url or '')).hostname or '').lower().rstrip('.')
        except ValueError:
            return ''

    def _probe_host(self, torrent, downloader_obj=None):
        host = self._tracker_host(getattr(torrent, 'tracker', ''))
        if host or not downloader_obj or getattr(torrent, 'tracker', None) is None:
            return host
        # qB 的 tracker 字段只返回当前工作站。未启动时按需读取少量候选的站点列表。
        identity = (torrent.hash, torrent.added_on)
        if identity not in self._probe_hosts and len(self._probe_hosts) < self.MAX_PROBE_CHECKS:
            self._probe_hosts[identity] = ''
            try:
                trackers = downloader_obj.qbc.torrents_trackers(torrent_hash=torrent.hash)
                hosts = [self._tracker_host(self._tracker_field(item, 'url')) for item in trackers or ()]
                self._probe_hosts[identity] = next((name for name in hosts if name), '')
            except Exception as error:
                logger.debug(f'读取试速站点失败 ({type(error).__name__})')
        return self._probe_hosts.get(identity, '')

    def _tracker_order(self, candidates, downloader_obj=None):
        groups = defaultdict(list)
        history = self._schedule_entries('probe_tracker_times')
        now = time.time()
        for host in list(history):
            history[host] = [stamp for stamp in history[host] if now - stamp < 3600]
            if not history[host]:
                del history[host]
        for torrent in candidates:
            host = self._probe_host(torrent, downloader_obj)
            if not host:
                # 未知私有站或尚未返回有效站点地址时，仅允许正常首启。
                if (getattr(torrent, 'private', False) or getattr(torrent, 'is_private', False)
                        or getattr(torrent, 'tracker', None) is not None):
                    continue
                groups[torrent.hash].append(torrent)
            elif len(groups[host]) < min(2, 12 - len(history.get(host, ()))):
                groups[host].append(torrent)
        return [group[i] for i in range(2) for group in groups.values() if i < len(group)]

    def _classify_probe_result(self, torrent, elapsed, seeders, *, fallback=False):
        self._probe_unknown_reason = None
        if torrent.progress >= 1:
            return 'completed'
        speed = (getattr(torrent, 'dlspeed', 0) or 0) / 1024 ** 2
        connected = self._first_int_attr(torrent, ['num_seeds', 'connected_seeds']) > 0
        if self._is_downloading_state(torrent) and (speed >= 5 or (speed > self.DEAD_SPEED_MBPS
                and (torrent.progress >= 0.85 or connected))):
            return 'promote'
        if elapsed < self.PROBE_BACKLOG_MIN_SECONDS:
            self._probe_unknown_reason = 'elapsed_short'
        elif seeders is None:
            self._probe_unknown_reason = 'tracker_none'
        elif fallback:
            self._probe_unknown_reason = 'fallback'
        elif connected and speed <= self.DEAD_SPEED_MBPS:
            self._probe_unknown_reason = 'connected_zero_speed'
        if self._probe_unknown_reason:
            return 'unknown'
        return 'slow'

    def _probe_backoff(self, torrent, reason, defer_start=True):
        entries = self._schedule_entries('probe_unknown_streaks')
        previous = entries.get(torrent.hash, {})
        streak = previous.get('count', 0) if previous.get('added_on') == torrent.added_on else 0
        delay = (600, 1800, 7200, 21600)[min(streak, 3)]
        entries[torrent.hash] = dict(added_on=torrent.added_on, count=streak + 1, reason=reason,
                                     until=time.time() + delay)
        if defer_start:
            self._defer_new(torrent, 'probe_retry')
            self._backoff_entries()[torrent.hash]['until'] = time.time() + delay
        logger.info(f'【轻量试速】{torrent.hash[:10]} 样本不足 {reason}，{delay} 秒后重试')

    def _promote_probe(self, downloader_obj, torrent, reserved, paused_by_plugin):
        # 启动时已按整包计重。转正只复核实际剩余量，不再记一次启动或扣第二次预算。
        free = self._get_free_space_gb(downloader_obj)
        if (not self._disk_capacity(free)
                or self._emergency_low_disk or self._spool_blocked() or self._spool_thaw_slots is not None):
            return False
        self._get_torrent_files(downloader_obj, torrent.hash, force_refresh=True)
        remaining = self._remaining_download_bytes(downloader_obj, torrent)
        if remaining is None or not 0 <= remaining <= min(reserved, self._disk_capacity(free)):
            return False
        switches = self.get_data('threshold_switch') or {}
        switches[torrent.hash] = dict(ts=time.time(), action='resume')
        self.save_data('threshold_switch', switches)
        if self._zombie_clean_active():
            self._record_zombie_plugin_resume(torrent)
        paused_by_plugin.discard(torrent.hash)
        if self._schedule_entries('probe_paused').pop(torrent.hash, None) is not None:
            self._probe_ownership_dirty = True
        self._promoted_probes.add(torrent.hash)
        self._inc_metric('probe', 'promoted', 1)
        return True

    def _stop_probes(self, downloader_obj, added, paused_by_plugin, prefix, *, lightweight=False, keep=()):
        # 按会话逐个核对后才构造停止列表，撤销临时强启也不能命中重添的同哈希任务。
        current = self._probe_sessions(downloader_obj.qbc, list(added))
        valid = [key for key, stamp in added.items() if current.get(key)
                 and getattr(current[key], 'added_on', None) == stamp]
        if valid:
            self._set_force_start(downloader_obj, valid, False)
            current = self._probe_sessions(downloader_obj.qbc, valid)
        hashes = [key for key in valid if key not in keep and current.get(key)
                  and getattr(current[key], 'added_on', None) == added[key]
                  and getattr(current[key], 'progress', 1) < 1
                  and (self._is_downloading_state(current[key]) or self._unfinished_pause(current[key]))]
        if not hashes:
            return
        accepted = False
        try:
            accepted = downloader_obj.stop_torrents(ids=hashes)
        except Exception as error:
            logger.warning(f"{prefix}试速后停止异常，回查 qB ({type(error).__name__})")
        confirmed = set()
        running = set()
        for delay in (0, *self.GUARD_PAUSE_CONFIRM_DELAYS):
            if delay:
                time.sleep(delay)
            sessions = self._probe_sessions(downloader_obj.qbc, hashes)
            running.clear()
            retry = []
            for key in hashes:
                torrent = sessions.get(key)
                if key not in sessions:
                    retry.append(key)
                    continue
                if (not torrent or getattr(torrent, 'added_on', None) != added[key]
                        or getattr(torrent, 'progress', 1) >= 1):
                    continue
                if self._unfinished_pause(torrent):
                    confirmed.add(key)
                elif self._is_downloading_state(torrent):
                    running.add(key)
                    retry.append(key)
            hashes = retry
            if not hashes:
                break
        now = time.time()
        self._record_confirmed_pauses({h: added[h] for h in confirmed}, now)
        if lightweight and confirmed:
            self._schedule_entries('probe_paused').update({
                h: dict(added_on=added[h], ts=now) for h in confirmed})
            self._save_schedule_entries('probe_paused')
        elif not lightweight:
            paused_by_plugin.update(confirmed)
        if accepted and running:
            self._schedule_entries('probe_pause_pending').update({
                h: dict(added_on=added[h], ts=now, lightweight=lightweight) for h in running})
            self._save_schedule_entries('probe_pause_pending')

    def _lightweight_candidates(self, torrents, speed_ema, downloader_obj=None, occupied=None, budget=math.inf):
        candidates = []
        occupied = self._path_index(occupied)
        self._thaw_path_backoff(torrents, occupied)
        signatures = set()
        guards = self._schedule_entries('file_upload_guard')
        pending = self._pending_hashes()
        limit = min(budget, self.PROBE_BACKLOG_MAX_ITEM_BYTES, self._spool_admit_bytes)
        for torrent in sorted(torrents, key=lambda t: (-t.added_on, t.hash)):
            key = torrent.hash
            retry = self._schedule_entries('probe_unknown_streaks').get(key, {})
            if retry.get('added_on') == torrent.added_on and retry.get('until', 0) > time.time():
                continue
            blocked, _ = self._candidate_guard(torrent, guards, pending)
            retry_due = retry.get('added_on') == torrent.added_on and retry.get('count', 0) > 0
            if (blocked or key in self._attempted_starts or key in self._recovering_hashes or self._deferred(torrent)
                    or self._get_exclude_reason(torrent) or self._hot_candidate(torrent)
                    or not retry_due and (self._probe_sample('probed_seeders', torrent)
                                          or self._probe_sample('probe_speed_meta', torrent))
                    or key in speed_ema and key not in self._schedule_entries('probe_speed_meta')
                    or not (self._probe_owned(torrent) or self._is_add_stopped_new(torrent))):
                continue
            if not 0 < self._candidate_size(torrent) <= limit:
                continue
            paths = frozenset(self._schedule_paths(torrent))
            if self._path_conflict(paths, occupied, key):
                continue
            if paths and paths in signatures:
                self._defer_new(torrent, 'path_group_dup')
                continue
            if paths:
                signatures.add(paths)
            candidates.append(torrent)
        return self._tracker_order(candidates, downloader_obj)

    def _probe_new_torrents(self, downloader_obj, torrents, speed_ema: dict, paused_by_plugin: set,
                            prefix: str, disk_available=math.inf, occupied=None, *, lightweight=False,
                            deadline=None, preferred=(), max_starts=None) -> list:
        """只用本轮剩余空间试速，逐个核验启动，退出时收回实际启动的任务。"""
        if max_starts is not None and max_starts <= 0:
            self._skip_probe('disk_recovery')
            return []
        full_sample = lightweight and deadline is not None
        deadline = min(self._round_deadline, deadline if deadline is not None else math.inf)
        self._skip_probe('empty')
        if disk_available <= 0 or time.monotonic() >= deadline or not self._probe_allowed():
            self._skip_probe('deadline' if time.monotonic() >= deadline else 'disk_or_spool')
            return []
        now = time.time()
        limit = self.PROBE_NEW_PER_RUN
        if occupied is None:
            occupied = self._occupied_paths(downloader_obj, self._ownership_torrents, deadline=deadline)
            if occupied is None:
                self._skip_probe('deadline')
                return []
        if not lightweight:
            self._thaw_path_backoff(torrents, occupied)
        if lightweight:
            if full_sample and deadline - time.monotonic() < self.PROBE_BACKLOG_MIN_SECONDS + 2.5:
                self._skip_probe('deadline')
                for table in ('probe_speed_meta', 'probed_seeders'):
                    self._schedule_entries(table)
                    self._save_schedule_entries(table)
                if torrents and time.monotonic() < deadline and getattr(self, '_metrics', None) is not None:
                    sample = {item.hash: item.added_on for item in torrents[:self.PROBE_BACKLOG_PER_RUN]}
                    if not self._probe_sessions(downloader_obj.qbc, list(sample)):
                        counts = Counter()
                        self._confirm_probes(downloader_obj.qbc, sample, deadline, counts)
                        if counts['pre_force_missing']:
                            self._skip_probe('session_changed')
                            self._inc_metric('probe', 'pre_force_missing', counts['pre_force_missing'])
                return []
            limit = min(self.PROBE_BACKLOG_PER_RUN - self._lightweight_starts, self._admission_slots())
            disk_available = min(disk_available, self._spool_admit_bytes, self.PROBE_BACKLOG_BUDGET_BYTES)
            if limit <= 0 or disk_available <= 0:
                self._skip_probe('quota' if limit <= 0 else 'budget')
                return []
            torrents = self._lightweight_candidates(torrents, speed_ema, downloader_obj, occupied, disk_available)
            torrents.sort(key=lambda t: t.hash not in preferred)
            probed, retry = {}, {}
        else:
            probed = {h: ts for h, ts in (self.get_data('probed_new') or {}).items() if now - ts < self.PROBE_CACHE_TTL}
            retry = {h: ts for h, ts in (self.get_data('probe_retry') or {}).items() if now - ts < self.PROBE_RETRY_SECONDS}
        if max_starts is not None:
            limit = min(limit, max_starts)
        started, lines = {}, []
        admitted, started_at, keep = {}, {}, set()
        self._inc_metric('probe', 'candidates', len(torrents))
        counts = Counter()
        isolated = set()
        checks = discoveries = 0
        probe_deadline = deadline
        if full_sample:
            probe_deadline -= self.PROBE_BACKLOG_MIN_SECONDS
        elif lightweight:
            probe_deadline = min(deadline, time.monotonic() + self.PROBE_BACKLOG_MIN_SECONDS)
        streaks = self._schedule_entries('probe_unknown_streaks')
        seed_cache = self._schedule_entries('probed_seeders')
        initial = self._schedule_entries('probe_speed_meta')
        try:
            for torrent in torrents:
                if (len(started) >= limit or checks >= self.MAX_PROBE_CHECKS or disk_available <= 0
                        or time.monotonic() >= probe_deadline):
                    break
                key = torrent.hash
                if lightweight and key in paused_by_plugin:
                    continue
                if not lightweight and (
                        getattr(torrent, 'private', False) or getattr(torrent, 'is_private', False)
                        or key in speed_ema and key not in initial or key in probed or key in retry
                        or self._probe_sample('probe_speed_meta', torrent) or self._probe_owned(torrent)
                        or key in self._metadata_hashes or key in self._recovering_hashes
                        or key in self._attempted_starts or self._deferred(torrent)
                        or not self._never_started(torrent, paused_by_plugin)
                        or (key not in paused_by_plugin or self._zero_payload_needs_admission(torrent, paused_by_plugin))
                        and not self._admission_slots()):
                    continue
                available = min(disk_available, self._spool_admit_bytes)
                if self._candidate_size(torrent) > available:
                    self._inc_metric('rejected', 'probe_budget', 1)
                    continue
                if self._path_conflict(self._schedule_paths(torrent), occupied, key):
                    self._inc_metric('rejected', 'probe_path_conflict', 1)
                    continue
                if key not in paused_by_plugin and key not in self._checked_new:
                    if (key not in self._path_preflights and
                            len(self._checked_new | self._path_preflights) >= self.MAX_ADD_STOPPED_CHECKS):
                        self._inc_metric('rejected', 'probe_checks', 1)
                        continue
                    self._checked_new.add(key)
                checks += 1
                remaining = self._remaining_download_bytes(downloader_obj, torrent)
                if not remaining or remaining > available or self._path_conflict(self._schedule_paths(torrent), occupied, key):
                    self._inc_metric('rejected', 'probe_files_or_budget', 1)
                    continue
                if time.monotonic() >= probe_deadline or full_sample and probe_deadline - time.monotonic() < 2.5:
                    break
                retry[key] = now
                before = self._spool_reserved
                added_on = torrent.added_on
                try:
                    if self._start_guarded(downloader_obj, torrent, disk_available=available,
                                           occupied=occupied, paused_by_plugin=paused_by_plugin,
                                           probing=True, deadline=probe_deadline):
                        started[key] = added_on
                        started_at[key] = time.monotonic()
                        admitted[key] = self._spool_reserved - before
                        if lightweight:
                            self._lightweight_starts += 1
                            host = self._probe_host(torrent, downloader_obj)
                            if host:
                                self._schedule_entries('probe_tracker_times').setdefault(host, []).append(time.time())
                                self._save_schedule_entries('probe_tracker_times')
                        paused_by_plugin.discard(key)
                        disk_available -= self._spool_reserved - before
                    else:
                        if self._last_start_reason == 'deadline':
                            break
                        self._defer_new(torrent, self._last_start_reason)
                        if self._uncertain_start:
                            break
                except Exception as error:
                    logger.warning(f"{prefix}试速启动失败 {key} ({type(error).__name__})")
                    self._skip_probe('exception')
                    return []
            if not started or self._uncertain_start:
                if self._uncertain_start:
                    self._skip_probe('uncertain')
                elif torrents:
                    self._skip_probe('deadline' if time.monotonic() >= deadline else 'rejected')
                return []
            self._skip_probe('none')
            hashes = list(started)
            if lightweight:
                hashes, completed = self._confirm_probes(downloader_obj.qbc, started, probe_deadline, counts)
                keep.update(completed)
                for key in completed:
                    streaks.pop(key, None)
                isolated.update(started.keys() - set(hashes))
                if not hashes:
                    if not completed:
                        self._skip_probe('session_changed')
                    return []
            start_mono = time.monotonic()
            if start_mono >= probe_deadline or not self._set_force_start(downloader_obj, hashes, True):
                self._skip_probe('deadline' if start_mono >= probe_deadline else 'force_failed')
                return []
            if not lightweight:
                self._reannounce(downloader_obj, hashes)
            sample_start = time.monotonic()
            if full_sample:
                probe_deadline = min(deadline, sample_start + self.PROBE_BACKLOG_MIN_SECONDS)
            self._tracker_fallback.clear()
            seeders = self._poll_tracker_seeders(downloader_obj, hashes, deadline=probe_deadline)
            ramp_end = probe_deadline if lightweight else min(probe_deadline, start_mono + self.PROBE_MIN_SECONDS)
            ramp_left = ramp_end - time.monotonic()
            if ramp_left > 0 and (lightweight or any((n or 0) > 0 for n in seeders.values())):
                time.sleep(ramp_left)
            refreshed, error = downloader_obj.get_torrents(ids=hashes)
            if error:
                self._skip_probe('snapshot_failed')
                return []
            if lightweight:
                sessions = {t.hash: t for t in refreshed or () if getattr(t, 'hash', None) in hashes}
                refreshed = []
                for key in hashes:
                    state = self._probe_state(sessions.get(key), started[key])
                    if state in ('running', 'completed'):
                        refreshed.append(sessions[key])
                    else:
                        counts['post_sample_changed'] += 1
                        self._log_probe_state(key, state, 1, started_at[key])
                        # 异常任务只撤销原会话的临时强启，禁止接管或停止。
                        if state == 'readded':
                            isolated.add(key)
                        else:
                            keep.add(key)
                if not refreshed and not completed:
                    self._skip_probe('session_changed')
                    return []
            sampled_at = time.time()
            for torrent in refreshed or []:
                key = torrent.hash
                if key not in started or torrent.added_on != started[key]:
                    continue
                if torrent.progress >= 1:
                    keep.add(key)
                    streaks.pop(key, None)
                    retry.pop(key, None)
                    self._inc_metric('probe', 'completed', 1)
                    continue
                n = seeders.get(key)
                speed = (getattr(torrent, 'dlspeed', 0) or 0) / 1024 ** 2
                if n is None and speed <= 0 and not lightweight:
                    continue
                source = 'fallback' if n is None or key in self._tracker_fallback else 'tracker'
                unknown = False
                if lightweight:
                    result = self._classify_probe_result(torrent, time.monotonic() - sample_start, n,
                                                         fallback=source == 'fallback')
                    if result == 'promote':
                        if self._promote_probe(downloader_obj, torrent, admitted[key], paused_by_plugin):
                            keep.add(key)
                        else:
                            result = 'promotion_rejected'
                    if result != 'promote':
                        self._inc_metric('probe', result, 1)
                    unknown = result == 'unknown'
                    if unknown:
                        self._probe_backoff(torrent, self._probe_unknown_reason,
                                            defer_start=speed <= 0 and (n if n is not None else self._get_seeder_count(torrent)) <= 0)
                        retry.pop(key, None)
                    else:
                        streaks.pop(key, None)
                if n is None:
                    n = self._get_seeder_count(torrent)
                if n > 0 or (not unknown and source == 'tracker' and speed <= 0):
                    seed_cache[key] = dict(added_on=torrent.added_on, ts=sampled_at, seeders=max(0, int(n)), source=source)
                if speed > 0 or (not unknown and (n == 0 or lightweight)):
                    speed_ema[key] = round(speed, 3)
                    initial[key] = dict(added_on=torrent.added_on, ts=sampled_at, speed=speed_ema[key])
                if not unknown or speed > 0 or n > 0:
                    probed[key] = sampled_at
                    retry.pop(key, None)
                discoveries += int(n > 0)
                if unknown and speed <= 0 and n <= 0:
                    logger.info(f"{prefix}试速: {torrent.name} 样本不足，待后续复测")
                    continue
                logger.info(f"{prefix}试速: {torrent.name} 做种{n}，初始速度{speed:.2f}MB/s")
                lines.append(f"• {self._name(torrent.name)}\n  做种 {n} · 初始 {speed:.2f}MB/s"
                             + (" · ⚠️ 无人做种" if n == 0 and source == 'tracker' else ""))
        except Exception as error:
            self._skip_probe('exception')
            logger.warning(f"{prefix}试速未完成 ({type(error).__name__})")
        finally:
            if started:
                cleanup = {key: stamp for key, stamp in started.items() if key not in isolated}
                if cleanup:
                    self._stop_probes(downloader_obj, cleanup, paused_by_plugin, prefix, lightweight=lightweight, keep=keep)
                if self._probe_ownership_dirty:
                    self._save_schedule_entries('probe_paused')
                if not lightweight:
                    self._save_threshold_paused(paused_by_plugin, torrents)
                self._save_schedule_entries('probed_seeders')
                self._save_schedule_entries('probe_speed_meta')
                self._save_schedule_entries('probe_unknown_streaks')
            if lightweight:
                for torrent in torrents:
                    if torrent.hash in started and torrent.hash in retry and torrent.hash not in keep:
                        self._defer_new(torrent, 'probe_retry')
                logger.info(f"{prefix}轻量试速 {len(started)} 个，发现有做种 {discoveries} 个")
            else:
                self.save_data('probe_retry', retry)
                self.save_data('probed_new', probed)
            self._flush_backoff()
            failed = sum(counts[k] for k in counts if k.startswith('pre_force_')) + counts['post_sample_changed']
            if 0 < failed < len(started):
                counts['partial_batch'] += 1
            counts.update(started=len(started), checked=checks, probe_start_bytes=sum(admitted.values()))
            for name, count in counts.items():
                self._inc_metric('probe', name, count)
        return lines

    def _log_qb_add_settings(self, prefs, downloader_name):
        """记录会导致新种子添加后处于停止状态的 qB 设置，便于排查"""
        if downloader_name in self._qb_settings_logged:
            return
        self._qb_settings_logged.add(downloader_name)
        add_stopped = self._qb_add_stopped
        stop_condition = prefs.get('torrent_stop_condition')
        logger.info(f"【QB种子优化】{downloader_name} qB设置: add_stopped_enabled={add_stopped}，种子停止条件={stop_condition}，"
                    f"队列={prefs.get('queueing_enabled')}（最大活动下载{prefs.get('max_active_downloads')}），"
                    f"预分配={prefs.get('preallocate_all')}")
        if add_stopped or (stop_condition and str(stop_condition) not in ('None', '0')):
            logger.warning(f"【QB种子优化】{downloader_name} 的 qB 设置会让新种子添加后处于停止状态"
                           f"（添加后不自动开始={add_stopped}，停止条件={stop_condition}），下载阈值控制开启时"
                           "可限量接管添加即停止且从未运行的 MoviePilot 新种，并恢复插件暂停任务")

    def _re_download_torrent(self, torrent_info) -> Tuple[bool, str]:
        audit = {} if torrent_info.get('source') == 'zombie' else None
        ok, reason = False, 'API_ERROR'
        torrent_info['budget_diag'] = dict(site_search_ms=0, filter_ms=0, recognition_ms=0, scanned=0,
                                           total_candidates=0, timeout_stage=None)
        if audit is not None:
            torrent_info['search_verified_for_zombie'] = False
        try:
            ok, reason = self._search_and_submit_replacement(torrent_info, audit)
            return ok, reason
        finally:
            if audit or reason in ('下载预算不足', 'SEARCH_TIMEOUT'):
                breakdown = self._last_available_breakdown
                diag = dict(hash=torrent_info['hash'], source=torrent_info.get('source', 'error'),
                            reason='submitted' if ok else reason,
                            available_bytes=breakdown.get('available_bytes', torrent_info.get('available_bytes')),
                            spool_admit_bytes=self._spool_admit_bytes if math.isfinite(self._spool_admit_bytes) else None,
                            breakdown=breakdown, budget_filtered=0, min_candidate_bytes=None)
                diag.update(torrent_info.get('budget_diag') or {})
                diag['deadline_left_ms'] = self._deadline_left_ms(self._cleanup_deadline)
                if reason == 'SEARCH_TIMEOUT' and not diag['timeout_stage']:
                    diag['timeout_stage'] = 'site_search'
                if audit is not None:
                    for field in ('site_count', 'finished_sites', 'failed_sites', 'retries',
                                  'dup_pages_stopped', 'search_elapsed_ms'):
                        diag[field] = audit.get(field, 0)
                logger.info('【换种预算诊断】' + json.dumps(diag, ensure_ascii=False))

    def _search_and_submit_replacement(self, torrent_info, audit):
        name = torrent_info['name']
        old_hash = torrent_info['hash']
        meta = MetaInfo(name)
        media = torrent_info.get('original_media') or self._recognize_for_redownload(old_hash, meta)
        if not media:
            return False, self.IDENTITY_UNCONFIRMED
        torrent_info['identity_verified'] = True
        attempt_key = self._redownload_key(meta, name)
        history = self._load_redownload_history(strict=True)
        if history is None:
            return False, '重试记录读取失败'
        previous = history.get(attempt_key, {})
        attempts = previous.get('count', 0)
        if attempts >= self._redownload_max_attempts:
            return False, '重试次数已达上限'
        deadline = self._cleanup_deadline
        self._replacement_searches += 1
        zombie = audit is not None
        started = time.monotonic()
        if zombie:
            candidates = self._zombie_search_candidates(meta, media, name, deadline, audit)
        else:
            candidates = self._search_candidates(meta, media, name, deadline)
        diag = torrent_info.setdefault('budget_diag', {})
        diag['site_search_ms'] = round((time.monotonic() - started) * 1000)
        if isinstance(candidates, list):
            diag['total_candidates'] = len(candidates)
        if isinstance(candidates, str) and candidates == 'SEARCH_BUSY':
            self._replacement_searches -= 1
        else:
            self._admission_metric('replacement_searches_used')
        if isinstance(candidates, str):
            return False, candidates
        if time.monotonic() >= deadline:
            return False, 'SEARCH_TIMEOUT'
        if candidates is None:
            return False, 'SEARCH_ERROR'
        torrent_info['original_media'] = media
        torrent_info['previous_replacements'] = [*previous.get('titles', []), previous.get('title') or '']
        best, reason = self._select_best_torrent(candidates, torrent_info, meta, deadline, zombie_audit=audit)
        if not zombie and not best and reason == 'NO_CANDIDATE' and time.monotonic() < deadline:
            started = time.monotonic()
            fallback = self._search_candidates(meta, None, name, deadline)
            diag['site_search_ms'] += round((time.monotonic() - started) * 1000)
            if isinstance(fallback, str):
                return False, fallback
            if time.monotonic() >= deadline:
                return False, 'SEARCH_TIMEOUT'
            if fallback is None:
                return False, 'SEARCH_ERROR'
            best, reason = self._select_best_torrent(fallback, torrent_info, meta, deadline)
        if time.monotonic() >= deadline:
            return False, 'SEARCH_TIMEOUT'
        if zombie:
            if not best:
                reason = self._zombie_search_verdict(torrent_info, media, audit, reason)
        elif not best and self._search_incomplete:
            logger.warning(f'搜索结果不完整 {old_hash}，候选筛选结果 {reason}')
            reason = 'SEARCH_ERROR'
        elif not best and self._search_truncated and reason == 'NO_CANDIDATE':
            reason = 'SEARCH_TIMEOUT'
        torrent_info['search_succeeded'] = reason not in ('SEARCH_ERROR', 'SEARCH_TIMEOUT', 'SEARCH_BUSY')
        if not torrent_info['search_succeeded']:
            return False, reason
        if torrent_info.get('unparsed_media') and reason != 'CONFLICT_EXISTING':
            logger.warning(f'旧种集数无法核验 {old_hash} unparsed_media')
            return False, self.IDENTITY_UNCONFIRMED
        if not best:
            return False, reason
        size = int(best.torrent_info.size or 0)
        if self._spool_blocked() or size <= 0 or size > min(torrent_info['available_bytes'], self._spool_admit_bytes):
            return False, '下载预算不足'
        pending = self._replacement_pending()
        if old_hash in pending:
            return False, '等待换种确认'
        dl_obj = torrent_info['downloader_obj']
        live_list, live_err = dl_obj.get_torrents()
        if live_err or live_list is None:
            return False, '无法核对下载器会话'
        live_list = [copy(self._as_torrent_obj(item)) for item in live_list]
        pre_existing = {item.hash.lower(): item.added_on for item in live_list}
        old = next((item for item in live_list if item.hash.lower() == old_hash.lower()), None)
        if (not old or old.added_on != torrent_info['added_on'] or old.save_path != torrent_info['save_path']
                or len(pre_existing) != len(live_list)):
            return False, '原任务会话变化'
        for key in self._submitted_hashes:
            pre_existing.setdefault(key, None)
        torrent_info['pre_existing'] = pre_existing
        ti_best = best.torrent_info
        cand_hashes = {str(getattr(ti_best, f, '') or '').strip().lower() for f in ('info_hash', 'infohash', 'hash')}
        cand_hashes.update(re.findall(r'btih:([^&]+)', str(getattr(ti_best, 'enclosure', '') or '').lower()))
        cand_hashes.discard('')
        conflicts = cand_hashes & pre_existing.keys()
        if conflicts:
            conflict = min(conflicts)
            self._remember_conflict(torrent_info, ti_best, conflict, pre_existing[conflict])
            return False, 'CONFLICT_EXISTING'
        if time.monotonic() >= deadline:
            return False, 'PRE_SUBMIT_TIMEOUT'
        available = self._replacement_available_bytes(dl_obj, old, live_list, force_refresh=True, deadline=deadline)
        if time.monotonic() >= deadline:
            return False, 'PRE_SUBMIT_TIMEOUT'
        if size > available:
            return False, '下载预算不足'
        entry = {'downloader': self._current_downloader, 'old_added_on': torrent_info['added_on'],
                 'pre_existing_count': len(pre_existing), 'require_fresh_session': True,
                 'pre_existing_absent_hashes': sorted(cand_hashes), 'pre_existing_verified': True,
                 'attempt_v2': True, 'attempt_recorded': False,
                 'candidate_hashes': sorted(cand_hashes), 'candidate_size': size, 'attempt_key': attempt_key,
                 'old_save_path': torrent_info['save_path'], 'old_tops': torrent_info['old_tops'],
                 'candidate_title': best.torrent_info.title, 'candidate_tmdbid': media.tmdb_id,
                 'candidate_type': media.type.value,
                 'source': torrent_info.get('source', 'error'), 'episode_pairs': torrent_info.get('episode_pairs', []),
                 'episodes': torrent_info.get('episodes') or list(getattr(meta, 'episode_list', None) or []),
                 'seasons': list(getattr(meta, 'season_list', None) or []), 'submitted_at': time.time(), 'new_hash': None}
        if zombie:
            entry.update(zombie_baseline=torrent_info['zombie_baseline'], history_stamp=torrent_info['history_stamp'],
                         media_id=self._media_fingerprint(media))
        pending[old_hash] = entry
        if time.monotonic() >= deadline:
            return False, 'PRE_SUBMIT_TIMEOUT'
        if self.save_data('replacement_pending', pending) is False:
            return False, 'PENDING_SAVE_FAILED'
        try:
            self._renew_replacement_lease(old_hash, entry)
        except Exception:
            self._clear_replacement(pending, old_hash)
            raise
        ok, download_id = self._download_torrent(best, torrent_info, torrent_info['candidate_media_info'],
                                                 deadline=deadline)
        if download_id == 'PRE_SUBMIT_TIMEOUT':
            self._clear_replacement(pending, old_hash)
            return False, download_id
        if download_id == 'SUBMIT_UNCERTAIN':
            entry['uncertain_submit'] = True
            self._protected_hashes.add(old_hash)
            self._submitted_hashes.update(cand_hashes)
            self._start_reservations[('pending', old_hash.lower())] = (None, size)
            self._spool_reserved += size
            self._pending_spool_reserved[old_hash.lower(), ''] = size
            self._persist_submission(pending, old_hash)
            return False, download_id
        if download_id == 'CONFLICT_EXISTING' or download_id and download_id.lower() in pre_existing:
            self._clear_replacement(pending, old_hash)
            conflict_hash = torrent_info.get('conflict_hash') or download_id.lower()
            if conflict_hash in pre_existing:
                self._remember_conflict(torrent_info, ti_best, conflict_hash, pre_existing[conflict_hash])
            return False, 'CONFLICT_EXISTING'
        if not ok or not download_id or download_id.lower() == old_hash.lower():
            self._clear_replacement(pending, old_hash)
            return False, '提交失败或返回原种哈希'
        entry['new_hash'] = download_id.lower()
        self._submitted_hashes.add(entry['new_hash'])
        self._spool_reserved += size
        self._pending_spool_reserved[old_hash.lower(), entry['new_hash']] = size
        self._start_reservations[entry['new_hash']] = (None, size)
        if not self._persist_submission(pending, old_hash):
            return False, 'PENDING_SAVE_FAILED'
        return True, download_id

    def _persist_submission(self, pending, old_hash):
        entry = pending[old_hash]
        try:
            saved = self.save_data('replacement_pending', pending) is not False
        except Exception:
            saved = False
        if not saved:
            self._protected_hashes.add(old_hash)
            if entry['new_hash']:
                self._protected_hashes.add(entry['new_hash'])
            try:
                self._schedule_entries('replacement_submitted')[old_hash] = dict(
                    added_on=entry['old_added_on'], submitted_at=entry['submitted_at'], new_hash=entry['new_hash'],
                    uncertain_submit=entry.get('uncertain_submit', False))
                self._save_schedule_entries('replacement_submitted')
            except Exception as error:
                logger.error(f'换种备用记录写入失败 {old_hash}: {error}')
            logger.error(f'换种提交后记录保存失败，保留原种与租约 {old_hash}')
        try:
            self._renew_replacement_lease(old_hash, entry)
        except Exception as error:
            self._protected_hashes.add(old_hash)
            logger.error(f'换种提交后续租失败，等待下轮核对 {old_hash}: {error}')
            return False
        return saved

    @staticmethod
    def _redownload_key(meta, name: str) -> str:
        title = getattr(meta, 'name', None) or name
        year = getattr(meta, 'year', None) or ''
        season_episode = (getattr(meta, 'season_episode', '') or '').replace(' ', '')
        return f"{title}|{year}|{season_episode}"

    def _load_redownload_history(self, strict=False):
        try:
            history = dict(self.get_data('redownload_history') or {})
            expire = int(time.time()) - 30 * 24 * 3600
            return {k: v for k, v in history.items() if v.get('ts', 0) >= expire}
        except Exception:
            return None if strict else {}

    def _record_replacement_attempt(self, entry, old_hash) -> bool:
        history = self._load_redownload_history(strict=True)
        if history is None or not entry.get('attempt_key'):
            return False
        key = entry['attempt_key']
        previous = history.get(key, {})
        attempt_id = (f"{entry['downloader']}|{old_hash}|{entry['old_added_on']}|{entry['submitted_at']}|"
                      f"{entry['new_hash']}|{entry['new_added_on']}")
        attempts = previous.get('attempt_ids', [])
        if attempt_id in attempts:
            return True
        titles = set(previous.get('titles', []))
        if previous.get('title'):
            titles.add(previous['title'])
        history[key] = dict(count=previous.get('count', 0) + 1, ts=int(time.time()),
                            title=entry['candidate_title'], titles=sorted(titles),
                            attempt_ids=[*attempts[-31:], attempt_id])
        return self._save_redownload_history(history)

    def _save_redownload_history(self, history: dict) -> bool:
        try:
            return self.save_data('redownload_history', history) is not False
        except Exception as e:
            logger.debug(f"【重新下载】保存重试记录失败: {e}")
            return False

    @staticmethod
    def _movie_but_has_episodes(mediainfo, meta) -> bool:
        """识别结果是电影，种子名却带季号或集号，说明识别有误"""
        if getattr(mediainfo, 'type', None) != MediaType.MOVIE:
            return False
        return bool(getattr(meta, 'begin_episode', None) or getattr(meta, 'begin_season', None))

    @staticmethod
    def _normal_title(value):
        return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', str(value or '')).casefold())

    @classmethod
    def _title_set(cls, item):
        names = [getattr(item, field, '') for field in ('title', 'name', 'cn_name', 'en_name', 'original_title')]
        for key in ('aliases', 'names', 'alternative_titles'):
            items = getattr(item, key, None) or []
            if isinstance(items, str):
                items = [items]
            names.extend(cls._field(value, 'title') if isinstance(value, dict) else value for value in items)
        return {cls._normal_title(name) for name in names if isinstance(name, str)} - {''}

    @classmethod
    def _same_media(cls, original, actual, meta, raw_name=''):
        if not original or not actual or not getattr(actual, 'tmdb_id', None):
            return False
        year = str(getattr(actual, 'year', '') or '')
        if (actual.type not in (MediaType.MOVIE, MediaType.TV) or actual.type != original.type
                or str(actual.tmdb_id) != str(original.tmdb_id) or not year or year != str(original.year)
                or cls._movie_but_has_episodes(actual, meta)):
            return False
        meta_year = getattr(meta, 'year', None)
        if meta_year:
            meta_year_str = str(meta_year)
            if actual.type == MediaType.MOVIE:
                if year != meta_year_str:
                    return False
            else:
                begin_season = getattr(meta, 'begin_season', None)
                text = ' '.join([raw_name, *(str(getattr(meta, field, '') or '')
                                              for field in ('org_string', 'name', 'title', 'subtitle'))])
                special = (str(begin_season) == '1' or set(getattr(meta, 'season_list', []) or []) == {1}
                           or re.search(r'(?i)\bS01(?:E\d+)?\b', text)) and re.search(
                               r'(?:特别篇|番外|special|\bsp\b|\bova\b)', text, re.I)
                if special or begin_season is not None and int(begin_season) > 1:
                    if not (meta_year_str.isdigit() and year.isdigit() and int(meta_year_str) >= int(year)):
                        return False
                elif year != meta_year_str:
                    return False
        aliases = cls._title_set(original) | cls._title_set(actual)
        return bool(cls._title_set(original) & cls._title_set(actual) and cls._title_set(meta) & aliases)

    def _recognize_for_redownload(self, torrent_hash: str, meta, *, history=_UNSET) -> Optional[MediaInfo]:
        if history is _UNSET:
            from app.db.downloadhistory_oper import DownloadHistoryOper
            history = DownloadHistoryOper().get_by_hash(torrent_hash)
        media = MediaChain().recognize_by_meta(metainfo=meta)
        if not self._same_media(media, media, meta):
            return None
        if history:
            history_type = getattr(history, 'type', None)
            if (getattr(history, 'tmdbid', None) and str(history.tmdbid) != str(media.tmdb_id)
                    or history_type and MediaType(history_type) != media.type
                    or getattr(history, 'year', None) and str(history.year) != str(media.year)
                    or getattr(history, 'title', None) and self._normal_title(history.title) not in self._title_set(media)):
                return None
        return media

    @staticmethod
    def _strict_nonneg_int(value):
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, str) and re.fullmatch('[0-9]+', value):
            try:
                return int(value)
            except ValueError:
                return None
        return None

    @classmethod
    def _strict_nonneg_size(cls, value):
        parsed = cls._strict_nonneg_int(value)
        if parsed is not None:
            return parsed
        if type(value) is float and math.isfinite(value) and 0 <= value <= 2 ** 53 and value.is_integer():
            return int(value)
        return None

    def _zombie_row_sig(self, row) -> Tuple[Optional[str], bool]:
        if row is None:
            return None, True
        title = getattr(row, 'title', None)
        if not isinstance(title, str) or not title.strip():
            return None, True
        seeders = getattr(row, 'seeders', None)
        if type(seeders) is not int or seeders < 0:
            return None, True
        size = getattr(row, 'size', None)
        valid_int_size = type(size) is int and size > 0
        valid_float_size = (type(size) is float and math.isfinite(size) and 0 < size <= 2 ** 53
                            and size.is_integer())
        if not valid_int_size and not valid_float_size:
            return None, True
        enclosure = getattr(row, 'enclosure', None)
        page_url = getattr(row, 'page_url', None)
        if enclosure is not None and not isinstance(enclosure, str):
            return None, True
        if page_url is not None and not isinstance(page_url, str):
            return None, True
        payload = {key: getattr(row, key, None) for key in self.ZOMBIE_ROW_SIG_FIELDS}
        payload['size'] = int(size)
        try:
            encoded = json.dumps(payload, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError):
            return None, True
        if not (enclosure or '').strip() and not (page_url or '').strip():
            return None, False
        return hashlib.sha256(encoded.encode('utf-8')).hexdigest(), False

    @staticmethod
    def _zombie_domain(site):
        raw = site.get('domain')
        if not isinstance(raw, str) or not raw or re.search(r'[\s\x00\\]', raw):
            return None
        url = urlparse(raw if '://' in raw else 'https://' + raw)
        if (url.scheme not in ('http', 'https') or url.username is not None or not url.hostname
                or url.query or url.fragment or url.port == 0 or url.netloc.endswith(':')
                or len(url.hostname) > 253 or '.' not in url.hostname
                or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                       for label in url.hostname.split('.'))):
            return None
        # 与 MoviePilot 索引器的流控、统计使用同一域名键，原站点对象仍保留完整 URL。
        return StringUtils.get_url_domain(raw) if hasattr(StringUtils, 'get_url_domain') else url.hostname

    def _zombie_effective_search_sites(self):
        try:
            from app.helper.sites import SitesHelper
            ids = self._search_sites
            if not ids:
                from app.db.systemconfig_oper import SystemConfigOper
                from app.schemas.types import SystemConfigKey
                ids = SystemConfigOper().get(SystemConfigKey.IndexerSites) or []
            configured = {str(site_id) for site_id in ids}
            sites = []
            for site in SitesHelper().get_indexers():
                if (site.get('id') is None or configured and str(site['id']) not in configured
                        or not site.get('enabled', site.get('is_active', True)) or not site.get('authenticated', True)):
                    continue
                if not self._zombie_domain(site) or not str(site.get('name') or '').strip():
                    return []
                sites.append(dict(site, language=site.get('language') or 'zh'))
            return sites
        except Exception:
            return []

    @staticmethod
    def _snapshot_site_stats(domains):
        try:
            from app.db import ScopedSession
            from app.db.models.sitestatistic import SiteStatistic
            stats = dict.fromkeys(domains, (0, 0, None))
            with ScopedSession() as session:
                rows = session.query(SiteStatistic).filter(SiteStatistic.domain.in_(domains)).all()
                for row in rows:
                    if (row.domain not in stats or stats[row.domain] != (0, 0, None)
                            or any(type(n) is not int or n < 0 for n in (row.success, row.fail))):
                        return None
                    stats[row.domain] = (row.success, row.fail, row.lst_state)
            return stats
        except Exception:
            return None

    def _zombie_query_site_page(self, search_chain, site, keyword, mtype, page, deadline, *, strict_retry_success=False):
        # 把统计快照和监听器也放在同一搜索槽内。超时线程只能返回局部数据。
        def query():
            from app.core.config import global_vars
            from app.helper.sites import SitesHelper
            domain = self._zombie_domain(site)
            if (not domain or global_vars.is_system_stopped or SitesHelper().check(domain)[0] is not False
                    or site.get('language') == 'en' and StringUtils.is_chinese(keyword)):
                return [dict(status='ERROR', retryable=False)]
            before = self._snapshot_site_stats([domain])
            if before is None:
                return [dict(status='UNVERIFIED', retryable=False)]
            tid = threading.get_ident()
            receipts = []
            failed = False
            name = re.escape(site['name'])
            # MoviePilot 的 LoggerManager 会把来源放进消息前缀，LogRecord.funcName 是包装器。
            receipt = re.compile(r'^(?:(?:indexer(?:\.py)?|log\.py) - )?' + name
                                 + r'\s+(未搜索到数据(?:，耗时 [\d.]+ 秒)?|搜索完成.*?返回数据[：:]\s*(\d+))\s*$')

            def observe(record):
                nonlocal failed
                if record.thread != tid:
                    return True
                message = record.getMessage()
                if record.levelno >= logging.ERROR or re.search(
                        r'流控|限流|请求过于频繁|触发.*限制|不支持中文|搜索出错', message):
                    failed = True
                match = receipt.search(message)
                if match and (record.funcName == '__parse_result'
                              or message.startswith(('indexer - ', 'indexer.py - ', 'log.py - '))):
                    receipts.append(int(match[2]) if match[2] else 0)
                    if match[2] and not int(match[2]):
                        failed = True
                return True

            channels = {logging.getLogger(name) for name in ('moviepilot', 'qboptimizerplus', 'indexer', 'app.modules.indexer')}
            channels.add(logging.getLogger())
            if isinstance(logger, logging.Logger):
                channels.add(logger)
            for managed in getattr(logger, '_loggers', {}).values():
                if isinstance(managed, logging.Logger):
                    channels.add(managed)
            for channel in channels:
                channel.addFilter(observe)
            try:
                if global_vars.is_system_stopped:
                    return [dict(status='ERROR', retryable=False)]
                if strict_retry_success and deadline - time.monotonic() < self.ZOMBIE_RETRY_MIN_REMAINING_SECONDS:
                    return [dict(status='TIMEOUT', retryable=False)]
                if time.monotonic() >= deadline:
                    return [dict(status='TIMEOUT', retryable=False)]
                rows = search_chain.search_torrents(site=site, keyword=keyword, mtype=mtype, page=page)
            finally:
                for channel in channels:
                    channel.removeFilter(observe)
            if failed or not isinstance(rows, list) or global_vars.is_system_stopped:
                return [dict(status='ERROR', retryable=False)]
            after = self._snapshot_site_stats([domain])
            if after is None:
                return [dict(status='UNVERIFIED', retryable=False)]
            try:
                before_state = before[domain]
                after_state = after[domain]
            except (KeyError, TypeError):
                return [dict(status='UNVERIFIED', retryable=False)]
            if (not strict_retry_success and not failed and not global_vars.is_system_stopped
                    and isinstance(rows, list) and len(rows) == 0
                    and receipts == [0] and before_state is not None and after_state is not None
                    and after_state[0] == before_state[0] and after_state[1] == before_state[1] + 1
                    and after_state[2] == 1):
                return [dict(status='UNVERIFIED', retryable=True)]
            if strict_retry_success:
                verified = (receipts == [len(rows)] and after_state[0] == before_state[0] + 1
                            and after_state[1] == before_state[1] and after_state[2] == 0)
            else:
                verified = (receipts == [len(rows)] and after_state[1] == before_state[1]
                            and after_state[0] > before_state[0] and after_state[2] == 0)
            if not verified:
                return [dict(status='UNVERIFIED', retryable=False)]
            return [dict(status='OK', rows=rows, raw_count=len(rows), retryable=False)]

        outcome = self._search_call(query, deadline)
        if isinstance(outcome, list) and outcome:
            return outcome[0]
        return dict(status='TIMEOUT' if outcome == 'SEARCH_TIMEOUT' else 'ERROR',
                    busy=outcome == 'SEARCH_BUSY', retryable=False)

    ZOMBIE_SEARCH_BLOCKERS = ('had_malformed', 'had_ambiguous_same', 'had_unparsed_season', 'had_size_filtered',
                              'had_identity_unconfirmed', 'had_conflict', 'had_budget_filtered')

    def _zombie_search_candidates(self, meta, media, name, deadline, audit):
        from app.core.config import global_vars
        from app.helper.sites import SitesHelper
        started_ts = time.monotonic()
        sites = self._zombie_effective_search_sites()
        audit.update(system_stopped=bool(global_vars.is_system_stopped), incomplete=False, truncated=False,
                     failed_sites=0, had_timeout=False, had_busy=False, search_elapsed_ms=0,
                     raw_candidates=0, site_count=len(sites), finished_sites=0, retries=0, dup_pages_stopped=0)
        audit.update(dict.fromkeys(self.ZOMBIE_SEARCH_BLOCKERS, False))
        audit['had_backoff_filtered'] = False
        if not sites or audit['system_stopped']:
            audit['incomplete'] = True
            audit['search_elapsed_ms'] = int((time.monotonic() - started_ts) * 1000)
            return 'SEARCH_ERROR'
        chain = SearchChain()
        results = []
        total_retries = 0
        for site in sites:
            if global_vars.is_system_stopped or time.monotonic() >= deadline:
                break
            site_rows = []
            site_failed = False
            keyword = getattr(media, 'title', None) or self._extract_search_keyword(name, meta)
            if site['language'] == 'en':
                titles = (getattr(media, 'en_title', None), getattr(media, 'original_title', None),
                          getattr(meta, 'en_name', None), getattr(media, 'imdb_id', None))
                keyword = next((s.strip() for s in titles if isinstance(s, str) and s.strip()
                                and not StringUtils.is_chinese(s)), '')
            if not keyword or not keyword.strip():
                audit['incomplete'] = True
                audit['failed_sites'] += 1
                continue
            prev_page_sigs = None
            for page in range(3):
                if page >= 1:
                    if global_vars.is_system_stopped:
                        audit['system_stopped'] = True
                        site_failed = True
                        break
                    if deadline - time.monotonic() <= self.ZOMBIE_PAGE_DELAY_SECONDS:
                        site_failed = True
                        audit['had_timeout'] = True
                        break
                    time.sleep(self.ZOMBIE_PAGE_DELAY_SECONDS)
                    if global_vars.is_system_stopped or time.monotonic() >= deadline:
                        site_failed = True
                        break
                attempt = 0
                while True:
                    result = self._zombie_query_site_page(
                        chain, site, keyword.strip(), media.type, page, deadline,
                        strict_retry_success=attempt > 0)
                    if not result.get('retryable'):
                        break
                    domain = self._zombie_domain(site)
                    retry_allowed = (not audit['system_stopped'] and not global_vars.is_system_stopped
                                     and not _SEARCH_LOCK.locked()
                                     and SitesHelper().check(domain)[0] is False
                                     and attempt < self.ZOMBIE_PAGE_MAX_RETRIES
                                     and total_retries < self.ZOMBIE_SEARCH_MAX_RETRIES
                                     and deadline - time.monotonic() >= (self.ZOMBIE_RETRY_BACKOFF_SECONDS
                                                                         + self.ZOMBIE_RETRY_MIN_REMAINING_SECONDS))
                    if not retry_allowed:
                        break
                    total_retries += 1
                    audit['retries'] += 1
                    logger.warning(f"【QB种子优化】站点 {site['name']} 第 {page} 页查询结果未核验，"
                                   f"等待 {self.ZOMBIE_RETRY_BACKOFF_SECONDS:.1f} 秒后重试")
                    time.sleep(self.ZOMBIE_RETRY_BACKOFF_SECONDS)
                    if global_vars.is_system_stopped:
                        audit['system_stopped'] = True
                        result = dict(status='ERROR', retryable=False)
                        break
                    if deadline - time.monotonic() < self.ZOMBIE_RETRY_MIN_REMAINING_SECONDS:
                        result = dict(status='TIMEOUT', retryable=False)
                        break
                    if _SEARCH_LOCK.locked():
                        result = dict(status='ERROR', busy=True, retryable=False)
                        break
                    if SitesHelper().check(domain)[0] is not False:
                        result = dict(status='ERROR', retryable=False)
                        break
                    attempt += 1
                if result.get('status') != 'OK':
                    logger.warning(f"【QB种子优化】站点 {site['name']} 第 {page} 页查询失败，"
                                   f"status={result.get('status')} retryable={result.get('retryable', False)} "
                                   f"retries={audit['retries']}")
                status = result['status']
                audit['system_stopped'] |= bool(global_vars.is_system_stopped)
                rows = result.get('rows')
                if (status != 'OK' or audit['system_stopped'] or not isinstance(rows, list)
                        or result.get('raw_count') != len(rows) or time.monotonic() >= deadline):
                    site_failed = True
                    audit['had_busy'] |= bool(result.get('busy'))
                    audit['had_timeout'] |= status == 'TIMEOUT'
                    break
                if result['raw_count'] == 0:
                    audit['finished_sites'] += 1
                    break
                audit['raw_candidates'] += len(rows)
                valid_rows = []
                page_sigs = []
                page_valid = bool(rows)
                for row in rows:
                    sig, malformed = self._zombie_row_sig(row)
                    if malformed:
                        audit['had_malformed'] = True
                        page_valid = False
                        continue
                    valid_rows.append(row)
                    page_sigs.append(sig)
                page_valid = page_valid and all(sig is not None for sig in page_sigs)
                page_valid = page_valid and len(set(page_sigs)) == len(rows)
                if (page >= 1 and prev_page_sigs is not None and page_valid
                        and len(page_sigs) == len(prev_page_sigs) and set(page_sigs) == prev_page_sigs):
                    audit['dup_pages_stopped'] += 1
                    audit['truncated'] = True
                    break
                site_rows.extend(Context(torrent_info=row) for row in valid_rows)
                prev_page_sigs = set(page_sigs) if page_valid else None
            else:
                audit['truncated'] = True
            if site_failed:
                audit['incomplete'] = True
                audit['failed_sites'] += 1
                if audit['system_stopped'] or global_vars.is_system_stopped or audit['had_busy']:
                    break
                continue
            results.extend(site_rows)

        ended = time.monotonic()
        audit['search_elapsed_ms'] = int((ended - started_ts) * 1000)
        audit['system_stopped'] |= bool(global_vars.is_system_stopped)
        if audit['system_stopped']:
            audit['incomplete'] = True
            return 'SEARCH_ERROR'
        if ended >= deadline:
            audit.update(incomplete=True, had_timeout=True)
        elif results or not audit['incomplete']:
            return results
        if not results and audit['had_busy']:
            return 'SEARCH_BUSY'
        return 'SEARCH_TIMEOUT' if audit['had_timeout'] else 'SEARCH_ERROR'

    def _zombie_search_verdict(self, info, media, audit, detail):
        from app.core.config import global_vars
        if audit['system_stopped'] or global_vars.is_system_stopped:
            return 'SEARCH_ERROR'
        if audit['incomplete'] or audit.get('failed_sites') or audit.get('had_busy') or audit.get('had_timeout'):
            return 'SEARCH_TIMEOUT' if audit.get('had_timeout') else 'SEARCH_ERROR'
        if audit['had_malformed']:
            return 'SEARCH_ERROR'
        if audit['truncated'] or detail == 'SEARCH_TIMEOUT':
            return 'SEARCH_TIMEOUT'
        if not audit['site_count'] or audit['finished_sites'] != audit['site_count']:
            return 'SEARCH_ERROR'
        if not audit['raw_candidates']:
            return 'SEARCH_EMPTY_UNVERIFIED'
        if detail in ('SEARCH_ERROR', 'CONFLICT_EXISTING', '下载预算不足'):
            return detail
        if audit.get('had_backoff_filtered'):
            return 'CANDIDATE_BACKOFF'
        if audit['had_size_filtered']:
            return 'SIZE_FILTERED'
        if (detail != 'NO_CANDIDATE' or any(audit[k] is not False for k in self.ZOMBIE_SEARCH_BLOCKERS)
                or info.get('known') is not True or media.type == MediaType.TV and not info.get('episode_pairs')):
            return 'CANDIDATE_UNVERIFIED'
        info['search_verified_for_zombie'] = True
        return detail


    def _sites_search_ready(self) -> list:
        try:
            from app.helper.sites import SitesHelper
            configured = {str(site) for site in self._search_sites or ()}
            return [site['id'] for site in SitesHelper().get_indexers()
                    if site.get('id') is not None and site.get('enabled', site.get('is_active', True))
                    and site.get('authenticated', True)
                    and (not configured or str(site['id']) in configured)]
        except Exception as error:
            logger.warning(f"【重新下载】读取可搜索站点失败: {error}")
            return []

    def _search_call(self, search, deadline, **kwargs):
        started = time.monotonic()
        timeout = min(max(0.0, deadline - started), self.SEARCH_CALL_TIMEOUT)
        if not timeout:
            return 'SEARCH_TIMEOUT'
        if not _SEARCH_LOCK.acquire(blocking=False):
            return 'SEARCH_BUSY'
        # 结果仅属于本次调用。等待超时后工作线程无法接触插件的提交或清理逻辑。
        outcome = {}

        def run():
            try:
                rows = search(**kwargs)
                if rows is not None and not isinstance(rows, (str, bytes, dict, bool)):
                    outcome['rows'] = list(rows)
            except TimeoutError:
                outcome['rows'] = 'SEARCH_TIMEOUT'
            except Exception:
                outcome['rows'] = 'SEARCH_ERROR'
            finally:
                _SEARCH_LOCK.release()

        try:
            worker = threading.Thread(target=run, daemon=True, name='QbOptimizerPlus-search')
            worker.start()
        except Exception:
            _SEARCH_LOCK.release()
            raise
        worker.join(max(0.0, started + timeout - time.monotonic()))
        if worker.is_alive() or time.monotonic() >= started + timeout:
            return 'SEARCH_TIMEOUT'
        return outcome.get('rows', 'SEARCH_ERROR')

    def _search_keyword_pages(self, search_chain, title, sites, deadline):
        results = []
        for page in range(3):
            rows = self._search_call(search_chain.search_by_title, deadline, title=title, page=page, sites=sites)
            if isinstance(rows, str):
                if rows != 'SEARCH_ERROR':
                    return rows
                self._search_incomplete = True
                break
            if not rows:
                break
            results.extend(rows)
        else:
            self._search_truncated = True
        return results

    def _search_candidates(self, meta, mediainfo: Optional[MediaInfo], name: str, deadline=math.inf):
        self._search_truncated = False
        self._search_incomplete = False
        search_chain = SearchChain()
        sites = self._sites_search_ready()
        if not sites:
            return 'SEARCH_ERROR'
        search_sites = sites if self._search_sites else None
        if mediainfo:
            return self._search_call(search_chain.process, deadline, mediainfo=mediainfo, sites=search_sites)

        keyword = self._extract_search_keyword(name, meta).strip()
        results = self._search_keyword_pages(search_chain, keyword, search_sites, deadline) if keyword else []
        if isinstance(results, str):
            return results
        if time.monotonic() >= deadline:
            return 'SEARCH_TIMEOUT'
        seen = {keyword.casefold()}
        guess = self._ai_guess(name, deadline=deadline) or {}
        if time.monotonic() >= deadline:
            return 'SEARCH_TIMEOUT'
        for title in (guess.get('title'), guess.get('original_title')):
            title = str(title or '').strip()
            if not title or title.casefold() in seen:
                continue
            seen.add(title.casefold())
            rows = self._search_keyword_pages(search_chain, title, search_sites, deadline)
            if isinstance(rows, str):
                return rows
            results.extend(rows)
        return results

    @staticmethod
    def _extract_search_keyword(torrent_name: str, meta=None) -> str:
        """用 MoviePilot 的元数据解析取片名，避免把剧集标题、来源、编码等带进搜索词"""
        meta = meta or MetaInfo(torrent_name)
        keyword = (getattr(meta, 'cn_name', None) or getattr(meta, 'en_name', None)
                   or getattr(meta, 'name', None) or '').strip()
        return keyword or torrent_name

    DISC_FORMAT = (
        r'(?<![a-z0-9])(?:BDMV|VIDEO[\s._-]*TS|(?:BD|UHD|4K|DVD|Blu[\s._-]*ray|Full)[\s._-]*ISO|'
        r'(?:UHD|Blu[\s._-]*ray|Full)[\s._-]*Disc|Complete[\s._-]*(?:Blu[\s._-]*ray|UHD)|'
        r'BD[\s._-]*(?:25|50|66|100)|DVD[\s._-]*(?:5|9))(?![a-z0-9])|'
        r'\.iso(?![a-z0-9])|\[ISO\]|(?:蓝光电影|蓝光|UHD|4K)?原[盘盤]'
    )
    FULL_DISC_RE = re.compile(DISC_FORMAT + r'|[\s._-]ISO(?!\s+9001\b)(?=$|[\s._\-\[(])', re.I)

    @classmethod
    def _full_disc(cls, title, description=''):
        title = unicodedata.normalize('NFKC', title or '')
        description = unicodedata.normalize('NFKC', description or '')
        return bool(cls.FULL_DISC_RE.search(title) or re.search(cls.DISC_FORMAT, description, re.I))

    @classmethod
    def _disc_files(cls, files):
        for file in files or []:
            name = file if isinstance(file, str) else cls._field(file, 'name') or cls._field(file, 'path') or ''
            name = unicodedata.normalize('NFKC', name).replace('\\', '/')
            if re.search(r'(?i)(?:^|/)(?:BDMV|VIDEO_TS)/|\.iso(?:\.!qb)?$', name):
                return True
        return False
    CHINESE_SUB_RE = re.compile(r'(?:中字|中文字幕|简繁|双语字幕|简体|繁体|国粤|特效字幕|\b(?:CHS|CHT|chi|zh[-_]?cn|zh[-_]?tw)\b)', re.I)

    @staticmethod
    def _parse_resolution_rank(text: str) -> int:
        if re.search(r'(?:2160p|4k|uhd)', text or '', re.I):
            return 2160
        m = re.search(r'(?<!\d)(1080|720|480)[pi](?![a-z0-9])', text or '', re.I)
        return int(m.group(1)) if m else 0

    def _backoff_failed_replacement(self, task, now):
        origin = self._schedule_entries('replacement_origins').get(task.hash, {})
        if origin.get('added_on') != task.added_on or not origin.get('tmdb_id'):
            return
        failures = self._schedule_entries('replacement_failed_candidates')
        for key, row in list(failures.items()):
            if not self._valid_epoch(row.get('until')) or row['until'] <= now:
                failures.pop(key)
        failures[task.hash.lower()] = dict(origin, until=now + self.REPLACEMENT_FAILURE_TTL)
        self._save_schedule_entries('replacement_failed_candidates')

    def _failed_replacement_hashes(self, media):
        tmdb_id = str(getattr(media, 'tmdb_id', None) or '')
        kind = getattr(getattr(media, 'type', None), 'value', None)
        now = time.time()
        return {key for key, row in self._schedule_entries('replacement_failed_candidates').items()
                if tmdb_id and row.get('tmdb_id') == tmdb_id and row.get('kind') in (None, kind)
                and self._valid_epoch(row.get('until')) and now < row['until'] <= now + self.REPLACEMENT_FAILURE_TTL}

    def _remember_conflict(self, info, candidate, conflict_hash, added_on):
        table = self._schedule_entries('replacement_conflicts')
        entry = table.get(info['hash'], {})
        if entry.get('added_on') != info['added_on']:
            entry = {}
        title = self._normal_title(candidate.title)
        size = int(candidate.size)
        items = [item for item in entry.get('items', []) if item['expires'] > time.time()
                 and (item['title'], item['size']) != (title, size)]
        items.append(dict(title=title, size=size, conflict_hash=conflict_hash, conflict_added_on=added_on,
                          expires=time.time() + self.CONFLICT_TTL))
        table[info['hash']] = dict(added_on=info['added_on'], items=items)
        self._save_schedule_entries('replacement_conflicts')

    def _active_conflicts(self, info):
        table = self._schedule_entries('replacement_conflicts')
        key = info.get('hash')
        entry = table.get(key)
        if not entry:
            return {}
        sessions = {t.hash.lower(): t.added_on for t in self._ownership_torrents}
        active = [item for item in entry['items'] if entry['added_on'] == info.get('added_on')
                  and item['expires'] > time.time() and item['conflict_hash'] in sessions
                  and sessions[item['conflict_hash']] == item['conflict_added_on']]
        if active != entry['items']:
            if active:
                entry['items'] = active
            else:
                del table[key]
            self._save_schedule_entries('replacement_conflicts')
        return {(item['title'], item['size']): item['conflict_hash'] for item in active}

    @staticmethod
    def _deadline_left_ms(deadline):
        return max(0, round((deadline - time.monotonic()) * 1000)) if math.isfinite(deadline) else None

    def _select_best_torrent(self, search_results, original_torrent_info, original_meta,
                             deadline=math.inf, *, zombie_audit=None) -> Tuple[Optional[Context], str]:
        """
        过滤：排除原种子自身、默认排除原盘（BDMV/ISO）、做种数达标、季集一致、大小在允许偏差内；
        排序：不低于原分辨率优先 → 中文字幕优先 → 做种数优先 → 大小与原种子接近。
        """
        prefix = "【重新下载】"
        min_seeders = max(1, self._redownload_min_seeders, self._zero_seed_threshold + 1)
        original_size = original_torrent_info.get('size', 0) or 0
        orig_name = (original_torrent_info.get('name') or '').strip()
        orig_res = self._parse_resolution_rank(orig_name)
        orig_seasons = set(getattr(original_meta, 'season_list', None) or [])
        orig_episodes = set(getattr(original_meta, 'episode_list', None) or [])
        requested = set(original_torrent_info.get('episodes') or ())
        zombie = zombie_audit is not None
        if zombie:
            req_pairs = {tuple(pair) for pair in original_torrent_info.get('episode_pairs') or ()}
            if len(orig_seasons) == 1:
                req_pairs.update((next(iter(orig_seasons)), ep) for ep in orig_episodes | requested)
            target_seasons = {s for s, _ in req_pairs} or orig_seasons
            target_episodes = {ep for _, ep in req_pairs} or requested or orig_episodes
        previous_titles = {str(title).strip().casefold() for title in original_torrent_info.get('previous_replacements') or ()}
        previous_titles.add(orig_name.casefold())
        orig_hash = str(original_torrent_info.get('hash') or '').lower()
        tolerance = self._redownload_size_tolerance / 100 if self._redownload_size_tolerance > 0 else None

        partial_search = zombie and zombie_audit.get('incomplete')
        if partial_search:
            min_seeders = max(min_seeders, 3)
        stats = dict(seeders=0, season=0, size=0, disc=0, same=0, resolution=0, budget=0)
        started = time.monotonic()
        budget_diag = original_torrent_info.setdefault('budget_diag', {})
        budget_diag.update(budget_filtered=0, min_candidate_bytes=None, scanned=0, total_candidates=len(search_results),
                           filter_ms=0, recognition_ms=0, timeout_stage=None)
        budget_diag.setdefault('site_search_ms', 0)
        recognition_start = None

        def finish(result, reason):
            now = time.monotonic()
            budget_diag['filter_ms'] = round(((recognition_start or now) - started) * 1000)
            if recognition_start is not None:
                budget_diag['recognition_ms'] = round((now - recognition_start) * 1000)
            budget_diag['deadline_left_ms'] = self._deadline_left_ms(deadline)
            if now >= deadline or reason == 'SEARCH_TIMEOUT':
                budget_diag['timeout_stage'] = 'recognition' if recognition_start is not None else 'filter'
                return None, 'SEARCH_TIMEOUT'
            return result, reason

        parsed = {}
        backoff = self._failed_replacement_hashes(original_torrent_info.get('original_media'))
        qualified = []
        unavailable = None
        existing = {item.hash.lower() for item in self._ownership_torrents} | self._submitted_hashes
        conflicts = self._active_conflicts(original_torrent_info)
        for result in search_results:
            if time.monotonic() >= deadline:
                return finish(None, 'SEARCH_TIMEOUT')
            budget_diag['scanned'] += 1
            ti = getattr(result, 'torrent_info', None)
            if zombie and self._zombie_row_sig(ti)[1]:
                zombie_audit['had_malformed'] = True
                unavailable = 'SEARCH_ERROR'
                continue
            if not ti:
                unavailable = 'SEARCH_ERROR'
                if zombie:
                    zombie_audit['had_malformed'] = True
                continue
            title = str(getattr(ti, 'title', '') or '').strip()
            desc = str(getattr(ti, 'description', '') or '')
            if zombie:
                seeders = self._strict_nonneg_int(getattr(ti, 'seeders', None))
                size = self._strict_nonneg_size(getattr(ti, 'size', None))
            else:
                seeders = self._to_int(getattr(ti, 'seeders', None), -1)
                size = self._to_int(getattr(ti, 'size', None), 0)
            if not title or seeders is None or seeders < 0 or not size or size < 0 or zombie and not isinstance(ti.title, str):
                unavailable = 'SEARCH_ERROR'
                if zombie:
                    zombie_audit['had_malformed'] = True
                continue
            hashes = {str(getattr(ti, field, '') or '').strip().lower() for field in ('info_hash', 'infohash', 'hash')}
            enclosure = str(getattr(ti, 'enclosure', '') or '')
            hashes.update(re.findall(r'btih:([^&]+)', enclosure.lower()))
            hashes.discard('')
            if zombie and len(hashes) > 1:
                zombie_audit['had_malformed'] = True
                unavailable = 'SEARCH_ERROR'
                continue
            if hashes & backoff:
                if zombie:
                    zombie_audit['had_backoff_filtered'] = True
                unavailable = unavailable or 'CANDIDATE_BACKOFF'
                continue
            same_hash = bool(orig_hash and orig_hash in hashes)
            if zombie and title.casefold() in previous_titles and not same_hash:
                zombie_audit['had_ambiguous_same'] = True
            foreign_existing = existing - ({orig_hash} if orig_hash else set())
            conflict = conflicts.get((self._normal_title(title), size))
            if hashes & foreign_existing or conflict and (not hashes or conflict in hashes):
                if zombie:
                    zombie_audit['had_conflict'] = True
                if not zombie or unavailable != 'SEARCH_ERROR':
                    unavailable = 'CONFLICT_EXISTING'
                continue
            if same_hash or not zombie and title.casefold() in previous_titles:
                stats['same'] += 1
                continue
            if zombie and title.casefold() in previous_titles:
                continue
            if self._full_disc(title, desc) or self._disc_files(getattr(ti, 'files', None) or getattr(ti, 'file_list', None)
                                                               or getattr(result, 'files', None)):
                stats['disc'] += 1
                continue
            if seeders < min_seeders:
                stats['seeders'] += 1
                continue
            movie_only = not (orig_seasons or orig_episodes or requested) and not (zombie and (target_seasons or target_episodes))
            if movie_only and size > original_torrent_info.get('available_bytes', math.inf):
                cand_res = self._parse_resolution_rank(title)
                if partial_search and orig_res and cand_res < orig_res:
                    stats['resolution'] += 1
                    continue
                stats['budget'] += 1
                budget_diag.update(budget_filtered=stats['budget'],
                                   min_candidate_bytes=min(size, budget_diag['min_candidate_bytes'] or size))
                if zombie:
                    zombie_audit['had_budget_filtered'] = True
                if not zombie or not unavailable:
                    unavailable = '下载预算不足'
                continue
            if (title, desc) not in parsed:
                parsed[title, desc] = MetaInfo(title, desc)
            cand_meta = parsed[title, desc]
            cand_seasons = set(getattr(cand_meta, 'season_list', None) or [])
            cand_episodes = set(getattr(cand_meta, 'episode_list', None) or [])
            season_pack = bool(not cand_episodes and re.search(
                r'(?i)(?:\bcomplete\b|全\s*\d*\s*集|整季|全集|全季|season[\s._-]*pack)', title))
            if zombie and (target_seasons or target_episodes):
                if (cand_seasons != target_seasons or not target_seasons
                        or not season_pack and (len(target_seasons) != 1 or not cand_episodes
                                                or not target_episodes <= cand_episodes)):
                    missing_season = cand_seasons and target_seasons and not target_seasons <= cand_seasons
                    missing_episode = (len(target_seasons) == 1 and cand_seasons == target_seasons
                                       and cand_episodes and not target_episodes <= cand_episodes)
                    if missing_season or missing_episode:
                        stats['season'] += 1
                    else:
                        zombie_audit['had_unparsed_season'] = True
                    continue
            elif requested:
                season_pack = bool(orig_seasons and cand_seasons == orig_seasons and season_pack)
                episodes_match = requested <= cand_episodes or season_pack
            else:
                episodes_match = cand_episodes == orig_episodes
            if not zombie and (orig_seasons or orig_episodes or requested) and (cand_seasons != orig_seasons or not episodes_match):
                stats['season'] += 1
                continue
            cand_res = self._parse_resolution_rank(title)
            upgrade = orig_res < 2160 and cand_res == 2160
            res_ok = 1 if not orig_res or cand_res >= orig_res else 0
            if partial_search and not res_ok:
                stats['resolution'] += 1
                continue
            if size > original_torrent_info.get('available_bytes', math.inf):
                stats['budget'] += 1
                budget_diag.update(budget_filtered=stats['budget'],
                                   min_candidate_bytes=min(size, budget_diag['min_candidate_bytes'] or size))
                if zombie:
                    zombie_audit['had_budget_filtered'] = True
                if not zombie or not unavailable:
                    unavailable = '下载预算不足'
                continue
            if (not upgrade and not requested and tolerance is not None and original_size > 0
                    and abs(size - original_size) / original_size > tolerance):
                stats['size'] += 1
                if zombie:
                    zombie_audit['had_size_filtered'] = True
                continue
            has_cn_sub = 1 if self.CHINESE_SUB_RE.search(f"{title} {desc}") else 0
            qualified.append((int(cand_res == 2160), res_ok, has_cn_sub, seeders, -abs(size - original_size), result))

        summary = (f"候选{len(search_results)}个：做种<{min_seeders} {stats['seeders']}个，"
                   f"原盘排除 {stats['disc']}个，季集不一致 {stats['season']}个，"
                   f"大小偏差>{self._redownload_size_tolerance}% {stats['size']}个，"
                   f"分辨率不足 {stats['resolution']}个，预算不足 {stats['budget']}个")
        logger.info(f"{prefix}{summary}，符合条件{len(qualified)}个")
        if not qualified:
            return finish(None, unavailable or 'NO_CANDIDATE')

        qualified.sort(key=lambda item: item[:-1], reverse=True)
        for idx, (_, res_ok, has_cn_sub, seeders, _, result) in enumerate(qualified[:5], 1):
            ti = result.torrent_info
            logger.info(f"{prefix}  {idx}. 做种{seeders} | {'中字' if has_cn_sub else '无中字标'} | "
                        f"{StringUtils.str_filesize(ti.size)} | {getattr(ti, 'site_name', '')} | {ti.title}")
        if time.monotonic() >= deadline:
            return finish(None, 'SEARCH_TIMEOUT')
        recognition_start = time.monotonic()
        for *_, result in qualified[:5]:
            candidate = result.torrent_info
            cand_meta = parsed[str(candidate.title).strip(), str(getattr(candidate, 'description', '') or '')]
            if time.monotonic() >= deadline:
                return finish(None, 'SEARCH_TIMEOUT')
            candidate_media_info = MediaChain().recognize_by_meta(metainfo=cand_meta)
            if time.monotonic() >= deadline:
                return finish(None, 'SEARCH_TIMEOUT')
            if self._same_media(original_torrent_info.get('original_media'), candidate_media_info, cand_meta, candidate.title):
                original_torrent_info['candidate_media_info'] = candidate_media_info
                return finish(result, '')
            if zombie:
                zombie_audit['had_identity_unconfirmed'] = True
        if zombie and unavailable:
            return finish(None, unavailable)
        return finish(None, self.IDENTITY_UNCONFIRMED)

    def _download_torrent(self, search_result, original_torrent_info, candidate_media_info=None, *,
                          deadline=math.inf) -> Tuple[bool, Optional[str]]:
        prefix = "【重新下载】"
        if time.monotonic() >= deadline:
            return False, 'PRE_SUBMIT_TIMEOUT'
        try:
            torrent_info = search_result.torrent_info
            meta_info = MetaInfo(torrent_info.title, getattr(torrent_info, 'description', '') or '')
            if (self._spool_blocked() or candidate_media_info is not original_torrent_info.get('candidate_media_info')
                    or not self._same_media(original_torrent_info.get('original_media'), candidate_media_info, meta_info,
                                            torrent_info.title)):
                return False, None
            context = Context(meta_info=meta_info, media_info=candidate_media_info, torrent_info=torrent_info)
            # 标记绕过下载器负载均衡，避免与负载均衡插件冲突
            setattr(context, "_bypass_downloader_balancer", True)

            save_path = original_torrent_info.get('save_path') or None
            logger.info(f"{prefix}提交下载: {torrent_info.title} | 站点={torrent_info.site_name} | "
                        f"下载器={self._current_downloader} | 目录={save_path or '默认'}")
            episodes = set(original_torrent_info.get('episodes') or []) or None
            chain = DownloadChain()
            if time.monotonic() >= deadline:
                return False, 'PRE_SUBMIT_TIMEOUT'
            try:
                download_id = chain.download_single(context=context, episodes=episodes,
                                                    downloader=self._current_downloader, save_path=save_path,
                                                    username=self.plugin_name)
            except Exception as error:
                logger.warning(f'{prefix}提交结果未知，等待会话核对 {torrent_info.title}: {error}')
                return False, 'SUBMIT_UNCERTAIN'
            if isinstance(download_id, str) and download_id and download_id.lower() != original_torrent_info['hash'].lower():
                if (download_id.lower() in original_torrent_info.get('pre_existing', {})
                        or any(download_id.lower() == owner.hash.lower() for owner in self._ownership_torrents)):
                    original_torrent_info['conflict_hash'] = download_id.lower()
                    return False, 'CONFLICT_EXISTING'
                logger.info(f"{prefix}下载成功: {torrent_info.title}, 下载ID: {download_id}")
                return True, download_id
            logger.error(f"{prefix}下载失败: {torrent_info.title}")
            return False, None
        except Exception as e:
            logger.error(f"{prefix}下载异常: {e}")
            import traceback
            logger.error(f"{prefix}异常详情: {traceback.format_exc()}")
            return False, None

    def show_status(self):
        """
        显示优化状态
        """
        logger.info("【QB种子优化】开始显示状态...")
        
        for downloader_name in self._downloaders:
            logger.info(f"【QB种子优化】检查下载器状态: {downloader_name}")
            
            try:
                downloader_obj = self.__get_downloader(downloader_name)
                if not downloader_obj:
                    logger.error(f"【QB种子优化】无法获取下载器: {downloader_name}")
                    continue

                logger.info(f"【QB种子优化】获取种子列表: {downloader_name}")
                all_torrents, error = downloader_obj.get_torrents()
                if error:
                    logger.error(f"【QB种子优化】获取种子列表失败: {downloader_name}, 错误: {error}")
                    continue

                logger.info(f"【QB种子优化】种子列表获取成功: {downloader_name}, 总数: {len(all_torrents)}")

                # 统计各种状态的种子
                downloading = [t for t in all_torrents if self._is_downloading_state(t)]
                uploading = [t for t in all_torrents if self._is_uploading_state(t)]
                zero_seed = [t for t in downloading if self._get_seeder_count(t) <= self._zero_seed_threshold]
                # high_seed = [t for t in downloading if t.num_seeds >= 10]  # 已改为综合评分判断
                
                # 详细统计
                logger.info(f"【QB种子优化】{downloader_name} 详细统计:")
                logger.info(f"  - 总种子数: {len(all_torrents)}")
                logger.info(f"  - 下载中: {len(downloading)}")
                logger.info(f"  - 做种中: {len(uploading)}")
                logger.info(f"  - 做种数为0 (阈值≤{self._zero_seed_threshold}): {len(zero_seed)}")
                # logger.info(f"  - 高做种数: 已改为综合评分判断")
                
                # 显示做种数为0的种子详情
                if zero_seed:
                    logger.info(f"【QB种子优化】做种数为0的种子详情:")
                    for i, torrent in enumerate(zero_seed[:5], 1):  # 只显示前5个
                        logger.info(f"  {i}. {torrent.name} (做种数: {self._get_seeder_count(torrent)}, 进度: {torrent.progress * 100:.1f}%)")
                    if len(zero_seed) > 5:
                        logger.info(f"  ... 还有 {len(zero_seed) - 5} 个")
                
                # 显示高做种数的种子详情（已改为综合评分判断）
                # if high_seed:
                #     logger.info(f"【QB种子优化】高做种数的种子详情:")
                #     for i, torrent in enumerate(high_seed[:5], 1):  # 只显示前5个
                #         logger.info(f"  {i}. {torrent.name} (做种数: {torrent.num_seeds})")
                #     if len(high_seed) > 5:
                #         logger.info(f"  ... 还有 {len(high_seed) - 5} 个")
                
                errors = [t for t in all_torrents if (getattr(t, 'state', '') or '').lower() in ('error', 'missingfiles')]
                try:
                    paused_by_plugin = len(self.get_data('threshold_paused') or [])
                except Exception:
                    paused_by_plugin = 0
                free_gb = self._get_free_space_gb(downloader_obj)
                status_msg = (f"📊 总数 {len(all_torrents)}｜⬇️ 下载中 {len(downloading)}｜⬆️ 做种中 {len(uploading)}\n"
                              f"⏸ 插件暂停 {paused_by_plugin}｜❗ 报错 {len(errors)}｜显示无人做种（未复核）{len(zero_seed)}\n"
                              f"💾 剩余空间 {f'{free_gb:.1f}G' if free_gb is not None else '未知'}"
                              f"（阈值控制最小保留 {self._min_disk_space_threshold}G）")
                logger.info(f"【QB种子优化】状态消息: {status_msg}")
                # 状态查询是主动请求，不受通知类型开关限制
                self.post_message(mtype=NotificationType.Manual,
                                  title=f"📊 {self._notify_prefix}｜{downloader_name} 状态", text=status_msg)

            except Exception as e:
                logger.error(f"【QB种子优化】获取状态异常：{str(e)}")
                import traceback
                logger.error(f"【QB种子优化】状态异常详情: {traceback.format_exc()}")
        
        logger.info("【QB种子优化】状态显示完成")

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [
            {
                'component': 'VForm',
                'content': [
                    # 基础配置组
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {
                                            'text': '基础配置'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enabled',
                                            'label': '启用插件',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'notify',
                                            'label': '发送通知',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'multiple': True,
                                            'chips': True,
                                            'clearable': True,
                                            'model': 'downloaders',
                                            'label': '下载器',
                                            'items': [{"title": config.name, "value": config.name}
                                                      for config in DownloaderHelper().get_configs().values()]
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VCronField',
                                        'props': {
                                            'model': 'cron',
                                            'label': '执行周期',
                                            'placeholder': '0 */6 * * *'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'onlyonce',
                                            'label': '立即运行一次',
                                        }
                                    }
                                ]
                            }
                        ]
                    },

                    # 过滤设置
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'secondary',
                                            'variant': 'tonal',
                                            'title': '🔍 过滤设置',
                                            'text': '命中任一条件的种子视为“保持下载”：不会被无人做种、慢速下载、识别不到媒体信息三项清理删除；下载阈值控制不会暂停它们（优先占用空间预算）；优先级优化会把它们置顶。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'exclude_keywords',
                                            'label': '🔤 排除关键字',
                                            'rows': 3,
                                            'placeholder': '种子名称包含这些关键字将被跳过（不区分大小写）\n每行一个关键字',
                                            'prepend-inner-icon': 'mdi-text-search'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'exclude_categories',
                                            'label': '📂 排除分类',
                                            'rows': 3,
                                            'placeholder': '这些分类的种子将被跳过\n每行一个分类名',
                                            'prepend-inner-icon': 'mdi-folder-outline'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'exclude_labels',
                                            'label': '🏷️ 排除标签',
                                            'rows': 3,
                                            'placeholder': '这些标签的种子将被跳过\n每行一个标签名',
                                            'prepend-inner-icon': 'mdi-tag-outline'
                                        }
                                    }
                                ]
                            }
                        ]
                    },

                    # 通知设置
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {'text': '通知设置'}
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'multiple': True,
                                            'chips': True,
                                            'clearable': True,
                                            'model': 'notify_types',
                                            'label': '发送哪些通知',
                                            'items': [{"title": v, "value": k} for k, v in self.NOTIFY_KINDS.items()]
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 2},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {'model': 'notify_prefix', 'label': '标题前缀', 'placeholder': 'QB优化Plus'}
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 2},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {'model': 'notify_name_length', 'label': '名称最多显示字数',
                                                  'placeholder': '40', 'type': 'number'}
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 2},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {'model': 'notify_max_items', 'label': '每组最多列出',
                                                  'placeholder': '10', 'type': 'number'}
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {'model': 'notify_compact',
                                                  'label': '精简通知（每个种子一行，只保留关键信息）'}
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 5},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'notify_summary_title',
                                            'label': '清理汇总标题模板（留空用默认）',
                                            'placeholder': self.DEFAULT_SUMMARY_TITLE
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 7},
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'notify_summary_body',
                                            'label': '清理汇总正文模板（留空用默认）',
                                            'rows': 3,
                                            'placeholder': self.DEFAULT_SUMMARY_BODY
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'density': 'compact',
                                            'text': '模板可用占位符：{前缀} {摘要}（只列出有发生的类别） {替换数} {保留数} {删除数} {整理数} {同步数} {替换列表} {保留列表} {删除列表} {同步列表} {整理列表} {下载器} {剩余空间} {时间}。'
                                                    '列表占位符已包含小标题，没有内容时为空。每条记录包含名称、大小、进度、原因，替换记录还有新资源的站点、做种数和大小。'
                                                    '每轮最多发送一条汇总，状态不变时不会重复提醒。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },

                    # 无人做种任务配置组
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {
                                            'text': '清理下载中无人做种任务'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enable_zero_seed_clean',
                                            'label': '启用无人做种清理',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'zero_seed_threshold',
                                            'label': '做种数阈值',
                                            'placeholder': '0',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'max_zero_seed_process',
                                            'label': '每次处理数量',
                                            'placeholder': '50',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'seed_check_grace_minutes',
                                            'label': '活跃满N分钟后才判定（分钟）',
                                            'placeholder': '30',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 8},
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'density': 'compact',
                                            'text': 'qB 列表中的做种数在 tracker 返回数据前会显示为 0（刚添加、刚恢复、排队中的种子都是如此）。'
                                                    '插件会再核对：实际活跃时长、当前下载速度、已连接做种者、可用分布以及 tracker 返回的做种数，'
                                                    'tracker 未返回数据的种子会触发重新汇报，下次运行再判断。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    
                    # 慢速下载任务配置组
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {
                                            'text': '清理慢速下载任务'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enable_timeout_clean',
                                            'label': '启用慢速下载清理',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'timeout_hours',
                                            'label': '实际活跃&&预计剩余时长超出（小时）',
                                            'placeholder': '24',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'max_timeout_process',
                                            'label': '每次处理数量',
                                            'placeholder': '50',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    
                    # 识别不到媒体信息任务配置组
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {
                                            'text': '媒体身份检查，仅记录识别异常，不自动删除'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enable_unrecognized_clean',
                                            'label': '启用媒体身份检查',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'max_unrecognized_process',
                                            'label': '每次处理数量',
                                            'placeholder': '50',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            }
                        ]
                    },

                    # 清理已整理移走的种子
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {'text': '处理被整理移走的文件（目录监控）'}
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {'model': 'enable_moved_clean', 'label': '处理被MP整理移走的文件'}
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'moved_clean_delay_minutes',
                                            'label': '下载完成满N分钟后清理',
                                            'placeholder': '30',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'density': 'compact',
                                            'text': '适配 MP 目录监控+移动：下载中的季包有单集被移走时，把这些文件设为不下载并重新校验一次，'
                                                    '避免 qB 读不到文件而报错，其余集数继续下载；需要换资源时只下载还没整理的集数；'
                                                    '已完成且已移走的种子只删除种子记录，不删除任何文件。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enable_diskless_shell_clean',
                                            'label': '清理无盘完成空壳记录（仅删记录，默认关闭）'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 6},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'diskless_shell_clean_cross_version',
                                            'label': '无盘空壳清理允许跨版本在库匹配'
                                        }
                                    }
                                ]
                            }
                        ]
                    },

                    # 错误种子处理
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {'text': '处理报错的种子'}
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {'model': 'enable_error_handle', 'label': '启用报错种子处理'}
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'error_timeout_hours',
                                            'label': '报错超过N小时删除并重新下载（0为不删除）',
                                            'placeholder': '24',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'density': 'compact',
                                            'text': '逐文件核验后按退避周期重试，磁盘空间不足或上传状态未确认时暂停恢复。'
                                                    '已完成的做种种子和命中过滤设置的种子只重试不删除。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    
                    # 综合评分优先级配置组
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {
                                            'text': '优先级优化'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enable_score_priority',
                                            'label': '启用优先级优化',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'min_score_threshold',
                                            'label': '最低综合评分阈值',
                                            'placeholder': '1.0',
                                            'type': 'number',
                                            'step': 0.1
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'max_priority_process',
                                            'label': '每次处理数量',
                                            'placeholder': '100',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'new_first_hours',
                                            'label': '新种子优先（小时）',
                                            'placeholder': '24',
                                            'type': 'number',
                                            'hint': '这段时间内添加的未完成种子排在下载队列最前，最新的最先下载；0为关闭',
                                            'persistent-hint': True
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 8},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'fresh_fast_track',
                                            'label': '新种快车道（紧张盘也优先下新种、收尾高进度）',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'probe_wait_seconds',
                                            'label': '排队种子探测最长等待（秒）',
                                            'placeholder': '30',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 8},
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'density': 'compact',
                                            'text': '排队中的种子不会向 tracker 汇报，拿不到做种数。插件会临时强制启动一小批、主动重新汇报，'
                                                    '拿到 tracker 数据后立即取消强制启动；结果缓存6小时，避免重复探测。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'speed_weight',
                                            'label': '下载速度权重',
                                            'placeholder': '1.0',
                                            'type': 'number',
                                            'step': 0.1
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'seeder_weight',
                                            'label': '做种数权重',
                                            'placeholder': '0.5',
                                            'type': 'number',
                                            'step': 0.1
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    
                    # 磁盘空间和I/O监控配置组
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {
                                            'text': '磁盘空间和I/O监控'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enable_disk_monitor',
                                            'label': '启用磁盘监控',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'disk_space_threshold',
                                            'label': '磁盘空间阈值（GB）',
                                            'placeholder': '10',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'speed_limit_mbps',
                                            'label': '磁盘空间不足时限速（MB/s）',
                                            'placeholder': '1',
                                            'type': 'number',
                                            'step': 0.1
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'monitor_duration',
                                            'label': '持续监测时长（秒）',
                                            'placeholder': '30',
                                            'type': 'number',
                                            'min': 10,
                                            'max': 300
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'monitor_interval',
                                            'label': '监测间隔（秒）',
                                            'placeholder': '3',
                                            'type': 'number',
                                            'min': 1,
                                            'max': 30
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'io_cache_threshold',
                                            'label': 'I/O缓存阈值（%）',
                                            'placeholder': '70',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'io_queue_threshold',
                                            'label': 'I/O队列阈值',
                                            'placeholder': '8000',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    
                    # 下载阈值控制配置组
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {
                                            'text': '下载阈值控制'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enable_download_threshold',
                                            'label': '启用下载阈值控制',
                                            'hint': '旧配置 max_download_slots 仍可读取，实际槽位由动态预算和高积压额度接管。',
                                            'persistent-hint': True,
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'min_disk_space_threshold',
                                            'label': '最小磁盘空间阈值（GB）',
                                            'placeholder': '50',
                                            'hint': '最低可设 20G（低于 20 按 20）',
                                            'persistent-hint': True,
                                            'type': 'number'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': '📊 下载阈值控制：预算 = 磁盘剩余空间 − 最小阈值。在预算内选出总下载速度最大的一组种子同时下载（背包算法，按种子还需下载的大小计算，只算要下载的文件），其余暂停；空间释放后按同一规则恢复。被暂停的种子每等1小时加分，保证慢种子最终也能下载完；正在下载的种子有加权，避免来回切换。单个种子超过整个预算时会通知。恢复插件暂停的任务。qB 开启添加即停止时，每轮最多接管 15 个带 MOVIEPILOT 标签或有同哈希下载历史且从未运行的新种，共享路径的任务错开启动。启用上传水位保护时同时受可用上传空间限制。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    
                    # 其他配置组
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {
                                            'text': '僵尸半成品清理'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {'component': 'VAlert', 'props': {
                        'type': 'warning', 'variant': 'tonal',
                        'text': '此功能会永久删除已下载的半成品数据，需同时开启「启用自动重新下载」。'
                                '仅处理连续停滞且由插件管理的慢速任务。优先换种，确认无可用替代资源后才直接清理。'
                    }},
                    {'component': 'VSwitch', 'props': {
                        'model': 'enable_zombie_partial_clean', 'label': '启用僵尸半成品清理'
                    }},
                    {'component': 'VRow', 'content': [
                        {'component': 'VCol', 'props': {'cols': 12, 'md': 4}, 'content': [
                            {'component': 'VTextField', 'props': {
                                'model': key, 'label': label, 'type': 'number', 'min': lo, 'max': hi,
                                'step': 1 if type(lo) is int else 0.01, 'hint': f'{lo} ～ {hi}'
                            }}
                        ]} for key, label, lo, hi in self.ZOMBIE_FIELDS
                    ]},
                    {'component': 'VDivider', 'props': {'text': '其他配置'}},
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enable_auto_redownload',
                                            'label': '启用自动重新下载',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'redownload_min_seeders',
                                            'label': '替代资源最少做种数',
                                            'placeholder': '3',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'redownload_size_tolerance',
                                            'label': '大小允许偏差（%，0为不限制）',
                                            'placeholder': '50',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 4},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'redownload_max_attempts',
                                            'label': '同一资源最多重新下载次数',
                                            'placeholder': '3',
                                            'type': 'number'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'density': 'compact',
                                            'text': '独立核验原任务与候选资源的媒体身份、季集和原盘结构。新种提交后最多等待 15 分钟，'
                                                    '取得文件清单并确认覆盖目标集数后才处理原种。身份不明或接口异常时保留原种并冷却 6 小时。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },

                    # AI 辅助识别（可选）
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {'text': 'AI辅助识别（可选）'}
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {'model': 'ai_enabled', 'label': '启用AI辅助识别'}
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {'model': 'ai_model', 'label': '模型（留空用系统设置）'}
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {'model': 'ai_base_url', 'label': 'API地址（留空用系统设置）'}
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'md': 3},
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {'model': 'ai_api_key', 'label': 'API Key（留空用系统设置）', 'type': 'password'}
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12},
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'density': 'compact',
                                            'text': '仅在 MoviePilot 和 TMDB 都识别不出种子时调用：AI 根据种子名推测片名、年份、类型，再交给 TMDB 核对，'
                                                    '核对成功才采用（避免误删识别不到的种子、帮助重新下载时找到正确资源）。AI 不参与任何删除/暂停决定。'
                                                    '默认使用 MoviePilot 系统的 AI 设置；每轮最多调用10次，结果按种子名缓存7天。'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    


                    
                    # 搜索站点配置组
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VDivider',
                                        'props': {
                                            'text': '搜索站点配置'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'multiple': True,
                                            'chips': True,
                                            'clearable': True,
                                            'model': 'search_sites',
                                            'label': '重新下载时用于搜索的站点',
                                            'items': [{"title": site.name, "value": site.id}
                                                      for site in SiteOper().list_order_by_pri()]
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    
                    {
                        'component': 'VRow',
                        'content': [
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 6},
                             'content': [{'component': 'VSwitch' if key == 'enable_spool_guard' else 'VTextField',
                                          'props': {'model': key, 'label': label}}]}
                            for key, label in (
                                ('enable_spool_guard', '启用上传背压及逐文件强回执'),
                                ('spool_status_file', '上传水位采样文件'),
                                ('spool_receipts_file', '上传回执文件'),
                                ('spool_account_id', '目标账户 ID（整理记录未提供时使用）'),
                                ('spool_stop_ratio', '冻结水位比例（最高 0.88）'),
                                ('spool_max_write_mbps', '最大写入速度（MiB/s）'),
                                ('spool_schedule_seconds', '调度周期（秒）'),
                            )
                        ]
                    },
                    # 功能说明
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': '📊 综合评分算法：评分 = 下载速度(MB/s) × 速度权重 + 做种数 × 做种数权重'
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ], {
            "enabled": False,
            "notify": True,
            "onlyonce": False,
            "cron": "0 */6 * * *",
            "downloaders": [],
            "search_sites": [],
            "enable_zero_seed_clean": True,
            "enable_priority_boost": True,
            "enable_timeout_clean": True,
            "enable_unrecognized_clean": False,
            "enable_auto_redownload": True,
            "zero_seed_threshold": 0,
            "timeout_hours": 24,
            "max_download_slots": 5,
            "max_zero_seed_process": 50,
            "max_timeout_process": 50,
            "max_unrecognized_process": 50,
            "max_priority_process": 100,
            # 综合评分配置
            "enable_score_priority": True,
            "speed_weight": 1.0,
            "seeder_weight": 0.5,
            "min_score_threshold": 1.0,
            "new_first_hours": 24,
            "fresh_fast_track": False,
            # 磁盘空间和I/O监控配置
            "enable_disk_monitor": False,
            "disk_space_threshold": 10,
            "io_cache_threshold": 70,
            "io_queue_threshold": 8000,
            "speed_limit_mbps": 1,
            "monitor_duration": 30,
            "monitor_interval": 3,
            # 下载阈值控制配置
            "enable_download_threshold": False,
            **self.SPOOL_DEFAULTS,
            **self.ZOMBIE_DEFAULTS,
            "min_disk_space_threshold": 50,
            # 过滤设置
            "exclude_keywords": "",
            "exclude_categories": "",
            "exclude_labels": "",
            # 做种数据复核与重新下载
            "seed_check_grace_minutes": 30,
            "probe_wait_seconds": 30,
            "redownload_min_seeders": 3,
            "redownload_size_tolerance": 50,
            "redownload_max_attempts": 3,
            # AI 辅助识别
            "ai_enabled": False,
            # 通知设置
            "notify_types": ['summary', 'threshold', 'limit', 'error', 'oversize', 'identity'],
            "notify_prefix": "QB优化Plus",
            "notify_name_length": 40,
            "notify_max_items": 10,
            "notify_compact": True,
            "notify_summary_title": "",
            "notify_summary_body": "",
            # 清理已整理移走的种子
            "enable_moved_clean": True,
            "moved_clean_delay_minutes": 30,
            "enable_diskless_shell_clean": False,
            "diskless_shell_clean_cross_version": False,
            # 错误种子处理
            "enable_error_handle": True,
            "error_timeout_hours": 24,
            "ai_model": "",
            "ai_base_url": "",
            "ai_api_key": "",
        }

    def get_page(self) -> List[dict]:
        pass

    def stop_service(self):
        """
        退出插件
        """
        logger.info("【QB种子优化】开始停止服务...")
        try:
            if self._scheduler:
                logger.info("【QB种子优化】移除所有调度任务")
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    logger.info("【QB种子优化】停止调度器")
                    self._event.set()
                    self._scheduler.shutdown()
                    self._event.clear()
                self._scheduler = None
                logger.info("【QB种子优化】调度器已停止")
            else:
                logger.info("【QB种子优化】没有运行中的调度器")
        except Exception as e:
            logger.error(f"【QB种子优化】退出插件失败：{str(e)}")
            import traceback
            logger.error(f"【QB种子优化】退出异常详情: {traceback.format_exc()}")
        logger.info("【QB种子优化】服务停止完成")
