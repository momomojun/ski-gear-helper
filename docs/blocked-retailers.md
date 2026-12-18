# 不可直接抓取的网站与正规数据渠道（2026-12-18 复查）

最近一次完整抓取中有 7 家网站失败。逐家用项目的 `Fetcher`（curl_cffi，遵守 robots，每个入口只请求 1–3 次，不开浏览器回退）复查，结果如下。

## 复查结果

| 网站 | 真实响应 | 原因分类 | 处理 |
|---|---|---|---|
| backcountry | 首页、分类页、连 robots.txt 都是 HTTP 202，`server: CloudFront`，`x-amzn-waf-action: challenge`，正文 2383 字节的 AWS WAF `challenge.js` 页 | 真反爬挑战 | 停用（`enabled = false`，写明原因） |
| steepandcheap | 同上（Backcountry 同一套 AWS WAF） | 真反爬挑战 | 停用 |
| levelnine | 同上（2387 字节 AWS WAF 挑战页） | 真反爬挑战 | 停用。另外：它借用 backcountry 抓取器，但 categories.toml 写的是 `pages`，抓取器只认 `categories`，就算没有 WAF 也会请求错误的 `/cat/...` 地址 |
| sportconrad | 首页和分类页都是 HTTP 403，`server: cloudflare`，`cf-mitigated: challenge`，标题 “Just a moment...”；robots.txt 200 且允许 | 真反爬挑战 | 停用 |
| stance | Shopify 店铺：`/products.json`、`/collections/snow-socks/products.json`、`/search/suggest.json`、`.atom` 全部 200 但为空；商品页跳回首页；`/collections/snow-socks.json` 显示 150 个商品。换 TLS 指纹 / 普通 urllib 结果一样。`robots.txt` 和 `/agents.md` 要求代理使用 UCP（MCP）接口，并用 Web Bot Auth 标明身份 | 网站改版：对匿名客户端隐藏目录，要求走正规接口 | 停用（不注册身份就不抓） |
| danner | `/graphql` 返回 HTTP 403 + `cf-mitigated: challenge`；分类页 `/men/hike`、`/women/hike` 正常 200 | 原接口被挑战；页面本身公开 | **已修复**：改读分类页里的 Constructor.io 前端配置，调用页面自己用的公开 browse 接口（见下） |
| bobssportschalet | 复查时首页、分类页都正常 200（Cloudflare 后面，robots `Crawl-delay: 10`） | 无法复现；最可能是限流 / 临时错误被旧代码误判成“被挡” | 保持启用；429 / Retry-After 修复后不会再被误判 |

### Danner 的判断依据

- `/graphql` 被 Cloudflare 托管挑战，不再请求，也不尝试通过挑战。
- 分类页 robots 允许、正常 200；商品网格由前端从 `ac.cnstrc.com/browse/group_id/<分组>` 加载，key、分组、预过滤条件、隐藏字段、价格字段名都写在分类页的 `Lfi_ConstructorUi` 配置里。抓取器每次从分类页读出这些值，只调用同一个 browse 接口（每页 100 个）；`ac.cnstrc.com` 没有 robots.txt（404）。
- 沿用 Fetcher 的限速；如果这个接口也出现挑战或 403，按“被挡”处理并停用，不再换路。
- 这个接口没有尺码和库存，所以 Danner 商品现在不带尺码，库存状态为“未知”。

## 正规数据渠道调研（只调研，未注册任何账号）

| 网站 | 渠道 | 需要什么 | 数据字段 / 频率 | 限制 |
|---|---|---|---|---|
| Backcountry | 联盟计划，公开资料显示在 **AvantLink** 和 **Impact** 上（官网 `/sc/affiliate-program` 页写佣金 4–12%） | 申请成为联盟发布者（publisher）并通过商家审批 | AvantLink 商家 datafeed：商品名、SKU、品牌、类目、现价 / 原价、库存、图片、商品链接（带联盟跟踪）；AvantLink 每天拉取更新一次 | 只能在联盟合作范围内使用，展示时要用联盟链接；有发布者被踢出计划的案例，审批不保证 |
| Steep & Cheap | Backcountry 旗下，第三方目录显示在 **Impact** 上（另有 FlexOffers 条目显示已关闭） | Impact 发布者账号 + 商家审批 | Impact 的 Catalog（商品目录）功能可提供商品 feed，字段类似；是否开放 feed 要在审批后看 | 同上；目录信息可能过时，需要在 Impact 后台确认 |
| Level Nine Sports | 第三方目录显示在 **Impact**（状态 open）和 Sale Gains 上；没找到 AvantLink 的证据 | Impact 发布者账号 + 审批 | 未确认是否提供商品 feed | 需要在网络后台确认 |
| Sport Conrad | 没找到它在 Awin 等德语区联盟网络的公开商家页 | 直接联系商家询问合作 / 数据接口 | 未知 | 德语区联盟商家常见条款：商品数据只能用于自己的网站 / 比价，禁止转投 Google Shopping 等平台 |
| Stance | **Shopify UCP**（店铺 `/.well-known/ucp` 公布了 `dev.ucp.shopping.catalog.search`，MCP 端点 `stance-us.myshopify.com/api/ucp/mcp`）；联盟方面第三方目录显示美国站在 Impact、欧洲站在 Awin（CJ 条目已关闭） | UCP：服务端调用必须使用 **Web Bot Auth**（给请求签名、公布公钥，按 Shopify 文档注册代理身份）；联盟：Impact / Awin 账号 + 审批 | UCP 目录搜索返回商品、变体、价格、库存；实时 | `agents.md` 要求代理标明身份、遇到 429 要退避并遵守 Retry-After；不能用脚本绕过 |

其他渠道的结论：

- **Google Merchant Center / Content API**：只对商家自己的账号开放，没有公开读取别家商品数据的接口；Google Shopping 页面本身也禁止自动抓取。
- **商品 sitemap**：Backcountry 系的 sitemap 同样在 AWS WAF 后面；Stance 的 sitemap 里已经没有商品 sitemap（只有页面、集合、博客和 agents.md）。sitemap 也不带价格。
- **公开 API**：这几家都没有面向第三方的公开商品 API（Stance 的 UCP 除外，但需要 Web Bot Auth）。

建议：如果以后要恢复 Backcountry / Steep & Cheap，优先申请 AvantLink（户外行业商家多，datafeed 每天更新，也能顺带覆盖其他户外店）；Stance 可以等项目有固定的 Web Bot Auth 身份后再走 UCP。

资料来源：[Backcountry 联盟计划页](https://backcountry.com/sc/affiliate-program)、[AvantLink：All About Datafeeds](https://support.avantlink.com/hc/en-us/articles/203883345-All-About-Datafeeds)、[affilimate：Backcountry 联盟计划](https://affilimate.com/programs/backcountry-affiliate-program/)、[affilitizer：Steep and Cheap](https://www.affilitizer.com/programs/steepandcheap.com)、[affi.io：Level Nine Sports](https://affi.io/m/level-nine-sports)、[affi.io：Stance](https://affi.io/m/stance)、[Awin 商家条款示例（Decathlon DE）](https://ui.awin.com/merchant-profile-terms/14353)、Stance 的 `/robots.txt`、`/agents.md`、`/.well-known/ucp`（2026-12-18 读取）。
