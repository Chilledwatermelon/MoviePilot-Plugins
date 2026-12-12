import errno
import fnmatch
import json
import os
import re
import stat as stat_module
import subprocess
import threading
import time
from collections.abc import Mapping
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


class DownloadResidueCleaner(_PluginBase):
    plugin_name = "下载残留目录清理"
    plugin_desc = "清理下载目录中转移后留下的空目录、字幕、NFO、截图、过期临时文件等残留目录。"
    plugin_icon = "refresh2.png"
    plugin_color = "#607D8B"
    plugin_version = "1.2.2"
    plugin_author = "leGO9"
    author_url = "https://github.com/leG09"
    plugin_config_prefix = "downloadresiduecleaner"
    plugin_order = 30
    auth_level = 1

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

    @classmethod
    def _protected_downloads(cls, root: Path, now: float) -> Tuple[Set[str], bool]:
        protected = set()
        complete = True
        def protect(path):
            nonlocal complete
            path = Path(path)
            if not path.is_absolute():
                complete = False
                return
            resolved = path.resolve()
            if resolved == root or resolved in root.parents:
                complete = False
                return
            for candidate in (path, resolved):
                if root in candidate.parents:
                    top = cls._alias(candidate.relative_to(root).parts[0])
                    protected.update((top, top + '.!qB'))
        leases = root / '.qbp-inflight'
        pending = set()
        try:
            if leases.is_symlink():
                raise ValueError('租约目录为符号链接')
            for lease in leases.iterdir() if os.path.lexists(leases) else []:
                if lease.suffix != '.json':
                    continue
                if not lease.is_file() or lease.is_symlink():
                    complete = False
                    continue
                try:
                    data = json.loads(lease.read_text(encoding='utf-8'))
                    age = now - float(data['ts'])
                    tops = data['tops']
                    if (not 0 <= age < now or not isinstance(tops, list) or not tops
                            or any(not isinstance(top, str) or top in ('', '.', '..') or '/' in top for top in tops)):
                        raise ValueError('租约格式错误')
                    if age < 900:
                        pending.add(data.get('hash') or lease.stem)
                        if data.get('new_hash'):
                            pending.add(data['new_hash'])
                        for top in tops:
                            protect(root / top)
                except (OSError, ValueError, KeyError, TypeError):
                    complete = False
        except (OSError, ValueError):
            complete = False
        try:
            helper = DownloaderHelper()
            services = helper.get_services() or {}
            configs = {key for key, cfg in (helper.get_configs() or {}).items() if cls._field(cfg, 'enabled', True)}
            if not configs or not services or configs - set(services):
                complete = False
            for name, service in services.items():
                try:
                    instance = service.instance
                    if not instance or instance.is_inactive():
                        raise RuntimeError('下载器未连接')
                    torrents, error = instance.get_torrents()
                    if error or torrents is None:
                        raise RuntimeError('未取得全量种子列表')
                    transmission = str(service.type).lower().endswith('transmission')
                    temporary = None
                    if not transmission:
                        prefs = instance.qbc.app_preferences()
                        if prefs.get('temp_path_enabled'):
                            temporary = prefs.get('temp_path')
                            if not temporary or not os.path.isabs(temporary):
                                complete = False
                    for torrent in torrents:
                        fields = getattr(torrent, 'fields', torrent) if transmission else torrent
                        def field(key):
                            return cls._field(fields, key, cls._field(torrent, key))
                        torrent_hash = field('hash') or field('hashString') or field('hash_string')
                        save = field('save_path') or field('downloadDir') or field('download_dir')
                        content = field('content_path')
                        roots = {Path(value) for value in (save, temporary, field('temp_path'), field('download_path')) if value}
                        if not save or not torrent_hash or not all(path.is_absolute() for path in roots):
                            complete = False
                            continue
                        payload = bool(content and Path(content).resolve() not in {path.resolve() for path in roots})
                        if payload:
                            protect(content)
                        for directory in roots:
                            if root in directory.parents:
                                protect(directory)
                            if field('name'):
                                protect(directory / field('name'))
                        if transmission:
                            files = field('files')
                            if callable(files):
                                files = files()
                            if not files and hasattr(instance, 'get_files'):
                                files = instance.get_files(tid=torrent_hash)
                            if isinstance(files, dict):
                                files = files.values()
                        else:
                            files = instance.qbc.torrents_files(torrent_hash=torrent_hash)
                        if files is None or isinstance(files, (str, bytes, dict)):
                            complete = False
                            continue
                        files = list(files)
                        if not files:
                            counts = (field('downloaded'), field('completed'))
                            if (transmission or str(field('state')).lower() != 'metadl' or payload
                                    or torrent_hash in pending or field('replacement_pending') or field('partfile_pending')
                                    or not all(type(value) in (int, float) and value == 0 for value in counts)):
                                complete = False
                        for file in files:
                            relative = (cls._field(file, 'name') or '').replace('\\', '/')
                            if not Path(relative).parts or Path(relative).is_absolute() or '..' in Path(relative).parts:
                                complete = False
                                continue
                            for directory in roots:
                                protect(directory / relative)
                except Exception as error:
                    complete = False
                    logger.warning(f'查询下载器 {name} 失败: {error}')
        except Exception as error:
            complete = False
            logger.warning(f'读取下载器配置失败: {error}')
        return protected, complete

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
            if not 0 <= time.time() - sample <= 90 or data.get('complete', True) is not True:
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

    def _quarantine(self, root, child, fingerprint, kind, now):
        folder = self._quarantine_root(root, create=True)
        target = folder / f'{int(now * 1000000)}_{child.name}'
        manifest = folder / (target.name + '.manifest.json')
        protected, complete = self._protected_downloads(root, time.time())
        if not complete or self._protected(child, protected) or os.path.lexists(target):
            return False
        files, _, current = self.__walk(child)
        if (not current or current != fingerprint or not self._subtitles_safe(child, child, files)
                or child.lstat().st_dev != folder.lstat().st_dev):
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
                protected, complete = self._protected_downloads(root, time.time())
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
                if (blocked or not self.__resolve_kind(categories, files)[1]
                        or not self._subtitles_safe(original, directory, files)):
                    result['skipped_protected'] += 1
                    continue
                if dry_run:
                    result['would_purge'] += 1
                    continue
                protected, complete = self._protected_downloads(root, time.time())
                if (not complete or self._protected(original, protected) or os.path.lexists(original)
                        or os.path.lexists(root / self._alias(name)) or os.path.lexists(root / (name + '.!qB'))
                        or self.__walk(directory)[2] != fingerprint or self._open_handles(directory, fingerprint)):
                    result['skipped_protected'] += 1
                    continue
                self._purge_files(directory, fingerprint)
                manifest.unlink()
                result['freed_bytes'] += sum(size for _, size, _ in files)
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
            msg = f"下载目录不存在或不是目录：{root}"
            logger.warning(msg)
            result["errors"].append(msg)
            return result

        now = time.time()
        try:
            self._settle_quarantine(root, now, dry_run, result)
        except OSError as error:
            result['errors'].append(f'隔离目录不可用: {error}')
            result['failed'] += 1
            return result
        protected, complete = self._protected_downloads(root, now)
        previous = self.get_data('orphan_qb_seen') or {}
        seen = {}
        if not complete and not dry_run:
            logger.warning("下载器或租约状态未能完整核实，本轮仅清理纯空目录")
        min_age_seconds = self._min_age_minutes * 60
        temp_age_seconds = self._temp_age_minutes * 60

        try:
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError as e:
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
                if not self._quarantine(root, child, fingerprint, kind, now):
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
