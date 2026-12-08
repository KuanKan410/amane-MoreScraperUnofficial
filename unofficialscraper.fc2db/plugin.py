"""fc2db.net —— FC2 元数据源（按番号直取作品页，含女优「別名義」）。

站点：https://fc2db.net
路由：``/work/<FC2 数字>/`` 作品页；``/actress/<id>/`` 女优页。
反爬：HTTP 快路径 + 内联 CDP 浏览器过 Cloudflare（复用 fc2ppvdb 的实现）。
形态：WordPress 服务端渲染，作品页带 ``VideoObject`` JSON-LD。
"""

from __future__ import annotations

import asyncio
import base64
import html as _html
import importlib
import json
import os
import random
import re
import shutil
import socket
import struct
import subprocess  # noqa: F401 - 内联 CDP 客户端需要
import sys
import tempfile
import threading
import time
import unicodedata
import weakref
from pathlib import Path
from typing import Any
from urllib.request import ProxyHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field


# ---- 宿主 SDK 握手 ----

# 不能直接 ``from amane.plugin import ...``：宿主判定插件是否合法时用的是
# ``amane.plugins.api.FilmSourcePlugin`` 这个具体对象，而 ``amane.plugin`` 只是
# 再导出壳；打包版（PyInstaller）下两条路径可能解析到不同的类对象，
# ``issubclass()`` 为假，宿主报 "plugin.py must define a FilmSourcePlugin ...
# subclass named Plugin"——即便插件代码完全正确。
# 解法与 supjav / fc2ppvdb / javarchive 插件一致：按优先级走
# ``importlib.import_module``，优先命中宿主自己在用的模块。

_SDK_API_NAMES = (
    "FailureReason",
    "FetchOptions",
    "FilmSourcePlugin",
    "FilmSourceProvider",
    "MediaMetadata",
    "PluginContext",
    "RequestError",
    "SearchQuery",
    "SourceCapability",
    "SourceDescriptor",
    "SourceError",
    "WebClient",
)

# (模块, 该模块负责提供的名字) —— 顺序即优先级
_API_PLAN = (
    ("amane.plugins.api", (
        "FilmSourcePlugin", "FilmSourceProvider", "PluginContext", "ConnectivityOutcome")),
    ("amane.plugins.models", ("SourceCapability", "SourceDescriptor")),
    ("amane.net.errors", ("FailureReason", "SourceError", "RequestError")),
    ("amane.net.http", ("WebClient",)),
    ("amane.crawlers.models", ("MediaMetadata", "SearchQuery", "FetchOptions")),
    ("amane.plugin", (*_SDK_API_NAMES, "ConnectivityOutcome")),  # 兜底：作者 SDK 壳
)


def _load_host_api() -> tuple[dict[str, object], list[str], list[str]]:
    """按优先级把插件 API 凑齐，返回 (名字 -> 对象, 诊断行, 缺失的名字)。"""
    found: dict[str, object] = {}
    notes: list[str] = []
    for module_name, provided in _API_PLAN:
        try:
            module = importlib.import_module(module_name)
        except BaseException as exc:  # 任何一种失败都只记一笔，继续尝试后面的模块
            notes.append(f"[x] {module_name}: {type(exc).__name__}: {exc}")
            continue
        notes.append(f"[v] {module_name}: {getattr(module, '__file__', '?')}")
        for name in provided:
            if name in found or not hasattr(module, name):
                continue
            found[name] = getattr(module, name)
    missing = [name for name in _SDK_API_NAMES if name not in found]
    return found, notes, missing


_API, _IMPORT_NOTES, _MISSING_API = _load_host_api()

# 连通性探测类型。旧版宿主没有这个类时保持 None，check_connectivity 退回宿主默认探测。
ConnectivityOutcome = _API.get("ConnectivityOutcome")


def _write_import_report() -> None:
    """把导入实况写进插件目录，便于核对基类身份；任何异常都不允许影响加载。"""
    try:
        canonical: object | None = None
        try:
            canonical = importlib.import_module("amane.plugins.api").FilmSourcePlugin
        except BaseException:
            pass
        base = _API.get("FilmSourcePlugin")
        lines = [
            "# amane 插件导入实况（排查加载失败时先看这个文件）",
            f"插件文件 : {__file__}",
            f"Python   : {sys.version.split()[0]}",
            f"frozen   : {getattr(sys, 'frozen', None)}",
            f"执行文件 : {getattr(sys, 'executable', '?')}",
            f"amane    : {getattr(sys.modules.get('amane'), '__file__', '未导入')}",
            "",
            "## 候选模块导入结果",
            *_IMPORT_NOTES,
            "",
            "## 基类身份",
            f"本插件用的 FilmSourcePlugin   = {base!r}",
            f"宿主 manager 比对用的那个     = {canonical!r}",
            f"两者是同一对象                = {base is canonical}",
            "",
            "## 缺失的名字",
            "（无）" if not _MISSING_API else ", ".join(_MISSING_API),
        ]
        Path(__file__).with_name("import-report.txt").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
    except BaseException:
        pass


_write_import_report()

if _MISSING_API:  # pragma: no cover - 只有宿主 API 与插件不兼容时才会走到
    raise ImportError(
        "amane 插件 API 不完整，缺少: "
        + ", ".join(_MISSING_API)
        + "；诊断: "
        + " | ".join(_IMPORT_NOTES)
    )

FailureReason = _API["FailureReason"]
FetchOptions = _API["FetchOptions"]
FilmSourcePlugin = _API["FilmSourcePlugin"]
FilmSourceProvider = _API["FilmSourceProvider"]
MediaMetadata = _API["MediaMetadata"]
PluginContext = _API["PluginContext"]
RequestError = _API["RequestError"]
SearchQuery = _API["SearchQuery"]
SourceCapability = _API["SourceCapability"]
SourceDescriptor = _API["SourceDescriptor"]
SourceError = _API["SourceError"]
WebClient = _API["WebClient"]


# ---------- 站点常量 ----------

BASE = "https://fc2db.net"

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# FC2 番号 → 数字。容忍 FC2-PPV-3125926 / FC2-3125926 / FC2PPV 3125926
_FC2_RE = re.compile(r"^FC2(?:[-_\s]?PPV)?[-_\s]*(\d{4,9})$", re.I)
_SPACE_RE = re.compile(r"\s+")


def _digits(number: str) -> str | None:
    """``FC2-PPV-3125926`` / ``FC2-3125926`` / ``3125926`` → ``"3125926"``。"""
    raw = (number or "").strip()
    if not raw:
        return None
    m = _FC2_RE.match(raw)
    if m:
        return m.group(1)
    if raw.isdigit() and 4 <= len(raw) <= 9:
        return raw
    tail = re.findall(r"\d{4,9}", raw.replace(" ", ""))
    return tail[-1] if tail else None


def _norm_duration(value) -> int | None:
    """``01:03:21`` → 63；``28:47`` → 28；``90`` → 90；非法 → None。

    fc2db 的时长既有 ``HH:MM:SS`` 也有 ``MM:SS``；两段格式是分:秒，
    不能当成小时。秒段向上凑整到分，``00:xx`` 这类纯秒数至少记 1 分。
    """
    if isinstance(value, int):
        return value if value > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    iso = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", text, re.I)
    if iso:
        hours = int(iso.group(1) or 0)
        minutes = int(iso.group(2) or 0)
        seconds = int(iso.group(3) or 0)
        total = hours * 60 + minutes
        if total == 0 and seconds > 0:
            total = 1
        return total or None
    parts = text.split(":")
    try:
        if len(parts) == 3:
            h, m, s = (int(x) for x in parts)
            return h * 60 + m if h >= 0 and 0 <= m < 60 else None
        if len(parts) == 2:
            m, s = (int(x) for x in parts)
            if m < 0 or not (0 <= s < 60):
                return None
            mins = m if m > 0 else (1 if s > 0 else 0)
            return mins if mins > 0 else None
        if parts[0].isdigit():
            n = int(parts[0])
            return n if n > 0 else None
    except Exception:  # noqa: BLE001
        pass
    return None


def _norm_name(text: str) -> str:
    """别名去重用的归一化：NFKC + 折叠空白 + casefold。"""
    s = unicodedata.normalize("NFKC", text or "")
    return _SPACE_RE.sub(" ", s).strip().casefold()


def _split_aliases(raw: str) -> list[str]:
    """``すがわらゆうり / 一ノ瀬かえで`` → 两个名字，保持顺序去重。"""
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"\s*[/／]\s*", raw or ""):
        name = _SPACE_RE.sub(" ", part).strip()
        key = _norm_name(name)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


_CHALLENGE_MARKERS = (
    "one moment, please",
    "少々お待ちください",
    "just a moment",
    "checking your browser",
    "_cf_chl_opt",
    "cf-chl",
)


def _is_challenge(text: str) -> bool:
    """页面是不是 Cloudflare 挑战页（HTTP 200 也可能是挑战）。"""
    low = (text or "")[:8000].lower()
    return any(marker in low for marker in _CHALLENGE_MARKERS)


_AGE_GATE_MARKERS = (
    "<title>年齢確認</title>",
    "このサイトには成人向けの表現",
    "__verify_age__",
)


def _is_age_gate(text: str) -> bool:
    """页面是不是站点的年龄确认页（不是 Cloudflare 挑战）。"""
    head = (text or "")[:8000]
    return any(marker in head for marker in _AGE_GATE_MARKERS)


# ---------- 纯函数：文本 / 作品页解析 ----------

_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_JSONLD_RE = re.compile(
    r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', re.S | re.I
)
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S | re.I)
_PAGE_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_NUMBER_RE = re.compile(r"商品ID\s*</dt>\s*<dd>\s*(\d+)\s*</dd>", re.S | re.I)
_RELEASE_RE = re.compile(r"販売日\s*</dt>\s*<dd>\s*([^<]+?)\s*</dd>", re.S | re.I)
_RUNTIME_RE = re.compile(r"収録時間\s*</dt>\s*<dd>\s*([^<]+?)\s*</dd>", re.S | re.I)
_RUNTIME_TEXT_RE = re.compile(r"収録時間[：:]\s*([0-9]+(?::[0-9]{1,2}){0,2})")
_SELLER_DD_RE = re.compile(r"作品販売者\s*</dt>\s*<dd[^>]*>(.*?)</dd>", re.S | re.I)
_SELLER_LINK_RE = re.compile(
    r'<a[^>]+href="[^"]*/seller/[^"]*"[^>]*>(.*?)</a>', re.S | re.I
)
_TAG_RE = re.compile(
    r'<a[^>]+href="[^"]*/work-tags/[^"]*"[^>]*>(.*?)</a>', re.S | re.I
)
_ACTRESS_LINK_RE = re.compile(
    r'<a[^>]+href="[^"]*/actress/(\d+)/[^"]*"[^>]*>(.*?)</a>', re.S | re.I
)
_OG_IMAGE_RE = re.compile(
    r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', re.S | re.I
)
_OG_IMAGE_RE_R = re.compile(
    r'<meta[^>]+content="([^"]+)"[^>]+property="og:image"', re.S | re.I
)
_TITLE_PREFIX_RE = re.compile(r"^\s*\[FC2-PPV-\d+\]\s*", re.I)
_PAGE_TITLE_SUFFIX_RE = re.compile(r"\s*[–-]\s*FC2DB\s*$", re.I)
_IMAGE_BAD_PREFIX = ("data:", "javascript:")


def _strip_tags(fragment: str) -> str:
    return _TAG_STRIP_RE.sub(" ", fragment or "")


def _squash(text: str) -> str:
    return _SPACE_RE.sub(" ", (text or "")).strip()


def _text_of(fragment: str) -> str:
    """去标签 + 解 HTML 实体 + 折叠空白。"""
    return _squash(_html.unescape(_strip_tags(fragment)))


def _clean_image(url: str | None) -> str | None:
    s = _squash(url or "")
    if not s or s.lower().startswith(_IMAGE_BAD_PREFIX):
        return None
    return s


def _extract_jsonld(html: str) -> dict | None:
    """取出第一个 ``VideoObject`` JSON-LD；损坏的脚本跳过。"""
    for match in _JSONLD_RE.finditer(html or ""):
        try:
            data = json.loads(match.group(1))
        except Exception:  # noqa: BLE001 - 页面偶尔带坏 JSON
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "VideoObject":
                return item
    return None


def _dedupe_names(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        name = _squash(item)
        key = _norm_name(name)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


def _actress_from_ld(actor) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for item in actor if isinstance(actor, list) else []:
        if not isinstance(item, dict):
            continue
        name = _squash(item.get("name") or "")
        url = str(item.get("url") or "")
        m = re.search(r"/actress/(\d+)/", url)
        if not name or name == "不明" or not m:
            continue
        aid = m.group(1)
        if aid in seen:
            continue
        seen.add(aid)
        out.append({"id": aid, "name": name})
    return out


def _actress_from_html(html: str) -> list[dict]:
    marker = html.find("出演女優")
    block = html[marker: marker + 4000] if marker >= 0 else html
    out: list[dict] = []
    seen: set[str] = set()
    for aid, raw_name in _ACTRESS_LINK_RE.findall(block):
        name = _text_of(raw_name)
        if not name or name == "不明" or aid in seen:
            continue
        seen.add(aid)
        out.append({"id": aid, "name": name})
    return out


def extract_work_fields(html: str) -> dict:
    """解析作品页；JSON-LD 优先，HTML 回退。永不因缺字段抛异常。"""
    text = html or ""
    ld = _extract_jsonld(text) or {}

    h1 = _H1_RE.search(text)
    title = _text_of(h1.group(1)) if h1 else ""
    title = _TITLE_PREFIX_RE.sub("", title).strip()
    if not title:
        tm = _PAGE_TITLE_RE.search(text)
        if tm:
            title = _PAGE_TITLE_SUFFIX_RE.sub("", _text_of(tm.group(1))).strip()

    nm = _NUMBER_RE.search(text)
    number = nm.group(1) if nm else ""
    if not number:
        ld_name = str(ld.get("name") or "")
        dm = re.search(r"(\d{4,9})", ld_name)
        number = dm.group(1) if dm else ""

    release = _squash(str(ld.get("uploadDate") or ""))
    if not release:
        rm = _RELEASE_RE.search(text)
        release = _squash(rm.group(1)) if rm else ""

    duration = ld.get("duration")
    if not duration:
        um = _RUNTIME_RE.search(text)
        duration = um.group(1) if um else ""
    if not duration:
        tm = _RUNTIME_TEXT_RE.search(text)
        duration = tm.group(1) if tm else ""
    runtime = _norm_duration(duration)

    studio = ""
    publisher = ld.get("publisher")
    if isinstance(publisher, dict):
        studio = _squash(publisher.get("name") or "")
    if not studio:
        sm = _SELLER_DD_RE.search(text)
        if sm:
            link = _SELLER_LINK_RE.search(sm.group(1))
            studio = _text_of(link.group(1)) if link else _text_of(sm.group(1))

    tags = _dedupe_names([_text_of(x) for x in _TAG_RE.findall(text)])

    actresses = _actress_from_ld(ld.get("actor"))
    if not actresses:
        actresses = _actress_from_html(text)

    cover = _clean_image(ld.get("thumbnailUrl"))
    if not cover:
        om = _OG_IMAGE_RE.search(text) or _OG_IMAGE_RE_R.search(text)
        cover = _clean_image(om.group(1)) if om else None

    return {
        "title": title,
        "number": number,
        "release": release,
        "runtime": runtime,
        "studio": studio or None,
        "tags": tags,
        "actresses": actresses,
        "cover": cover,
    }


def _metadata_field_names() -> set[str]:
    """宿主 MediaMetadata 认得的字段名；拿不到就返回空集（不过滤）。"""
    try:
        fields = getattr(MediaMetadata, "model_fields", None)
        if callable(fields) or fields is None:
            fields = getattr(MediaMetadata, "__fields__", {})
        return set(fields.keys())
    except Exception:  # noqa: BLE001
        return set()


_ALIAS_RE = re.compile(r"別名義\s*[：:]\s*([^<]+)")


def extract_aliases(html: str) -> list[str]:
    """从女优页取 ``別名義：`` 后的别名列表；没有则空列表。"""
    match = _ALIAS_RE.search(html or "")
    if not match:
        return []
    return _split_aliases(_text_of(match.group(1)))


class AliasCache:
    """女优 id → 别名列表的本地缓存，原子写盘，任何文件异常都不外抛。"""

    VERSION = 1

    def __init__(self, path: Path, ttl_days: float) -> None:
        self._path = Path(path)
        self._ttl_seconds = max(0.0, float(ttl_days)) * 86400.0

    def _load(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 文件不存在 / 半截 / 非 JSON
            return {}
        if not isinstance(data, dict) or data.get("version") != self.VERSION:
            return {}
        entries = data.get("entries")
        return entries if isinstance(entries, dict) else {}

    def get(self, actress_id: str) -> list[str] | None:
        entry = self._load().get(str(actress_id))
        if not isinstance(entry, dict):
            return None
        try:
            ts = float(entry.get("ts", 0))
        except (TypeError, ValueError):
            return None
        if self._ttl_seconds <= 0 or time.time() - ts > self._ttl_seconds:
            return None
        aliases = entry.get("aliases")
        if not isinstance(aliases, list):
            return None
        return [x for x in aliases if isinstance(x, str)]

    def put(self, actress_id: str, aliases: list[str]) -> None:
        entries = self._load()
        entries[str(actress_id)] = {
            "aliases": [x for x in aliases if isinstance(x, str)],
            "ts": time.time(),
        }
        payload = {"version": self.VERSION, "entries": entries}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(tmp, self._path)
        except Exception:  # noqa: BLE001 - 缓存失败不影响抓取
            pass


class _SessionGate:
    """进程级会话 / 浏览器互斥协调器。跨 provider 实例共享。"""

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        # 事件循环 → 锁。用弱引用，避免循环被回收后 key 残留（id 会被复用）。
        self._locks: weakref.WeakKeyDictionary[Any, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )
        self._sessions: dict[str, dict[str, Any]] = {}
        self._failed_at: dict[str, float] = {}
        self.launches = 0
        self.reuses = 0
        self.already_open = 0  # 省下来的浏览器次数（差点又起一个）

    def lock_for_current_loop(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._mutex:
            lock = self._locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[loop] = lock
            return lock

    def session(self, key: str, ttl: float) -> dict[str, Any] | None:
        """取进程级缓存里仍然有效的会话；过期 / 不存在返回 None。"""
        with self._mutex:
            data = self._sessions.get(key)
        if not data or not data.get("cookie_header"):
            return None
        if time.time() - float(data.get("ts", 0)) > ttl:
            return None
        return dict(data)

    def any_session(self, key: str) -> dict[str, Any] | None:
        """不看有效期，取缓存里最新的那条（用来在冷却期搏一把）。"""
        with self._mutex:
            data = self._sessions.get(key)
        return dict(data) if data else None

    def publish(self, key: str, session: dict[str, Any]) -> None:
        """把一条新会话放进进程缓存（谁过完挑战，大家都看得见）。"""
        with self._mutex:
            self._sessions[key] = dict(session)

    def note_launch(self) -> None:
        with self._mutex:
            self.launches += 1

    def note_success(self, key: str) -> None:
        with self._mutex:
            self._failed_at.pop(key, None)

    def note_reuse(self, spared: bool = False) -> None:
        with self._mutex:
            self.reuses += 1
            if spared:
                self.already_open += 1

    def cooldown_left(self, key: str, cooldown: float) -> float:
        with self._mutex:
            last = self._failed_at.get(key)
        if not last:
            return 0.0
        return max(0.0, cooldown - (time.time() - last))

    def note_failure(self, key: str) -> None:
        with self._mutex:
            self._failed_at[key] = time.time()

    def stats(self) -> tuple[int, int, int]:
        with self._mutex:
            return self.launches, self.reuses, self.already_open

    def reset(self) -> None:
        """测试用：清空进程级状态。"""
        with self._mutex:
            self._sessions.clear()
            self._failed_at.clear()
            self.launches = self.reuses = self.already_open = 0


_GATE = _SessionGate()

# ---------- 配置 ----------

class Fc2DbConfig(BaseModel):  # type: ignore[misc]
    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(
        default=BASE, title="站点地址",
        description="fc2db.net 基址；换镜像/代理前缀时改这里。",
    )
    include_cover: bool = Field(
        default=True, title="抓封面",
        description="写入 poster_urls / thumb_urls。",
    )
    include_tags: bool = Field(
        default=True, title="抓标签",
        description="把 /work-tags/ 链接文本写进 tags。",
    )
    include_actresses: bool = Field(
        default=True, title="抓女优",
        description="把出演女优写进 actors。",
    )
    include_aliases: bool = Field(
        default=True, title="抓别名",
        description="抓女优页「別名義」并追加到 actors；关闭可省每女优一次请求。",
    )
    max_aliases: int = Field(
        default=20, title="别名上限",
        description="单个女优最多保留的别名数，0 = 不限。",
    )
    max_alias_lookups: int = Field(
        default=5, title="别名页请求上限",
        description="每条作品最多抓几个女优页，0 = 不限。合集作品调小可省请求。",
    )
    alias_cache_ttl_days: float = Field(
        default=30.0, title="别名缓存有效期(天)",
        description="女优 id → 别名列表的本地缓存时长。",
    )
    drop_seller_same_tag: bool = Field(
        default=True, title="去掉与片商同名的标签",
        description="本站会把片商名也塞进标签，开启则剔除。",
    )
    max_tags: int = Field(
        default=30, title="标签数量上限",
        description="0 = 不限。",
    )
    verify_number: bool = Field(
        default=True, title="校验番号",
        description="确认页面商品 ID 与请求数字一致（忽略前导零），防止错配。",
    )
    retries: int = Field(
        default=3, title="重试次数",
        description="普通请求失败后的最大尝试次数。",
    )
    rate_limit: float = Field(
        default=1.0, title="请求间隔(秒)",
        description="每次请求前的 sleep 间隔，避免触发限速。",
    )
    request_retry_delay: float = Field(
        default=1.5, title="重试间隔(秒)",
        description="重试起始间隔，逐次递增。",
    )
    browser_fallback: bool = Field(
        default=True, title="撞挑战时启动浏览器",
        description="站点挂 Cloudflare 挑战，纯 HTTP 过不去。开启后自动拉起本机 Chrome 拿 cf_clearance。",
    )
    browser_path: str = Field(
        default="", title="浏览器路径",
        description="留空则自动找本机 Chrome / Edge。",
    )
    browser_headless: bool = Field(
        default=False, title="无头模式",
        description="无头 Chrome 会被 Cloudflare 识破，默认关闭。",
    )
    browser_singleton: bool = Field(
        default=True, title="批量时只起一个浏览器",
        description="同一时刻只允许一个任务去启动浏览器过挑战，其余等待并复用结果。",
    )
    browser_attempts: int = Field(
        default=2, title="过挑战尝试次数",
        description="一次放行内最多顺序尝试几次过挑战。",
    )
    refresh_cooldown: float = Field(
        default=20.0, title="过挑战失败冷却(秒)",
        description="全部尝试失败后，这段时间内其它任务不再重复启动浏览器。",
    )
    browser_proxy: str = Field(
        default="", title="浏览器代理",
        description="留空则跟随 amane 的网络设置。",
    )
    challenge_timeout: float = Field(
        default=45.0, title="过挑战超时(秒)",
        description="等待 Cloudflare 挑战通过的最长时间。",
    )
    session_ttl: float = Field(
        default=1500.0, title="会话有效期(秒)",
        description="cf_clearance 的复用时长。过期才会再次启动浏览器。",
    )
    cookie: str = Field(
        default="", title="手动 cookie",
        description="可选。整条 Cookie 头，作为会话种子；留空则自动获取。",
    )
    user_agent: str = Field(
        default="", title="User-Agent",
        description="留空则用会话里保存的 UA。cf_clearance 与 UA 绑定，手动改会让 cookie 失效。",
    )
    debug_dump: bool = Field(
        default=True, title="写调试日志",
        description="在插件数据目录 debug/debug.log 记录每一步。",
    )
    debug_save_pages: bool = Field(
        default=True, title="保存抓到的页面",
        description="把页面原文存到 debug/ 下，便于事后核对选择器。",
    )
    report_misses: bool = Field(
        default=True, title="报告未命中原因",
        description="站点确实没有该番号时抛出原因，而不是静默返回空。",
    )


# ---------- Provider ----------

class Fc2DbProvider(FilmSourceProvider):  # type: ignore[misc]
    """按番号直接拼作品页 URL，解析 JSON-LD / HTML 取元数据。"""

    def __init__(self, context, config: Fc2DbConfig) -> None:
        self._http = context.http_client
        self._config = config
        self._data_dir = Path(context.data_dir)
        self._debug_dir = self._data_dir / "debug"
        self._session: dict[str, object] = {}
        self._alias_cache = AliasCache(
            self._data_dir / "actor_aliases.json",
            ttl_days=float(config.alias_cache_ttl_days),
        )

    # ---------- 主流程 ----------

    async def fetch(self, query, options=None):
        number = (getattr(query, "number", "") or "").strip()
        digits = _digits(number)
        if not digits:
            self._log(f"番号解析不出 FC2 数字：{number!r}")
            return self._miss(number, ["番号解析不出 FC2 数字"])
        canonical = digits.lstrip("0") or digits
        base = (self._config.base_url or BASE).rstrip("/")
        url = f"{base}/work/{canonical}/"
        self._log(f"=== 开始 {number} digits={canonical} → {url}")

        html, err = await self._get(url)
        if err:
            sent_cookie = self._cookie_header()
            if "403" in err and await self._ensure_session(
                url, failed_cookie=sent_cookie
            ):
                html, err = await self._get(url)
            if err:
                return self._error(number, err)
        if not html:
            return self._miss(number, ["空响应"])
        if _is_challenge(html) or _is_age_gate(html):
            self._log("撞到 Cloudflare 挑战页 → 申请会话")
            sent_cookie = self._cookie_header()
            if not await self._ensure_session(url, failed_cookie=sent_cookie):
                return self._fail(
                    number,
                    FailureReason.CLOUDFLARE_CHALLENGE,
                    "Cloudflare 挑战没过",
                )
            html, err = await self._get(url)
            if err:
                return self._error(number, err)
            if not html or _is_challenge(html) or _is_age_gate(html):
                return self._fail(
                    number,
                    FailureReason.CLOUDFLARE_CHALLENGE,
                    "过挑战后仍是挑战页",
                )

        data = extract_work_fields(html)
        if not data["title"]:
            return self._miss(number, ["详情页没有标题（站点可能改版 / 未收录）"])
        if self._config.verify_number:
            if not data["number"]:
                return self._miss(
                    number, ["详情页没有商品ID（可能撞年龄确认页或站点改版）"]
                )
            page_number = data["number"].lstrip("0")
            if page_number != canonical:
                return self._miss(
                    number, [f"详情页番号不符：页面 {data['number']} ≠ 目标 {canonical}"]
                )

        actresses = data["actresses"] if self._config.include_actresses else []
        actor_names = await self._collect_actors(actresses)
        if self._config.debug_save_pages:
            self._dump(f"work_{canonical}.html", html)
        return self._build_meta(number, canonical, url, data, actor_names)

    async def _collect_actors(self, actresses: list[dict]) -> list[str]:
        """主名 + 每个女优的别名；顺序为主名在前、其别名随后。"""
        names: list[str] = []
        seen: set[str] = set()

        def add(name: str) -> None:
            key = _norm_name(name)
            if not key or key in seen:
                return
            seen.add(key)
            names.append(name)

        limit = int(self._config.max_alias_lookups)
        for index, actress in enumerate(actresses):
            add(str(actress.get("name") or ""))
            if not self._config.include_aliases:
                continue
            if limit and index >= limit:
                continue
            aliases = await self._fetch_aliases(str(actress.get("id") or ""))
            cap = int(self._config.max_aliases)
            if cap:
                aliases = aliases[:cap]
            for alias in aliases:
                add(alias)
        return names

    async def _fetch_aliases(self, actress_id: str) -> list[str]:
        if not actress_id:
            return []
        cached = self._alias_cache.get(actress_id)
        if cached is not None:
            return cached
        base = (self._config.base_url or BASE).rstrip("/")
        url = f"{base}/actress/{actress_id}/"
        html, err = await self._get(url)
        if err and "403" in err:
            sent_cookie = self._cookie_header()
            if await self._ensure_session(url, failed_cookie=sent_cookie):
                html, err = await self._get(url)
        if err or not html:
            return []
        if _is_challenge(html) or _is_age_gate(html):
            self._log(f"女优 {actress_id} 页撞挑战 → 申请会话")
            sent_cookie = self._cookie_header()
            if not await self._ensure_session(url, failed_cookie=sent_cookie):
                return []
            html, err = await self._get(url)
            if err or not html or _is_challenge(html) or _is_age_gate(html):
                return []
        aliases = extract_aliases(html)
        if self._config.debug_save_pages:
            self._dump(f"actress_{actress_id}.html", html)
        self._alias_cache.put(actress_id, aliases)
        return aliases

    def _build_meta(self, number, canonical, url, data, actor_names):
        tags = list(data.get("tags") or []) if self._config.include_tags else []
        studio = data.get("studio")
        if self._config.drop_seller_same_tag and studio:
            seller_key = _norm_name(studio)
            tags = [t for t in tags if _norm_name(t) != seller_key]
        if self._config.max_tags:
            tags = tags[: int(self._config.max_tags)]

        kwargs: dict[str, object] = {
            "number": number,
            "title": data["title"],
            "tags": tags,
            "source_url": url,
            "external_id": canonical,
        }
        for key in ("release", "runtime", "studio"):
            if data.get(key):
                kwargs[key] = data[key]
        if self._config.include_cover and data.get("cover"):
            kwargs["poster_urls"] = [data["cover"]]
            kwargs["thumb_urls"] = [data["cover"]]
        if actor_names:
            kwargs["actors"] = [
                {"name": name, "gender": "female"} for name in actor_names
            ]
        allowed = _metadata_field_names()
        if allowed:
            kwargs = {k: v for k, v in kwargs.items() if k in allowed}
        self._log(
            "组装完成: " + ", ".join(f"{k}={str(v)[:60]}" for k, v in kwargs.items())
        )
        try:
            return MediaMetadata(**kwargs)  # type: ignore[misc]
        except (TypeError, ValueError):
            if "actors" in kwargs:
                kwargs["actors"] = list(actor_names)
                return MediaMetadata(**kwargs)  # type: ignore[misc]
            raise

    def _session_key(self) -> str:
        """会话 / 冷却的共享键：同一个 data_dir 下所有 provider 实例共用一条。"""
        return str(self._data_dir)

    def _session_path(self) -> Path:
        return self._data_dir / "cf_session.json"

    def _read_disk_session(self) -> dict[str, Any] | None:
        path = self._session_path()
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 半截 JSON / 文件正被写
            return None
        if isinstance(data, dict) and data.get("cookie_header"):
            return data
        return None

    def _cookie_header(self) -> str:
        return (self._session.get("cookie_header") or "").strip()

    def _populate_session(self) -> None:
        """把当前能拿到的最新会话装进 ``self._session``（尽力而为，不判有效期）。

        顺序：内存 → 进程缓存 → 磁盘；配置里手填的 cookie 只作为**兜底种子**
        （内存里一条都没有时才用）。这一点很关键：手填 cookie 一旦被浏览器
        刷出来的新 cookie 取代，就不能在下一次 ``_populate_session()`` 时又把它
        盖回去 —— 否则会一直拿着那条死 cookie 空转。
        """
        key = self._session_key()
        ttl = float(self._config.session_ttl)
        best_ts = (
            float(self._session.get("ts", 0)) if self._session.get("cookie_header") else 0.0
        )
        if not best_ts and self._config.cookie.strip():
            self._session = {
                "cookie_header": self._config.cookie.strip(),
                "user_agent": self._config.user_agent.strip() or _DEFAULT_UA,
                "ts": time.time(),
                "manual": True,
            }
            return
        if best_ts and time.time() - best_ts <= ttl:
            return  # 内存里那条还新鲜，不用再翻别处
        shared = _GATE.any_session(key)
        if shared and float(shared.get("ts", 0)) > best_ts:
            self._session = shared
            best_ts = float(shared.get("ts", 0))
            self._log("会话来源：进程缓存（同一批的其它任务已过挑战）")
        disk = self._read_disk_session()
        if disk and float(disk.get("ts", 0)) > best_ts:
            self._session = disk
            self._log("会话来源：磁盘缓存")

    def _adopt_shared_session(self, ttl: float) -> bool:
        """有没有一条**仍然有效**的会话？有就装上并返回 True（意味着不用起浏览器）。

        手填 cookie（``manual``）不算「有效会话」：它只是种子，能不能用要撞一次才知道。
        否则它会骗过调用方，让 ``_get()`` 拿着同一条死 cookie 无限重试。
        """
        key = self._session_key()
        best: dict[str, Any] = {}
        for item in (self._session, _GATE.session(key, ttl), self._read_disk_session() or {}):
            if not isinstance(item, dict) or not item.get("cookie_header"):
                continue
            if item.get("manual"):
                continue
            if time.time() - float(item.get("ts", 0)) > ttl:
                continue
            if float(item.get("ts", 0)) > float(best.get("ts", 0)):
                best = item
        if not best:
            return False
        self._session = dict(best)
        _GATE.publish(key, best)  # 顺手回填进程缓存，供其它实例复用
        return True

    def _write_session(self, session: dict[str, Any]) -> None:
        """原子落盘：先写临时文件再替换，避免别的进程读到半截 JSON。"""
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            path = self._session_path()
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001
            self._log(f"会话写盘失败：{exc}")

    async def _ensure_session(self, url: str, *, failed_cookie: str = "") -> bool:
        """确保手上有可用的 Cloudflare 会话；批量并发时只放行一个浏览器。

        ``failed_cookie`` 是本次刚被拒的那条 Cookie 头。只有当会话**确实被换掉了**
        （新 cookie ≠ 旧 cookie）才返回 True —— 这是「不会拿着同一条死 cookie
        空转」的硬保证。返回 False 表示过挑战这条路走不通，调用方应当把原因抛出去
        （而不是静默返回 None）。
        """
        if not self._config.browser_fallback:
            return False
        cfg = self._config
        key = self._session_key()
        ttl = float(cfg.session_ttl)

        def renewed() -> bool:
            """手上这条是不是换过的新 cookie？"""
            return bool(self._cookie_header()) and self._cookie_header() != failed_cookie.strip()

        # ① 快路径：已经有有效会话（自己 / 进程缓存 / 磁盘）→ 直接复用
        if self._adopt_shared_session(ttl) and renewed():
            _GATE.note_reuse()
            self._log("复用已有 Cloudflare 会话（不起浏览器）")
            return True

        if not cfg.browser_singleton:
            # 关掉单例保护 = 回到旧行为（每个任务各起一个），仅供诊断对比
            for attempt in range(1, max(1, int(cfg.browser_attempts)) + 1):
                _GATE.note_launch()
                if await self._refresh_session(url) and renewed():
                    return True
                if attempt < cfg.browser_attempts:
                    await asyncio.sleep(1.5)
            return False

        # ② 抢闸门：同一时刻只有一个任务能去起浏览器，其余在锁上等结果
        lock = _GATE.lock_for_current_loop()
        async with lock:
            # 双检 —— 等锁期间别人可能已经过完挑战了
            if self._adopt_shared_session(ttl) and renewed():
                _GATE.note_reuse(spared=True)
                self._log("等锁期间拿到别的任务过好的会话（不起浏览器）")
                return True

            left = _GATE.cooldown_left(key, float(cfg.refresh_cooldown))
            if left > 0:
                self._log(f"过挑战刚失败过，冷却中（还剩 {left:.0f}s）→ 本次不再起浏览器")
                return False

            # 惊群阻尼：锁一放开，等待者会同时醒来重试，错开一点点
            await asyncio.sleep(random.uniform(0.2, 0.8))
            if self._adopt_shared_session(ttl) and renewed():
                _GATE.note_reuse(spared=True)
                self._log("阻尼等待期间拿到会话（不起浏览器）")
                return True

            attempts = max(1, int(cfg.browser_attempts))
            launches, reuses, spared = _GATE.stats()
            self._log(
                f"闸门放行：起浏览器过挑战（本进程累计启动 {launches + 1} 次 / "
                f"复用 {reuses} 次 / 拦下重复启动 {spared} 次）"
            )
            for attempt in range(1, attempts + 1):
                _GATE.note_launch()
                if await self._refresh_session(url) and renewed():
                    return True
                if attempt < attempts:
                    self._log(f"过挑战第 {attempt} 次没过，顺序再试一次")
                    await asyncio.sleep(1.5)
            _GATE.note_failure(key)
            self._log(
                f"过挑战 {attempts} 次都没过 → 进入 {float(cfg.refresh_cooldown):.0f}s 冷却，"
                "冷却期内其它任务不再重复起浏览器"
            )
            return False

    async def _refresh_session(self, url: str) -> bool:
        """起本机浏览器过一次 Cloudflare，拿到 cf_clearance 后写进程缓存 + 落盘。"""
        if not self._config.browser_fallback:
            return False
        self._log(f"Cloudflare 挑战：起浏览器过挑战（{url}）")
        profile = Path(tempfile.mkdtemp(prefix="fc2db-"))
        try:

            def _run() -> dict[str, Any]:
                return browser_fetch(
                    url,
                    profile_dir=profile,
                    browser_path=self._config.browser_path.strip() or None,
                    headless=self._config.browser_headless,
                    proxy=self._config.browser_proxy.strip() or None,
                    challenge_timeout=self._config.challenge_timeout,
                    stealth=False,
                    minimize=True,
                    log_path=self._debug_dir / "chrome.log",
                    extra_cookies={"mdb_age_gate_confirmed": "1"},
                )

            result = await asyncio.to_thread(_run)
        except Exception as exc:  # noqa: BLE001
            self._log(f"过挑战异常：{type(exc).__name__}: {exc}")
            return False
        finally:
            shutil.rmtree(profile, ignore_errors=True)

        for line in result.get("diag") or []:
            self._log(f"  浏览器诊断 {line}")
        cookie_header = str(result.get("cookie_header") or "")
        if "cf_clearance=" not in cookie_header:
            self._dump("cloudflare.last.html", result.get("raw_html") or "")
            self._log("过挑战失败：没拿到 cf_clearance（页面已存 cloudflare.last.html）")
            return False

        session = {
            "cookie_header": result["cookie_header"],
            "user_agent": result.get("user_agent") or _DEFAULT_UA,
            "ts": time.time(),
        }
        self._session = session
        key = self._session_key()
        _GATE.publish(key, session)  # 先给进程里其它等待者，再落盘
        _GATE.note_success(key)
        self._write_session(session)
        cookies = (
            list((result.get("cookies") or {}).keys())
            if isinstance(result.get("cookies"), dict)
            else [c.get("name") for c in (result.get("cookies") or [])]
        )
        self._log(f"过挑战成功：cookies={cookies}")
        return True

    # ---------- 网络 ----------

    async def _get(self, url: str) -> tuple[str | None, str | None]:
        self._populate_session()
        attempts = max(0, int(self._config.retries)) + 1
        delay = float(self._config.request_retry_delay)
        last_err = "未知错误"
        for i in range(1, attempts + 1):
            if self._config.rate_limit > 0:
                await asyncio.sleep(float(self._config.rate_limit))
            try:
                text = await self._http.get_html(url, headers=self._headers())
                if text:
                    return text, None
                last_err = "空响应"
            except SourceError as exc:  # type: ignore[misc]
                status = getattr(exc, "http_status", None)
                reason = getattr(getattr(exc, "reason", None), "value", str(exc))
                if status in (404, 410):
                    return None, f"HTTP {status}：站点未收录 {url}"
                last_err = f"HTTP {status or '-'} {reason}"
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
            if i < attempts:
                self._log(
                    f"抓取失败（{last_err}），{delay:.1f}s 后重试（{i}/{attempts - 1}）"
                )
                await asyncio.sleep(delay)
                delay += float(self._config.request_retry_delay)
        return None, last_err

    def _headers(self) -> dict[str, str]:
        ua = (
            self._config.user_agent.strip()
            or str(self._session.get("user_agent") or "")
            or _DEFAULT_UA
        )
        headers = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "ja,en;q=0.9",
        }
        cookie = (
            str(self._session.get("cookie_header") or "")
            or self._config.cookie.strip()
        ).strip()
        parts = [part.strip() for part in cookie.split(";") if part.strip()]
        if not any(part.startswith("mdb_age_gate_confirmed=") for part in parts):
            parts.append("mdb_age_gate_confirmed=1")
        if parts:
            headers["Cookie"] = "; ".join(parts)
        return headers

    async def check_connectivity(self):
        """探测站点首页；挑战 / 403 按缺 clearance 跳过，不误报网络失败。"""
        cls = ConnectivityOutcome
        if cls is None:
            return None
        url = (self._config.base_url or BASE).rstrip("/") + "/"
        try:
            text = await self._http.get_html(url, headers=self._headers())
        except SourceError as exc:  # type: ignore[misc]
            reason = getattr(exc, "reason", None)
            status = getattr(exc, "http_status", None)
            if status == 403:
                return cls.skipped(
                    "missing_credential", detail="cf_clearance", url=url,
                    http_status=status,
                )
            return cls.failed(
                reason or FailureReason.NETWORK, url=url, http_status=status
            )
        except Exception as exc:  # noqa: BLE001 - 底层可能直接抛 TimeoutError/OSError
            return cls.failed(
                FailureReason.NETWORK,
                url=url,
                detail=f"{type(exc).__name__}: {exc}",
            )
        if _is_challenge(text) or _is_age_gate(text):
            return cls.skipped(
                "missing_credential", detail="cf_clearance", url=url, http_status=200
            )
        return cls.ok(url, 200)

    def _error(self, number: str, err: str):
        """把 `_get` 的错误串归类：404/410 算未收录，挑战算挑战，其余算网络。"""
        if "404" in err or "410" in err:
            return self._miss(number, [err])
        if "403" in err:
            return self._fail(
                number, FailureReason.CLOUDFLARE_CHALLENGE, f"HTTP 403：{err}"
            )
        reason = (
            FailureReason.HTTP_ERROR
            if err.startswith("HTTP ")
            else FailureReason.NETWORK
        )
        return self._fail(number, reason, err)

    def _fail(self, number: str, reason, detail: str):
        self._log(f"来源失败 {number}：{detail}")
        raise SourceError(reason, detail=f"fc2db: {detail}")  # type: ignore[misc]

    def _miss(self, number: str, notes: list[str]):
        detail = "; ".join(notes) if notes else "没有任何可用来源"
        self._log(f"未命中 {number}：{detail}")
        if self._config.report_misses:
            raise SourceError(  # type: ignore[misc]
                FailureReason.NO_USABLE_METADATA, detail=f"fc2db: {detail}"
            )
        return None

    # ---------- 诊断 ----------

    def _log(self, line: str) -> None:
        if not self._config.debug_dump:
            return
        try:
            self._debug_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with (self._debug_dir / "debug.log").open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {line}\n")
        except Exception:  # noqa: BLE001
            pass

    def _dump(self, name: str, text: str) -> None:
        if not self._config.debug_save_pages:
            return
        try:
            self._debug_dir.mkdir(parents=True, exist_ok=True)
            (self._debug_dir / name).write_text(text or "", encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass


# ---------- 插件入口 ----------

class Plugin(FilmSourcePlugin):  # type: ignore[misc]
    """放在 ``{数据目录}/plugins/sources/unofficialscraper.fc2db/`` 下的 plugin.py 必须导出此类。"""

    config_model = Fc2DbConfig

    @classmethod
    def descriptor(cls):
        return SourceDescriptor(
            id="unofficialscraper.fc2db",
            name="FC2DB (fc2db.net)",
            version="0.1.0",
            capabilities=frozenset({SourceCapability.FILM_METADATA}),
            content_types=frozenset({"fc2"}),
            metadata_fields=frozenset({
                "title", "release", "runtime", "studio", "tags", "actors",
                "poster_urls", "thumb_urls", "source_url", "external_id",
            }),
            urls=(BASE,),
            rate_limit=1.0,
        )

    def build(self, context, config):
        if not isinstance(config, Fc2DbConfig):
            raise TypeError("unexpected config type")
        return Fc2DbProvider(context, config)


# --------------------------------------------------------------------------
# 下面是内联的、只用标准库实现的 Chrome DevTools Protocol 客户端。
#
# 为什么不用 playwright / selenium：打包版 amane（PyInstaller）里装不了这些
# 第三方包，而 Cloudflare 的挑战**只有真实浏览器能过**（curl_cffi 任何指纹
# 都是 403，无头 Chrome 也会被识破）。所以只能自己拼 WebSocket 帧驱动本机
# Chrome。这段代码与 supjav 插件里的那份是同一份实现。
# --------------------------------------------------------------------------

# ---------- 找浏览器 ----------

_WIN_BROWSERS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
)

_POSIX_BROWSERS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/microsoft-edge",
)

CHALLENGE_MARKERS = (
    "just a moment",
    "one moment, please",
    "少々お待ちください",
    "请稍候",
    "cf-chl",
    "checking your browser",
    "attention required",
)

# 无头 Chrome 会自己暴露 navigator.webdriver 等信号，Cloudflare 一眼识破。
# 这段在新文档执行前注入，抹掉最常见的几个自动化痕迹。
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => false});
if (!window.chrome) { window.chrome = {}; }
if (!window.chrome.runtime) { window.chrome.runtime = {}; }
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en']});
Object.defineProperty(navigator, 'plugins', {
  get: () => [
    {name: 'PDF Viewer'}, {name: 'Chrome PDF Viewer'},
    {name: 'Chromium PDF Viewer'}, {name: 'Microsoft Edge PDF Viewer'},
    {name: 'WebKit built-in PDF'},
  ],
});
if (navigator.permissions && navigator.permissions.query) {
  const original = navigator.permissions.query.bind(navigator.permissions);
  navigator.permissions.query = (params) =>
    params && params.name === 'notifications'
      ? Promise.resolve({state: Notification.permission})
      : original(params);
}
"""


def find_browser(explicit: str | None = None) -> str | None:
    """定位可用的 Chrome / Edge。``explicit`` 非空时优先。"""
    if explicit:
        path = Path(os.path.expandvars(explicit)).expanduser()
        if path.exists():
            return str(path)
    for name in ("chrome", "google-chrome", "chromium", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (_WIN_BROWSERS if sys.platform == "win32" else _POSIX_BROWSERS):
        path = Path(os.path.expandvars(candidate))
        if path.exists():
            return str(path)
    return None


def looks_blocked(html: str) -> bool:
    low = (html or "").lower()
    return any(marker in low for marker in CHALLENGE_MARKERS)


# ---------- 最小 WebSocket 客户端 ----------


class WSError(RuntimeError):
    pass


class _WebSocket:
    def __init__(self, url: str, timeout: float = 30.0) -> None:
        if not url.startswith("ws://"):
            raise WSError(f"只支持 ws://：{url}")
        rest = url[5:]
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.partition(":")
        self._sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        handshake = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {hostport}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(handshake.encode())
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise WSError("握手时连接被关闭")
            header += chunk
        head, _, remainder = header.partition(b"\r\n\r\n")
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise WSError(f"握手失败：{head.split(b'\r\n')[0]!r}")
        self._buf = remainder
        self._frag_opcode: int | None = None
        self._frag_data = b""

    # -- 底层读写 --

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WSError("连接被关闭")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        mask = os.urandom(4)
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < (1 << 16):
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, timeout: float | None = None) -> str:
        if timeout is not None:
            self._sock.settimeout(timeout)
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if b2 & 0x80 else None
            payload = self._read_exact(length) if length else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise WSError("服务端关闭了 WebSocket")
            if opcode == 0x9:  # ping → pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                if fin:
                    return payload.decode("utf-8", "replace")
                self._frag_opcode, self._frag_data = opcode, payload
                continue
            if opcode == 0x0 and self._frag_opcode is not None:
                self._frag_data += payload
                if fin:
                    data = self._frag_data
                    self._frag_opcode, self._frag_data = None, b""
                    return data.decode("utf-8", "replace")
                continue

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:  # noqa: BLE001
            pass
        try:
            self._sock.close()
        except Exception:  # noqa: BLE001
            pass


# ---------- CDP 会话 ----------


class CDP:
    def __init__(self, ws_url: str, timeout: float = 30.0) -> None:
        self._ws = _WebSocket(ws_url, timeout=timeout)
        self._id = 0

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        """发一条命令并等它的回包（事件顺手丢弃）。"""
        self._id += 1
        mid = self._id
        self._ws.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while True:
            left = max(0.5, deadline - time.time())
            message = json.loads(self._ws.recv_text(timeout=left))
            if message.get("id") == mid:
                if "error" in message:
                    raise WSError(f"{method} 失败：{message['error']}")
                return message.get("result") or {}

    def evaluate(self, expression: str, timeout: float = 20.0):
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        return (result.get("result") or {}).get("value")

    def close(self) -> None:
        self._ws.close()


def _json_get(url: str, method: str = "GET", timeout: float = 10.0):
    # 本机回环的调试端口必须**绕过代理**：urllib 默认会读 http_proxy 环境变量，
    # 于是 127.0.0.1:<port> 也被发去代理，表现为「调试接口没有就绪」。
    opener = build_opener(ProxyHandler({}))
    request = Request(url, method=method)
    with opener.open(request, timeout=timeout) as response:  # noqa: S310 - 本机回环
        return json.loads(response.read().decode("utf-8", "replace") or "{}")


class Browser:
    """临时起一个带独立 profile 的 Chrome，用完关掉。"""

    def __init__(
        self,
        profile_dir: str | Path,
        *,
        browser_path: str | None = None,
        headless: bool = True,
        proxy: str | None = None,
        extra_args: tuple[str, ...] = (),
        log_path: str | Path | None = None,
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.exe = find_browser(browser_path)
        if not self.exe:
            raise WSError("找不到 Chrome / Edge，请安装或在设置里指定路径")
        self.headless = headless
        self.proxy = proxy
        self.extra_args = extra_args
        self.log_path = Path(log_path) if log_path else None
        self.proc: subprocess.Popen | None = None
        self.port: int | None = None
        self._log_handle = subprocess.DEVNULL

    def __enter__(self) -> "Browser":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def start(self) -> "Browser":
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        # 上一次崩溃残留的锁会让 Chrome 直接退出，先清掉
        for stale in ("SingletonLock", "SingletonCookie", "SingletonSocket", "DevToolsActivePort"):
            try:
                (self.profile_dir / stale).unlink()
            except Exception:  # noqa: BLE001
                pass
        args = [
            self.exe,
            f"--user-data-dir={self.profile_dir}",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--disable-extensions",
            "--disable-blink-features=AutomationControlled",
            # 这三条很关键：Chrome 会「省电」地掐掉后台/被遮挡窗口的定时器和
            # requestAnimationFrame，而 Cloudflare 的挑战页正是靠定时器和 rAF
            # 跑完的 —— 掐掉就永远停在「请稍候」。从后台进程（比如 amane 服务）
            # 启动的浏览器窗口更容易被判成后台，所以必须显式关掉这些节流。
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-features=Translate,OptimizationHints,MediaRouter,CalculateNativeWinOcclusion",
            "--lang=zh-CN",
        ]
        if self.headless:
            args.append("--headless=new")
            args.append("--disable-gpu")
        else:
            args += ["--window-size=1280,800", "--window-position=0,0"]
        if self.proxy:
            args.insert(1, f"--proxy-server={self.proxy}")
        args += list(self.extra_args)
        args.append("about:blank")
        if self.log_path:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                self._log_handle = self.log_path.open("wb")
            except Exception:  # noqa: BLE001
                self._log_handle = subprocess.DEVNULL
        else:
            self._log_handle = subprocess.DEVNULL
        creation = 0x08000000 if sys.platform == "win32" else 0
        try:
            self.proc = subprocess.Popen(  # noqa: S603
                args,
                stdout=self._log_handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                creationflags=creation,
            )
        except Exception as exc:  # noqa: BLE001
            raise WSError(f"启动浏览器失败：{exc}") from exc
        port_file = self.profile_dir / "DevToolsActivePort"
        deadline = time.time() + 30
        while time.time() < deadline:
            if port_file.exists():
                try:
                    first = port_file.read_text(encoding="utf-8", errors="replace").splitlines()[0]
                    if first.strip().isdigit():
                        self.port = int(first.strip())
                        break
                except Exception:  # noqa: BLE001
                    pass
            if self.proc.poll() is not None:
                raise WSError(f"浏览器启动即退出（exit={self.proc.returncode}）")
            time.sleep(0.25)
        if not self.port:
            raise WSError("浏览器没写出调试端口（启动超时）")
        # 等调试接口就绪。真实原因必须带到异常里 —— 早期版本在这里裸吞异常，
        # 结果一个 NameError / 代理故障都伪装成"调试接口没有就绪"，极难排查。
        deadline = time.time() + 15
        last: BaseException | None = None
        while time.time() < deadline:
            try:
                _json_get(f"http://127.0.0.1:{self.port}/json/version", timeout=3)
                return self
            except Exception as exc:  # noqa: BLE001
                last = exc
                time.sleep(0.3)
        raise WSError(
            f"调试接口没有就绪（port={self.port}）："
            f"{type(last).__name__}: {last}" if last else "调试接口没有就绪"
        )

    def open_tab(self, url: str = "about:blank") -> CDP:
        base = f"http://127.0.0.1:{self.port}"
        target = None
        for method in ("PUT", "GET"):
            try:
                target = _json_get(f"{base}/json/new?{url}", method=method, timeout=10)
                break
            except Exception:  # noqa: BLE001
                continue
        if not target or "webSocketDebuggerUrl" not in target:
            raise WSError("新建标签页失败")
        return CDP(target["webSocketDebuggerUrl"])

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=6)
            except Exception:  # noqa: BLE001
                try:
                    self.proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        try:
            if self._log_handle not in (subprocess.DEVNULL, None):
                self._log_handle.close()
        except Exception:  # noqa: BLE001
            pass


# ---------- 对外主函数 ----------


def browser_fetch(
    url: str,
    *,
    profile_dir: str | Path,
    browser_path: str | None = None,
    headless: bool = True,
    proxy: str | None = None,
    challenge_timeout: float = 45.0,
    stealth: bool = True,
    minimize: bool = False,
    log_path: str | Path | None = None,
    extra_cookies: dict[str, str] | None = None,
) -> dict:
    """用本机浏览器打开 ``url``，等 Cloudflare 过关后取 DOM / cookie / UA。

    返回 ``{"html", "cookies", "cookie_header", "user_agent", "url", "blocked"}``；
    页面一直停在挑战页则 ``html`` 为 ``None``、``blocked=True``，
    并在 ``raw_html`` 里给出当时的页面，便于事后判断到底卡在哪。
    """
    diag: list[str] = []
    with Browser(
        profile_dir,
        browser_path=browser_path,
        headless=headless,
        proxy=proxy,
        log_path=log_path,
    ) as browser:
        diag.append(f"browser={browser.exe} headless={headless} port={browser.port}")
        cdp = browser.open_tab("about:blank")
        try:
            cdp.call("Page.enable", timeout=15)
            cdp.call("Runtime.enable", timeout=15)
            try:
                cdp.call("Network.enable", timeout=15)
            except Exception:  # noqa: BLE001
                pass
            for cookie_name, cookie_value in (extra_cookies or {}).items():
                try:
                    cdp.call(
                        "Network.setCookie",
                        {
                            "name": cookie_name,
                            "value": cookie_value,
                            "domain": ".fc2db.net",
                            "path": "/",
                            "secure": True,
                            "url": "https://fc2db.net/",
                        },
                        timeout=10,
                    )
                except Exception as exc:  # noqa: BLE001
                    diag.append(f"setCookie {cookie_name} failed: {type(exc).__name__}: {exc}")
            if minimize:
                try:
                    window = cdp.call("Browser.getWindowForTarget", timeout=10)
                    cdp.call(
                        "Browser.setWindowBounds",
                        {"windowId": window["windowId"], "bounds": {"windowState": "minimized"}},
                        timeout=10,
                    )
                    diag.append("window minimized")
                except Exception as exc:  # noqa: BLE001
                    diag.append(f"minimize failed: {type(exc).__name__}: {exc}")
            if stealth:
                try:
                    cdp.call(
                        "Page.addScriptToEvaluateOnNewDocument",
                        {"source": STEALTH_JS},
                        timeout=10,
                    )
                except Exception:  # noqa: BLE001
                    pass
            # 让页面以为自己在前台：被遮挡/未聚焦的页面会被 Chrome 掐掉定时器，
            # Cloudflare 的挑战就跑不完。
            try:
                cdp.call("Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=10)
            except Exception:  # noqa: BLE001
                pass
            try:
                cdp.call("Page.bringToFront", timeout=10)
            except Exception:  # noqa: BLE001
                pass
            # 无头模式 UA 里带 "HeadlessChrome"，Cloudflare 一眼识破 —— 必须换掉
            try:
                raw_ua = cdp.evaluate("navigator.userAgent") or ""
                clean_ua = raw_ua.replace("HeadlessChrome/", "Chrome/")
                if clean_ua and clean_ua != raw_ua:
                    cdp.call(
                        "Emulation.setUserAgentOverride",
                        {
                            "userAgent": clean_ua,
                            "acceptLanguage": "zh-CN,zh;q=0.9,en;q=0.8",
                            "platform": "Win32",
                        },
                        timeout=15,
                    )
            except Exception:  # noqa: BLE001
                pass

            html = ""
            start = time.time()
            deadline = start + challenge_timeout
            # t=0 先导航；如果挑战卡住不动，过了一半时间再刷新一次
            # （有时第一次请求只发 tk 不跳转）。
            pending: list[tuple[float, str]] = [
                (0.0, "navigate"),
                (challenge_timeout * 0.55, "reload"),
            ]
            while time.time() < deadline:
                elapsed = time.time() - start
                while pending and elapsed >= pending[0][0]:
                    _, action = pending.pop(0)
                    try:
                        if action == "navigate":
                            cdp.call("Page.navigate", {"url": url}, timeout=30)
                        else:
                            cdp.call("Page.reload", timeout=20)
                            diag.append("挑战卡住 → 刷新一次")
                    except Exception as exc:  # noqa: BLE001
                        diag.append(f"{action} failed: {type(exc).__name__}: {exc}")
                time.sleep(1.2)
                try:
                    state = cdp.evaluate(
                        "document.readyState + '\\u0000' + document.documentElement.outerHTML.length"
                    )
                except Exception:  # noqa: BLE001 - 导航中执行上下文会短暂失效
                    continue
                if not state:
                    continue
                try:
                    html = cdp.evaluate("document.documentElement.outerHTML") or ""
                except Exception:  # noqa: BLE001
                    continue
                if html and not looks_blocked(html):
                    break
            cookies = []
            try:
                raw = cdp.call("Network.getCookies", {"urls": [url]}, timeout=15)
                cookies = raw.get("cookies") or []
            except Exception:  # noqa: BLE001
                pass
            try:
                ua = cdp.evaluate("navigator.userAgent")
            except Exception:  # noqa: BLE001
                ua = None
            final_url = None
            try:
                final_url = cdp.evaluate("location.href")
            except Exception:  # noqa: BLE001
                pass
            if looks_blocked(html or ""):
                # 失败时把现场信息留下来，省得反复猜
                for probe_expr, label in (
                    ("document.title", "title"),
                    ("document.readyState", "readyState"),
                    ("String(navigator.webdriver)", "webdriver"),
                    ("String(navigator.plugins.length)", "plugins"),
                    ("String(Boolean(window.chrome))", "window.chrome"),
                    ("String(document.visibilityState)", "visibility"),
                    ("String(document.scripts.length)", "scripts"),
                ):
                    try:
                        diag.append(f"{label}={cdp.evaluate(probe_expr)}")
                    except Exception:  # noqa: BLE001
                        pass
                diag.append(f"html_len={len(html or '')}")
        finally:
            cdp.close()
    blocked = (not html) or looks_blocked(html)
    header = "; ".join(f"{c.get('name')}={c.get('value')}" for c in cookies if c.get("name"))
    return {
        "html": None if blocked else html,
        "blocked": blocked,
        "cookies": cookies,
        "cookie_header": header,
        "user_agent": ua,
        "url": final_url or url,
        "raw_html": html,
        "diag": diag,
    }
