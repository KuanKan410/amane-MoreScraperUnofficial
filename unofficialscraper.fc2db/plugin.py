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
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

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
    parts = value.strip().split(":")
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
            return self._miss(number, [err])
        if not html:
            return self._miss(number, ["空响应"])
        if _is_challenge(html):
            self._log("撞到 Cloudflare 挑战页 → 申请会话")
            if not await self._ensure_session(url):
                return self._miss(number, ["Cloudflare 挑战没过"])
            html, err = await self._get(url)
            if err:
                return self._miss(number, [err])
            if not html or _is_challenge(html):
                return self._miss(number, ["过挑战后仍是挑战页"])

        data = extract_work_fields(html)
        if not data["title"]:
            return self._miss(number, ["详情页没有标题（站点可能改版 / 未收录）"])
        if self._config.verify_number:
            page_number = (data["number"] or "").lstrip("0")
            if page_number and page_number != canonical:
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
        if err or not html:
            return []
        if _is_challenge(html):
            self._log(f"女优 {actress_id} 页撞挑战 → 申请会话")
            if not await self._ensure_session(url):
                return []
            html, err = await self._get(url)
            if err or not html or _is_challenge(html):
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

    # ---------- 网络 ----------

    async def _get(self, url: str) -> tuple[str | None, str | None]:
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
        if cookie:
            headers["Cookie"] = cookie
        return headers

    async def _ensure_session(self, url: str, *, failed_cookie: str = "") -> bool:
        return False  # 任务 6 替换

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
