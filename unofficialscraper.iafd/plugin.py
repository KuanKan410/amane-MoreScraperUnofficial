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
from urllib.parse import quote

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

BASE = "https://www.iafd.com"

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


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
    # 只有年月齐全才返回（spec 承诺 YYYY-MM-DD 可降级 YYYY-MM）；裸年份不喂给宿主
    return None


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
        "director": _clean(bio.get("Director")),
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


def _year_in_title(raw: str) -> int | None:
    """从未被打散的查询里抽出 4 位年份（如文件名里的 2010）。"""
    m = re.search(r"\b(19|20)\d{2}\b", raw or "")
    return int(m.group(0)) if m else None


def _metadata_field_names() -> set[str]:
    """宿主 MediaMetadata 认得的字段名；拿不到就返回空集（不过滤）。"""
    try:
        fields = getattr(MediaMetadata, "model_fields", None)  # pydantic v2
        if callable(fields) or fields is None:
            fields = getattr(MediaMetadata, "__fields__", {})  # pydantic v1
        return set(fields.keys())
    except Exception:  # noqa: BLE001
        return set()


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
    """标题 → 搜索 → title 详情页。"""

    def __init__(self, context, config):
        self._http = context.http_client
        self._config = config
        self._data_dir = Path(context.data_dir)
        self._debug_dir = self._data_dir / "debug"

    # ---------- 主流程 ----------

    async def fetch(self, query, options=None):
        # amane 对欧美片把标识(片名)放在 query.number，title 常为空，需回退
        raw = getattr(query, "title", None) or getattr(query, "number", None) or ""
        title = str(raw).strip()
        if not title:
            self._log("跳过：查询里没有标题/番号")
            return None
        year = getattr(query, "year", None) or _year_in_title(title)
        url = self._search_url(title)
        self._log(f"=== 开始 {title} year={year} → {url}")

        search_html, err = await self._get(url)
        if err:
            return self._miss(title, [err])
        if not search_html:
            return self._miss(title, ["空响应"])
        if self._is_challenge(search_html):
            return self._miss(title, ["撞到 Cloudflare 挑战页"])
        cands = search_candidates(search_html)
        if not cands:
            return self._miss(title, ["搜索结果里没有影片候选"])
        uuid = pick_candidate(cands, title, year)
        if not uuid:
            return self._miss(title, [f"没有标题精确匹配的结果（{len(cands)} 个候选）"])
        detail_url = self._detail_url(uuid)
        dpage, derr = await self._get(detail_url)
        if derr:
            return self._miss(title, [derr])
        if not dpage:
            return self._miss(title, ["详情页空响应"])
        if self._is_challenge(dpage):
            return self._miss(title, ["详情页撞到 Cloudflare 挑战页"])
        if self._config.debug_save_pages:
            self._dump(f"{_safe_name(uuid)}.html", dpage)
        data = extract_title_fields(dpage)
        if not data.get("title"):
            return self._miss(title, ["详情页没有片名（站点可能改版）"])
        if _norm_title(data["title"]) != _norm_title(title):
            return self._miss(title, [f"详情页片名不符：{data['title']}"])
        return self._build_meta(title, uuid, detail_url, data)

    def _build_meta(self, title: str, uuid: str, url: str, data: dict):
        kwargs: dict[str, object] = {
            "number": uuid,
            "title": data["title"],
            "source_url": url,
            "external_id": uuid,
        }
        for key, src in (("release", "release"), ("runtime", "runtime"), ("studio", "studio")):
            if data.get(src):
                kwargs[key] = data[src]
        if self._config.include_director and data.get("director"):
            kwargs["director"] = data["director"]
        if self._config.include_actors and data.get("actors"):
            kwargs["actors"] = list(data["actors"])
        allowed = _metadata_field_names()
        if allowed:
            kwargs = {k: v for k, v in kwargs.items() if k in allowed}
        self._log("组装完成: " + ", ".join(f"{k}={str(v)[:60]}" for k, v in kwargs.items()))
        return MediaMetadata(**kwargs)  # type: ignore[misc]

    def _search_url(self, title: str) -> str:
        base = (self._config.base_url or BASE).rstrip("/")
        return base + "/ramesearch.asp?searchtype=comprehensive&searchstring=" + quote(title)

    def _detail_url(self, uuid: str) -> str:
        return (self._config.base_url or BASE).rstrip("/") + f"/title.rme/id={uuid}"

    def _miss(self, number: str, notes: list[str]):
        detail = "; ".join(notes) if notes else "没有任何可用来源"
        self._log(f"未命中 {number}：{detail}")
        if self._config.report_misses:
            raise SourceError(FailureReason.NO_USABLE_METADATA, detail=f"iafd: {detail}")
        return None

    async def check_connectivity(self):
        """探测站点首页；不能走 HttpClient.check()，它会永久切换宿主渲染。"""
        cls = ConnectivityOutcome
        if cls is None:
            return None
        url = (self._config.base_url or BASE).rstrip("/") + "/"
        try:
            text = await self._http.web_client.get_text(url, headers=self._headers())
        except SourceError as exc:  # type: ignore[misc]
            reason = getattr(exc, "reason", None)
            status = getattr(exc, "http_status", None)
            return cls.failed(reason or FailureReason.NETWORK, url=url, http_status=status)
        if self._is_challenge(text):
            return cls.failed(
                FailureReason.CLOUDFLARE_CHALLENGE, url=url, http_status=200
            )
        return cls.ok(url, 200)

    # ---------- 网络 ----------

    async def _get(self, url: str) -> tuple[str | None, str | None]:
        attempts = max(0, self._config.request_retries) + 1
        delay = self._config.request_retry_delay
        last_err = "未知错误"
        for i in range(1, attempts + 1):
            await asyncio.sleep(self._config.rate_limit)  # 限速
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
                self._log(f"抓取失败（{last_err}），{delay:.1f}s 后重试（{i}/{attempts - 1}）")
                await asyncio.sleep(delay)
                delay += self._config.request_retry_delay
        return None, last_err

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": _DEFAULT_UA,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

    def _is_challenge(self, text: str) -> bool:
        low = (text or "")[:8000].lower()
        # 只信高特异性挑战标记：真实 IAFD 页面正文自带被动 cloudflare 信标 /
        # cloudflare-static 静态链路，宽泛地查 "cloudflare" 会把每页都误判成挑战页。
        return any(marker in low for marker in (
            "just a moment",
            "checking your browser",
            "attention required",
            "enable javascript and cookies",
            "_cf_chl_opt",
            "cf-chl-block",
        ))

    # ---------- 诊断 ----------

    def _log(self, message: str) -> None:
        if not self._config.debug_dump:
            return
        try:
            self._debug_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with (self._debug_dir / "debug.log").open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {message}\n")
        except Exception:  # noqa: BLE001
            pass

    def _dump(self, name: str, text: str) -> None:
        try:
            self._debug_dir.mkdir(parents=True, exist_ok=True)
            (self._debug_dir / name).write_text(text, encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass


class Plugin(FilmSourcePlugin):
    """放在 ``{数据目录}/plugins/sources/unofficialscraper.iafd/`` 下的 plugin.py 必须导出此类。"""

    config_model = IafdConfig

    @classmethod
    def descriptor(cls):
        return SourceDescriptor(
            id="unofficialscraper.iafd",
            name="iafd.com (欧美电影元数据)",
            version="0.1.2",
            capabilities=frozenset({SourceCapability.FILM_METADATA}),
            content_types=frozenset({"western"}),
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
