"""iafd.com —— 欧美电影元数据源（标题搜索，纯 HTTP）。

站点：https://www.iafd.com
路由：综合搜索 ``/ramesearch.asp?searchtype=comprehensive&searchstring=<title>``
      得到候选，详情页 ``/title.rme/id=<uuid>``。
反爬：Cloudflare 仅以被动 JS 信标存在，裸 HTTP + 桌面 UA 即可直连；
      撞挑战页判 miss，不硬碰。首版不取封面。
形态：服务端渲染的静态 HTML（老式 .asp，无 JSON 接口）。
"""

from __future__ import annotations

import asyncio
import html as _html
import importlib
import json
import re
import sys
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
    ("amane.plugins.api", ("FilmSourcePlugin", "FilmSourceProvider", "PluginContext")),
    ("amane.plugins.models", ("SourceCapability", "SourceDescriptor")),
    ("amane.net.errors", ("FailureReason", "SourceError", "RequestError")),
    ("amane.net.http", ("WebClient",)),
    ("amane.crawlers.models", ("MediaMetadata", "SearchQuery", "FetchOptions")),
    ("amane.plugin", _SDK_API_NAMES),  # 兜底：作者 SDK 壳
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

BASE = "https://www.iafd.com"


# ---------- 纯函数：文本 ----------

_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def _strip_tags(fragment: str) -> str:
    return _TAG_STRIP_RE.sub(" ", fragment or "")


def _squash(text: str) -> str:
    return _SPACE_RE.sub(" ", (text or "")).strip()


def _text_of(fragment: str) -> str:
    """去标签 + 解 HTML 实体 + 折叠空白。"""
    return _squash(_html.unescape(_strip_tags(fragment)))


def _safe_name(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]+", "_", (text or "").strip())[:80] or "x"


# ---------- 纯函数：标题 / 日期 / 时长归一化 ----------

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "september": 9, "oct": 10, "october": 10,
    "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_DATE_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})")
_DATE2_RE = re.compile(r"([A-Za-z]{3,9})\s+(\d{1,2})[,]?\s+(\d{4})")


def _norm_title(raw: str) -> str:
    """标题 → 大小写归一化的精确匹配键（去 HTML、折叠空白、去重音/符号）。"""
    s = _squash(_html.unescape(_strip_tags(raw or "")))
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"[^0-9a-z]+", " ", s.lower()).strip()


def _norm_iafd_date(raw: str) -> str | None:
    s = _squash(raw or "")
    if not s:
        return None
    for rx in (_DATE_RE, _DATE2_RE):
        m = rx.search(s)
        if m:
            g0, g1, g2 = m.groups()
            if g0.isdigit():
                d, mon, y = g0, g1, g2
            else:
                mon, d, y = g0, g1, g2
            mon_n = _MONTHS.get(mon.lower()) or 0
            if mon_n:
                return f"{y}-{mon_n:02d}-{int(d):02d}"
    m = re.search(r"\b(19|20)\d{2}\b", s)
    return m.group(0) if m else None


# ---------- 纯函数：解析搜索页候选 ----------

_TITLE_ANCHOR_RE = re.compile(
    r'<a[^>]+href="[^"]*?/title\.rme/id=([0-9a-f]{8}-[0-9a-f-]{27})"[^>]*>(.*?)</a>',
    re.S | re.I,
)


def search_candidates(html: str) -> list[tuple[str, str]]:
    """从综合搜索结果页抽出 (uuid, 片名) 候选列表，保持页面顺序。"""
    out: list[tuple[str, str]] = []
    for m in _TITLE_ANCHOR_RE.finditer(html or ""):
        out.append((m.group(1), _text_of(m.group(2))))
    return out


# ---------- 纯函数：解析 title 页字段 ----------

_PAGE_TITLE_RE = re.compile(r"<title>\s*(.*?)\s*(?:-\s*iafd\.com.*)?</title>", re.S | re.I)
_BIO_RE = re.compile(
    r'<p class="bioheading">(.*?)</p>\s*<p class="biodata">(.*?)</p>', re.S | re.I
)
_CASTBOX_RE = re.compile(
    r'<div class="castbox">\s*<a[^>]+href="[^"]*?/person\.rme/id=[0-9a-f-]{36}"[^>]*>(.*?)</a>',
    re.S | re.I,
)
_UNKNOWN = {"", "unknown", "na", "n/a", "not specified"}


def extract_title_fields(html: str) -> dict:
    text = html or ""
    bio: dict[str, str] = {}
    for m in _BIO_RE.finditer(text):
        lab = _text_of(m.group(1))
        if lab and lab not in bio:
            bio[lab] = _text_of(m.group(2))

    tm = _PAGE_TITLE_RE.search(text)
    title = _squash(tm.group(1)) if tm else ""

    def _clean(v: str | None) -> str | None:
        s = _squash(v or "")
        return None if s.lower() in _UNKNOWN else s

    actors = [_clean(x) for x in _CASTBOX_RE.findall(text)]

    return {
        "title": title,
        "release": _norm_iafd_date(bio.get("Release Date", "")),
        "runtime": _norm_minutes(bio.get("Minutes", "")),
        "studio": _clean(bio.get("Studio")),
        "distributor": _clean(bio.get("Distributor")),
        "director": _clean(bio.get("Director")),
        "all_girl": _clean(bio.get("All-Girl")),
        "all_male": _clean(bio.get("All-Male")),
        "actors": [a for a in actors if a],
    }


# ---------- 选题逻辑 ----------


def pick_candidate(
    candidates: list[tuple[str, str]], query_title: str, query_year: int | None = None
) -> str | None:
    """从候选里选一个 uuid。

    标题先用归一化精确匹配；给了年份则优先命中「标题 + 年份」整体一致的候选
    （IAFD 可能有 ``Big Wet Butts 3`` 与 ``Big Wet Butts 3 (2010)`` 并存），
    否则回落纯标题匹配。
    """
    nt = _norm_title(query_title) or ""
    if not nt:
        return None
    if query_year:
        ny = _norm_title(f"{query_title} {query_year}")
        for uid, raw in candidates:
            if _norm_title(raw) == ny:
                return uid
    for uid, raw in candidates:
        if _norm_title(raw) == nt:
            return uid
    return None


def _norm_minutes(raw: str) -> int | None:
    s = _squash(raw or "")
    m = re.match(r"^\s*(\d+)\s*$", s)
    if m:
        n = int(m.group(1))
        return n or None
    m = re.match(r"^\s*(\d+)\s*min", s, re.I)
    return int(m.group(1)) if m else None


class IafdConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(
        default="https://www.iafd.com", title="站点地址",
        description="iafd.com 基址；换镜像/代理前缀时改这里。",
    )
    request_retries: int = Field(
        default=2, title="重试次数",
        description="普通请求失败后的重试次数。",
    )
    request_retry_delay: float = Field(
        default=1.5, title="重试间隔(秒)",
        description="重试起始间隔，逐次递增。",
    )
    rate_limit: float = Field(
        default=1.0, title="请求间隔(秒)",
        description="每次请求前的 sleep 间隔，避免触发限速。",
    )

    include_actors: bool = Field(
        default=True, title="抓取演员",
        description="把 Performers 区演员名写进 actors；Unknown/空名自动过滤。",
    )
    include_director: bool = Field(
        default=True, title="抓取导演",
        description="把 Director 写进 director（宿主字段允许时）。",
    )

    report_misses: bool = Field(
        default=False, title="未命中报错",
        description="开启后未命中抛 SourceError 让 Amane 记录，否则静默返回 None。",
    )
    debug_dump: bool = Field(
        default=False, title="调试日志",
        description="把流程写入插件数据目录下的 debug/debug.log。",
    )
    debug_save_pages: bool = Field(
        default=False, title="保存页面",
        description="把抓到的 HTML 存进 debug/ 便于排查。",
    )


class IafdProvider(FilmSourceProvider):
    """标题 → 搜索 → title 详情页（完整实现在本计划任务 6 落地，此处为可编译桩）。"""


class Plugin(FilmSourcePlugin):
    """放在 ``{数据目录}/plugins/sources/unofficialscraper.iafd/`` 下的 plugin.py 必须导出此类。"""

    config_model = IafdConfig

    @classmethod
    def descriptor(cls):
        return SourceDescriptor(
            id="unofficialscraper.iafd",
            name="iafd.com (欧美电影元数据)",
            version="0.1.0",
            capabilities=frozenset({SourceCapability.FILM_METADATA}),
            content_types=frozenset({"american"}),
            metadata_fields=frozenset(
                {"title", "release", "runtime", "studio",
                 "director", "actors", "source_url", "external_id"}
            ),
            urls=(BASE,),
            rate_limit=1.0,
        )

    def build(self, context, config):
        if not isinstance(config, IafdConfig):
            raise TypeError("unexpected config type")
        return IafdProvider(context, config)