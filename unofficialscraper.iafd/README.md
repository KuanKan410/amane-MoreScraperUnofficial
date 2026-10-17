# unofficialscraper.iafd —— IAFD（欧美电影元数据）

IAFD（Internet Adult Film Database，iafd.com）欧美电影元数据源。标题搜索 + 详情页解析，纯 HTTP，无需浏览器。

## 覆盖字段
| 字段 | 来源 | 备注 |
| --- | --- | --- |
| title | 详情页片名 | 必填 |
| release | Release Date | YYYY-MM-DD |
| runtime | Minutes | 分钟 |
| studio | Studio 链接 | |
| director | Director 链接 | 可关 include_director |
| actors | Performers 区 | 过滤 Unknown |

**不提供**：封面（poster）、剧情、标签、剧照——IAFD 标题页无这些来源，请用其它源兜底封面。

## 站点实测细节
- 可抓性：标题搜索和详情页均可通过纯 HTTP 请求获取，无需浏览器或反爬绕过工具
- 内容类型：`content_types={"western"}`，适配欧美地区内容
- 请求方式：纯 HTTP，不依赖 JavaScript 渲染或浏览器环境

## 配置项表
| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `base_url` | "https://www.iafd.com" | 站点基址，可替换为镜像/代理前缀 |
| `request_retries` | 2 | 普通请求失败后的重试次数 |
| `request_retry_delay` | 1.5 | 重试起始间隔（秒），逐次递增 |
| `rate_limit` | 1.0 | 每次请求前的 sleep 间隔（秒），避免触发限速 |
| `include_actors` | 开 | 是否获取演员信息 |
| `include_director` | 开 | 是否获取导演信息 |
| `report_misses` | 关 | 未命中是否抛 SourceError 让 Amane 记录，否则静默返回 None |
| `debug_dump` | 关 | 是否开启调试日志 |
| `debug_save_pages` | 关 | 是否保存抓取的 HTML 页面用于排查 |

## 反爬与限速注意事项
- IAFD 存在 Cloudflare 被动 JS 信标，无主动托管挑战，纯 HTTP + 桌面 UA 即可直连获取内容
- 需注意请求速率，避免频繁请求导致 IP 被临时限制（建议按`request_retries`和`rate_limit`配置使用）

## 排错指引
- 请求超时：检查网络连接，适当调整`request_retry_delay`或`rate_limit`参数
- 字段缺失：确认详情页对应选择器是否变更，可通过调试日志（开启`debug_dump`）检查返回的 HTML 内容
- 搜索无结果：确认搜索关键词格式正确，IAFD 的标题搜索支持英文片名

## content_types 说明
本插件支持欧美（Western）内容，因此配置中需设置`content_types={"western"}`；在 Amane 内容路由里把 `unofficialscraper.iafd` 勾进 `western` 内容类型。

---

## 开发自测
```bash
python -m pytest tests/test_iafd_parse.py -q   # 离线解析测试
```
