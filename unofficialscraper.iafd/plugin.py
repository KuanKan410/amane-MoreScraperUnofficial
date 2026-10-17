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