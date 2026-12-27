# -*- coding: utf-8 -*-
"""在线识别上传服务

把「识别 + 上传」的完整流程搬到 Web 中，全部走 Emos 官方 API：

1. 浏览/扫描服务器上配置的视频根目录
2. ffprobe 校验视频文件并提取基础信息
3. 在线识别：优先调用 ``/api/upload/video/recognize`` 按文件名定位目标；失败时
   再用 Renamer + TMDB / ``/api/video/getVideoId`` 兜底，并可用标题调用
   ``/api/video/tree`` 搜索候选，交由前端人工选择
4. 调用 ``/api/upload/getUploadToken`` → 分片/直传 → ``/api/upload/video/save`` 完成上传

任务在后台线程池中执行，状态保存在内存中，供 Web 轮询。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

import requests

from .emos_client import EmosApiError, EmosClient
from .guessit_parser import (
    extract_leading_bracket_titles,
    strip_leading_bracket_prefix,
)
from .incomplete_downloads import collect_incomplete_paths, is_incomplete
from .probe import probe_summary_for_upload, probe_video
from .title_matching import normalize_title, title_matches
from ..upload.upload_emos import (
    DEFAULT_CHUNK_MB,
    DEFAULT_UPLOAD_CONCURRENCY,
    SUBTITLE_EXTENSIONS,
    RobustEmosVideoUploader,
    find_subtitle_files,
    format_size,
)

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m2ts",
    ".webm", ".m4v", ".mpg", ".mpeg", ".rmvb", ".iso", ".strm",
}

MAX_SCAN_FILES = 2000
MAX_TASKS = 200
UPLOAD_SUBDIR = ".web_uploads"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _to_int(value: Any) -> Optional[int]:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_title(value: Any) -> str:
    """标题归一化：去掉空格/标点并转小写，便于比较中英文标题"""
    return normalize_title(value)


def _title_matches(candidate: Any, query: Any) -> bool:
    """候选标题与搜索标题是否相关。

    不能用字符串子串判断：搜索词退回 ``Yi`` / ``Your`` / ``Star`` 时，
    ``flying`` / ``Just Bring Your Own Body`` / ``Starring`` 都会被误判成
    同一部剧。这里按完整词元（以及中文拼音）比较。
    """
    return title_matches(candidate, query)


def _search_title_candidates(metadata: Dict[str, Any], file_name: str) -> List[str]:
    """Emos 搜索标题：优先 TMDB 标题，再退回文件名里的原始标题

    TMDB 的中文译名可能与 Emos 不一致（例如 VIVANT 被译成
    「成吉思-VIVANT THE ORIGIN STORY-」），只用 TMDB 标题会搜不到。
    这里同时保留 show_name / original_show_name / 文件名标题作为兜底。
    """
    bracket_titles = extract_leading_bracket_titles(file_name or "")
    values = [
        # 方括号里的中文译名通常比 TMDB 的英文名 / 罗马音更接近 Emos 条目。
        *bracket_titles,
        metadata.get("title"),
        metadata.get("show_name"),
        metadata.get("original_show_name"),
        *(metadata.get("title_aliases") or []),
    ]
    values.extend(bracket_titles)
    stem = Path(file_name or "").stem
    if stem:
        values.append(strip_leading_bracket_prefix(stem))

    titles: List[str] = []
    seen = set()
    for value in values:
        text = " ".join(str(value or "").split()).strip()
        key = _normalize_title(text)
        if not text or not key or key in seen:
            continue
        seen.add(key)
        titles.append(text)
    # Emos 以中文标题为主；中文译名优先尝试，英文原名 / 罗马音作为兜底。
    titles.sort(key=lambda text: 0 if re.search(r"[\u3400-\u9fff]", text) else 1)
    return titles


def _filename_title_guard_reason(match: Any, file_name: str) -> str:
    """自动匹配目标的标题是否和文件名里的方括号标题一致。

    该守卫只针对带方括号标题的文件生效：文件名里的译名 / 原名是比 TMDB
    搜索词更可靠的最后一道校验，能阻止上游返回完全无关的作品。
    """
    target_title = str((match or {}).get("video_title") or "").strip()
    if not target_title:
        return ""
    bracket_titles = extract_leading_bracket_titles(file_name or "")
    if not bracket_titles:
        return ""
    titles = list(bracket_titles)
    fallback = strip_leading_bracket_prefix(Path(file_name or "").stem)
    if fallback and fallback not in titles:
        titles.append(fallback)
    if any(title_matches(target_title, item) for item in titles):
        return ""
    return (
        f"自动匹配目标「{target_title}」与文件名标题 {titles} 不一致，"
        "请手动选择目标"
    )


# 播出 / 上映年份可能出现的字段名（Emos 各条目字段不统一）
_DATE_KEYS = (
    "date_air",
    "air_date",
    "release_date",
    "first_air_date",
    "premiere_date",
    "year",
)


def _pick_date(item: Any) -> str:
    """从季 / 集条目里取播出日期（多季剧的年份按季算：第一季 2024、第二季 2026）"""
    if not isinstance(item, dict):
        return ""
    for key in _DATE_KEYS:
        value = item.get(key)
        if value in (None, ""):
            continue
        text = str(value).strip()
        if len(text) >= 4 and text[:4].isdigit():
            return text
    return ""


def _matches_year(item: Any, year: Optional[int]) -> bool:
    """条目的播出年份是否等于给定年份（取不到年份时不算命中）"""
    if year is None or not isinstance(item, dict):
        return False
    return _pick_date(item)[:4] == str(year)


def _video_matches_year(video: Any, year: Optional[int]) -> bool:
    """年份是否命中作品 / 任意季 / 任意集

    很多剧按季标年份（第一季 2024、第二季 2026），用户回复「狂王.2026.S02E04」
    里的 2026 属于第二季。只看作品级 date_air 会把「第二季 2026」当成另一部
    2026 年的同名剧，反而把正确候选过滤掉，所以这里逐层比对。
    """
    if year is None or not isinstance(video, dict):
        return False
    if _matches_year(video, year):
        return True
    for season in video.get("seasons") or []:
        if not isinstance(season, dict):
            continue
        if _matches_year(season, year):
            return True
        for episode in season.get("episodes") or []:
            if _matches_year(episode, year):
                return True
    return False


@dataclass
class OnlineUploadTask:
    """在线识别上传任务"""

    id: str
    file_path: str
    file_name: str
    file_size: int
    item_type: str
    item_id: str
    storage: str
    title: str = ""
    media_type: str = ""
    season_number: Optional[int] = None
    episode_number: Optional[int] = None
    status: str = "queued"          # queued / uploading / completed / failed
    stage: str = "等待上传"
    progress: float = 0.0
    uploaded_bytes: int = 0
    total_bytes: int = 0
    speed: str = ""
    error: str = ""
    file_id: str = ""
    media_id: str = ""
    original_deleted: bool = False
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "file_path": self.file_path,
            "file_name": self.file_name,
            "file_size": self.file_size,
            "file_size_text": format_size(self.file_size),
            "item_type": self.item_type,
            "item_id": self.item_id,
            "storage": self.storage,
            "title": self.title,
            "media_type": self.media_type,
            "season_number": self.season_number,
            "episode_number": self.episode_number,
            "status": self.status,
            "stage": self.stage,
            "progress": round(self.progress, 2),
            "uploaded_bytes": self.uploaded_bytes,
            "total_bytes": self.total_bytes,
            "speed": self.speed,
            "error": self.error,
            "file_id": self.file_id,
            "media_id": self.media_id,
            "original_deleted": self.original_deleted,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class OnlineUploadService:
    """在线识别上传服务（单例）"""

    _instance: Optional["OnlineUploadService"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def instance(cls) -> "OnlineUploadService":
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: Dict[str, OnlineUploadTask] = {}
        self._executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="online-upload")
        self._config: Dict[str, Any] = {}
        self._config_path: Optional[str] = None
        self._client: Optional[EmosClient] = None
        self._renamer = None
        self._probe_cache: Dict[str, Dict[str, Any]] = {}
        # 可选：上传后清理原文件时的下载器回调（见 core/source_cleanup.py）
        self._downloader_cleanup: Optional[Callable[[str], Optional[bool]]] = None

    def set_downloader_cleanup(
        self, cleanup: Optional[Callable[[str], Optional[bool]]]
    ) -> None:
        """注册「上传后删除原文件」时的下载器清理回调（由 VideoFileHandler 提供）

        没有这个回调时，手动选片 / Telegram 回复修正上传成功后只会删掉文件、
        不会删除下载器任务，qBittorrent 里会留下「文件已不存在」的空种子。
        """
        self._downloader_cleanup = cleanup

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------

    def configure(self, config: Optional[Dict[str, Any]], config_path: Optional[Any] = None) -> None:
        """更新配置（在线修改配置后立即生效，无需重启）"""
        with self._lock:
            self._config = dict(config or {})
            if config_path is not None:
                self._config_path = str(config_path)
            self._client = None
            self._renamer = None
            self._probe_cache.clear()

    def ensure_configured(self, config: Optional[Dict[str, Any]] = None) -> None:
        """仅在尚未配置时初始化，避免每次请求都清空缓存"""
        if self._config:
            return
        self.configure(config)

    def _emos_config(self) -> Dict[str, Any]:
        return dict(self._config.get("emos") or {})

    def _online_config(self) -> Dict[str, Any]:
        return dict(self._config.get("online_upload") or {})

    def _token(self) -> str:
        raw = str(self._emos_config().get("auth_token") or "")
        return raw.split("#")[0].split(";")[0].strip()

    def _base_url(self) -> str:
        return str(self._emos_config().get("base_url") or "https://emos.best").strip()

    def get_client(self) -> EmosClient:
        """获取（惰性创建）Emos 客户端"""
        with self._lock:
            if self._client is None:
                token = self._token()
                if not token:
                    raise EmosApiError("未配置 Emos auth_token，请先在「配置管理 → Emos」中填写")
                self._client = EmosClient(base_url=self._base_url(), auth_token=token)
            return self._client

    def get_renamer(self):
        """获取（惰性创建）文件名识别器"""
        with self._lock:
            if self._renamer is None:
                from .renamer import VideoRenamer

                tmdb_config = self._config.get("tmdb") or {}
                self._renamer = VideoRenamer(
                    tmdb_api_key=tmdb_config.get("api_key") or None,
                    naming_rules=self._config.get("naming_rules"),
                    config=self._config,
                )
            return self._renamer

    def delete_after_upload_enabled(self) -> bool:
        """是否开启「上传后删除原文件」（processing.delete_after_upload）"""
        processing = self._config.get("processing") or {}
        return bool(processing.get("delete_after_upload", False))

    def _delete_source_if_configured(self, file_path: str) -> Tuple[bool, str]:
        """上传成功后按配置处理原文件

        Returns:
            (是否已删除, 追加到任务阶段文案的后缀)
        """
        if not self.delete_after_upload_enabled():
            return False, ""
        try:
            from .source_cleanup import cleanup_uploaded_source

            cleanup = self._downloader_cleanup or self._handler_downloader_cleanup()
            outcome = cleanup_uploaded_source(file_path, downloader_cleanup=cleanup)
        except Exception as exc:
            logger.warning("上传后处理原文件失败: %s", exc)
            return False, "（原文件删除失败）"
        deleted = bool(outcome.get("deleted"))
        reason = str(outcome.get("reason") or "")
        logger.info("上传后处理原文件: %s -> %s", file_path, reason)
        if deleted:
            return True, "（已删除原文件）"
        return False, (f"（原文件未删除：{reason}）" if reason else "（原文件未删除）")

    def _handler_downloader_cleanup(
        self,
    ) -> Optional[Callable[[str], Optional[bool]]]:
        """兜底：从全局状态里取 VideoFileHandler 的下载器清理回调"""
        try:
            from ..web.services.state import get_state_manager

            handler = get_state_manager().get_video_handler()
        except Exception:
            return None
        cleanup = getattr(handler, "_downloader_cleanup_state", None)
        if callable(cleanup):
            self._downloader_cleanup = cleanup
            return cleanup
        return None

    @staticmethod
    def _subtitle_stage_note(summary: Optional[Dict[str, Any]]) -> str:
        """把字幕上传结果整理成任务阶段文案后缀"""
        if not isinstance(summary, dict):
            return ""
        try:
            found = int(summary.get("found") or 0)
        except (TypeError, ValueError):
            return ""
        if not found:
            return ""
        uploaded = len(summary.get("uploaded") or [])
        if uploaded == found:
            return f"（含 {found} 个字幕）"
        return f"（字幕 {uploaded}/{found}）"

    @staticmethod
    def _delete_uploaded_subtitles(result: Dict[str, Any]) -> None:
        """视频源文件已删除时，顺带清理已上传成功的外挂字幕"""
        for raw in result.get("subtitle_paths") or []:
            try:
                Path(raw).unlink()
                logger.info("已删除已上传的字幕: %s", raw)
            except FileNotFoundError:
                continue
            except Exception as exc:
                logger.warning("删除字幕失败: %s - %s", raw, exc)

    def config_snapshot(self) -> Dict[str, Any]:
        """返回前端需要的配置信息（不含 token 明文）"""
        emos = self._emos_config()
        online = self._online_config()
        token = self._token()
        storages = [
            item.strip()
            for item in re.split(r"[,;\s]+", str(emos.get("file_storages") or "internal,default,google_drive,zn_r2_upload"))
            if item.strip()
        ]
        default_storage = str(emos.get("file_storage") or "internal").strip() or "internal"
        if default_storage not in storages:
            storages.insert(0, default_storage)
        return {
            "base_url": self._base_url(),
            "token_configured": bool(token),
            "default_storage": default_storage,
            "storages": storages,
            "video_root": str(online.get("video_root") or ""),
            "roots": self.roots(),
            "probe_enabled": bool(online.get("probe_enabled", True)),
            "chunk_size_mb": int(emos.get("chunk_size_mb") or DEFAULT_CHUNK_MB),
        }

    # ------------------------------------------------------------------
    # 路径安全
    # ------------------------------------------------------------------

    def roots(self) -> List[str]:
        """允许浏览的根目录列表"""
        online = self._online_config()
        raw = online.get("video_root") or ""
        roots = [item.strip() for item in re.split(r"[,;\n]", str(raw)) if item.strip()]
        if not roots:
            monitoring = self._config.get("monitoring") or {}
            for key in ("watch_dir", "output_dir", "directory_watch_dir"):
                value = monitoring.get(key)
                if value:
                    roots.append(str(value).strip())
        resolved: List[str] = []
        for root in roots:
            try:
                real = os.path.realpath(os.path.abspath(os.path.expanduser(root)))
            except Exception:
                continue
            if real not in resolved:
                resolved.append(real)
        return resolved

    def resolve(self, raw_path: Optional[str]) -> Path:
        """把用户输入路径解析为绝对路径，并做越界校验"""
        roots = self.roots()
        if not roots:
            raise PermissionError(
                "未配置视频根目录，请在「配置管理 → 在线上传」中设置 video_root"
            )
        if not raw_path:
            return Path(roots[0])
        text = str(raw_path).strip()
        candidate = os.path.realpath(os.path.abspath(os.path.expanduser(text)))
        for root in roots:
            if candidate == root or candidate.startswith(root + os.sep):
                return Path(candidate)
        raise PermissionError(f"路径不在允许的视频根目录内: {raw_path}")

    # ------------------------------------------------------------------
    # 目录浏览 / 扫描
    # ------------------------------------------------------------------

    def list_directory(self, raw_path: Optional[str] = None) -> Dict[str, Any]:
        """列出目录内容"""
        roots = self.roots()
        if not roots:
            raise PermissionError(
                "未配置视频根目录，请在「配置管理 → 在线上传」中设置 video_root"
            )
        if not raw_path and len(roots) > 1:
            entries = [
                {"name": os.path.basename(root) or root, "path": root, "kind": "root", "file_count": None}
                for root in roots
            ]
            return {"success": True, "path": "", "parent": None, "entries": entries}

        directory = self.resolve(raw_path)
        if not directory.exists():
            raise FileNotFoundError(f"目录不存在: {directory}")
        if not directory.is_dir():
            raise NotADirectoryError(f"不是目录: {directory}")

        entries: List[Dict[str, Any]] = []
        try:
            children = sorted(directory.iterdir(), key=lambda item: (item.is_file(), item.name.lower()))
        except PermissionError as exc:
            raise PermissionError(f"无法读取目录: {directory}") from exc

        for child in children:
            if child.name.startswith("."):
                continue
            try:
                if child.is_dir():
                    entries.append({"name": child.name, "path": str(child), "kind": "directory", "file_count": None})
                elif child.suffix.lower() in VIDEO_EXTENSIONS or child.suffix.lower() in SUBTITLE_EXTENSIONS:
                    stat = child.stat()
                    entries.append(
                        {
                            "name": child.name,
                            "path": str(child),
                            "kind": "subtitle" if child.suffix.lower() in SUBTITLE_EXTENSIONS else "video",
                            "size": stat.st_size,
                            "size_text": format_size(stat.st_size),
                            "modified_at": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        }
                    )
            except OSError:
                continue

        parent = None
        for root in roots:
            if str(directory) != root and str(directory).startswith(root + os.sep):
                parent = str(directory.parent)
                break

        return {"success": True, "path": str(directory), "parent": parent, "entries": entries}

    # ------------------------------------------------------------------
    # 浏览器本地上传 / 在线 URL 导入
    # ------------------------------------------------------------------

    @staticmethod
    def safe_upload_name(filename: Any) -> str:
        """清洗浏览器文件名，只保留安全的视频 / 字幕文件名"""
        raw = unquote(str(filename or "").replace("\\", "/")).strip()
        name = Path(raw).name.strip()
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
        if not name:
            name = f"upload-{uuid.uuid4().hex[:8]}.mp4"
        suffix = Path(name).suffix.lower()
        if suffix not in VIDEO_EXTENSIONS and suffix not in SUBTITLE_EXTENSIONS:
            raise ValueError("仅支持视频 / 字幕文件（mkv、mp4、avi、srt、ass 等）")
        return name

    def uploads_dir(self) -> Path:
        """浏览器上传文件的落盘目录（必须位于允许的视频根目录内）"""
        roots = self.roots()
        if not roots:
            raise PermissionError("未配置视频根目录，无法保存上传文件")
        online = self._online_config()
        configured = str(online.get("upload_dir") or "").strip()
        if configured:
            candidate = Path(os.path.expanduser(configured))
            if not candidate.is_absolute():
                candidate = Path(roots[0]) / candidate
        else:
            candidate = Path(roots[0]) / UPLOAD_SUBDIR
        real = os.path.realpath(os.path.abspath(str(candidate)))
        if not any(real == root or real.startswith(root + os.sep) for root in roots):
            raise PermissionError("upload_dir 必须位于 online_upload.video_root 内")
        directory = Path(real)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def max_upload_bytes(self) -> int:
        """浏览器上传 / URL 导入的单文件大小上限（字节，0 表示不限制）"""
        try:
            max_mb = float(self._online_config().get("max_upload_mb") or 0)
        except (TypeError, ValueError):
            return 0
        if max_mb <= 0:
            return 0
        return int(max_mb * 1024 * 1024)

    def alloc_upload_path(self, filename: Any) -> Path:
        """为一次上传分配独立子目录，保留原文件名供识别使用"""
        safe_name = self.safe_upload_name(filename)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        folder = self.uploads_dir() / f"{stamp}-{uuid.uuid4().hex[:8]}"
        folder.mkdir(parents=True, exist_ok=False)
        return folder / safe_name

    @staticmethod
    def file_info(path: Path) -> Dict[str, Any]:
        stat = path.stat()
        suffix = path.suffix.lower()
        return {
            "id": f"{path}:{stat.st_size}:{int(stat.st_mtime)}",
            "name": path.name,
            "path": str(path),
            "kind": "subtitle" if suffix in SUBTITLE_EXTENSIONS else "video",
            "size": stat.st_size,
            "size_text": format_size(stat.st_size),
            "modified_at": datetime.fromtimestamp(stat.st_mtime).strftime(
                "%Y-%m-%d %H:%M"
            ),
        }

    @staticmethod
    def _response_filename(url: str, response: Any, filename: Any = "") -> str:
        """从用户输入 / Content-Disposition / URL 中确定保存文件名"""
        candidate = str(filename or "").strip()
        if not candidate:
            disposition = str(response.headers.get("Content-Disposition") or "")
            match = re.search(
                r"filename\*?=(?:UTF-8''|[\"'])?([^\"';]+)", disposition, re.I
            )
            if match:
                candidate = unquote(match.group(1).strip())
        if not candidate:
            candidate = unquote(Path(urlparse(url).path).name)
        if not candidate:
            candidate = f"online-{uuid.uuid4().hex[:8]}"
        if not Path(candidate).suffix:
            content_type = str(response.headers.get("Content-Type") or "").lower()
            for prefix, suffix in (
                ("video/mp4", ".mp4"),
                ("video/x-matroska", ".mkv"),
                ("video/webm", ".webm"),
                ("application/x-subrip", ".srt"),
            ):
                if prefix in content_type:
                    candidate += suffix
                    break
        return candidate

    def import_url(self, url: str, filename: Any = "") -> Dict[str, Any]:
        """把 http/https 直链流式下载到上传目录，随后交给识别流程"""
        text = str(url or "").strip()
        parsed = urlparse(text)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError("请填写 http/https 视频直链")
        online = self._online_config()
        try:
            timeout = max(10, int(online.get("timeout") or 60))
        except (TypeError, ValueError):
            timeout = 60
        max_bytes = self.max_upload_bytes()
        try:
            response = requests.get(
                text,
                stream=True,
                timeout=timeout,
                headers={"User-Agent": "VideoOrganizer/1.0"},
            )
        except requests.RequestException as exc:
            raise ValueError(f"下载在线文件失败：{exc}") from exc

        target: Optional[Path] = None
        temp: Optional[Path] = None
        try:
            if response.status_code >= 400:
                raise ValueError(f"下载在线文件失败：HTTP {response.status_code}")
            declared = _to_int(response.headers.get("Content-Length"))
            if max_bytes and declared and declared > max_bytes:
                raise ValueError(
                    f"在线文件超过 max_upload_mb={max_bytes / 1024 / 1024:g} MB 限制"
                )
            target = self.alloc_upload_path(
                self._response_filename(text, response, filename)
            )
            temp = target.with_suffix(target.suffix + ".part")
            written = 0
            with temp.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if max_bytes and written > max_bytes:
                        raise ValueError(
                            f"在线文件超过 max_upload_mb={max_bytes / 1024 / 1024:g} MB 限制"
                        )
                    handle.write(chunk)
            temp.replace(target)
            temp = None
            return self.file_info(target)
        except Exception:
            for path in (temp, target):
                if path is not None:
                    try:
                        path.unlink()
                    except OSError:
                        pass
            raise
        finally:
            response.close()

    def scan_videos(self, raw_path: Optional[str] = None, recursive: bool = True) -> Dict[str, Any]:
        """扫描目录中的视频文件"""
        directory = self.resolve(raw_path)
        if not directory.is_dir():
            raise NotADirectoryError(f"不是目录: {directory}")
        files: List[Dict[str, Any]] = []
        # 排除下载器里还没下完的文件，避免识别到半成品
        incomplete = collect_incomplete_paths()
        skipped_incomplete = 0
        iterator = directory.rglob("*") if recursive else directory.glob("*")
        for item in iterator:
            try:
                suffix = item.suffix.lower()
                if not item.is_file() or (
                    suffix not in VIDEO_EXTENSIONS and suffix not in SUBTITLE_EXTENSIONS
                ):
                    continue
                if incomplete and is_incomplete(item, incomplete):
                    skipped_incomplete += 1
                    continue
                stat = item.stat()
            except OSError:
                continue
            files.append(
                {
                    "id": f"{item}:{stat.st_size}:{int(stat.st_mtime)}",
                    "name": item.name,
                    "path": str(item),
                    "kind": "subtitle" if suffix in SUBTITLE_EXTENSIONS else "video",
                    "size": stat.st_size,
                    "size_text": format_size(stat.st_size),
                    "modified_at": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                }
            )
            if len(files) >= MAX_SCAN_FILES:
                break
        files.sort(key=lambda entry: entry["modified_at"], reverse=True)
        return {
            "success": True,
            "path": str(directory),
            "count": len(files),
            "skipped_incomplete": skipped_incomplete,
            "files": files,
        }

    # ------------------------------------------------------------------
    # 探测 + 识别
    # ------------------------------------------------------------------

    def probe(self, raw_path: str, use_cache: bool = True) -> Dict[str, Any]:
        """ffprobe 校验视频文件"""
        path = self.resolve(raw_path)
        if not path.is_file():
            raise FileNotFoundError(f"文件不存在: {path}")
        online = self._online_config()
        if not bool(online.get("probe_enabled", True)):
            return {"success": True, "valid": True, "available": False, "skipped": True, "summary": {}, "error": ""}

        cache_key = str(path)
        if use_cache:
            try:
                stat = path.stat()
                cache_key = f"{path}:{stat.st_size}:{int(stat.st_mtime)}"
                cached = self._probe_cache.get(cache_key)
                if cached is not None:
                    return cached
            except OSError:
                pass

        ffprobe_path = str(online.get("ffprobe_path") or "").strip() or None
        result = probe_video(str(path), ffprobe_path=ffprobe_path)
        payload = {"success": True, **result}
        if use_cache:
            self._probe_cache[cache_key] = payload
            if len(self._probe_cache) > 200:
                self._probe_cache.clear()
        return payload

    def recognize(self, raw_path: str) -> Dict[str, Any]:
        """在线识别：解析文件名 + 查询 Emos 条目"""
        path = self.resolve(raw_path)
        if not path.is_file():
            raise FileNotFoundError(f"文件不存在: {path}")

        is_subtitle = path.suffix.lower() in SUBTITLE_EXTENSIONS
        metadata: Dict[str, Any] = {}
        errors: List[str] = []
        try:
            metadata = self.get_renamer().extract_metadata(str(path)) or {}
        except Exception as exc:  # TMDB 失败不阻塞识别
            logger.warning("识别文件名失败: %s", exc)
            errors.append(f"文件名识别失败: {exc}")

        tmdb_id = str(metadata.get("tmdb_id") or "").strip()
        media_type = str(metadata.get("media_type") or "").strip().lower()
        title = str(metadata.get("title") or metadata.get("show_name") or metadata.get("movie_name") or "").strip()
        season = _to_int(metadata.get("season"))
        episode = _to_int(metadata.get("episode"))
        year = _to_int(metadata.get("year"))
        search_titles = _search_title_candidates(metadata, path.name)
        if not title and search_titles:
            title = search_titles[0]

        if not media_type and metadata:
            # renamer 没判定出类型时（电影常见的「片名.(年份).1080p.H.265」格式，
            # 没有 SxxExx 也没有 WEB-DL/BluRay 这类片源标签）用「有没有季/集号」判断：
            # show_name 几乎总是有值（电影格式里也有），按它判断会把电影当成电视剧，
            # 接着用 tmdb_type=tv 去查 Emos（getVideoId 返回 404），
            # 报错回复里选作品级条目时又会被当成「电视剧没选到具体某一集」卡住。
            has_episode_info = season is not None or episode is not None
            media_type = "tv" if has_episode_info else "movie"

        match: Optional[Dict[str, Any]] = None
        candidates: List[Dict[str, Any]] = []
        mapping_matched = False

        # 目标映射表优先：手动指定过的目标直接命中，跳过 TMDB/Emos 搜索
        try:
            from .mapping_store import TargetMappingStore

            mapped = TargetMappingStore.resolve(
                title=title,
                season=season,
                episode=episode,
                media_type=media_type,
                file_name=path.name,
            )
        except Exception as exc:
            logger.debug("查询目标映射表失败: %s", exc)
            mapped = None

        if mapped:
            match = mapped
            mapping_matched = True
        else:
            title_guard_error = ""
            try:
                client = self.get_client()
                recognize_video = getattr(client, "recognize_video", None)
                if not is_subtitle and callable(recognize_video):
                    try:
                        recognized = recognize_video(path.name, provider="binary")
                    except EmosApiError as exc:
                        logger.debug("Emos 文件名识别未命中: %s", exc)
                        recognized = {}
                    except Exception as exc:
                        logger.debug("Emos 文件名识别失败: %s", exc)
                        recognized = {}
                    match = self._match_from_recognized_video(recognized)
                    if match:
                        reason = _filename_title_guard_reason(match, path.name)
                        if not reason:
                            reason = self._recognized_tmdb_guard_reason(
                                client, recognized, match, tmdb_id
                            )
                        if reason:
                            title_guard_error = reason
                            logger.warning(
                                "跳过文件名识别目标: 文件=%s 目标=%r 原因=%s",
                                path.name,
                                match.get("video_title") or match.get("label"),
                                reason,
                            )
                            match = None
                expected_titles = [
                    title,
                    metadata.get("show_name"),
                    metadata.get("original_show_name"),
                    *search_titles,
                ]
                if not match and tmdb_id:
                    tmdb_type = "movie" if media_type == "movie" else "tv"
                    payload = client.get_video_id(
                        tmdb_id,
                        "tmdb",
                        tmdb_type=tmdb_type,
                        season_number=season if tmdb_type == "tv" else None,
                        episode_number=episode if tmdb_type == "tv" else None,
                    )
                    match = self._pick_match(
                        payload,
                        media_type,
                        season,
                        episode,
                        expected_titles=expected_titles,
                    )
                    if match and not match.get("video_title"):
                        try:
                            base_info = client.get_video_base(
                                match.get("item_type"), match.get("item_id")
                            )
                        except Exception as exc:
                            logger.debug("查询上传目标标题失败: %s", exc)
                        else:
                            actual_title = str(
                                (base_info or {}).get("title") or ""
                            ).strip()
                            if actual_title and not any(
                                title_matches(actual_title, item)
                                for item in expected_titles
                                if str(item or "").strip()
                            ):
                                logger.info(
                                    "跳过标题不匹配的 Emos 目标: %s", actual_title
                                )
                                match = None
                            elif actual_title:
                                match["video_title"] = actual_title
                    if not match and tmdb_type == "tv":
                        # getVideoId 没给到具体集时，用该剧的目录树兜底定位
                        match = self.resolve_episode_from_tree(
                            client,
                            payload.get("item_id"),
                            season,
                            episode,
                            expected_titles=expected_titles,
                            video_title=str(
                                payload.get("title")
                                or payload.get("video_title")
                                or payload.get("video_list_name")
                                or ""
                            ),
                        )
                    if match and not mapping_matched:
                        # TMDB 映射也可能指向无关作品；先按文件名标题拦下，
                        # 再继续尝试下面的标题搜索，而不是直接返回错误目标。
                        reason = _filename_title_guard_reason(match, path.name)
                        if reason:
                            title_guard_error = reason
                            logger.warning(
                                "跳过标题不一致的 TMDB 映射目标: 文件=%s 目标=%r",
                                path.name,
                                match.get("video_title") or match.get("label"),
                            )
                            match = None
                if not match and search_titles:
                    video_type = (
                        "movie" if media_type == "movie" else ("tv" if media_type else None)
                    )
                    for search_title in search_titles:
                        found = self.search_targets(
                            video_type=video_type,
                            title=search_title,
                            todb_id=None,
                        )
                        if found:
                            candidates = found
                        # 没有 TMDB ID（或接口未返回具体集）时，用目录树候选自动定位季/集
                        match = self._pick_from_candidates(
                            found, season, episode, media_type, title=search_title
                        )
                        if not match and episode is not None:
                            # 搜索结果可能只有作品级信息、没有嵌套季/集，拉完整目录树再定位
                            match = self.resolve_episode_from_candidates(
                                found, season, episode, media_type, title=search_title
                            )
                        if match and match.get("title_matched") is False:
                            # 自动匹配不能拿标题不相关的候选硬凑：Emos 搜索「Brothers」
                            # 可能返回 Ang Probinsyano 等其他剧，再按同号集就传错片了。
                            logger.info(
                                "跳过标题不匹配的 Emos 候选: %s（搜索词: %s）",
                                match.get("video_title") or match.get("label") or "",
                                search_title,
                            )
                            match = None
                        if match:
                            reason = _filename_title_guard_reason(match, path.name)
                            if reason:
                                title_guard_error = reason
                                logger.info(
                                    "跳过标题不一致的 Emos 搜索候选: %s（搜索词: %s）",
                                    match.get("video_title") or match.get("label") or "",
                                    search_title,
                                )
                                match = None
                        if match:
                            break
                if not match and (media_type == "tv" or (media_type != "movie" and episode is not None)):
                    if title_guard_error:
                        errors.append(title_guard_error)
                    elif episode is None:
                        errors.append("未能从文件名解析出季/集号，无法定位到具体某一集")
                    else:
                        errors.append(
                            f"Emos 中没有「{title or tmdb_id}」S{season if season is not None else '?'}"
                            f"E{episode} 这一集，请先在 Emos 建集，或在「在线识别上传」里手动选择目标"
                        )
            except EmosApiError as exc:
                errors.append(str(exc))
            except Exception as exc:
                errors.append(f"查询 Emos 失败: {exc}")

        if match and not mapping_matched:
            guard_reason = _filename_title_guard_reason(match, path.name)
            if guard_reason:
                logger.warning(
                    "在线识别拦截错误目标: 文件=%s 目标=%r 标题=%r",
                    path.name,
                    match.get("item_id"),
                    match.get("video_title"),
                )
                errors.append(guard_reason)
                match = None

        return {
            "success": True,
            "file_path": str(path),
            "file_name": path.name,
            "file_size": path.stat().st_size,
            "metadata": {
                "tmdb_id": tmdb_id,
                "media_type": media_type,
                "title": title,
                "year": year,
                "season": season,
                "episode": episode,
                "quality_tags": metadata.get("quality_tags") or "",
                "release_group": metadata.get("release_group") or "",
            },
            "match": match,
            "candidates": candidates,
            "mapping_matched": mapping_matched,
            "file_kind": "subtitle" if is_subtitle else "video",
            "subtitles": [] if is_subtitle else [item.name for item in find_subtitle_files(path)],
            "error": "；".join(errors),
        }

    def recognize_many(self, paths: List[str], max_workers: int = 6) -> Dict[str, Any]:
        """批量识别（并发），显著加快整季/整部剧的识别速度"""
        unique: List[str] = []
        seen = set()
        for raw in paths or []:
            text = str(raw or "").strip()
            if text and text not in seen:
                seen.add(text)
                unique.append(text)
        if not unique:
            return {"success": True, "count": 0, "results": []}
        results: List[Optional[Dict[str, Any]]] = [None] * len(unique)
        workers = max(1, min(int(max_workers or 6), 12, len(unique)))

        def worker(index: int, raw_path: str) -> None:
            try:
                results[index] = self.recognize(raw_path)
            except Exception as exc:
                logger.warning("批量识别失败: %s - %s", raw_path, exc)
                results[index] = {
                    "success": False,
                    "file_path": raw_path,
                    "file_name": os.path.basename(raw_path),
                    "file_size": 0,
                    "metadata": {},
                    "match": None,
                    "candidates": [],
                    "mapping_matched": False,
                    "file_kind": "subtitle"
                    if raw_path.lower().endswith(tuple(SUBTITLE_EXTENSIONS))
                    else "video",
                    "subtitles": [],
                    "error": str(exc),
                }

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="online-recognize") as pool:
            futures = [pool.submit(worker, i, p) for i, p in enumerate(unique)]
            for future in futures:
                future.result()
        return {"success": True, "count": len(results), "results": results}

    @staticmethod
    def _match_from_recognized_video(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """把 ``/api/upload/video/recognize`` 的响应转换成上传目标"""
        if not isinstance(payload, dict):
            return None
        item_id = payload.get("item_id")
        if item_id in (None, ""):
            return None

        item_type = str(payload.get("item_type") or "").strip().lower()
        video_type = str(payload.get("video_type") or "").strip().lower()
        video_title = str(
            payload.get("video_title") or payload.get("title") or ""
        ).strip()
        season_number = _to_int(payload.get("video_season_number"))
        episode_number = _to_int(payload.get("video_episode_number"))
        episode_title = str(payload.get("video_episode_title") or "").strip()

        if item_type == "ve" or episode_number is not None:
            return {
                "item_type": item_type or "ve",
                "item_id": str(item_id),
                "label": episode_title or video_title,
                "kind": "episode",
                "season_number": season_number,
                "episode_number": episode_number,
                "title_matched": True,
                "video_title": video_title,
            }

        # 电视剧必须落到具体某一集；作品级 vl 不能作为上传目标。
        if video_type == "tv" and item_type != "ve":
            return None

        return {
            "item_type": item_type or "vl",
            "item_id": str(item_id),
            "label": video_title,
            "kind": "movie" if video_type == "movie" else "video",
            "title_matched": True,
            "video_title": video_title,
        }

    @staticmethod
    def _recognized_tmdb_guard_reason(
        client: EmosClient,
        recognized: Dict[str, Any],
        match: Dict[str, Any],
        expected_tmdb_id: Any,
    ) -> str:
        """用 TMDB ID 校验新识别接口的目标，拦截完全同名的动漫 / 电视剧误配"""
        expected = str(expected_tmdb_id or "").strip()
        video_id = (recognized or {}).get("video_id")
        if not expected or video_id in (None, ""):
            return ""

        items: List[Dict[str, Any]] = []
        try:
            page_method = getattr(client, "search_videos_page", None)
            list_method = getattr(client, "search_videos", None)
            if callable(page_method):
                payload = page_method(
                    video_id=video_id, page=1, page_size=10
                )
                items = [
                    item
                    for item in (payload.get("items") or [])
                    if isinstance(item, dict)
                ]
            elif callable(list_method):
                items = [
                    item
                    for item in (
                        list_method(video_id=video_id, page=1, page_size=10) or []
                    )
                    if isinstance(item, dict)
                ]
        except Exception as exc:
            logger.debug("校验 Emos 识别目标 TMDB ID 失败: %s", exc)
            return ""

        found = {
            str(item.get("tmdb_id") or "").strip()
            for item in items
            if item.get("tmdb_id") not in (None, "")
        }
        found.discard("")
        if found and expected not in found:
            label = (
                match.get("video_title")
                or match.get("label")
                or recognized.get("video_title")
                or video_id
            )
            return (
                f"Emos 文件名识别目标「{label}」的 TMDB ID 为 {sorted(found)}，"
                f"与文件匹配的 TMDB ID {expected} 不一致，请手动选择目标"
            )
        return ""

    @staticmethod
    def _pick_match(
        payload: Dict[str, Any],
        media_type: str,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        expected_titles: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """从 getVideoId 返回结果中挑选最合适的上传目标

        电视剧必须定位到具体某一集（ve）：季/集号对不上或接口未返回 episode_info 时返回 None，
        由调用方改用目录树兜底或给出明确提示，绝不退回整部剧（vl）/整季（vs），
        否则上传接口 /api/upload/video/base 会返回 404。
        """
        if not isinstance(payload, dict):
            return None

        payload_title = str(
            payload.get("title") or payload.get("video_title") or payload.get("video_list_name") or ""
        ).strip()
        expected = [
            str(item).strip()
            for item in (expected_titles or [])
            if str(item or "").strip()
        ]
        if payload_title and expected and not any(
            title_matches(payload_title, item) for item in expected
        ):
            logger.info(
                "拒绝 Emos 目标: 标题=%r 与期望标题=%s 不匹配",
                payload_title,
                expected,
            )
            return None

        # 只要不是电影且能确定集号，就按电视剧处理，必须定位到具体某一集
        is_tv = payload.get("video_type") == "tv" or (
            media_type != "movie" and episode is not None
        )

        episode_info = payload.get("episode_info") or {}
        if isinstance(episode_info, dict) and episode_info.get("item_id"):
            if is_tv:
                got_episode = _to_int(episode_info.get("episode_number"))
                got_season = _to_int(episode_info.get("season_number"))
                if episode is None or got_episode is None or got_episode != episode:
                    return None
                if season is not None and got_season is not None and got_season != season:
                    return None
                if str(episode_info.get("item_type") or "ve") != "ve":
                    return None
            return {
                "item_type": episode_info.get("item_type") or "ve",
                "item_id": str(episode_info.get("item_id")),
                "label": episode_info.get("episode_title") or payload.get("title") or "",
                "kind": "episode",
                "season_number": _to_int(episode_info.get("season_number")),
                "episode_number": _to_int(episode_info.get("episode_number")),
                "video_title": payload_title,
            }

        if media_type == "movie" or payload.get("video_type") == "movie":
            if payload.get("item_id"):
                return {
                    "item_type": payload.get("item_type") or "vl",
                    "item_id": str(payload.get("item_id")),
                    "label": payload.get("title") or payload.get("video_list_name") or "",
                    "kind": "movie",
                    "video_title": payload_title,
                }

        # 电视剧找不到具体某一集时不再退回整季/整剧，避免上传到错误目标
        if is_tv:
            return None

        season_info = payload.get("season_info") or {}
        if isinstance(season_info, dict) and season_info.get("item_id"):
            return {
                "item_type": season_info.get("item_type") or "vs",
                "item_id": str(season_info.get("item_id")),
                "label": season_info.get("season_title") or payload.get("title") or "",
                "kind": "season",
                "season_number": _to_int(season_info.get("season_number")),
                "video_title": payload_title,
            }

        if payload.get("item_id"):
            return {
                "item_type": payload.get("item_type") or "vl",
                "item_id": str(payload.get("item_id")),
                "label": payload.get("title") or "",
                "kind": "video",
                "video_title": payload_title,
            }
        return None

    @staticmethod
    def resolve_episode_from_tree(
        client: EmosClient,
        vl_id: Any,
        season: Optional[int],
        episode: Optional[int],
        expected_titles: Optional[List[str]] = None,
        video_title: str = "",
    ) -> Optional[Dict[str, Any]]:
        """getVideoId 未返回 episode_info 时，用视频目录树兜底定位具体某一集（ve）

        ``video_title`` 是 getVideoId 返回的作品标题。目录树兜底只能在这个标题
        与文件名识别结果一致时使用；否则错误 TMDB ID 指向别的作品后，按同季
        同集也能凑出一个 ve，最终把文件传到完全无关的剧。
        """
        if not vl_id or episode is None:
            return None
        payload_title = str(video_title or "").strip()
        expected = [
            str(item).strip()
            for item in (expected_titles or [])
            if str(item or "").strip()
        ]
        if payload_title and expected and not any(
            title_matches(payload_title, item) for item in expected
        ):
            logger.info(
                "拒绝目录树兜底: 目标标题=%r 与期望标题=%s 不匹配",
                payload_title,
                expected,
            )
            return None
        tree: List[Dict[str, Any]] = []
        try:
            tree = client.get_video_tree(video_id=vl_id)
        except Exception as exc:
            logger.debug("Emos 目录树兜底查询失败: %s", exc)
        narrowed = [
            item
            for item in (tree or [])
            if isinstance(item, dict) and str(item.get("item_id")) == str(vl_id)
        ]
        if not payload_title:
            for item in narrowed or tree:
                if isinstance(item, dict) and str(item.get("item_id")) == str(vl_id):
                    payload_title = str(item.get("title") or "").strip()
                    if payload_title:
                        break
        if payload_title and expected and not any(
            title_matches(payload_title, item) for item in expected
        ):
            logger.info(
                "拒绝目录树兜底: 目录树标题=%r 与期望标题=%s 不匹配",
                payload_title,
                expected,
            )
            return None
        match = OnlineUploadService._pick_from_candidates(
            narrowed or tree, season, episode, "tv"
        )
        if match:
            if payload_title:
                match["video_title"] = payload_title
            return match
        # Emos 里手动新增的集有时不会出现在目录树的嵌套结构里，
        # 再用 Emos 自己的季 / 集接口兜底查一次，避免「明明有集却匹配不到」。
        resolved = OnlineUploadService._resolve_episode_via_endpoints(
            client, vl_id, season, episode
        )
        if resolved and payload_title:
            resolved["video_title"] = payload_title
        return resolved

    @staticmethod
    def _resolve_episode_via_endpoints(
        client: EmosClient,
        vl_id: Any,
        season: Optional[int],
        episode: Optional[int],
    ) -> Optional[Dict[str, Any]]:
        """用 Emos 的季 / 集接口兜底定位具体某一集（ve）

        手动新增的集可能不在 /api/video/tree 的嵌套结构里，但能在
        /api/video/{id}/season 与 /api/video/{id}/episode 查到。
        只有集号命中且季号能对上（或全局唯一）时才返回，避免误选同号集。
        """
        if not vl_id or episode is None:
            return None
        season_numbers: List[Optional[int]] = []
        if season is not None:
            season_numbers.append(season)
        try:
            seasons = [
                item
                for item in (client.get_seasons(vl_id) or [])
                if isinstance(item, dict)
            ]
        except Exception as exc:
            logger.debug("Emos 季接口兜底查询失败: %s", exc)
            seasons = []
        for item in seasons:
            number = _to_int(item.get("season_number"))
            if number is not None and number not in season_numbers:
                season_numbers.append(number)
        if not season_numbers:
            season_numbers.append(None)

        matches: List[Dict[str, Any]] = []
        for number in season_numbers:
            try:
                episodes = client.get_episodes(vl_id, number) or []
            except Exception as exc:
                logger.debug("Emos 集接口兜底查询失败(S%s): %s", number, exc)
                continue
            for item in episodes:
                if not isinstance(item, dict):
                    continue
                if _to_int(item.get("episode_number")) != episode:
                    continue
                if not item.get("item_id"):
                    continue
                matches.append(
                    {
                        "item_type": item.get("item_type") or "ve",
                        "item_id": str(item.get("item_id")),
                        "label": item.get("episode_title") or "",
                        "kind": "episode",
                        "season_number": number,
                        "episode_number": episode,
                    }
                )
        if not matches:
            return None
        if season is not None:
            for match in matches:
                if match.get("season_number") == season:
                    return match
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _pick_from_candidates(
        candidates: List[Dict[str, Any]],
        season: Optional[int],
        episode: Optional[int],
        media_type: str,
        year: Optional[int] = None,
        title: Optional[str] = None,
        tmdb_id: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        """从目录树候选中挑选目标（没有 TMDB ID 时使用）

        去掉类型过滤兜底搜索时可能一次返回多个作品，这里优先在标题相关的
        候选里定位季/集，避免把别的剧的同名集号当成目标。
        """
        ordered: List[Dict[str, Any]] = []
        seen_ids = set()
        for video in candidates or []:
            if not isinstance(video, dict):
                continue
            item_id = str(video.get("item_id") or "")
            if item_id and item_id in seen_ids:
                continue
            if item_id:
                seen_ids.add(item_id)
            ordered.append(video)
        if media_type in {"movie", "tv"}:
            filtered: List[Dict[str, Any]] = []
            for video in ordered:
                raw_type = str(video.get("video_type") or "").strip().lower()
                is_movie = any(key in raw_type for key in ("movie", "film", "电影"))
                is_tv = any(key in raw_type for key in ("tv", "series", "电视剧"))
                if media_type == "movie" and is_tv and not is_movie:
                    continue
                if media_type == "tv" and is_movie and not is_tv:
                    continue
                filtered.append(video)
            if filtered:
                ordered = filtered
        expected_tmdb = str(tmdb_id or "").strip()
        if expected_tmdb:
            tmdb_matched = [
                video
                for video in ordered
                if str(video.get("tmdb_id") or "").strip() == expected_tmdb
            ]
            if tmdb_matched:
                ordered = tmdb_matched
        has_year_match = year is not None and any(
            _video_matches_year(video, year) for video in ordered
        )
        if has_year_match:
            matched_year = [
                video for video in ordered if _video_matches_year(video, year)
            ]
            rest_year = [
                video for video in ordered if not _video_matches_year(video, year)
            ]
            ordered = matched_year + rest_year
        if title:
            matched = [
                video
                for video in ordered
                if isinstance(video, dict) and _title_matches(video.get("title"), title)
            ]
            # 标题完全对不上时宁可返回 None，让用户手动选，也不能顺着候选
            # 列表拿另一部剧的同号集上传。中英文别名请通过 title_aliases /
            # 方括号译名提前加入搜索词，而不是在这里兜底。
            if not matched:
                logger.info(
                    "Emos 候选标题均不匹配 %r: %s",
                    title,
                    [
                        video.get("title")
                        for video in ordered[:8]
                        if isinstance(video, dict)
                    ],
                )
                return None
            ordered = matched
            if len(ordered) > 1:
                item_ids = {
                    str(video.get("item_id") or "")
                    for video in ordered
                    if video.get("item_id") not in (None, "")
                }
                if len(item_ids) > 1:
                    if year is not None:
                        year_matched = [
                            video
                            for video in ordered
                            if _video_matches_year(video, year)
                        ]
                        year_ids = {
                            str(video.get("item_id") or "")
                            for video in year_matched
                            if video.get("item_id") not in (None, "")
                        }
                        if len(year_ids) == 1:
                            ordered = year_matched
                            item_ids = year_ids
                    if len(item_ids) > 1:
                        logger.info(
                            "Emos 存在多个同名候选，无法自动区分作品: %s",
                            [
                                (video.get("title"), video.get("item_id"))
                                for video in ordered[:8]
                            ],
                        )
                        return None
        for video in ordered:
            if not isinstance(video, dict):
                continue
            seasons = [s for s in (video.get("seasons") or []) if isinstance(s, dict)]
            if media_type == "movie" or not seasons:
                item_id = video.get("item_id")
                if media_type == "movie" and item_id:
                    # 有年份命中的候选时优先它；一个都对不上就不再硬丢弃，退回第一部
                    if has_year_match and not _video_matches_year(video, year):
                        continue
                    return {
                        "item_type": video.get("item_type") or "vl",
                        "item_id": str(item_id),
                        "label": video.get("title") or "",
                        "kind": "movie",
                        "title_matched": True
                        if not title
                        else _title_matches(video.get("title"), title),
                        "video_title": video.get("title") or "",
                    }
                continue
            # 年份命中某季时优先选那季（多季剧按季标年份：S01=2024、S02=2026）
            if has_year_match:
                season_matched = [s for s in seasons if _matches_year(s, year)]
                if season_matched:
                    seasons = season_matched + [
                        s for s in seasons if not _matches_year(s, year)
                    ]
            for season_item in seasons:
                if not isinstance(season_item, dict):
                    continue
                season_number = _to_int(season_item.get("season_number"))
                if season is not None and season_number is not None and season_number != season:
                    continue
                episodes = season_item.get("episodes") or []
                if episode is not None:
                    for episode_item in episodes:
                        if not isinstance(episode_item, dict):
                            continue
                        if _to_int(episode_item.get("episode_number")) == episode and episode_item.get("item_id"):
                            label = episode_item.get("episode_title") or video.get("title") or ""
                            return {
                                "item_type": episode_item.get("item_type") or "ve",
                                "item_id": str(episode_item.get("item_id")),
                                "label": label,
                                "kind": "episode",
                                "season_number": season_number,
                                "episode_number": _to_int(episode_item.get("episode_number")),
                                "title_matched": True
                                if not title
                                else _title_matches(video.get("title"), title),
                                "video_title": video.get("title") or "",
                            }
                if episode is None and season_item.get("item_id"):
                    return {
                        "item_type": season_item.get("item_type") or "vs",
                        "item_id": str(season_item.get("item_id")),
                        "label": season_item.get("season_title") or video.get("title") or "",
                        "kind": "season",
                        "season_number": season_number,
                        "title_matched": True
                        if not title
                        else _title_matches(video.get("title"), title),
                        "video_title": video.get("title") or "",
                    }
        return None

    def pick_target(
        self,
        candidates: List[Dict[str, Any]],
        season: Optional[int] = None,
        episode: Optional[int] = None,
        media_type: str = "",
        year: Optional[int] = None,
        title: Optional[str] = None,
        tmdb_id: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        """公开的目标选择入口（在线识别与 Telegram 修正共用）"""
        return self._pick_from_candidates(
            candidates,
            season,
            episode,
            media_type,
            year=year,
            title=title,
            tmdb_id=tmdb_id,
        )

    def resolve_episode_from_candidates(
        self,
        candidates: List[Dict[str, Any]],
        season: Optional[int],
        episode: Optional[int],
        media_type: str = "",
        title: Optional[str] = None,
        tmdb_id: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        """按搜索结果候选的剧集 id 拉完整目录树，定位具体某一集

        搜索接口（尤其带 type 过滤时）返回的候选可能只有作品级信息、没有嵌套的
        季/集，导致明明存在的剧集被判成「未找到」。这里拿标题最相关的候选去查
        ``video_id`` 的完整目录树，再定位到具体某一集（ve）。
        """
        if episode is None:
            return None
        ordered = list(candidates or [])
        expected_tmdb = str(tmdb_id or "").strip()
        if expected_tmdb:
            tmdb_matched = [
                video
                for video in ordered
                if isinstance(video, dict)
                and str(video.get("tmdb_id") or "").strip() == expected_tmdb
            ]
            if tmdb_matched:
                ordered = tmdb_matched
        if title:
            matched = [
                video
                for video in ordered
                if isinstance(video, dict) and _title_matches(video.get("title"), title)
            ]
            if not matched:
                return None
            ordered = matched
        client = self.get_client()
        attempts = 0
        for video in ordered:
            if not isinstance(video, dict):
                continue
            vl_id = video.get("item_id")
            if not vl_id:
                continue
            attempts += 1
            if attempts > 5:
                break
            resolved = self.resolve_episode_from_tree(client, vl_id, season, episode)
            if resolved:
                resolved = dict(resolved)
                resolved["title_matched"] = (
                    True
                    if not title
                    else _title_matches(video.get("title"), title)
                )
                resolved["video_title"] = video.get("title") or ""
                return resolved
        return None

    def search_targets(
        self,
        video_type: Optional[str] = None,
        title: Optional[str] = None,
        todb_id: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """在线搜索 Emos 视频目录树（识别候选）"""
        if not (title or todb_id):
            return []
        client = self.get_client()
        tree = client.get_video_tree(video_type=video_type, title=title, todb_id=todb_id)
        if not tree and video_type:
            # Emos 的 type 过滤值不稳定（带 type=tv 时可能什么都搜不到），
            # 去掉类型再搜一次兜底，否则 TG 回复修正会误报「未在 Emos 中找到匹配条目」
            logger.debug("带 video_type=%s 搜索无结果，去掉类型重试: %s", video_type, title)
            tree = client.get_video_tree(title=title, todb_id=todb_id)
        results: List[Dict[str, Any]] = []
        seen_ids = set()
        for item in tree:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("item_id") or "")
            if item_id and item_id in seen_ids:
                continue
            if item_id:
                seen_ids.add(item_id)
            results.append(
                {
                    "title": item.get("title") or "",
                    "video_type": item.get("video_type") or "",
                    "item_type": item.get("item_type") or "vl",
                    "item_id": str(item.get("item_id") or ""),
                    "tmdb_id": item.get("tmdb_id"),
                    "todb_id": item.get("todb_id"),
                    "date_air": item.get("date_air") or "",
                    "has_media": bool(item.get("has_media")),
                    "kind": "video",
                    "seasons": self._shape_seasons(item.get("seasons")),
                }
            )
        self._merge_search_video_results(
            client,
            results,
            video_type=video_type,
            title=title,
            todb_id=todb_id,
        )
        self._fill_missing_seasons(client, results)
        return results

    @staticmethod
    def _merge_search_video_results(
        client: EmosClient,
        results: List[Dict[str, Any]],
        video_type: Optional[str],
        title: Optional[str],
        todb_id: Optional[Any],
        page_size: int = 50,
        max_results: int = 200,
    ) -> None:
        """把 ``/api/video/search`` 的分页候选合并进目录树结果

        ``/api/video/tree`` 在部分剧集上只返回少量结果；带 total / page 的
        搜索接口更完整，用来补齐 Telegram 与网页端的作品候选。
        """
        page_method = getattr(client, "search_videos_page", None)
        list_method = getattr(client, "search_videos", None)
        if not callable(page_method) and not callable(list_method):
            return

        seen_ids = {
            str(item.get("item_id") or "")
            for item in results
            if item.get("item_id") not in (None, "")
        }
        page = 1
        while len(results) < max_results and page <= 20:
            try:
                if callable(page_method):
                    payload = page_method(
                        video_type=video_type,
                        title=title,
                        todb_id=todb_id,
                        page=page,
                        page_size=page_size,
                    )
                    items = [
                        item
                        for item in (payload.get("items") or [])
                        if isinstance(item, dict)
                    ]
                    total = _to_int(payload.get("total"))
                else:
                    items = [
                        item
                        for item in (
                            list_method(
                                video_type=video_type,
                                title=title,
                                todb_id=todb_id,
                                page=page,
                                page_size=page_size,
                            )
                            or []
                        )
                        if isinstance(item, dict)
                    ]
                    total = None
            except Exception as exc:
                logger.debug("合并 Emos 搜索分页结果失败(page=%s): %s", page, exc)
                break
            if not items:
                break

            added = 0
            for item in items:
                item_id = str(item.get("video_id") or item.get("item_id") or "")
                if item_id and item_id in seen_ids:
                    continue
                if item_id:
                    seen_ids.add(item_id)
                results.append(
                    {
                        "title": item.get("video_title") or item.get("title") or "",
                        "video_type": item.get("video_type") or "",
                        "item_type": item.get("item_type") or "vl",
                        "item_id": item_id,
                        "tmdb_id": item.get("tmdb_id"),
                        "todb_id": item.get("todb_id"),
                        "date_air": item.get("date_air") or "",
                        "has_media": bool(item.get("has_media")),
                        "kind": "video",
                        "seasons": [],
                    }
                )
                added += 1

            target_total = min(total or max_results, max_results)
            if len(results) >= target_total or added == 0:
                break
            if total is None and len(items) < page_size:
                break
            page += 1

    @staticmethod
    def _shape_seasons(raw_seasons: Any) -> List[Dict[str, Any]]:
        """把 Emos 目录树里的季 / 集整理成前端使用的结构"""
        shaped: List[Dict[str, Any]] = []
        for season in raw_seasons or []:
            if not isinstance(season, dict):
                continue
            shaped.append(
                {
                    "season_number": season.get("season_number"),
                    "season_title": season.get("season_title") or "",
                    "date_air": _pick_date(season),
                    "item_type": season.get("item_type") or "vs",
                    "item_id": str(season.get("item_id") or ""),
                    "episodes_count": season.get("episodes_count")
                    or len(season.get("episodes") or []),
                    "episodes": [
                        {
                            "episode_number": episode.get("episode_number"),
                            "episode_title": episode.get("episode_title") or "",
                            "date_air": _pick_date(episode),
                            "item_type": episode.get("item_type") or "ve",
                            "item_id": str(episode.get("item_id") or ""),
                            "has_media": bool(episode.get("has_media")),
                        }
                        for episode in (season.get("episodes") or [])
                        if isinstance(episode, dict)
                    ],
                }
            )
        return shaped

    @staticmethod
    def _fill_missing_seasons(
        client: EmosClient,
        results: List[Dict[str, Any]],
        limit: int = 3,
    ) -> None:
        """目录树没带季 / 集时，用 Emos 季 / 集接口补齐

        手动新增的季 / 集有时不会出现在 ``/api/video/tree`` 的嵌套结构里，
        补齐后网页端搜索才能选到具体某一集（ve）来建「剧集集数映射」。
        只补前 ``limit`` 个候选，避免一次搜索打太多接口。
        """
        budget = limit
        for item in results:
            if budget <= 0:
                break
            if item.get("seasons"):
                continue
            if re.search(r"movie|电影", str(item.get("video_type") or ""), re.I):
                continue
            vl_id = item.get("item_id")
            if not vl_id:
                continue
            budget -= 1
            try:
                seasons = [
                    season
                    for season in (client.get_seasons(vl_id) or [])
                    if isinstance(season, dict)
                ]
            except Exception as exc:
                logger.debug("补齐季列表失败(vl=%s): %s", vl_id, exc)
                continue
            raw: List[Dict[str, Any]] = []
            for season in seasons:
                number = _to_int(season.get("season_number"))
                try:
                    episodes = [
                        episode
                        for episode in (client.get_episodes(vl_id, number) or [])
                        if isinstance(episode, dict)
                    ]
                except Exception as exc:
                    logger.debug("补齐集列表失败(vl=%s S%s): %s", vl_id, number, exc)
                    episodes = []
                raw.append({**season, "episodes": episodes})
            shaped = OnlineUploadService._shape_seasons(raw)
            if shaped:
                item["seasons"] = shaped

    def video_base(self, item_type: str, item_id: Any) -> Dict[str, Any]:
        """获取上传目标详情"""
        return self.get_client().get_video_base(item_type, item_id)

    def save_internal(
        self,
        item_type: str,
        item_id: Any,
        file_path: str,
        file_size: int,
        path_type: Optional[str] = None,
        upload_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        """内部入库（文件已在 Emos 存储上）"""
        online = self._online_config()
        return self.get_client().save_internal(
            item_type=item_type,
            item_id=item_id,
            path_type=path_type or str(online.get("path_type") or "local_emos_1"),
            file_path=file_path,
            file_size=file_size,
            upload_username=upload_username,
        )

    # ------------------------------------------------------------------
    # 上传任务
    # ------------------------------------------------------------------

    def create_tasks(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """批量创建上传任务"""
        created: List[Dict[str, Any]] = []
        duplicates: List[Dict[str, Any]] = []
        errors: List[str] = []
        for item in items or []:
            try:
                task = self.create_task(item)
                if task.get("duplicate"):
                    duplicates.append(task)
                else:
                    created.append(task)
            except Exception as exc:
                errors.append(f"{item.get('file_path', '')}: {exc}")
                self._notify_failure(
                    {
                        "file_path": item.get("file_path"),
                        "file_name": os.path.basename(str(item.get("file_path") or "")),
                        "title": item.get("title"),
                        "media_type": item.get("media_type"),
                        "item_type": item.get("item_type"),
                        "item_id": item.get("item_id"),
                        "storage": item.get("storage"),
                        "season_number": item.get("season_number"),
                        "episode_number": item.get("episode_number"),
                    },
                    str(exc),
                    header="上传任务创建失败",
                )
        return {
            "success": not errors,
            "tasks": created,
            "duplicates": duplicates,
            "errors": errors,
        }

    def _find_duplicate_task(self, file_path: str) -> Optional[OnlineUploadTask]:
        """查找同一文件的进行中 / 已完成任务，避免重复上传"""
        with self._lock:
            for task in self._tasks.values():
                if task.file_path != file_path:
                    continue
                if task.status in {"queued", "uploading", "completed"}:
                    return task
        return None

    def create_task(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """创建单个上传任务并开始后台上传"""
        path = self.resolve(str(item.get("file_path") or ""))
        if not path.is_file():
            raise FileNotFoundError(f"文件不存在: {path}")

        duplicate = self._find_duplicate_task(str(path))
        if duplicate is not None:
            payload = duplicate.to_dict()
            payload["duplicate"] = True
            payload["duplicate_reason"] = (
                "该文件已有上传任务正在进行"
                if duplicate.status in {"queued", "uploading"}
                else "该文件已上传完成，如需重传请先删除对应任务记录"
            )
            return payload

        item_type = str(item.get("item_type") or "").strip()
        item_id = str(item.get("item_id") or "").strip()
        if not item_type or not item_id:
            raise ValueError("缺少上传目标（item_type / item_id）")

        media_type = str(item.get("media_type") or "").strip().lower()
        season_number = _to_int(item.get("season_number"))
        episode_number = _to_int(item.get("episode_number"))
        # 电视剧上传到「整部作品（vl）/ 整季（vs）」时 Emos 的 /api/upload/video/base
        # 会返回 404，这里按季/集号自动纠正到具体某一集（ve）
        item_type, item_id, season_number, episode_number = self._resolve_episode_target(
            item_type, item_id, media_type, season_number, episode_number
        )

        emos = self._emos_config()
        storage = str(item.get("storage") or emos.get("file_storage") or "internal").strip() or "internal"
        stat = path.stat()
        task = OnlineUploadTask(
            id=uuid.uuid4().hex[:12],
            file_path=str(path),
            file_name=path.name,
            file_size=stat.st_size,
            item_type=item_type,
            item_id=item_id,
            storage=storage,
            title=str(item.get("title") or ""),
            media_type=str(item.get("media_type") or ""),
            season_number=season_number,
            episode_number=episode_number,
            total_bytes=stat.st_size,
        )
        with self._lock:
            if len(self._tasks) >= MAX_TASKS:
                for old_id in list(self._tasks)[:50]:
                    if self._tasks[old_id].status in {"completed", "failed"}:
                        self._tasks.pop(old_id, None)
            self._tasks[task.id] = task
        self._executor.submit(self._run_task, task.id)
        return task.to_dict()

    def _resolve_episode_target(
        self,
        item_type: str,
        item_id: str,
        media_type: str,
        season_number: Optional[int],
        episode_number: Optional[int],
    ) -> Tuple[str, str, Optional[int], Optional[int]]:
        """把「整部作品（vl）/ 整季（vs）」纠正到具体某一集（ve）

        手动选片 / 搜索结果里如果选中了整部作品，电视剧的上传接口会返回 404。
        这里有季/集号时用 Emos 目录树自动定位到 ve；定位不到就明确报错，
        而不是让它去撞 404（电影仍然允许直接传 vl）。
        """
        if item_type not in {"vl", "vs"}:
            return item_type, item_id, season_number, episode_number
        if media_type == "movie":
            return item_type, item_id, season_number, episode_number
        if episode_number is None:
            if media_type == "tv":
                # 没有集号就没法定位到 ve，与其让它去撞 404，不如直接说清楚
                raise ValueError(
                    "电视剧必须选到具体某一集（ve）：当前选择的是整部作品/整季，"
                    "请在「在线识别上传」中展开季/集后选择对应剧集"
                )
            return item_type, item_id, season_number, episode_number

        try:
            resolved = self.resolve_episode_from_tree(
                self.get_client(), item_id, season_number, episode_number
            )
        except Exception as exc:
            logger.debug("定位具体剧集失败: %s", exc)
            resolved = None

        if not resolved or not resolved.get("item_id"):
            label = (
                f"S{season_number if season_number is not None else '?'}"
                f"E{episode_number}"
            )
            raise ValueError(
                f"电视剧必须选到具体某一集（ve）：未在 Emos 目录树中找到 {label}，"
                "请在「在线识别上传」中展开季/集后选择对应剧集"
            )

        resolved_season = _to_int(resolved.get("season_number"))
        resolved_episode = _to_int(resolved.get("episode_number"))
        return (
            str(resolved.get("item_type") or "ve"),
            str(resolved.get("item_id")),
            resolved_season if resolved_season is not None else season_number,
            resolved_episode if resolved_episode is not None else episode_number,
        )

    def list_tasks(self) -> List[Dict[str, Any]]:
        """按创建时间倒序列出任务"""
        with self._lock:
            tasks = sorted(self._tasks.values(), key=lambda item: item.created_at, reverse=True)
            return [task.to_dict() for task in tasks]

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            task = self._tasks.get(task_id)
            return task.to_dict() if task else None

    def retry_task(self, task_id: str) -> Dict[str, Any]:
        """重试失败任务"""
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise KeyError("任务不存在")
            if task.status == "uploading":
                raise RuntimeError("任务正在上传中")
            task.status = "queued"
            task.stage = "等待重试"
            task.progress = 0.0
            task.uploaded_bytes = 0
            task.error = ""
            task.updated_at = _now()
        self._executor.submit(self._run_task, task_id)
        return self.get_task(task_id) or {}

    def delete_task(self, task_id: str) -> bool:
        """删除任务记录，并停止该文件的 Telegram 报错提醒"""
        with self._lock:
            task = self._tasks.pop(task_id, None)
        if task is None:
            return False
        self._clear_error(task.file_path)
        return True

    def clear_finished(self) -> int:
        """清空已完成/失败的任务，并停止其 Telegram 报错提醒"""
        with self._lock:
            removable = [tid for tid, task in self._tasks.items() if task.status in {"completed", "failed"}]
            removed = [self._tasks.pop(tid, None) for tid in removable]
        for task in removed:
            if task is not None:
                self._clear_error(task.file_path)
        return len([task for task in removed if task is not None])

    def delete_tasks_for_file(self, file_path: str) -> int:
        """删除某个文件的全部任务记录，并停止其 Telegram 报错提醒（供 TG 回复「删除」）"""
        raw = str(file_path or "").strip()
        if not raw:
            return 0
        try:
            target = str(self.resolve(raw))
        except Exception:
            target = raw
        with self._lock:
            removable = [
                tid
                for tid, task in self._tasks.items()
                if str(task.file_path) in (target, raw)
            ]
            removed = [self._tasks.pop(tid, None) for tid in removable]
        for task in removed:
            if task is not None:
                self._clear_error(task.file_path)
        # 即使没有任务记录，也要清掉该文件遗留的报错提醒
        self._clear_error(target)
        return len([task for task in removed if task is not None])

    def _update_task(self, task_id: str, **changes: Any) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return
            for key, value in changes.items():
                setattr(task, key, value)
            task.updated_at = _now()

    def _notify_failure(self, context: Dict[str, Any], error: str, header: str = "上传失败") -> None:
        """上传失败时推送 Telegram 报错信息（推送失败不影响主流程）"""
        try:
            from .telegram_bot import TelegramBotService

            TelegramBotService.instance().notify_error(context or {}, error, header=header)
        except Exception as exc:
            logger.debug("推送 Telegram 报错信息失败: %s", exc)

    def _clear_error(self, file_path: Any) -> None:
        """上传成功后停止该文件的 Telegram 定时报错提醒"""
        try:
            from .telegram_bot import TelegramBotService

            TelegramBotService.instance().clear_error(str(file_path or ""))
        except Exception as exc:
            logger.debug("清除 Telegram 报错提醒失败: %s", exc)

    def _run_task(self, task_id: str) -> None:
        """后台执行上传"""
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return
            snapshot = task.to_dict()

        self._update_task(task_id, status="uploading", stage="准备上传", progress=0.0, error="")

        def on_progress(progress: float, uploaded: int, total: int, status: str) -> None:
            self._update_task(
                task_id,
                progress=progress,
                uploaded_bytes=uploaded,
                total_bytes=total,
                status="completed" if status == "completed" else ("failed" if status == "failed" else "uploading"),
                stage="上传中" if status == "uploading" else ("已完成" if status == "completed" else "上传失败"),
            )

        try:
            emos = self._emos_config()
            metadata: Dict[str, Any] = {}
            online = self._online_config()
            is_subtitle = str(snapshot.get("file_path") or "").lower().endswith(
                tuple(SUBTITLE_EXTENSIONS)
            )
            if not is_subtitle and bool(online.get("probe_enabled", True)):
                try:
                    metadata = probe_summary_for_upload(self.probe(snapshot["file_path"]))
                except Exception as exc:
                    logger.warning("ffprobe 校验失败（忽略）: %s", exc)

            uploader = RobustEmosVideoUploader(
                auth_token=self._token(),
                base_url=self._base_url(),
                chunk_size_mb=int(emos.get("chunk_size_mb") or DEFAULT_CHUNK_MB),
                upload_concurrency=int(
                    emos.get("upload_concurrency") or DEFAULT_UPLOAD_CONCURRENCY
                ),
                upload_subtitles=bool(emos.get("upload_subtitles", True)),
                telegram_config=self._config.get("telegram") or {},
                progress_callback=on_progress,
            )
            try:
                self._update_task(task_id, stage="获取上传凭证")
                if is_subtitle:
                    result = uploader.upload_subtitle(
                        snapshot["file_path"],
                        snapshot["item_type"],
                        snapshot["item_id"],
                        snapshot["storage"],
                    )
                else:
                    result = uploader.upload_video(
                        snapshot["file_path"],
                        snapshot["item_type"],
                        snapshot["item_id"],
                        snapshot["storage"],
                        metadata=metadata or None,
                    )
            finally:
                uploader.close()
            if result and result.get("deferred"):
                # Emos 限制一周内不能重复上传，而目标条目下又找不到该文件：
                # 不能算成功，短时间内重试也无意义，如实报失败并保留本地文件
                reason = str(result.get("reason") or "Emos 暂不允许上传该资源")
                self._update_task(
                    task_id, status="failed", stage="上传被 Emos 拒绝", error=reason
                )
                self._notify_failure(snapshot, reason)
            elif result:
                self._clear_error(snapshot.get("file_path"))
                if is_subtitle:
                    deleted, delete_note = self._delete_source_if_configured(snapshot["file_path"])
                    self._update_task(
                        task_id,
                        status="completed",
                        stage="字幕已上传" + delete_note,
                        progress=100.0,
                        uploaded_bytes=snapshot["file_size"],
                        total_bytes=snapshot["file_size"],
                        media_id=str(result.get("subtitle_id") or ""),
                        original_deleted=deleted,
                        error="",
                    )
                else:
                    # 上传成功后按配置处理原文件（手动选片 / 自动上传 / Telegram 修正三条链路一致）
                    deleted, delete_note = self._delete_source_if_configured(snapshot["file_path"])
                    if deleted:
                        self._delete_uploaded_subtitles(result)
                    subtitle_note = self._subtitle_stage_note(result.get("subtitles"))
                    base_stage = (
                        "已完成（Emos 已存在，跳过上传）"
                        if result.get("skipped")
                        else "已完成"
                    )
                    self._update_task(
                        task_id,
                        status="completed",
                        stage=base_stage + subtitle_note + delete_note,
                        progress=100.0,
                        uploaded_bytes=snapshot["file_size"],
                        total_bytes=snapshot["file_size"],
                        file_id=str(result.get("file_id") or ""),
                        media_id=str(result.get("media_id") or ""),
                        original_deleted=deleted,
                        error="",
                    )
            else:
                reason = str(getattr(uploader, "last_error", "") or "上传失败，请查看日志")
                self._update_task(task_id, status="failed", stage="上传失败", error=reason)
                self._notify_failure(snapshot, reason)
        except Exception as exc:
            logger.error("在线识别上传失败: %s", exc)
            self._update_task(task_id, status="failed", stage="上传失败", error=str(exc))
            self._notify_failure(snapshot, str(exc))
