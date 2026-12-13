import errno
import fnmatch
import json
import math
import os
import re
import stat as stat_module
import subprocess
import threading
import time
from collections import UserList
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pytz
from fastapi import Depends
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

try:
    from typing_extensions import Annotated
except ImportError:
    from typing import Annotated

from app.core.config import settings
from app.core.event import Event, eventmanager
from app.core.security import verify_apikey
from app.helper.downloader import DownloaderHelper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import NotificationType
from app.schemas.types import EventType


lock = threading.Lock()
_scan_context = ContextVar('download_residue_scan', default=None)


class DownloadResidueCleaner(_PluginBase):
    plugin_name = "下载残留目录清理"
    plugin_desc = "清理下载目录中转移后留下的空目录、字幕、NFO、截图、过期临时文件等残留目录。"
    plugin_icon = "refresh2.png"
    plugin_color = "#607D8B"
    plugin_version = "1.2.3"
    plugin_author = "leGO9"
    author_url = "https://github.com/leG09"
    plugin_config_prefix = "downloadresiduecleaner"
    plugin_order = 30
    auth_level = 1
    MAX_VANISHED_PER_SCAN = 5

    # 媒体文件后缀：目录中出现任意一个即视为有效下载，整个目录跳过
    MEDIA_SUFFIXES = {
        ".mkv",
        ".mp4",
        ".avi",
        ".ts",
        ".m2ts",
        ".m2v",
        ".iso",
        ".mov",
        ".wmv",
        ".flv",
        ".webm",
        ".m4v",
        ".mpg",
        ".mpeg",
        ".vob",
        ".rmvb",
        ".rm",
        ".asf",
        ".divx",
        ".ogm",
        ".ogv",
        ".3gp",
        ".3g2",
        ".tp",
        ".trp",
        ".rec",
        ".wtv",
        ".dvr-ms",
        ".mxf",
        ".f4v",
        ".mpe",
        ".m1v",
        ".bdmv",
        ".mpls",
    }

    # 附属残留文件后缀：转移后常被遗留的说明/校验/图片/文本类文件
    RESIDUE_SUFFIXES = {
        ".sfv",
        ".srr",
        ".srs",
        ".nfo",
        ".md5",
        ".sha1",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".bmp",
        ".tiff",
        ".txt",
        ".text",
        ".log",
        ".url",
        ".htm",
        ".html",
        ".pdf",
        ".diz",
        ".rtf",
        ".csv",
        ".json",
        ".xml",
        ".yaml",
        ".yml",
        ".ini",
        ".cfg",
        ".torrent",
        ".sample",
    }

    # 字幕文件后缀：媒体文件已转移、仅剩字幕时视为残留
    SUBTITLE_SUFFIXES = {
        ".srt",
        ".ass",
        ".ssa",
        ".sub",
        ".idx",
        ".sup",
        ".vtt",
        ".smi",
        ".sami",
        ".mks",
        ".usf",
        ".ssf",
        ".psb",
        ".aqt",
        ".jss",
        ".rt",
        ".stl",
        ".dks",
        ".pjs",
        ".subtitles",
    }

    # 下载器/传输工具的临时文件后缀：超过「临时文件年龄」仍未完成即视为残留
    TEMP_SUFFIXES = {
        ".tmp",
        ".temp",
        ".part",
        ".partial",
        ".crdownload",
        ".download",
        ".downloading",
        ".mtp",
        ".bcv",
        ".opdownload",
    }

    # 活跃下载标记：命中即认为目录仍在下载，无条件跳过
    ACTIVE_SUFFIXES = {
        ".!qb",
        ".!ut",
        ".aria2",
        ".td",
        ".xltd",
        ".bc!",
        ".mtd",
        ".!qbit",
        ".part.met",
    }

    # 默认忽略的目录名（glob 模式），避免误删回收站等系统目录
    DEFAULT_IGNORE_PATTERNS = [
        ".recycle*",
        "@recycle",
        "@eadir",
        "#recycle",
        "lost+found",
        ".snapshots",
        ".trash*",
        ".qbittorrent*",
        ".temporary*",
        ".zfile*",
        ".drc-quarantine*",
    ]

    _enabled = False
    _onlyonce = False
    _dry_run = True
    _notify = True
    _clean_empty = True
    _clean_residue = True
    _clean_subtitle = True
    _clean_temp = True
    _download_root = "/media/downloads"
    _min_age_minutes = 30
    _temp_age_minutes = 1440
    _clean_orphan_qb = False
    _orphan_qb_age_minutes = 1440
    _quarantine_hours = 24
    _spool_receipts_file = ""
    _cron = "17 * * * *"
    _extra_suffixes: List[str] = []
    _ignore_patterns: List[str] = []
    _scheduler = None

    def init_plugin(self, config: dict = None):
        self.stop_service()
        config = config or {}

        self._enabled = bool(config.get("enabled", False))
        self._onlyonce = bool(config.get("onlyonce", False))
        self._dry_run = bool(config.get("dry_run", True))
        self._notify = bool(config.get("notify", True))
        self._clean_empty = bool(config.get("clean_empty", True))
        self._clean_residue = bool(config.get("clean_residue", True))
        self._clean_subtitle = bool(config.get("clean_subtitle", True))
        self._clean_temp = bool(config.get("clean_temp", True))
        self._download_root = str(config.get("download_root") or "/media/downloads").strip()
        self._min_age_minutes = self._to_int(config.get("min_age_minutes"), 30)
        self._temp_age_minutes = self._to_int(config.get("temp_age_minutes"), 1440)
        self._clean_orphan_qb = bool(config.get("clean_orphan_qb", False))
        self._orphan_qb_age_minutes = max(1440, self._to_int(config.get("orphan_qb_age_minutes"), 1440))
        self._quarantine_hours = max(24, self._to_int(config.get("quarantine_hours"), 24))
        self._spool_receipts_file = str(config.get("spool_receipts_file") or "").strip()
        self._cron = str(config.get("cron") or "17 * * * *").strip()
        self._extra_suffixes = self._split_list(config.get("extra_suffixes"))
        self._ignore_patterns = self._split_list(config.get("ignore_patterns")) or list(self.DEFAULT_IGNORE_PATTERNS)
        if ".drc-quarantine*" not in self._ignore_patterns:
            self._ignore_patterns.append(".drc-quarantine*")

        if self._min_age_minutes < 0:
            self._min_age_minutes = 30
        if self._temp_age_minutes < 0:
            self._temp_age_minutes = 1440
        if not self._cron:
            self._cron = "17 * * * *"

        logger.info(
            f"下载残留目录清理初始化：enabled={self._enabled}, dry_run={self._dry_run}, "
            f"root={self._download_root}, min_age_minutes={self._min_age_minutes}, "
            f"temp_age_minutes={self._temp_age_minutes}, "
            f"clean=[empty={self._clean_empty}, residue={self._clean_residue}, "
            f"subtitle={self._clean_subtitle}, temp={self._clean_temp}], cron={self._cron}"
        )

        if self._onlyonce:
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)
            self._scheduler.add_job(
                func=self.clean,
                trigger="date",
                run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3),
                name="下载残留目录清理",
            )
            if self._scheduler.get_jobs():
                self._scheduler.start()

            self._onlyonce = False
            self.__update_config()

    @staticmethod
    def _to_int(value: Any, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _split_list(value: Any) -> List[str]:
        """把逗号/空格/换行分隔的字符串拆成小写去重列表"""
        if not value:
            return []
        if isinstance(value, (list, tuple, set)):
            items = [str(item) for item in value]
        else:
            items = re.split(r"[,\s;]+", str(value))
        result = []
        for item in items:
            item = item.strip().lower()
            if item and item not in result:
                result.append(item)
        return result

    def __update_config(self):
        self.update_config({
            "enabled": self._enabled,
            "onlyonce": self._onlyonce,
            "dry_run": self._dry_run,
            "notify": self._notify,
            "clean_empty": self._clean_empty,
            "clean_residue": self._clean_residue,
            "clean_subtitle": self._clean_subtitle,
            "clean_temp": self._clean_temp,
            "download_root": self._download_root,
            "min_age_minutes": self._min_age_minutes,
            "temp_age_minutes": self._temp_age_minutes,
            "clean_orphan_qb": self._clean_orphan_qb,
            "orphan_qb_age_minutes": self._orphan_qb_age_minutes,
            "quarantine_hours": self._quarantine_hours,
            "spool_receipts_file": self._spool_receipts_file,
            "cron": self._cron,
            "extra_suffixes": ",".join(self._extra_suffixes),
            "ignore_patterns": ",".join(self._ignore_patterns),
        })

    def get_state(self) -> bool:
        return bool(self._enabled and self._download_root and self._cron)

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [
            {
                "cmd": "/clean_download_residue",
                "event": EventType.PluginAction,
                "desc": "清理下载残留目录",
                "category": "清理",
                "data": {"action": "clean_download_residue"},
            },
            {
                "cmd": "/preview_download_residue",
                "event": EventType.PluginAction,
                "desc": "预览下载残留目录",
                "category": "清理",
                "data": {"action": "preview_download_residue"},
            },
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/clean",
                "endpoint": self.api_clean,
                "methods": ["POST"],
                "summary": "清理下载残留目录",
            },
            {
                "path": "/preview",
                "endpoint": self.api_preview,
                "methods": ["POST"],
                "summary": "预览下载残留目录",
            },
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        if not self.get_state():
            return []
        try:
            return [{
                "id": "DownloadResidueCleaner",
                "name": "下载残留目录清理服务",
                "trigger": CronTrigger.from_crontab(self._cron),
                "func": self.clean,
                "kwargs": {},
            }]
        except Exception as e:
            logger.error(f"下载残留目录清理创建定时任务失败：{e}")
            return []

    @eventmanager.register(EventType.PluginAction)
    def handle_plugin_action(self, event: Event):
        if not event or not event.event_data:
            return
        action = event.event_data.get("action")
        if action not in {"clean_download_residue", "preview_download_residue"}:
            return

        dry_run = True if action == "preview_download_residue" else None
        result = self.clean(dry_run=dry_run)

        text = self._format_result(result)
        self.post_message(
            channel=event.event_data.get("channel"),
            title="下载残留目录清理完成",
            text=text,
            mtype=NotificationType.Plugin,
        )

    def api_clean(self, request_data: Dict[str, Any], apikey: Annotated[str, Depends(verify_apikey)]) -> Dict[str, Any]:
        return {"success": True, "result": self.clean()}

    def api_preview(self, request_data: Dict[str, Any], apikey: Annotated[str, Depends(verify_apikey)]) -> Dict[str, Any]:
        return {"success": True, "result": self.clean(dry_run=True)}

    def get_form(self) -> tuple:
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "enabled", "label": "启用插件", "color": "primary"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "dry_run", "label": "预览模式", "color": "warning"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "onlyonce", "label": "立即运行一次", "color": "success"},
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "download_root",
                                        "label": "下载目录",
                                        "placeholder": "/media/downloads",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "min_age_minutes",
                                        "label": "最小目录年龄(分钟)",
                                        "type": "number",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "cron",
                                        "label": "Cron 表达式",
                                        "placeholder": "17 * * * *",
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "clean_empty", "label": "清理空目录", "color": "primary"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "clean_residue", "label": "清理附属残留", "color": "primary"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "clean_subtitle", "label": "清理残留字幕", "color": "primary"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "clean_temp", "label": "清理过期临时文件", "color": "primary"},
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "temp_age_minutes",
                                        "label": "临时文件年龄(分钟)",
                                        "type": "number",
                                        "hint": "超过该时长未变化的 .tmp/.part 才清理，默认 1440（24小时）",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 9},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "notify", "label": "发送通知", "color": "primary"},
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "extra_suffixes",
                                        "label": "附加残留后缀",
                                        "placeholder": ".ass,.ssa",
                                        "hint": "额外按残留处理的文件后缀，逗号分隔",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "ignore_patterns",
                                        "label": "忽略目录名",
                                        "placeholder": ".recycle*,@eaDir,lost+found",
                                        "hint": "跳过任意层级匹配的目录名（glob），留空使用内置默认值",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 6},
                             "content": [{"component": component, "props": {"model": key, "label": label}}]}
                            for component, key, label in (
                                ("VSwitch", "clean_orphan_qb", "回收已二次确认的孤儿 .!qB 文件"),
                                ("VTextField", "orphan_qb_age_minutes", "孤儿文件最小年龄（至少 1440 分钟）"),
                                ("VTextField", "quarantine_hours", "隔离观察时间（至少 24 小时）"),
                                ("VTextField", "spool_receipts_file", "字幕上传回执 JSON 路径（可选）"),
                            )
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "text": (
                                "递归清理各层级空目录，即使同一分类目录内还有视频或下载任务，也能清理独立的空子目录。"
                                "空目录只使用 rmdir 删除，并按清理前的修改时间判断年龄，跳过隐藏、忽略、符号链接、挂载及在役下载目录。"
                                "附属残留按顶层目录整体检查，先移入 .drc-quarantine，观察期满后重新核验再清算。"
                                "字幕须逐个确认整理成功。默认保留 .!qB，启用回收时需两轮完整扫描间隔至少 60 分钟。"
                                "跳过在役种子、重建租约、媒体文件、压缩分卷、.!ut/.aria2 等下载中标记、"
                                "含未超时的 .tmp/.part 临时文件、含无法识别的文件、含符号链接或以 . 开头的隐藏目录。"
                                "可清理的残留类型：空目录（含只剩空子目录）、附属残留（nfo/sfv/图片/txt 等）、"
                                "残留字幕（srt/ass/sub/idx/sup 等）、过期临时文件。"
                            ),
                        },
                    },
                ],
            }
        ], {
            "enabled": False,
            "onlyonce": False,
            "dry_run": True,
            "notify": True,
            "clean_empty": True,
            "clean_residue": True,
            "clean_subtitle": True,
            "clean_temp": True,
            "download_root": "/media/downloads",
            "min_age_minutes": 30,
            "temp_age_minutes": 1440,
            "clean_orphan_qb": False,
            "orphan_qb_age_minutes": 1440,
            "quarantine_hours": 24,
            "spool_receipts_file": "",
            "cron": "17 * * * *",
            "extra_suffixes": "",
            "ignore_patterns": ",".join(self.DEFAULT_IGNORE_PATTERNS),
        }

    def get_page(self) -> List[dict]:
        return []

    def clean(self, dry_run: Optional[bool] = None) -> Dict[str, Any]:
        with lock:
            return self.__clean(self._dry_run if dry_run is None else bool(dry_run))

    @staticmethod
    def _field(item, key, default=None):
        return item.get(key, default) if isinstance(item, Mapping) else getattr(item, key, default)

    @staticmethod
    def _alias(name):
        return re.sub(r'\.!qb$', '', name, flags=re.I)

    @staticmethod
    def _is_not_found_error(exc):
        return (type(exc).__name__ == 'NotFound404Error' or getattr(exc, 'http_status_code', None) == 404
                or getattr(exc, 'status_code', None) == 404)

    @staticmethod
    def _is_sequence_list(value):
        # 按实际类型判断，避免仅伪装 __class__ 的代理对象被当成空列表。
        return issubclass(type(value), (list, UserList))

    @classmethod
    def _protected_downloads(cls, root: Path, now: float) -> Tuple[Set[str], bool]:
        stage, stats = _scan_context.get() or ('scan', _scan_stats())
        return _ProtectionScan(cls, root, stage, stats).run(now)

    def _snapshot(self, root, now, stage, result):
        # 保留两参数入口，复核阶段和统计仅在本次调用中可见。
        token = _scan_context.set((stage, result['scan_stats']))
        try:
            protected, complete = self._protected_downloads(root, now)
            if not complete:
                result['complete'] = False
            return protected, complete
        finally:
            _scan_context.reset(token)

    @staticmethod
    def _timestamp(value):
        if isinstance(value, datetime):
            return value.timestamp()
        try:
            stamp = float(value)
            return stamp / 1000 if stamp > 1e11 else stamp
        except (TypeError, ValueError):
            return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()

    def _subtitle_confirmed(self, source, size):
        try:
            from app.db import ScopedSession
            from app.db.models.transferhistory import TransferHistory
            from app.db.transferhistory_oper import TransferHistoryOper
            oper = TransferHistoryOper()
            paths = {str(source), self._alias(str(source))}
            with ScopedSession() as session:
                rows = session.query(TransferHistory).filter(TransferHistory.src.in_(paths)).all()
            for path in paths:
                rows.extend(oper.list_success_by_src(src=path, recursive=False) or [])
                row = oper.get_by_src(path)
                if row:
                    rows.append(row)
            rows = [row for row in rows if self._field(row, 'src') in paths]
            if not rows or any(self._field(row, 'status') not in (True, 1) for row in rows):
                return False
            latest = max(rows, key=lambda row: (self._timestamp(self._field(row, 'date') or self._field(row, 'ts')),
                                                int(self._field(row, 'id', 0) or 0)))
            src = self._field(latest, 'src_fileitem') or {}
            if isinstance(src, str):
                src = json.loads(src)
            expected = self._field(src, 'size') or self._field(latest, 'size') or self._field(latest, 'total_size')
            if expected is not None and int(expected) != size:
                return False
            if not self._spool_receipts_file:
                return True
            def _norm_target(val):
                text = str(val or '').replace('\\', '/').strip()
                while '//' in text:
                    text = text.replace('//', '/')
                if text.startswith('/mnt/media/'):
                    text = text[len('/mnt/media/'):]
                return text.lstrip('/')
            rpath = Path(self._spool_receipts_file)
            rstat = rpath.stat()
            rkey = (rstat.st_ino, rstat.st_mtime_ns, rstat.st_size)
            cache = getattr(self, '_receipts_cache', None)
            if not cache or cache[0] != rkey:
                loaded = json.loads(rpath.read_text(encoding='utf-8'))
                raw_receipts = loaded['receipts']
                records = raw_receipts.values() if isinstance(raw_receipts, dict) else raw_receipts
                index: Dict[Tuple[str, str], list] = {}
                for row in records:
                    if not isinstance(row, Mapping):
                        continue
                    acct = str(row['account_id'])
                    tpath = row['target_path']
                    index.setdefault((acct, _norm_target(tpath)), []).append(row)
                self._receipts_cache = (rkey, loaded, index)
            _, data, index = self._receipts_cache
            sample = self._timestamp(data.get('sampled_at') or data.get('generated_at'))
            if not 0 <= time.time() - sample <= 90 or data.get('complete') is not True:
                return False
            dest = self._field(latest, 'dest_fileitem') or {}
            if isinstance(dest, str):
                dest = json.loads(dest)
            account = self._field(latest, 'account_id') or self._field(dest, 'account_id') or data.get('account_id')
            target = self._field(latest, 'target_path') or self._field(dest, 'path') or self._field(latest, 'dest')
            norm_target = _norm_target(target)
            matches = index.get((str(account), norm_target), [])
            if not account or not target or not matches or any(row.get('task_status') in ('WAITING', 'RUNNING') for row in matches):
                return False
            receipt = max(matches, key=lambda row: self._timestamp(row.get('updated_at') or row['uploaded_at']))
            return (receipt['status'] == 'DONE' and receipt['phase'] == 'COMPLETED' and receipt['task_status'] == 'SUCCEEDED'
                    and receipt['bytes_uploaded'] == receipt['size'] == size > 0
                    and self._timestamp(self._field(latest, 'date') or self._field(latest, 'ts')) - 60
                    <= self._timestamp(receipt['uploaded_at']) <= sample + 5)
        except Exception as error:
            logger.warning(f'字幕整理证据不可用，保留 {source}: {error}')
            return False

    def _subtitles_safe(self, original, directory, files):
        return all(self._subtitle_confirmed(original / path.relative_to(directory), size)
                   for path, size, _ in files if self.__suffix_of(self._alias(path.name)) in self.SUBTITLE_SUFFIXES)

    @staticmethod
    def _open_handles(directory, fingerprint):
        try:
            if Path('/proc/self/fd').is_dir():
                objects = {(item[1], item[2]) for item in fingerprint}
                for process in Path('/proc').iterdir():
                    if not process.name.isdigit():
                        continue
                    try:
                        for handle in (process / 'fd').iterdir():
                            try:
                                info = handle.stat()
                            except FileNotFoundError:
                                continue
                            if (info.st_dev, info.st_ino) in objects:
                                return True
                    except FileNotFoundError:
                        continue
                return False
            result = subprocess.run(['lsof', '-nP', '-Fn'], capture_output=True, timeout=20, text=True)
            if result.returncode or result.stderr or not result.stdout:
                return True
            return any(line == f'n{directory}' or line.startswith(f'n{directory}/')
                       for line in result.stdout.splitlines())
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return True

    @staticmethod
    def _quarantine_root(root, create=False):
        folder = root / '.drc-quarantine'
        if create:
            folder.mkdir(mode=0o700, exist_ok=True)
        if not os.path.lexists(folder):
            return None
        info = folder.lstat()
        if (not stat_module.S_ISDIR(info.st_mode) or info.st_dev != root.stat().st_dev
                or folder.is_mount() or info.st_mode & 0o022):
            raise OSError('隔离目录权限、类型或设备异常')
        return folder

    @classmethod
    def _protected(cls, path, names):
        return path.name in names or cls._alias(path.name) in names

    def _quarantine(self, root, child, fingerprint, kind, now, result):
        folder = self._quarantine_root(root, create=True)
        target = folder / f'{int(now * 1000000)}_{child.name}'
        manifest = folder / (target.name + '.manifest.json')
        protected, complete = self._snapshot(root, time.time(), 'quarantine', result)
        if not complete or self._protected(child, protected) or os.path.lexists(target):
            return False
        files, _, current = self.__walk(child)
        if (not current or current != fingerprint or not self._subtitles_safe(child, child, files)
                or child.lstat().st_dev != folder.lstat().st_dev or self._open_handles(child, current)):
            return False
        with manifest.open('x', encoding='utf-8') as stream:
            json.dump({'source': child.name, 'target': target.name, 'ts': now, 'kind': kind,
                       'fingerprint': current}, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.lexists(target) or self.__walk(child)[2] != current:
            return False
        os.rename(child, target)
        if self.__walk(target)[2] != current:
            logger.warning(f'隔离时文件变动，保留待复核 {target}')
            return False
        return True

    @staticmethod
    def _purge_files(directory, fingerprint):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        def remove_tree(parent, name, relative):
            expected = records[relative]
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns] != expected:
                raise OSError('清单指纹变化')
            if stat_module.S_ISREG(info.st_mode):
                os.unlink(name, dir_fd=parent)
                return
            if not stat_module.S_ISDIR(info.st_mode):
                raise OSError('清单外文件类型')
            handle = os.open(name, flags, dir_fd=parent)
            try:
                actual = os.fstat(handle)
                if (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino):
                    raise OSError('清算目录已替换')
                for child in os.listdir(handle):
                    child_path = str(Path(relative) / child)
                    if child_path not in records:
                        raise OSError('清算目录新增文件')
                    remove_tree(handle, child, child_path)
            finally:
                os.close(handle)
            if os.stat(name, dir_fd=parent, follow_symlinks=False).st_ino != info.st_ino:
                raise OSError('清算目录身份变化')
            os.rmdir(name, dir_fd=parent)
        records = {item[0]: item[1:] for item in fingerprint}
        parent = os.open(directory.parent, flags)
        try:
            remove_tree(parent, directory.name, '.')
        finally:
            os.close(parent)

    def _settle_quarantine(self, root, now, dry_run, result):
        folder = self._quarantine_root(root)
        if not folder:
            return
        for manifest in folder.glob('*.manifest.json'):
            try:
                if manifest.is_symlink() or not manifest.is_file():
                    continue
                data = json.loads(manifest.read_text(encoding='utf-8'))
                name, target = data['source'], data['target']
                if (not name or name.startswith('.') or Path(name).name != name or self.__is_ignored(name)
                        or target != f"{int(data['ts'] * 1000000)}_{name}"
                        or manifest.name != target + '.manifest.json' or not 0 < data['ts'] <= now - self._quarantine_hours * 3600):
                    continue
                original = root / name
                directory = folder / target
                protected, complete = self._snapshot(root, time.time(), 'settle', result)
                if (not complete or self._protected(original, protected) or os.path.lexists(original)
                        or os.path.lexists(root / self._alias(name)) or os.path.lexists(root / (name + '.!qB'))):
                    result['skipped_protected'] += 1
                    continue
                files, _, fingerprint = self.__walk(directory)
                if (not fingerprint or fingerprint != data['fingerprint'] or not files
                        or self._open_handles(directory, fingerprint)):
                    result['skipped_protected'] += 1
                    continue
                categories, blocked = self.__categorize(files, now, self._temp_age_minutes * 60)
                kind, enabled = self.__resolve_kind(categories, files)
                if blocked or not enabled or not self._subtitles_safe(original, directory, files):
                    result['skipped_protected'] += 1
                    continue
                protected, complete = self._snapshot(root, time.time(), 'purge', result)
                if (not complete or self._protected(original, protected) or os.path.lexists(original)
                        or os.path.lexists(root / self._alias(name)) or os.path.lexists(root / (name + '.!qB'))
                        or self.__walk(directory)[2] != fingerprint or self._open_handles(directory, fingerprint)
                        or not self._subtitles_safe(original, directory, files)):
                    result['skipped_protected'] += 1
                    continue
                size = sum(size for _, size, _ in files)
                if dry_run:
                    result['would_purge'] += 1
                    result['would_purge_items'].append({
                        'path': str(original), 'kind': kind, 'files': len(files), 'bytes': size,
                    })
                    continue
                self._purge_files(directory, fingerprint)
                manifest.unlink()
                result['freed_bytes'] += size
                result['purged'] += 1
                logger.info(f'隔离观察结束，已清算 {original}')
            except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
                result['failed'] += 1
                result['errors'].append(f'清算失败 {manifest.name}: {error}')

    def __clean(self, dry_run: bool) -> Dict[str, Any]:
        root = Path(self._download_root).resolve()
        result = {
            "root": str(root),
            "dry_run": dry_run,
            "complete": True,
            "scan_stats": _scan_stats(),
            "would_purge_items": [],
            "scanned": 0,
            "empty_scanned": 0,
            "empty_removed": 0,
            "empty_would_remove": 0,
            "removed": 0,
            "would_remove": 0,
            "skipped_young": 0,
            "skipped_ignored": 0,
            "skipped_disabled": 0,
            "skipped_protected": 0,
            "quarantined": 0,
            "purged": 0,
            "would_purge": 0,
            "failed": 0,
            "freed_bytes": 0,
            "kinds": {},
            "items": [],
            "errors": [],
        }

        if not root.is_dir():
            result['complete'] = False
            msg = f"下载目录不存在或不是目录：{root}"
            logger.warning(msg)
            result["errors"].append(msg)
            return result

        now = time.time()
        try:
            self._settle_quarantine(root, now, dry_run, result)
        except OSError as error:
            result['complete'] = False
            result['errors'].append(f'隔离目录不可用: {error}')
            result['failed'] += 1
            return result
        protected, complete = self._snapshot(root, time.time(), 'scan', result)
        previous = self.get_data('orphan_qb_seen') or {}
        seen = {}
        min_age_seconds = self._min_age_minutes * 60
        temp_age_seconds = self._temp_age_minutes * 60

        try:
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError as e:
            result['complete'] = False
            msg = f"读取下载目录失败：{root} - {e}"
            logger.error(msg)
            result["errors"].append(msg)
            return result

        for child in children:
            result["scanned"] += 1

            try:
                if child.is_symlink() or not child.is_dir():
                    continue
            except OSError:
                continue

            # 隐藏目录、在役保护与忽略名单
            if self._protected(child, protected) or child.name.startswith(".") or self.__is_ignored(child.name):
                result["skipped_ignored"] += 1
                continue

            if child.is_mount():
                result["skipped_ignored"] += 1
                continue

            files, latest_mtime, fingerprint = self.__walk(child)
            if not fingerprint:
                logger.debug(f"跳过无法安全判定的目录：{child}")
                continue

            # 空目录由独立流程处理，避免预览重复计数或绕过空目录年龄限制。
            if not files:
                continue

            if not complete:
                result['skipped_protected'] += 1
                continue

            try:
                dir_mtime = child.lstat().st_mtime
            except OSError:
                continue
            # 以目录自身与内部所有条目的最近变动时间判断年龄，避免误删正在写入的目录
            if max(dir_mtime, latest_mtime) > now - min_age_seconds:
                result["skipped_young"] += 1
                continue

            categories, blocked = self.__categorize(files, now, temp_age_seconds)
            if blocked:
                continue

            if not self._subtitles_safe(child, child, files):
                result['skipped_protected'] += 1
                continue

            if 'orphan' in categories:
                minimum = max(self._temp_age_minutes, self._orphan_qb_age_minutes, 1440) * 60
                if now - max(dir_mtime, latest_mtime) < minimum:
                    result['skipped_young'] += 1
                    continue
                observation = previous.get(str(child), {})
                if observation.get('fingerprint') != fingerprint:
                    observation = {'ts': now, 'fingerprint': fingerprint}
                seen[str(child)] = observation
                if now - observation['ts'] < 3600:
                    result['skipped_protected'] += 1
                    continue

            kind, enabled = self.__resolve_kind(categories, files)
            if not enabled:
                result["skipped_disabled"] += 1
                logger.debug(f"跳过未启用清理类型的目录 [{kind}]：{child}")
                continue

            size = sum(item[1] for item in files)
            item = {"path": str(child), "kind": kind, "files": len(files), "bytes": size}
            result["kinds"][kind] = result["kinds"].get(kind, 0) + 1

            if dry_run:
                result["would_remove"] += 1
                result["freed_bytes"] += size
                result["items"].append(item)
                logger.info(f"预览清理 [{kind}] {len(files)} 个文件 {self._human_size(size)}：{child}")
                continue

            try:
                if not self._quarantine(root, child, fingerprint, kind, now, result):
                    result['skipped_protected'] += 1
                    result['kinds'][kind] -= 1
                    continue
            except Exception as e:
                result["failed"] += 1
                result["kinds"][kind] -= 1
                item["error"] = str(e)
                result["errors"].append(f"{child}: {e}")
                logger.error(f"清理 [{kind}] 失败：{child} - {e}")
            else:
                seen.pop(str(child), None)
                result["quarantined"] += 1
                result["items"].append(item)
                logger.info(f"已隔离 [{kind}] {len(files)} 个文件 {self._human_size(size)}：{child}")

        if not dry_run:
            self.save_data('orphan_qb_seen', seen)
        if self._clean_empty:
            self.__clean_empty_tree(root, now - min_age_seconds, dry_run, result, protected)

        summary = self._format_result(result)
        logger.info(summary)
        if self._notify and any(result[key] for key in ('removed', 'would_remove', 'failed', 'purged', 'quarantined')):
            self.post_message(
                mtype=NotificationType.Plugin,
                title="下载残留目录清理",
                text=summary,
            )
        return result

    def __clean_empty_tree(self, root: Path, cutoff: float, dry_run: bool,
                           result: Dict[str, Any], protected: Set[str]):
        """先快照、再自底向上清理；预览模拟子目录删除，父目录年龄不受本轮删除影响。"""
        records = []
        stack = [root]
        root_device = root.stat().st_dev
        residue_paths = {Path(item["path"]) for item in result["items"] if item["kind"] != "empty"}
        while stack:
            current = stack.pop()
            try:
                if current != root and not self.__safe_directory(root, current, protected):
                    continue
                before = current.lstat()
                if not stat_module.S_ISDIR(before.st_mode) or before.st_dev != root_device:
                    continue
                with os.scandir(current) as entries:
                    children = list(entries)
                records.append((current, before, [Path(entry.path) for entry in children]))
                for entry in children:
                    path = Path(entry.path)
                    if (path in residue_paths or entry.name.startswith(".") or self.__is_ignored(entry.name)
                            or (current == root and entry.name in protected)
                            or not entry.is_dir(follow_symlinks=False) or path.is_mount()):
                        continue
                    stack.append(path)
            except OSError as e:
                result["failed"] += 1
                result["errors"].append(f"扫描空目录失败 {current}: {e}")

        removed = set()
        for path, before, children in reversed(records):
            if path == root:
                continue
            result["empty_scanned"] += 1
            if any(child not in removed for child in children):
                continue
            if before.st_mtime > cutoff:
                result["skipped_young"] += 1
                continue
            try:
                # 删除前再次确认身份和父路径，避免扫描期间目录被替换。
                if not self.__safe_directory(root, path, protected):
                    continue
                current = path.lstat()
                if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
                    continue
                if not children and current.st_mtime > cutoff:
                    continue
                if not dry_run:
                    # rmdir 原子检查是否为空；新文件出现时保留整个目录。
                    path.rmdir()
            except FileNotFoundError:
                continue
            except OSError as e:
                if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    continue
                result["failed"] += 1
                result["errors"].append(f"清理空目录失败 {path}: {e}")
                continue
            removed.add(path)
            result["would_remove" if dry_run else "removed"] += 1
            result["empty_would_remove" if dry_run else "empty_removed"] += 1
            result["kinds"]["empty"] = result["kinds"].get("empty", 0) + 1
            result["items"].append({"path": str(path), "kind": "empty", "files": 0, "bytes": 0})
            logger.info(f"{'预览清理' if dry_run else '已清理'} [empty]：{path}")

    def __safe_directory(self, root: Path, path: Path, protected: Set[str]) -> bool:
        for current in (path, *path.parents):
            if current == root:
                return True
            if current.parent == root and current.name in protected:
                return False
            st = current.lstat()
            if (not stat_module.S_ISDIR(st.st_mode) or current.is_mount()
                    or current.name.startswith(".") or self.__is_ignored(current.name)):
                return False
        return False

    def __is_ignored(self, name: str) -> bool:
        lowered = name.lower()
        for pattern in self._ignore_patterns:
            if fnmatch.fnmatch(lowered, pattern):
                return True
        return False

    def __walk(self, path: Path):
        files, fingerprint = [], []
        latest = 0.0
        stack = [path]
        try:
            device = path.parent.stat().st_dev
            while stack:
                current = stack.pop()
                info = current.lstat()
                if info.st_dev != device or current.is_symlink():
                    raise OSError('跨设备或符号链接')
                fingerprint.append([str(current.relative_to(path)), info.st_dev, info.st_ino,
                                    info.st_size, info.st_mtime_ns])
                latest = max(latest, info.st_mtime)
                if stat_module.S_ISDIR(info.st_mode):
                    if (current.is_mount() or (current != path and
                            (current.name.startswith('.') or self.__is_ignored(current.name)))):
                        raise OSError('挂载或受保护目录')
                    stack.extend(current.iterdir())
                elif current != path and stat_module.S_ISREG(info.st_mode):
                    files.append((current, info.st_size, info.st_mtime))
                else:
                    raise OSError('非常规文件')
        except OSError:
            return [], 0, None
        return files, latest, sorted(fingerprint)

    def __categorize(
        self,
        files: List[Tuple[Path, int, float]],
        now: float,
        temp_age_seconds: int,
    ) -> Tuple[Set[str], bool]:
        """把文件归类，返回（可清理类别集合, 是否应整体跳过）"""
        categories: Set[str] = set()
        for path, size, mtime in files:
            name = self._alias(path.name)
            orphan = name != path.name
            if orphan:
                if not self._clean_orphan_qb or now - mtime < max(86400, self._orphan_qb_age_minutes * 60, temp_age_seconds):
                    return set(), True
                categories.add('orphan')
            suffix = self.__suffix_of(name)
            if (suffix in self.ACTIVE_SUFFIXES or self.__is_active_name(name)
                    or re.search(r'(?i)\.(?:rar|r\d{2,3}|zip|z\d{2,3}|7z|\d{3,4}|tar|gz|bz2|xz)(?:\.|$)', name)):
                return set(), True
            if suffix in self.TEMP_SUFFIXES or suffix in self._extra_suffixes:
                inner = {part.lower() for part in Path(name).suffixes[:-1]}
                if inner & (self.MEDIA_SUFFIXES | self.SUBTITLE_SUFFIXES | self.ACTIVE_SUFFIXES):
                    return set(), True
            if suffix in self.MEDIA_SUFFIXES:
                if orphan and size == 0:
                    continue
                return set(), True
            if suffix in self.TEMP_SUFFIXES:
                # 未超时的临时文件说明仍在写入，整个目录跳过
                if now - mtime < temp_age_seconds:
                    return set(), True
                categories.add("temp")
                continue
            if suffix in self.SUBTITLE_SUFFIXES:
                categories.add("subtitle")
                continue
            if orphan and suffix not in self.RESIDUE_SUFFIXES:
                return set(), True
            if self.__is_residue(suffix, name):
                categories.add("residue")
                continue
            # 存在无法识别的文件，保守跳过
            logger.debug(f"目录含无法识别的文件，跳过：{path}")
            return set(), True
        return categories, False

    @staticmethod
    def __suffix_of(name: str) -> str:
        """获取小写后缀，兼容形如 .srt 这种「只有后缀」的文件名"""
        suffix = Path(name).suffix.lower()
        if not suffix and name.startswith("."):
            suffix = name.lower()
        return suffix

    @staticmethod
    def __is_active_name(name: str) -> bool:
        lowered = name.lower()
        return lowered.endswith(".!qb") or lowered.endswith(".aria2") or lowered.endswith(".!ut")

    def __is_residue(self, suffix: str, name: str) -> bool:
        if suffix == ".rar" or re.fullmatch(r"\.r\d{2}", suffix):
            return False
        if suffix in self.RESIDUE_SUFFIXES:
            return True
        if suffix in self._extra_suffixes:
            return True
        lowered = name.lower()
        # 无后缀的常见残留说明文件
        if not suffix and lowered in {"sample", "proof", "thumbs", "covers", "subs", "subtitles", "nfo", "sfv"}:
            return True
        return False

    def __resolve_kind(self, categories: Set[str], files: List[Tuple[Path, int, float]]) -> Tuple[str, bool]:
        """根据类别集合生成可读的类型标签，并判断对应清理开关是否开启"""
        if not categories:
            return "empty", self._clean_empty

        allowed = {
            "orphan": self._clean_orphan_qb,
            "temp": self._clean_temp,
            "subtitle": self._clean_subtitle,
            "residue": self._clean_residue,
        }
        enabled = all(allowed.get(category, False) for category in categories)
        # 展示顺序：temp > subtitle > residue
        order = ["orphan", "temp", "subtitle", "residue"]
        kind = "+".join(category for category in order if category in categories)
        return kind, enabled

    @staticmethod
    def _human_size(size: int) -> str:
        value = float(size)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if value < 1024 or unit == "TB":
                return f"{value:.1f}{unit}" if unit != "B" else f"{int(value)}B"
            value /= 1024
        return f"{value:.1f}TB"

    @staticmethod
    def _format_result(result: Dict[str, Any]) -> str:
        dry_run = result.get("dry_run")
        action_key = "would_remove" if dry_run else "removed"
        lines = [
            f"目录：{result.get('root')}",
            f"模式：{'预览' if dry_run else '隔离与清算'}",
            f"扫描：{result.get('scanned', 0)}",
            f"递归检查目录：{result.get('empty_scanned', 0)}",
            f"{'预计清理空目录' if dry_run else '已清理空目录'}：{result.get('empty_would_remove' if dry_run else 'empty_removed', 0)}",
            f"预计处理目录：{result.get(action_key, 0)}" if dry_run else f"已隔离：{result.get('quarantined', 0)}",
            f"{'预计清算' if dry_run else '已清算'}：{result.get('would_purge' if dry_run else 'purged', 0)}",
            f"受保护跳过：{result.get('skipped_protected', 0)}",
            f"{'预计释放' if dry_run else '已释放'}：{DownloadResidueCleaner._human_size(result.get('freed_bytes', 0))}",
            f"跳过新目录：{result.get('skipped_young', 0)}",
            f"失败：{result.get('failed', 0)}",
        ]
        kinds = result.get("kinds") or {}
        if kinds:
            detail = "，".join(f"{kind} {count}" for kind, count in sorted(kinds.items()) if count > 0)
            if detail:
                lines.append(f"类型：{detail}")
        items = result.get("items") or []
        if items:
            lines.append("项目：")
            for item in items[:20]:
                lines.append(
                    f"- [{item.get('kind')}] {item.get('path')}"
                    f"（{item.get('files', 0)} 文件 / {DownloadResidueCleaner._human_size(item.get('bytes', 0))}）"
                )
            if len(items) > 20:
                lines.append(f"- ... 另 {len(items) - 20} 项")
        errors = result.get("errors") or []
        if errors:
            lines.append("错误：")
            for error in errors[:5]:
                lines.append(f"- {error}")
        return "\n".join(lines)

    def stop_service(self):
        if self._scheduler:
            try:
                self._scheduler.shutdown()
            except Exception as e:
                logger.warning(f"停止下载残留目录清理调度器失败：{e}")
            self._scheduler = None


def _scan_stats():
    return dict(torrents_scanned=0, metadata_backoff=0, vanished=0, added_scanned=0, changed_rescanned=0)


def _finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _valid_component(value):
    return (isinstance(value, str) and value not in ('', '.', '..')
            and '/' not in value and '\\' not in value and '\x00' not in value)


class _ProtectionScan:
    """同一保护快照的所有下载器共享租约、持久化数据和路径并集。"""

    def __init__(self, plugin, root, stage, stats):
        self.plugin = plugin
        self.root = root
        self.stage = stage
        self.stats = stats
        self.protected = set()
        self.reasons = []
        self.leased = set()
        self.pending = {}
        self.exempt = set()
        self.metadata_wait = None
        self.optimizer_available = True

    def fail(self, reason):
        # 仅记录固定原因，异常文本可能含访问令牌、路径和种子名。
        if len(self.reasons) < 5:
            self.reasons.append(reason)

    def protect(self, path):
        path = Path(path)
        if not path.is_absolute() or '..' in path.parts:
            self.fail('保护路径无效')
            return
        resolved = path.resolve()
        if resolved == self.root or resolved in self.root.parents:
            self.fail('保护路径覆盖根目录')
            return
        for candidate in (path, resolved):
            if self.root in candidate.parents:
                top = self.plugin._alias(candidate.relative_to(self.root).parts[0])
                self.protected.update((top, top + '.!qB'))

    def _read_optimizer(self, key):
        try:
            from app.db.plugindata_oper import PluginDataOper
        except ImportError:
            self.optimizer_available = False
            if key == 'metadata_wait':
                self.fail('metadata_wait 不可用')
            return {}
        try:
            data = PluginDataOper().get_data('QbOptimizerPlus', key)
            if data is None and key != 'metadata_wait':
                return {}
            if isinstance(data, Mapping):
                return data
            self.fail(f'{key} 格式异常')
        except Exception:
            self.fail(f'{key} 读取失败')
        return {}

    def paused_at(self, name, torrent_hash, added_on):
        if self.metadata_wait is None:
            self.metadata_wait = self._read_optimizer('metadata_wait')
        entries = self.metadata_wait.get(name)
        if not isinstance(entries, Mapping):
            return False
        entry = entries.get(torrent_hash)
        return (isinstance(entry, Mapping) and entry.get('paused') is True
                and _finite_number(entry.get('added_on')) and entry['added_on'] == added_on)

    def _protect_pending_path(self, path):
        if (not path.is_relative_to(self.root) or '..' in path.parts
                or not path.resolve().is_relative_to(self.root)):
            raise ValueError
        if path != self.root:
            self.protect(path)

    def _pending_entry(self, name, torrent_hash, entry):
        if not _valid_component(torrent_hash) or not isinstance(entry, Mapping):
            raise ValueError
        if entry.get('downloader', name) != name:
            raise ValueError
        if name not in self.pending:
            return
        hashes = self.pending[name]
        hashes.add(torrent_hash)
        new_hash = entry.get('new_hash')
        if new_hash is not None:
            if not _valid_component(new_hash):
                raise ValueError
            hashes.add(new_hash)
        for key in ('tops', 'old_tops'):
            if key not in entry:
                continue
            tops = entry[key]
            if not isinstance(tops, list) or not tops or not all(map(_valid_component, tops)):
                raise ValueError
            for top in tops:
                self._protect_pending_path(self.root / top)
        for key in ('save_path', 'old_save_path'):
            if key in entry:
                value = entry[key]
                if not isinstance(value, str) or not value or '\\' in value:
                    raise ValueError
                self._protect_pending_path(Path(value))

    def _load_pending(self, key):
        for owner, entries in self._read_optimizer(key).items():
            try:
                if not isinstance(owner, str) or not owner or not isinstance(entries, Mapping):
                    raise ValueError
                # 兼容现有 QbOptimizerPlus 按哈希平铺、条目内标记 downloader 的记录。
                if 'downloader' in entries and not isinstance(entries['downloader'], Mapping):
                    name = entries['downloader']
                    if not isinstance(name, str) or not name or owner in self.pending:
                        raise ValueError
                    self._pending_entry(name, owner, entries)
                else:
                    for torrent_hash, entry in entries.items():
                        self._pending_entry(owner, torrent_hash, entry)
            except Exception:
                self.fail(f'{key} 条目异常')

    def _load_leases(self, now):
        folder = self.root / '.qbp-inflight'
        try:
            if folder.is_symlink():
                raise ValueError
            leases = list(folder.iterdir()) if os.path.lexists(folder) else []
        except (OSError, ValueError):
            self.fail('租约目录读取失败')
            return
        for lease in leases:
            if lease.suffix != '.json':
                continue
            try:
                if lease.is_symlink() or not lease.is_file():
                    raise ValueError
                data = json.loads(lease.read_text(encoding='utf-8'))
                tops = data['tops']
                stamp = data['ts']
                old_hash = data.get('hash', lease.stem)
                new_hash = data.get('new_hash')
                if (not _finite_number(stamp) or not 0 < stamp <= now or not _valid_component(old_hash)
                        or (new_hash is not None and not _valid_component(new_hash))
                        or not isinstance(tops, list) or not tops or not all(map(_valid_component, tops))):
                    raise ValueError
                if now - stamp < 900:
                    self.leased.add(old_hash)
                    if new_hash:
                        self.leased.add(new_hash)
                    for top in tops:
                        self._protect_pending_path(self.root / top)
            except Exception:
                self.fail('租约条目异常')

    def _refresh_pending(self):
        # 每阶段各读一次，尾核验刷新两个 pending 表并保留初扫保护。
        for key in ('replacement_pending', 'partfile_pending'):
            self._load_pending(key)
        for hashes in self.pending.values():
            hashes.update(self.leased)
        if any(key in self.pending[name] for name, key in self.exempt):
            self.fail('空文件种子进入 pending')

    def run(self, now):
        try:
            self._load_leases(now)
            helper = DownloaderHelper()
            services = helper.get_services() or {}
            self.pending = {name: set() for name in services}
            self._refresh_pending()
            configs = {key for key, cfg in (helper.get_configs() or {}).items()
                       if self.plugin._field(cfg, 'enabled', True)}
            if not configs or not services or configs - set(services):
                self.fail('下载器配置不完整')
            rechecks = []
            for name, service in services.items():
                try:
                    downloader = _DownloaderScan(self, name, service)
                    downloader.scan()
                    if self.stage in ('quarantine', 'purge') or downloader.vanished_hashes:
                        rechecks.append(downloader)
                except Exception:
                    self.fail('下载器初扫失败')
            if rechecks:
                self._load_leases(time.time())
                self._refresh_pending()
                for downloader in rechecks:
                    try:
                        downloader.scan(final=True)
                    except Exception:
                        self.fail('下载器尾核验失败')
        except Exception:
            self.fail('下载器配置或保护数据读取失败')
        if self.reasons:
            logger.warning(f"下载保护降级 stage={self.stage} 原因={'，'.join(self.reasons)}")
        return self.protected, not self.reasons


class _DownloaderScan:
    """保留初扫时的归属字段值，尾核验只查询新增或归属发生变化的文件列表。"""

    def __init__(self, protection, name, service):
        self.protection = protection
        self.plugin = protection.plugin
        self.name = name
        self.instance = service.instance
        self.transmission = str(service.type).lower().endswith('transmission')
        self.temporary = None
        self.seen_snapshots: Dict[str, tuple] = {}
        self.vanished_hashes = set()
        self.vanished_checks = 0
        self.initial_count = 0

    def scan(self, final=False):
        if not self.instance or self.instance.is_inactive():
            self.protection.fail('下载器未连接')
            return
        torrents, error = self.instance.get_torrents()
        if error or not self.plugin._is_sequence_list(torrents):
            self.protection.fail('种子列表不可用')
            return
        if final:
            if self.initial_count >= 10 and not torrents:
                self.protection.fail('尾核验种子列表异常清空')
                return
        else:
            self.initial_count = len(torrents)
            if not self.transmission:
                prefs = self.instance.qbc.app_preferences()
                if prefs.get('temp_path_enabled'):
                    self.temporary = prefs.get('temp_path')
                    if not self.temporary or not os.path.isabs(self.temporary):
                        self.protection.fail('临时目录无效')
        for torrent in torrents:
            try:
                self._inspect(torrent, final)
            except Exception:
                self.protection.fail('尾核验种子查询失败' if final else '初扫种子查询失败')

    def _inspect(self, torrent, final):
        fields = getattr(torrent, 'fields', torrent) if self.transmission else torrent

        def field(key, default=None):
            if fields is torrent:
                return self.plugin._field(torrent, key, default)
            return self.plugin._field(fields, key, self.plugin._field(torrent, key, default))

        torrent_hash = field('hash') or field('hashString') or field('hash_string')
        save = field('save_path') or field('downloadDir') or field('download_dir')
        if not save or not _valid_component(torrent_hash):
            self.protection.fail('种子归属字段缺失')
            return
        content = field('content_path')
        state = str(field('state')).lower()
        state_kind = state if state in ('metadl', 'forcedmetadl', 'stoppeddl', 'pauseddl') else 'other'
        ownership_snapshot = (field('added_on'), save, content, field('download_path'), field('temp_path'),
                              field('name'), field('has_metadata'), state_kind)
        stats = self.protection.stats
        if final:
            if torrent_hash in self.vanished_hashes:
                self.protection.fail('已消失种子重新出现')
                return
            previous = self.seen_snapshots.get(torrent_hash)
            if previous is None:
                stats['added_scanned'] += 1
            elif previous[0] != ownership_snapshot[0]:
                self.protection.fail('同哈希种子重新添加')
                return
            elif previous != ownership_snapshot:
                stats['changed_rescanned'] += 1
            else:
                # 即使路径未变，空文件例外仍须满足最新计数和 pending 标记。
                if (self.name, torrent_hash) in self.protection.exempt:
                    self._check_empty(torrent_hash, field, state, payload=False)
                return
        else:
            self.seen_snapshots[torrent_hash] = ownership_snapshot
        stats['torrents_scanned'] += 1
        roots = {Path(value) for value in (save, self.temporary, field('temp_path'), field('download_path')) if value}
        if not all(path.is_absolute() and '..' not in path.parts for path in roots):
            self.protection.fail('种子路径无效')
            return
        payload = bool(content and Path(content).resolve() not in {path.resolve() for path in roots})
        if payload:
            self.protection.protect(content)
        for directory in roots:
            if self.protection.root in directory.parents:
                self.protection.protect(directory)
            if field('name'):
                self.protection.protect(directory / field('name'))
        if self.transmission:
            files = field('files')
            if callable(files):
                files = files()
            if not files and hasattr(self.instance, 'get_files'):
                files = self.instance.get_files(tid=torrent_hash)
            if isinstance(files, Mapping):
                files = files.values()
            if files is None or isinstance(files, (str, bytes)):
                self.protection.fail('Transmission 文件列表无效')
                return
            files = list(files)
        else:
            try:
                files = self.instance.qbc.torrents_files(torrent_hash=torrent_hash)
            except Exception as exc:
                if not final and self.plugin._is_not_found_error(exc):
                    self._verify_vanished(torrent_hash)
                else:
                    self.protection.fail('尾核验文件列表查询失败' if final else '文件列表查询失败')
                return
        if not self.plugin._is_sequence_list(files):
            self.protection.fail('文件列表格式无效')
            return
        if not files:
            self._check_empty(torrent_hash, field, state, payload)
        for file in files:
            relative = Path((self.plugin._field(file, 'name') or '').replace('\\', '/'))
            if not relative.parts or relative.is_absolute() or '..' in relative.parts:
                self.protection.fail('文件相对路径无效')
                continue
            for directory in roots:
                self.protection.protect(directory / relative)

    def _verify_vanished(self, torrent_hash):
        self.vanished_checks += 1
        if self.vanished_checks > self.plugin.MAX_VANISHED_PER_SCAN:
            self.protection.fail('404 复核次数超限')
            return
        info = self.instance.qbc.torrents_info(torrent_hashes=torrent_hash)
        if not self.plugin._is_sequence_list(info) or len(info) != 0:
            self.protection.fail('404 未确认消失')
            return
        self.vanished_hashes.add(torrent_hash)
        self.protection.stats['vanished'] += 1

    def _check_empty(self, torrent_hash, field, state, payload):
        paused = state in ('stoppeddl', 'pauseddl')
        has_metadata = field('has_metadata', False)
        # 旧环境无法交叉核验 pending 时，已报正容量的强制下载须明确尚无元数据。
        if (state == 'forcedmetadl' and not self.protection.optimizer_available
                and field('has_metadata') is None and _finite_number(field('size')) and field('size') > 0):
            self.protection.fail('强制元数据下载缺少核验证据')
            return
        if (self.transmission or payload or torrent_hash in self.protection.pending[self.name]
                or field('replacement_pending') or field('partfile_pending')
                or not all(_finite_number(value) and value == 0 for value in (field('downloaded'), field('completed')))
                or (state not in ('metadl', 'forcedmetadl') and not paused)
                or (has_metadata is not False and not (paused and has_metadata is None))):
            self.protection.fail('空文件种子未通过元数据核验')
            return
        identity = (self.name, torrent_hash)
        if paused:
            size, total, added = field('size'), field('total_size'), field('added_on')
            if (not _finite_number(size) or size != 0
                    or (total is not None and (not _finite_number(total) or total not in (-1, 0)))
                    or not _finite_number(added) or added <= 0
                    or not self.protection.paused_at(self.name, torrent_hash, added)):
                self.protection.fail('退避磁力未通过 metadata_wait 核验')
                return
            if identity not in self.protection.exempt:
                self.protection.stats['metadata_backoff'] += 1
        self.protection.exempt.add(identity)
