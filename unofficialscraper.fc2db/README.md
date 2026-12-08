# unofficialscraper.fc2db —— fc2db.net 插件（amane）

给 amane 加一个 fc2db.net 的 FC2 元数据源。

* 插件 id：`unofficialscraper.fc2db`
* 版本：**v0.1.0**
* 内容路由：仅 `fc2`
* 提供字段：标题、封面（`poster_urls` / `thumb_urls`）、发行日、时长、片商、
  标签、女优（含女优页「別名義」）、来源 URL
* **不提供**：简介、剧照墙（站点详情页没有这些来源）
* 来源站点：<https://fc2db.net>

---

## 1. 这个站点是怎么工作的

### 1.1 番号直接拼 URL

fc2db 的作品页是 `https://fc2db.net/work/<FC2 数字>/`。番号数字就是 URL 的一段，
所以插件不需要搜索：

```
FC2-PPV-5013872  →  https://fc2db.net/work/5013872/
```

前导零会被去掉（`FC2-PPV-05013872` 与 `5013872` 视为同一作品）。

### 1.2 作品页字段

作品页是 WordPress 服务端渲染，插件优先读 `VideoObject` JSON-LD：

| 字段 | 来源 |
| --- | --- |
| 标题 | `h1` 去掉 `[FC2-PPV-<数字>]` 前缀 |
| 发行日 | JSON-LD `uploadDate`，回退 `販売日` |
| 时长 | JSON-LD `duration`，回退 `収録時間`（`HH:MM:SS` / `MM:SS`） |
| 片商 | JSON-LD `publisher.name`，回退 `作品販売者` |
| 标签 | `/work-tags/` 链接文本 |
| 女优 | JSON-LD `actor[]`，回退 `出演女優` 链接 |
| 封面 | JSON-LD `thumbnailUrl`，回退 `og:image` |

JSON-LD 缺失或改版时自动回退到 HTML，不会因为一个脚本坏掉就整条失败。

### 1.3 女优「別名義」

女优页 `https://fc2db.net/actress/<id>/` 的头部有：

```html
<div class="text-sm text-text-sub mt-1">別名義：冨沢ゆりか</div>
```

多个别名用 ` / ` 分隔，例如：

```
すがわらゆうり / 一ノ瀬かえで / ちえり20歳
```

插件的处理：

| 环节 | 行为 |
| --- | --- |
| 抓取 | 对作品页里的每个女优（受 `max_alias_lookups` 限制）请求一次女优页 |
| 拆分 | 按 ` / `、`／` 拆分，去空、去重、去掉与主名相同的项 |
| 落点 | **全部写入 `actors`**：主名在前，别名随后 |
| 缓存 | `actor_aliases.json`，默认 30 天，避免重复请求 |
| 失败 | 女优页 404 / 挑战 / 网络错误只跳过该女优的别名，不影响主元数据 |

> **别名会进 `actors`，这是有意的取舍。** amane 的别名是**演员级**字段
> （`actor_aliases` 表 / 演员详情页的 Aliases），由内置演员资料源或手动编辑维护；
> 影片源插件的 `MediaMetadata.actors` 没有别名字段。宿主落库时会先查
> `actors.name`，再查 `actor_aliases.name`：已登记的别名会归并到同一个演员，
> 没登记过的别名会新建一个演员条目。不想要这个行为就设 `include_aliases=false`。

### 1.4 Cloudflare 与年龄确认

站点挂在 Cloudflare 后面，纯 HTTP 请求十几次后会升级为挑战页
（HTTP 200 + `One moment, please...` / `少々お待ちください…`）。插件的策略：

1. **HTTP 快路径**：带着缓存的 `cf_clearance` 和年龄确认 cookie 直接抓；
2. **撞挑战**：用内联 CDP 客户端拉起本机 Chrome / Edge 过一次挑战，
   拿到新的 `cf_clearance` 后写进进程缓存 + `cf_session.json`（默认复用 1500 秒）；
3. **年龄确认**：浏览器启动时预置 `mdb_age_gate_confirmed=1`，
   不需要在窗口里点「18歳以上です」；
4. **批量刮削**：进程级闸门保证同一时刻只起一个浏览器，其余任务等结果复用。

---

## 2. 安装 / 升级

1. 目录：`%LOCALAPPDATA%\Amane\plugins\sources\unofficialscraper.fc2db\plugin.py`
   （目录名必须与 id 一致）
2. amane → **管理 → 插件 → 重新扫描**
3. 把 `unofficialscraper.fc2db` 加进 fc2 路由：

   ```toml
   [scraping.content_routes]
   fc2 = ["unofficialscraper.fc2db"]
   ```

4. 首次撞 Cloudflare 挑战时会弹一个浏览器窗口（有头 + 立即最小化），
   等它自己过挑战即可；之后 `session_ttl` 内复用会话。

---

## 3. 设置项（全部可在 amane 面板里改）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `base_url` | `https://fc2db.net` | 站点基址 |
| `include_cover` | 开 | 写 `poster_urls` / `thumb_urls` |
| `include_tags` | 开 | 抓标签 |
| `include_actresses` | 开 | 抓女优 |
| `include_aliases` | 开 | 抓女优页「別名義」并写入 `actors` |
| `max_aliases` | 20 | 单个女优最多保留的别名数，0 = 不限 |
| `max_alias_lookups` | 5 | 每条作品最多抓几个女优页，0 = 不限 |
| `alias_cache_ttl_days` | 30 | 别名缓存有效期 |
| `drop_seller_same_tag` | 开 | 去掉与片商同名的标签 |
| `max_tags` | 30 | 标签上限，0 = 不限 |
| `verify_number` | 开 | 校验页面 `商品ID` 与请求数字一致（忽略前导零） |
| `retries` | 3 | 普通请求失败重试次数 |
| `rate_limit` | 1.0 | 每次请求前的 sleep 秒数 |
| `request_retry_delay` | 1.5 | 重试起始间隔，逐次递增 |
| `browser_fallback` | 开 | 撞挑战时起浏览器 |
| `browser_path` | 空 | 留空自动找 Chrome / Edge |
| `browser_headless` | 关 | 无头 Chrome 会被 Cloudflare 识破 |
| `browser_singleton` | 开 | 批量时只起一个浏览器 |
| `browser_attempts` | 2 | 一次放行内最多顺序尝试几次 |
| `refresh_cooldown` | 20 | 过挑战失败后的冷却秒数 |
| `browser_proxy` | 空 | 留空跟随 amane 网络设置 |
| `challenge_timeout` | 45 | 等挑战通过的最长秒数 |
| `session_ttl` | 1500 | `cf_clearance` 复用时长 |
| `cookie` | 空 | 手动 Cookie 头种子 |
| `user_agent` | 空 | 留空用会话 UA |
| `debug_dump` | 开 | 写 `debug/debug.log` |
| `debug_save_pages` | 开 | 页面落盘到 `debug/` |
| `report_misses` | 开 | 未命中抛 `SourceError`，否则返回 `None` |

---

## 4. 排错

```bash
%LOCALAPPDATA%\Amane\plugins\unofficialscraper.fc2db\
    debug\debug.log          # 每一步
    debug\work_*.html        # 作品页原文
    debug\actress_*.html     # 女优页原文
    debug\cloudflare.last.html
    cf_session.json          # cf_clearance + UA（可删，删了会重新过挑战）
    actor_aliases.json       # 女优 id → 别名缓存（可删）
```

常见 `reason`：

| reason | 含义 | 处理 |
| --- | --- | --- |
| `missing_credential` | 没有 `cf_clearance`，连通性探测跳过 | 正常；实际刮削时会自动起浏览器 |
| `cloudflare_challenge` | 浏览器也没过挑战 | 看 `debug/cloudflare.last.html`；网络/代理问题居多 |
| `no_usable_metadata` | 页面拿到了但没解析出标题，或番号不符 | 看 `debug/work_*.html`，可能是站点改版或未收录 |

别名缺失时：先看 `debug/actress_*.html` 是否存在。如果女优页撞了挑战，
插件会跳过别名但保留主元数据；可以关掉 `include_aliases` 或调大
`max_alias_lookups` 再试。

---

## 5. 已知限制

* 只覆盖 `fc2`。
* 不提供简介、剧照墙（站点没有）。
* 别名全部写进 `actors`；未登记的别名会产生额外的演员条目。
* 需要本机 Chrome / Edge 过 Cloudflare。
* 站点数据完整性由站点决定，插件如实反映，不编造。
