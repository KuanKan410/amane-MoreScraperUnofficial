"""fc2cmadb.com 插件自测（不需要 amane，安装时只需要 plugin.py）。

用法：

    python selftest.py
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib.util
import json
import sys
import tempfile
import types
from enum import Enum
from pathlib import Path
from urllib.parse import quote

FIX = Path(__file__).parent / "fixtures"

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ---------- 打桩 amane.plugin ----------


class FailureReason(Enum):
    HTTP_ERROR = "http_error"
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"
    TIMEOUT = "timeout"
    NETWORK = "network"
    CLOUDFLARE_CHALLENGE = "cloudflare_challenge"
    CLOUDFLARE_BLOCKED = "cloudflare_blocked"
    IP_BANNED = "ip_banned"
    GEO_RESTRICTED = "geo_restricted"
    AGE_VERIFICATION = "age_verification"
    LOGIN_REQUIRED = "login_required"
    EMPTY_RESPONSE = "empty_response"
    NO_USABLE_METADATA = "no_usable_metadata"
    PARSE_ERROR = "parse_error"
    UNEXPECTED = "unexpected"


class SourceError(Exception):
    def __init__(self, reason, *, http_status=None, detail=None, url=None):
        self.reason = reason
        self.http_status = http_status
        self.detail = detail
        self.url = url
        super().__init__(detail or reason)


class RequestError(SourceError):
    def __init__(self, url, message="request failed", *, status=None, body=b"", reason=None):
        self.url = url
        self.failure = types.SimpleNamespace(message=message, status=status, body=body)
        super().__init__(
            reason or FailureReason.NETWORK, http_status=status, detail=message, url=url
        )


@dataclasses.dataclass
class ConnectivityOutcome:
    """宿主 ConnectivityOutcome 的最小替身（字段与真实类型对齐）。"""

    status: str
    url: str | None = None
    http_status: int | None = None
    reason: object | None = None
    skip_reason: str | None = None
    detail: str | None = None

    @classmethod
    def ok(cls, url, http_status=200):
        return cls("ok", url=url, http_status=http_status)

    @classmethod
    def failed(cls, reason, url=None, http_status=None, detail=None):
        return cls("failed", url=url, http_status=http_status, reason=reason, detail=detail)

    @classmethod
    def skipped(cls, skip_reason, detail=None):
        return cls("skipped", skip_reason=skip_reason, detail=detail)


@dataclasses.dataclass
class SearchQuery:
    number: str
    file_path: str | None = None
    file_hash: str | None = None
    content_type: str | None = None
    partial_result: object | None = None
    raw_results: dict | None = None


@dataclasses.dataclass
class FetchOptions:
    language: str | None = None


class FilmActor(BaseModel):
    name: str
    gender: str = "female"


class MediaMetadata(BaseModel):
    number: str
    title: str | None = None
    release: str | None = None
    runtime: int | None = None
    studio: str | None = None
    tags: list[str] = Field(default_factory=list)
    actors: list[FilmActor] = Field(default_factory=list)
    poster_urls: list[str] = Field(default_factory=list)
    thumb_urls: list[str] = Field(default_factory=list)
    extrafanart: list[str] = Field(default_factory=list)
    plot: str | None = None
    external_id: str | None = None
    source_url: str | None = None

    # 宿主 MediaMetadata 有同款校验器：把 list[str] 收成 FilmActor。
    # 打桩必须复现它，否则会误报"插件传了裸字符串"。
    @field_validator("actors", mode="before")
    @classmethod
    def _coerce_actors(cls, value):
        if not isinstance(value, (list, tuple)):
            return value
        return [
            item if isinstance(item, FilmActor) else FilmActor(name=str(item))
            for item in value
        ]


class SourceCapability(Enum):
    FILM_METADATA = "film_metadata"


class SourceDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    name: str
    version: str = "builtin"
    capabilities: frozenset[str] = frozenset()
    content_types: frozenset[str] = frozenset()
    metadata_fields: frozenset[str] = frozenset()
    urls: tuple[str, ...] = ()
    rate_limit: float | None = None


class FilmSourceProvider:
    async def fetch(self, query, options=None):  # pragma: no cover
        raise NotImplementedError


class FilmSourcePlugin:
    config_model = None

    @classmethod
    def descriptor(cls):  # pragma: no cover
        raise NotImplementedError

    def build(self, context, config):  # pragma: no cover
        raise NotImplementedError


@dataclasses.dataclass
class PluginContext:
    source_id: str
    http_client: object
    web_client: object
    data_dir: Path


class WebClient:
    pass


stub = types.ModuleType("amane.plugin")
for name, value in list(globals().items()):
    if name[0].isupper() or name in {"SourceError", "RequestError"}:
        setattr(stub, name, value)
package = types.ModuleType("amane")
package.plugin = stub
sys.modules["amane"] = package
sys.modules["amane.plugin"] = stub


# ---------- 载入被测插件 ----------

PLUGIN_PATH = Path(__file__).with_name("plugin.py")
spec = importlib.util.spec_from_file_location("fc2cmadb_plugin_under_test", PLUGIN_PATH)
assert spec and spec.loader
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


# ---------- 冒烟测试 ----------

def test_smoke_import():
    assert plugin.Plugin is not None and hasattr(plugin, 'Fc2CmDbProvider')
    print("ok  plugin.py 可导入且 Plugin/Provider 存在")

def test_descriptor_id_no_esl_namespace():
    desc = plugin.Plugin.descriptor()
    assert desc.id == "unofficialscraper.fc2cmadb", desc.id
    assert not desc.id.startswith("esl"), "禁止 esl 命名空间"
    assert desc.content_types == frozenset({"fc2"}), desc.content_types
    assert desc.version.count(".") == 2 and all(
        part.isdigit() for part in desc.version.split(".")
    ), desc.version
    print(f"ok  描述符 id=unofficialscraper.fc2cmadb（namespace.local）、fc2 路由、v{desc.version}")


def test_digits_and_url():
    assert plugin._digits("FC2-PPV-4988506") == "4988506"
    assert plugin._digits("FC2-4988506") == "4988506"
    assert plugin._digits("4988506") == "4988506"
    assert plugin._digits("FC2PPV 4988506") == "4988506"
    assert plugin._digits("HMN-625") is None
    assert plugin._digits("") is None
    assert plugin._detail_url("4988506", "https://fc2cmadb.com") == \
        "https://fc2cmadb.com/articles/4988506"
    print("ok  番号→URL（FC2-PPV-/FC2-/纯数字 都认；articles/{digits}）")


def _page_from_article(article: dict) -> str:
    payload = json.dumps({"component": "Articles/Show", "props": {"article": article}},
                         ensure_ascii=False, separators=(",", ":"))
    return '<!DOCTYPE html><html lang="ja"><body>' \
           f'<script data-page="app" type="application/json">{payload}</script>' \
           "</body></html>"

def test_data_page_and_article():
    art = json.loads((FIX / "article.json").read_text(encoding="utf-8"))
    page = _page_from_article(art)
    dp = plugin._data_page(page)
    assert dp is not None and dp["props"]["article"]["video_id"] == 4988506
    a = plugin._article(page)
    assert a is not None and a["title"].startswith("【無】")
    # 不是 Inertia data-page 形态（比如登录墙之外）返回 None
    assert plugin._article("<html><div>no script</div></html>") is None
    print("ok  抽取 data-page JSON 并定位 article（非 Inertia 形态返回 None）")


async def test_parse_full():
    FIX = Path(__file__).parent / "fixtures"
    art = json.loads((FIX / "article.json").read_text(encoding="utf-8"))
    data = plugin._parse_article(art, plugin.Fc2CmDbConfig())
    assert data["title"] == art["title"]
    assert data["release"] == "2026-10-06"
    assert data["runtime"] == 105, data["runtime"]   # 01:45:04 → 105 分钟
    assert data["studio"] == "情熱ハメしろ倶楽部"
    assert data["external_id"] == "4988506"
    assert "無修正" in data["tags"] and "美脚" in data["tags"]
    assert len(data["tags"]) == 10
    assert data["cover"] == art["image_url"]
    print("ok  完整字段映射（标题/日期 2026-10-06/时长 105 分/片商/标签 10/封面/番号）")


def test_duration_variants():
    assert plugin._norm_duration("01:45:04") == 105     # H:MM:SS
    assert plugin._norm_duration("90") == 90              # 纯分钟
    assert plugin._norm_duration("28:44") == 28           # MM:SS —— 修好的 bug，不再算成 1724
    assert plugin._norm_duration("00:50") == 1            # 纯秒数至少记 1 分
    assert plugin._norm_duration("00:00") is None         # 0 时长
    assert plugin._norm_duration(None) is None
    assert plugin._norm_duration("garbage") is None
    print("ok  时长 H:MM:SS / MM:SS / 纯分钟 都归一；28:44→28（不误当 H:MM 成 1724）")


async def test_drop_writer_same_tag_and_caps():
    FIX = Path(__file__).parent / "fixtures"
    art = json.loads((FIX / "article.json").read_text(encoding="utf-8"))
    # 把片商同名标签塞进去（插入到前面，确保在max_tags=3范围内）
    art2 = dict(art); art2["tags"] = [{"name": "情熱ハメしろ倶楽部"}] + art["tags"]
    data = plugin._parse_article(art2, plugin.Fc2CmDbConfig())      # drop_writer 默认开
    assert "情熱ハメしろ倶楽部" not in data["tags"] and len(data["tags"]) == 10
    data2 = plugin._parse_article(art2, plugin.Fc2CmDbConfig(drop_writer_same_tag=False, max_tags=3))
    assert "情熱ハメしろ倶楽部" in data2["tags"] and len(data2["tags"]) == 3
    print("ok  drop_writer_same_tag / max_tags 生效")


def test_notfound_empty():
    FIX = Path(__file__).parent / "fixtures"
    nf = json.loads((FIX / "article_notfound.json").read_text(encoding="utf-8"))
    data = plugin._parse_article(nf, plugin.Fc2CmDbConfig())
    assert data["title"] is None and data["release"] is None and data["runtime"] is None
    assert data["tags"] == [] and data["cover"] is None
    print("ok  未收录/残缺时如实留空，不编造")


# Task 9 tests
def test_schema_localized():
    props = plugin.Fc2CmDbConfig.model_json_schema()["properties"]
    missing = [k for k, v in props.items() if not v.get("title") or not v.get("description")]
    assert not missing, f"缺中文标题/说明：{missing}"
    print(f"ok  配置 schema 全部本地化（{len(props)} 个字段）")

def test_descriptor_fields():
    desc = plugin.Plugin.descriptor()
    required = {"title","release","runtime","studio","tags","actors",
                "poster_urls","thumb_urls","source_url","external_id"}
    assert desc.metadata_fields >= required, f"描述符元数据字段缺少：{required - desc.metadata_fields}"
    print("ok  描述符声明元数据字段（含 actors）")


# ---------- 假 HTTP 客户端与快路径测试（任务 5） ----------

# article.json 里的封面 URL，独立硬编码，防手抄错。
FIX_PIC_URL = ("https://contents-thumbnail2.fc2.com/w276/storage201000.contents.fc2.com/"
               "file/410/40976927/1791280681.43.png")

Config = plugin.Fc2CmDbConfig
Provider = plugin.Fc2CmDbProvider


class FakeHttp:
    """按脚本依次应答：("page", html) 正常 / ("429",) 抛限流 / ("loginwall",) 返回登录墙。"""

    def __init__(self, script: list[tuple]) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    @property
    def web_client(self):
        """插件走 ``context.http_client.web_client.get_text``；假对象自己兼作 web_client。"""
        return self

    async def get_text(self, url, *, headers=None, cookies=None, encoding="utf-8"):
        self.calls.append(
            {"url": url, "cookies": dict(cookies or {}), "headers": dict(headers or {})}
        )
        if not self.script:
            raise AssertionError("脚本用尽，却还在请求")
        kind, *rest = self.script.pop(0)
        if kind == "page":
            return rest[0]
        if kind == "429":
            raise SourceError(FailureReason.RATE_LIMITED, http_status=429, detail=url)
        if kind == "age":
            # 模拟宿主把正文误判成年龄验证（RequestError 带 reason/http_status）
            raise SourceError(FailureReason.AGE_VERIFICATION, http_status=200, detail=url)
        if kind == "404":
            # fc2cmadb 伪装的 404：HTTP 状态 404，需回落已登录浏览器看真伪
            raise SourceError(FailureReason.HTTP_ERROR, http_status=404, detail=url)
        if kind == "loginwall":
            return (Path(__file__).parent / "fixtures" / "loginwall.html").read_text(
                encoding="utf-8")
        raise AssertionError(f"未知脚本项 {kind}")


def _make(script, cfg=None, data_dir=None, ctx_kwargs=None):
    data_dir = data_dir or Path(tempfile.mkdtemp(prefix="fc2cmadb-test-"))
    http = FakeHttp(script)
    # PluginContext only has these 4 fields, ignore ctx_kwargs for now
    ctx = PluginContext("fc2cmadb", http, None, data_dir)
    return Provider(ctx, cfg or Config()), http, data_dir


def _article_page() -> str:
    """构造登录态详情页：Inertia data-page 里放 article.json。"""
    art = json.loads((Path(__file__).parent / "fixtures" / "article.json")
                     .read_text(encoding="utf-8"))
    payload = json.dumps({"component": "Articles/Show", "props": {"article": art}},
                          ensure_ascii=False, separators=(",", ":"))
    return '<!DOCTYPE html><html lang="ja"><body>' \
           f'<script data-page="app" type="application/json">{payload}</script></body></html>'


def _inertia_page(component: str) -> str:
    """构造只有 Inertia data-page 的页面（连通性探测用，不含 article）。"""
    payload = json.dumps(
        {"component": component, "props": {"auth": {"user": None}}},
        ensure_ascii=False, separators=(",", ":"),
    )
    return ('<!DOCTYPE html><html><body>'
            f'<script data-page="app" type="application/json">{payload}</script></body></html>')


def _notfound_art() -> dict:
    return json.loads((Path(__file__).parent / "fixtures" / "article_notfound.json")
                      .read_text(encoding="utf-8"))


async def test_fetch_fast_path():
    provider, http, _ = _make([("page", _article_page())])
    meta = await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
    assert meta is not None
    assert meta.number == "FC2-PPV-4988506"
    assert meta.title.startswith("【無】")
    assert meta.release == "2026-10-06"
    assert meta.runtime == 105
    assert meta.studio == "情熱ハメしろ倶楽部"
    assert meta.external_id == "4988506"
    assert http.calls[0]["url"] == "https://fc2cmadb.com/articles/4988506"
    assert meta.poster_urls == [FIX_PIC_URL]  # article.json 里的 image_url
    print("ok  快路径：curl_cffi 直连 + 解析全部字段")


async def test_fetch_with_actresses():
    """女优 → actors：文章刮到后，deferred 请求返回的女优名进 MediaMetadata.actors。"""
    data_dir = Path(tempfile.mkdtemp(prefix="fc2cmadb-act-"))
    http = FakeHttp([("page", _article_page())])
    provider = Provider(PluginContext("fc2cmadb", http, None, data_dir), Config())
    async def fake_actresses(url, version):  # noqa: D103, ARG001
        return ["まりか"]
    provider._fetch_actresses = fake_actresses  # type: ignore[method-assign]
    meta = await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
    assert meta is not None
    assert [a.name for a in (meta.actors or [])] == ["まりか"], [a.name for a in (meta.actors or [])]
    assert meta.title.startswith("【無】")
    print("ok  女优 → actors（まりか）进 MediaMetadata")


async def test_fetch_notfound_reports():
    provider, http, _ = _make([("page", _page_from_article(_notfound_art()))])
    try:
        await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
    except SourceError as exc:
        assert exc.reason == FailureReason.NO_USABLE_METADATA, exc.reason
    else:
        raise AssertionError("未收录应报 NO_USABLE_METADATA")
    print("ok  未收录时报原因（不开静默）")

async def test_fetch_title_none_raises():
    # 构造article，video_id匹配，title=None → 应报NO_USABLE_METADATA
    art = _notfound_art()
    art["video_id"] = 4988506
    art["title"] = None
    provider, http, _ = _make([("page", _page_from_article(art))])
    try:
        await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
    except SourceError as exc:
        assert exc.reason == FailureReason.NO_USABLE_METADATA, exc.reason
    else:
        raise AssertionError("title=None但video_id匹配，应报NO_USABLE_METADATA")
    print("ok  title=None时触发NO_USABLE_METADATA")


async def test_fetch_429_reports():
    provider, http, _ = _make([("429",), ("429",), ("429",), ("page", _article_page())])
    try:
        await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
    except SourceError as exc:
        assert exc.reason == FailureReason.RATE_LIMITED, exc.reason
    else:
        raise AssertionError("429 重试耗尽应报 RATE_LIMITED")
    print("ok  HTTP 429 退避重试后仍失败报 RATE_LIMITED")


async def test_fetch_429_recovers():
    """429 是突发软限流：快路径退避重试后拿到正文 → 成功，而非直接报 RATE_LIMITED。

    回归：fc2cmadb 对并发批量限流，连公开条目（4867210 这类）也会被误伤成 429。
    直接报限流 / 把整批送进浏览器闸门都会让本可刮到的公开番号失败；正确做法是
    快路径等它喘过气再取正文。"""
    provider, http, _ = _make(
        [("429",), ("429",), ("page", _article_page())],
        cfg=Config(retries=3))
    meta = await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
    assert meta is not None and meta.title.startswith("【無】")
    assert len(http.calls) == 3, f"应快路径重试 3 次后再成功，实际 {len(http.calls)}"
    print("ok  HTTP 429 → 快路径退避重试后成功（突发限流不自暴自弃）")


async def test_404_falls_back_to_browser():
    """快路径撞 404（本站对登录隐藏条目伪装 404）→ 回落已登录浏览器兜底拿正文。

    与登录墙（正文无 data-page）判定并列：HTTP 404 也不能当 not_found 直接结束，
    必须先让真实浏览器（带登录态）试一次真伪。
    """
    loginwall = _loginwall_html()
    spy = _AuthBrowserSpy(loginwall, _article_page(), flips=0)  # flips=0 → 浏览器这次就返回正文
    orig = plugin.browser_auth_fetch
    plugin.browser_auth_fetch = spy
    try:
        plugin._GATE.reset()
        provider, http, data_dir = _make([("404",)], cfg=Config(browser_attempts=3))
        meta = await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
    finally:
        plugin.browser_auth_fetch = orig
    assert meta is not None, "404 回落浏览器后应刮到"
    assert meta.title.startswith("【無】"), meta.title
    assert spy.calls == 1, f"404 回落浏览器应只起 1 次，实际 {spy.calls}"
    assert (data_dir / "session.json").exists(), "浏览器取得的会话应回填"
    print("ok  HTTP 404 回落浏览器兜底（不再误判 not_found 直接结束）")


async def test_unlogged_batch_of_notfound_prompts_login_once():
    """无会话 + 一批未收录番号：只弹一次登录窗，其余快速报「需先登录」不再反复弹。

    本站对「登录才可见」的视频向匿名伪装 404，所以 404 会回落浏览器去建立登录。
    但当用户一直没登录时，绝不能让每个未收录番号都弹一次浏览器、都干等 login_timeout。
    """
    loginwall = _loginwall_html()
    spy = _AuthBrowserSpy(loginwall, _article_page(), flips=9999)  # 永不登录
    orig = plugin.browser_auth_fetch
    plugin.browser_auth_fetch = spy
    try:
        plugin._GATE.reset()
        provider, http, _ = _make(
            [("404",), ("404",), ("404",)],
            cfg=Config(browser_attempts=1, refresh_cooldown=0.0),
        )
        reasons = []
        for n in ("FC2-4302474", "FC2-1111111", "FC2-2222222"):
            try:
                await provider.fetch(SearchQuery(number=n))
            except SourceError as exc:
                reasons.append(exc.reason)
        assert all(r == FailureReason.AGE_VERIFICATION for r in reasons), reasons
        assert spy.calls == 1, f"3 个未收录番号应只弹 1 次浏览器，实际 {spy.calls}"
    finally:
        plugin.browser_auth_fetch = orig
    print("ok  无会话多个 404 只弹一次登录窗，其余快速报需登录")


async def test_webclient_age_verify_falls_back_to_urllib():
    """amane WebClient 把 fc2cmadb 误判成年龄验证 → 插件回退自带 urllib 直连拿到正文。

    回归：fc2cmadb 被 amane WebClient（curl_cffi TLS 指纹）误判为 AGE_VERIFICATION，
    请求前就抛、公开条目（4867210 这类）都进不去。插件在 WebClient 抛 AGE_VERIFICATION
    时回退 urllib（系统 TLS，本站不封）就能拿到公开条目的 200-article。
    """
    art = json.loads((Path(__file__).parent / "fixtures" / "article.json")
                     .read_text(encoding="utf-8"))
    article_page = _page_from_article(art)

    class _AgeWebClient:
        @property
        def web_client(self):
            return self

        async def get_text(self, url, *, headers=None, cookies=None, encoding="utf-8"):
            raise SourceError(FailureReason.AGE_VERIFICATION, detail=url, url=url)

    orig_urllib = plugin._urllib_get_text
    plugin._urllib_get_text = lambda url, **kw: article_page
    data_dir = Path(tempfile.mkdtemp(prefix="fc2cmadb-urllib-"))
    ctx = PluginContext("fc2cmadb", _AgeWebClient(), None, data_dir)
    provider = Provider(ctx, Config(verify_number=True))
    try:
        meta = await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
    finally:
        plugin._urllib_get_text = orig_urllib
    assert meta is not None, "WebClient 误判年龄验证时，urllib 回退应拿到正文"
    assert meta.title.startswith("【無】"), meta.title
    assert meta.external_id == "4988506"
    print("ok  amane WebClient 误判年龄验证 → urllib 回退拿到正文")

async def test_session_persist_and_reuse():
    data_dir = Path(tempfile.mkdtemp(prefix="fc2cmadb-sess-"))
    provider, http, _ = _make([("page", _article_page())],
                              cfg=Config(cookie="fc2cmadb-session=LOGIN; XSRF-TOKEN=X",
                                         user_agent="FakeChrome/1.0"),
                              data_dir=data_dir)
    # 先手动写一条已登录会话
    (data_dir / "session.json").write_text(
        json.dumps({"cookie_header": "fc2cmadb-session=LOGIN; XSRF-TOKEN=X",
                    "user_agent": "FakeChrome/1.0", "ts": __import__("time").time()}),
        encoding="utf-8")
    await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
    sent = http.calls[0]["cookies"]
    assert sent.get("fc2cmadb-session") == "LOGIN", sent
    assert http.calls[0]["headers"]["User-Agent"] == "FakeChrome/1.0"
    print("ok  从 session.json 读回 cookie 头 + UA（写进请求）")

def test_write_session_atomic():
    data_dir = Path(tempfile.mkdtemp(prefix="fc2cmadb-w-"))
    provider, _, _ = _make([], cfg=Config(), data_dir=data_dir)
    provider._write_session({"cookie_header": "a=1", "user_agent": "u", "ts": 1.0})
    assert (data_dir / "session.json").exists()
    assert (data_dir / "session.json").read_text(encoding="utf-8").startswith('{"cookie_header"')
    print("ok  session.json 原子落盘")


# ---------- 慢路径测试（任务 7：假浏览器） ----------

def _loginwall_html() -> str:
    return (Path(__file__).parent / "fixtures" / "loginwall.html").read_text(encoding="utf-8")


class _AuthBrowserSpy:
    """序列：先返回 ``flips`` 次"登录墙"，然后翻转为已登录、返回正文。

    模拟用户在弹出的窗口里手动登录：前 ``flips`` 次打开浏览器都停在登录墙页，
    第 ``flips+1`` 次起认为登录态已写入持久化 profile，返回已登录的详情页。
    """

    def __init__(self, initial_html, article_html, flips: int = 2):
        self.initial = initial_html
        self.article = article_html
        self.flips = flips
        self.logged_in = False
        self.calls = 0

    def __call__(self, url, **kw):
        self.calls += 1
        if not self.logged_in and self.calls > self.flips:
            self.logged_in = True  # 到这轮以为用户登录成功（翻转登录态）
        if not self.logged_in:
            return {"html": self.initial, "ok": False, "cookies": [], "cookie_header": "",
                    "user_agent": "FakeChrome/1.0", "url": url, "raw_html": self.initial,
                    "diag": []}
        return {"html": self.article, "ok": True,
                "cookies": [{"name": "fc2cmadb-session", "value": "AUTH"}],
                "cookie_header": "fc2cmadb-session=AUTH",
                "user_agent": "FakeChrome/1.0", "url": url, "raw_html": self.article, "diag": []}


async def test_browser_login_wall_recovers():
    """快路径返回登录墙 → 起浏览器 → 假设用户登录成功 → 拿正文 + 回填 cookie。"""
    loginwall = _loginwall_html()
    spy = _AuthBrowserSpy(loginwall, _article_page(), flips=2)
    orig = plugin.browser_auth_fetch
    plugin.browser_auth_fetch = spy
    try:
        plugin._GATE.reset()  # 进程级协调器干净起步，避免残留冷却/会话影响本用例
        # flips=2 → 第 3 次打开浏览器才登录 → browser_attempts 给足重试次数
        provider, http, data_dir = _make([("page", loginwall)], cfg=Config(browser_attempts=5))
        meta = await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
    finally:
        plugin.browser_auth_fetch = orig
    assert meta is not None and meta.title.startswith("【無】")
    assert spy.calls >= 1
    assert (data_dir / "session.json").exists()          # 回填
    assert (data_dir / "browser-profile").is_dir()       # profile 目录已建（持久化）
    print("ok  登录墙→浏览器→用户登录→回填会话→继续拿到正文")


async def test_browser_login_timeout():
    """用户一直不登录 → 报 AGE_VERIFICATION，不静默空。"""
    loginwall = _loginwall_html()
    spy = _AuthBrowserSpy(loginwall, _article_page(), flips=9999)  # 永不翻转
    orig = plugin.browser_auth_fetch
    plugin.browser_auth_fetch = spy
    try:
        plugin._GATE.reset()
        provider, http, _ = _make([("page", loginwall)], cfg=Config(browser_attempts=2))
        try:
            await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
        except SourceError as exc:
            assert exc.reason == FailureReason.AGE_VERIFICATION, exc.reason
        else:
            raise AssertionError("未登录应报 AGE_VERIFICATION")
    finally:
        plugin.browser_auth_fetch = orig
    print("ok  一直不登录 → 超时报 AGE_VERIFICATION")


# ---------- F1 修复测试：已登录 + 未收录（article 存在但 title 空） ----------

class _FakeCDP:
    """模拟浏览器 CDP：PROBE 应答 authed:true(article 无 title)、outerHTML 返回正文、getCookies 空。"""

    def __init__(self, probe_json: str, page_html: str):
        self._probe = probe_json
        self._page = page_html

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        if method == "Network.getCookies":
            return {"cookies": []}
        return {}

    def evaluate(self, expression: str, timeout: float = 20.0):
        if "outerHTML" in expression:
            return self._page
        if "userAgent" in expression:
            return "FakeChrome/1.0"
        return self._probe  # 其余即 PROBE 脚本 → 返回其结果 JSON 字符串

    def close(self) -> None:
        pass


class _FakeBrowser:
    """打桩 plugin.Browser，让 browser_auth_fetch 直接在假 CDP 上跑真实轮询逻辑。

    browser_auth_fetch 会以关键字传 browser_path/headless/proxy/log_path 等，一律吞掉；
    probe/page 由测试在调用前写入 PROBE / PAGE 两个类属性。"""

    exe = "FakeChrome"
    port = 0
    PROBE = '{"ok":false,"authed":true,"article":null}'
    PAGE = "<html></html>"

    def __init__(self, *a, **kw):
        self._cdp = _FakeCDP(self.PROBE, self.PAGE)

    def __enter__(self) -> "_FakeBrowser":
        return self

    def __exit__(self, *exc) -> None:
        pass

    def open_tab(self, url: str = "about:blank") -> _FakeCDP:
        return self._cdp


def test_browser_auth_fetch_notcollected_no_spin():
    """F1 单元级：browser_auth_fetch 轮询读到 authed:true（article 存在、title 空）
    应立即 break 并置本地 authed=True，返回 ok:True 把正文交回。

    回归旧 bug：旧循环只按 `ok`（需 title/video_id 存在）break，未收录页 ok:false
    会空转满 login_timeout 且本地 authed 恒 False → 末尾被判 False → _go_browser 误报
    AGE_VERIFICATION。本用例用 login_timeout=15s 校准：若旧逻辑空转会拖满 15s。
    """
    import time as _t
    notcollected = _notfound_art()
    notcollected["video_id"] = None
    notcollected["title"] = None
    page = _page_from_article(notcollected)
    _FakeBrowser.PROBE = ('{"ok":false,"authed":true,"article":' +
                          json.dumps(notcollected, ensure_ascii=False) + '}')
    _FakeBrowser.PAGE = page
    orig = plugin.Browser
    plugin.Browser = _FakeBrowser
    try:
        t0 = _t.time()
        res = plugin.browser_auth_fetch("https://fc2cmadb.com/articles/4988506",
                                        profile_dir="nonexistent-profile",
                                        login_timeout=15.0)
        elapsed = _t.time() - t0
    finally:
        plugin.Browser = orig
    assert res["ok"] is True, f"authed 的未收录页应 ok:True（把正文交回），got {res}"
    assert plugin._article(res["raw_html"]) is not None, "raw_html 应含 article"
    assert plugin._article(res["html"]) is not None, "html 应含 article（供 fetch 解析）"
    assert elapsed < 15.0, f"未收录页不应空转满 login_timeout（elapsed={elapsed:.1f}s）"
    print("ok  F1：authed:true 未收录页立即 break，ok:True 且正文交回（不空转/login 超时）")


async def test_browser_notcollected_returns_no_usable():
    """F1 e2e：已登录 + 未收录 → 浏览器兜底把正文交回 fetch，title 空分支报
    NO_USABLE_METADATA，而非空转 login_timeout 误报 AGE_VERIFICATION。"""
    loginwall = _loginwall_html()
    notcollected = _notfound_art()
    notcollected["video_id"] = 4988506  # 番号校验要过，最终靠 title 空判 NO_USABLE_METADATA
    page = _page_from_article(notcollected)
    spy = _AuthBrowserSpy(loginwall, page, flips=0)  # 浏览器已登录，立即返回该未收录页
    orig = plugin.browser_auth_fetch
    plugin.browser_auth_fetch = spy
    try:
        plugin._GATE.reset()
        provider, http, _ = _make([("page", loginwall)], cfg=Config(browser_attempts=2))
        try:
            await provider.fetch(SearchQuery(number="FC2-PPV-4988506"))
        except SourceError as exc:
            assert exc.reason == FailureReason.NO_USABLE_METADATA, exc.reason
        else:
            raise AssertionError("已登录未收录应报 NO_USABLE_METADATA，而非 AGE_VERIFICATION")
    finally:
        plugin.browser_auth_fetch = orig
    print("ok  F1：已登录未收录 → 浏览器正文交回 fetch → NO_USABLE_METADATA（不误报 AGE_VERIFICATION）")


def test_browser_auth_fetch_decides_absent_when_loggedin_no_article():
    """回归：已登录 + 详情页无 article（条目确实不存在）→ 立刻判 not_found（decided_absent）。

    旧逻辑只按 article 有无判断，登录态下撞到「不存在的番号」的裸 404 页会被当成
    登录墙干等满 login_timeout，且留下「已弹过窗」标记，导致后面所有 404 番号
    都误报 AGE_VERIFICATION（用户却压根没见到登录框）。这版从 data-page 的
    auth.user 读登录态：已登录 + 无 article → decided_absent=True，不空转。
    """
    import time as _t
    _FakeBrowser.PROBE = '{"ok":false,"authed":false,"loggedIn":true,"hasPage":true,"article":null}'
    _FakeBrowser.PAGE = "<html><body>404 该条目不存在</body></html>"
    orig = plugin.Browser
    plugin.Browser = _FakeBrowser
    try:
        t0 = _t.time()
        res = plugin.browser_auth_fetch("https://fc2cmadb.com/articles/2030113",
                                        profile_dir="nonexistent-profile",
                                        login_timeout=30.0)
        elapsed = _t.time() - t0
    finally:
        plugin.Browser = orig
    assert res["decided_absent"] is True, f"已登录无 article 应 decided_absent=True，got {res}"
    assert res["ok"] is False
    assert elapsed < 30.0, f"不应空转满 login_timeout（elapsed={elapsed:.1f}s）"
    print("ok  已登录 + 无 article → 立刻判 not_found（decided_absent），不空转不误报登录墙")


def test_browser_auth_fetch_decides_absent_on_status404():
    """参考 fc2cmadb-crawler：Inertia Error 组件 status=404 → 直接判 not_found。

    Error 页可能不带 auth.user（loginedIn 判不到），若只依赖「已登录+无 article」会
    重新卡成登录墙/空转；status=404 是本站更直接的「不存在」信号，必须单独认出来。"""
    import time as _t
    _FakeBrowser.PROBE = '{"ok":false,"authed":false,"loggedIn":false,"hasPage":true,"status":404,"article":null}'
    _FakeBrowser.PAGE = "<html><body>Error 404</body></html>"
    orig = plugin.Browser
    plugin.Browser = _FakeBrowser
    try:
        t0 = _t.time()
        res = plugin.browser_auth_fetch("https://fc2cmadb.com/articles/2030113",
                                        profile_dir="nonexistent-profile",
                                        login_timeout=30.0)
        elapsed = _t.time() - t0
    finally:
        plugin.Browser = orig
    assert res["decided_absent"] is True, f"status=404 应按 not_found，got {res}"
    assert res["ok"] is False
    assert elapsed < 30.0, f"status=404 不应空转满 login_timeout（elapsed={elapsed:.1f}s）"
    print("ok  Inertia status=404 → 按 not_found（不依赖登录态，不空转不卡登录墙）")


async def test_browser_decides_absent_reports_notfound():
    """e2e：浏览器判定「已登录但条目不存在」→ 报 NO_USABLE_METADATA（未收录），
    而非 AGE_VERIFICATION；且不卡「弹过窗」标记、不进冷却、回填会话供复用。"""
    class _AbsentBrowser:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, url, **kw):  # noqa: ARG002
            self.calls += 1
            return {"html": None, "ok": False, "decided_absent": True,
                    "cookies": [{"name": "fc2cmadb-session", "value": "AUTH"}],
                    "cookie_header": "fc2cmadb-session=AUTH",
                    "user_agent": "FakeChrome/1.0", "url": url, "raw_html": "", "diag": []}

    spy = _AbsentBrowser()
    orig = plugin.browser_auth_fetch
    plugin.browser_auth_fetch = spy
    try:
        plugin._GATE.reset()
        provider, http, data_dir = _make([("404",)], cfg=Config(browser_attempts=3))
        try:
            await provider.fetch(SearchQuery(number="FC2-PPV-2030113"))
        except SourceError as exc:
            assert exc.reason == FailureReason.NO_USABLE_METADATA, exc.reason
        else:
            raise AssertionError("已登录确认不存在应报 NO_USABLE_METADATA，而非 AGE_VERIFICATION")
    finally:
        plugin.browser_auth_fetch = orig
    assert spy.calls == 1, f"判定不存在应一次到位，实际 {spy.calls}"
    key = provider._session_key()
    assert plugin._GATE.login_prompted(key) is False, "判定不存在不应卡住「弹过窗」标记"
    assert plugin._GATE.cooldown_left(key, 9999) == 0.0, "判定不存在不应进入冷却"
    assert (data_dir / "session.json").exists(), "登录会话应回填，供后续不在的番号复用"
    print("ok  已登录确认不存在 → NO_USABLE_METADATA，不误报 AGE_VERIFICATION，不卡标记/冷却")


# ---------- 并发闸门测试（任务 8：一批只起一个浏览器） ----------

class _GateHttp:
    """批量用例的假 HTTP：没带有效 cookie 就返回登录墙，带了才给正文。

    复用在 `_go_browser` 的双检路径里也会调它（用一个有效 cookie 再直连一次），
    因此直到批量结束都会持续响应（无脚本上限）。
    """

    def __init__(self, loginwall_html, article_html):
        self.loginwall = loginwall_html
        self.article = article_html
        self.calls = 0

    @property
    def web_client(self):
        return self

    async def get_text(self, url, *, headers=None, cookies=None, encoding="utf-8"):
        self.calls += 1
        # 有效登录态（spy 翻转后回填的 cookie）→ 正文；否则登录墙
        if (cookies or {}).get("fc2cmadb-session") == "AUTH":
            return self.article
        return self.loginwall


async def test_batch_opens_single_browser():
    """一批并发撞登录墙 → 只有 1 个任务真正起浏览器（其余复用其结果）。

    12 个 provider 共享同一个 `_GateHttp` 与同一个 `_AuthBrowserSpy`：第一个
    起浏览器翻转登录态后回填进程缓存，其余靠 `_go_browser` 拿锁后的双检直接
    复用，不再各起一个浏览器。
    """
    plugin._GATE.reset()
    loginwall = _loginwall_html()
    data_dir = Path(tempfile.mkdtemp(prefix="fc2cmadb-batch-"))
    http = _GateHttp(loginwall, _article_page())
    # flips=1 → 第一次调用停在登录墙，第二次翻转为已登录、返回正文，
    # 正好落在默认 browser_attempts=2 的次数内：第一个起浏览器的任务帮全批过登录。
    spy = _AuthBrowserSpy(loginwall, _article_page(), flips=1)
    orig = plugin.browser_auth_fetch
    plugin.browser_auth_fetch = spy
    try:
        ctx = PluginContext("fc2cmadb", http, None, data_dir)
        cfg = plugin.Fc2CmDbConfig(verify_number=False)  # 批量番号与 fixture 不同，别中途被番号校验掐掉
        providers = [plugin.Fc2CmDbProvider(ctx, cfg) for _ in range(12)]
        results = await asyncio.gather(
            *(p.fetch(SearchQuery(number=f"FC2-PPV-{5000000+i}"))
              for i, p in enumerate(providers)),
            return_exceptions=True)
    finally:
        plugin.browser_auth_fetch = orig
    assert all(not isinstance(r, BaseException) for r in results), results
    assert all(r is not None for r in results)
    assert spy.calls <= 2, f"12 个并发只该起≤2 个浏览器，实际 {spy.calls}"
    print(f"ok  12 并发撞登录墙，浏览器只起 {spy.calls} 次（进程级闸门，双检复用）")


# ---------- 连通性探测（issue #4：宿主 age_verification 误报） ----------

async def test_connectivity_home_ok():
    provider, http, _ = _make([("page", _inertia_page("Home"))])
    outcome = await provider.check_connectivity()
    assert outcome.status == "ok", outcome
    assert outcome.http_status == 200, outcome
    assert http.calls[0]["url"] == "https://fc2cmadb.com/", http.calls[0]
    print("ok  连通性：站根匿名 data-page=Home → ok（无凭据也不误报）")


async def test_connectivity_login_page_skipped():
    # 登录页本身也是 Inertia 页面；不能因为“有 data-page”就报 ok
    for cfg in (Config(), Config(cookie="fc2cmadb-session=STALE")):
        provider, _, _ = _make([("page", _inertia_page("Auth/Login"))], cfg=cfg)
        outcome = await provider.check_connectivity()
        assert outcome.status == "skipped", outcome
        assert outcome.skip_reason == "missing_credential", outcome
    print("ok  连通性：component=Auth/Login → skipped(missing_credential)（有/无 cookie 都一样）")


async def test_connectivity_not_inertia_failed():
    provider, _, _ = _make([("page", "<html><body>maintenance</body></html>")])
    outcome = await provider.check_connectivity()
    assert outcome.status == "failed", outcome
    assert outcome.reason == FailureReason.NO_USABLE_METADATA, outcome
    assert outcome.http_status == 200, outcome
    print("ok  连通性：非 Inertia 页（无 data-page）→ failed(NO_USABLE_METADATA)，不拿缺凭据掩盖故障")


async def test_connectivity_age_verify_falls_back():
    # 宿主把 200 正文误判成 AGE_VERIFICATION → 插件用 urllib 回退拿真实正文
    provider, _, _ = _make([("age",)])
    orig = plugin._urllib_get_text
    plugin._urllib_get_text = lambda url, **kw: _inertia_page("Home")
    try:
        outcome = await provider.check_connectivity()
    finally:
        plugin._urllib_get_text = orig
    assert outcome.status == "ok", outcome
    print("ok  连通性：宿主 AGE_VERIFICATION → urllib 回退拿正文 → ok（issue #4）")


async def test_connectivity_network_error_failed():
    provider, _, _ = _make([("429",)])
    outcome = await provider.check_connectivity()
    assert outcome.status == "failed", outcome
    assert outcome.reason == FailureReason.RATE_LIMITED, outcome
    assert outcome.http_status == 429, outcome
    print("ok  连通性：HTTP 429 → failed(rate_limited)，状态码原样上报")


async def test_connectivity_requires_host_support():
    # 旧宿主没有 ConnectivityOutcome → 返回 None，由宿主自行探测（插件不硬造类型）
    orig = plugin.ConnectivityOutcome
    plugin.ConnectivityOutcome = None
    try:
        provider, http, _ = _make([])
        assert await provider.check_connectivity() is None
        assert http.calls == [], "无 ConnectivityOutcome 时不应发请求"
    finally:
        plugin.ConnectivityOutcome = orig
    print("ok  连通性：旧宿主没有 ConnectivityOutcome → 返回 None（不硬造）")


async def main() -> int:
    test_smoke_import()
    test_descriptor_id_no_esl_namespace()
    test_digits_and_url()

    test_data_page_and_article()

    # Task 4 tests
    test_duration_variants()
    await test_parse_full()
    await test_drop_writer_same_tag_and_caps()
    test_notfound_empty()

    # Task 5 tests
    await test_fetch_fast_path()
    await test_fetch_with_actresses()
    await test_fetch_notfound_reports()
    await test_fetch_429_reports()
    await test_fetch_429_recovers()
    await test_404_falls_back_to_browser()
    await test_unlogged_batch_of_notfound_prompts_login_once()

    # Task 6 tests
    await test_webclient_age_verify_falls_back_to_urllib()
    await test_session_persist_and_reuse()
    test_write_session_atomic()

    # 连通性探测（issue #4）
    await test_connectivity_home_ok()
    await test_connectivity_login_page_skipped()
    await test_connectivity_not_inertia_failed()
    await test_connectivity_age_verify_falls_back()
    await test_connectivity_network_error_failed()
    await test_connectivity_requires_host_support()

    # Task 7 tests（慢路径：假浏览器 登录墙→等登录→正文；以及登录超时）
    await test_browser_login_wall_recovers()
    await test_browser_login_timeout()

    # F1 修复测试：已登录 + 未收录不再空转/误报，正文交回 fetch 报 NO_USABLE_METADATA
    test_browser_auth_fetch_notcollected_no_spin()
    await test_browser_notcollected_returns_no_usable()

    # 登录态区分修复：已登录 + 无 article（真不存在）→ decided_absent → NOT_FOUND
    test_browser_auth_fetch_decides_absent_when_loggedin_no_article()
    test_browser_auth_fetch_decides_absent_on_status404()
    await test_browser_decides_absent_reports_notfound()

    # Task 8 测试（并发闸门：一批只起一个浏览器）
    await test_batch_opens_single_browser()

    # Task 9 测试
    test_schema_localized()
    test_descriptor_fields()

    # Task 10 测试：title=None时触发NO_USABLE_METADATA
    await test_fetch_title_none_raises()

    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
