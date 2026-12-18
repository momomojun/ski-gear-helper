---
name: ski-gear-crawl
description: 用 ski-gear-helper（滑雪装备小帮手）的 Python 爬虫抓取最新滑雪装备价格，检查失败和商品数异常下降的网站、修复解析代码，做数据质量检查，然后打包数据并在用户确认后发布到 GitHub Release。用户说“抓价”“更新价格数据”“跑一次爬虫”“发布数据包”“ski gear crawl”“update ski prices”时使用。
---

# 滑雪装备抓价（ski-gear-helper）

抓取由项目自带的 Python 爬虫完成；你的工作是：准备环境 → 运行抓取 → 看结果、找出坏掉的网站 → 修解析代码（走 PR）→ 质量检查 → 打包 →
**向用户展示摘要并等待明确同意** → 发布 → 汇报。

## 0. 约定

- 所有命令都在项目根目录（有 `skideals/`、`config/` 的那个目录）运行。还没有代码就先 `git clone https://github.com/momomojun/ski-gear-helper.git`。
- 下文用 `PY` 代表虚拟环境里的 Python，两种系统写法不同，其余参数完全一样：
  - Windows（PowerShell / cmd）：`.venv\Scripts\python`
  - macOS / Linux：`.venv/bin/python`
- 路径参数统一写正斜杠（`data/skideals.db`），Windows 上 Python 也能识别。
- 不要用 `&&` 串命令（老版本 PowerShell 不支持），一条一条运行。

## 抓取礼仪（必须遵守，不许为了“抓全”去改）

- 遵守每个网站的 `robots.txt`（含 Crawl-delay）。爬虫已内置，**不要**关掉或绕过 `skideals/net.py` 里的 robots 检查和限速。
- 同一网站的请求串行、间隔 ≥ 1.5 秒；不要调大 `crawl_workers` 以外的并发，不要缩短 `min_interval`。
- 不破解验证码、不登录任何账号、不伪造 cookie。被反爬拦截（状态 `blocked`）就如实记录为失败，**不算 bug，不要试图绕过**。
- `robots` 状态表示网站禁止抓取该路径：如实报告，不要改路径去规避。
- 修代码时在本地用已保存的 HTML / JSON 或少量请求验证，不要为调试反复全量抓同一个网站。

## 1. 检查环境

依次检查，缺什么就告诉用户怎么装（不要自作主张装系统级软件）：

1. Python 3.11+：Windows 运行 `py -3 --version` 或 `python --version`；macOS 运行 `python3 --version`。
2. 虚拟环境：没有 `.venv` 就创建并装依赖
   - Windows：`py -3 -m venv .venv`，然后 `.venv\Scripts\python -m pip install -r requirements.txt`
   - macOS / Linux：`python3 -m venv .venv`，然后 `.venv/bin/python -m pip install -r requirements.txt`
   - 已有 `.venv` 也跑一次 `PY -m pip install -r requirements.txt`（依赖可能更新过）。
3. 代码最新：`git status` 干净的话 `git pull`；有未提交改动先问用户。
4. GitHub 命令行（只有发布时需要）：`gh --version` 和 `gh auth status`。没装：Windows `winget install GitHub.cli`，macOS `brew install gh`；没登录：让用户自己运行 `gh auth login`。

## 2. 拿到最新基线

本地数据库 `data/skideals.db` 不存在或明显过期时，先拉最新数据包（不比本地新会自动跳过，覆盖前自动备份）：

```
PY -m skideals release pull
```

然后保存抓取前每个网站的商品数，后面用来找异常下降（`<技能目录>` 是这个 SKILL.md 所在目录）：

```
PY <技能目录>/scripts/site_counts.py save data/before-crawl.json
```

## 3. 运行抓取

默认全部启用的网站、全部分类（118 家左右，约 1–2 小时，网络慢时更久）。用户只要部分时可以缩小范围：

```
PY -m skideals crawl                      # 全部
PY -m skideals crawl evo rei              # 只抓这些网站 id（见 config/retailers.toml）
PY -m skideals crawl -c ski -c boot       # 只抓这些分类
```

- 抓取时间长：放到后台运行并把输出写进日志文件（例如重定向到 `data/crawl-run.out`），定期看进度；不要因为超时把它杀掉重跑。
- 结束时会打印一段 JSON 汇总（每个网站的 `status` / `n` / 各分类结果）。日志在 `data/crawl.log`。
- 同时只能有一个抓取在跑：如果本地网页（`serve`）开着并且正在自动更新，先等它结束。

## 4. 找出有问题的网站

```
PY <技能目录>/scripts/site_counts.py diff data/before-crawl.json
PY scripts/diagnose_coverage.py
```

- `site_counts.py diff`：列出商品数下降超过 30% 的网站，和状态是 `error` / `blocked` / `robots` / `empty` 的网站。
- `diagnose_coverage.py`：报告写到 `data/diagnostics/coverage-report.md`（汇总、按站核查队列）和 `coverage-details.md`（网站 × 分类明细、日志证据）。
- 分类看待：
  - `blocked` / `robots`：礼仪问题，不修，只报告。
  - 偶发网络错误（超时、5xx）：可以对单个网站重抓一次 `PY -m skideals crawl <id>`，仍失败就报告。
  - `error`（解析异常、JSONDecodeError、404 入口）或商品数大幅下降而状态是 `ok`/`partial`：通常是网站改版，进入第 5 步。

## 5. 修复解析代码（走 PR，不要直接推 main）

1. 定位：`config/retailers.toml` 里找到该网站的 `adapter`；分类入口在 `config/categories.toml` 的 `[<网站id>.<分类>]`；
   解析代码在 `skideals/adapters/<adapter>.py`；联网测试样例在 `tests/live_*.py`，离线测试在 `tests/test_adapter_*.py`。
2. 用一两个请求看真实页面 / 接口变成了什么样（遵守上面的礼仪），改解析代码或入口配置。Shopify 店铺的分类入口可以用 `PY -m skideals discover <店铺网址>` 重新生成。
3. 给修好的情况加一条离线测试（把样例 HTML / JSON 写进测试里），然后跑全部测试，必须全过：
   ```
   PY -m pytest -q
   node --test tests/test_frontend_prices.cjs
   node --test tests/test_frontend_sections.cjs
   ```
   （没装 Node 就跳过两条 node 测试并在汇报里说明。）
4. 重抓修好的网站确认有商品：`PY -m skideals crawl <id>`。
5. 新开分支提交并开 PR，**不要推到 main**：
   ```
   git switch -c fix/crawl-<网站id>
   git add <改动的文件>
   git commit -m "fix: <网站> 适配改版后的页面结构"
   git push -u origin fix/crawl-<网站id>
   gh pr create --fill
   ```
   修不好或需要较大改动的，记下原因放进汇报，不要阻塞发布。

## 6. 数据质量检查

```
PY -m skideals audit
```

看有没有大量分错类、价格异常（比如价格为 0、原价低于现价、一下子出现很多 90% 折扣）。明显是某个网站解析错的，回到第 5 步，或者在汇报里点名。
数据整体可疑（比如在架商品比上一版少了一半以上）时，**不要发布**，先告诉用户。

## 7. 打包

```
PY -m skideals release pack
```

生成 `data/release/skideals-data-<数据日期>.tar.gz`、`.sha256` 和 `manifest.json`。不含关注、提醒、设置这些个人数据。

## 8. 停下来，请用户确认是否发布（必须）

先生成摘要（只读，不上传）：

```
PY -m skideals release summary
```

把下面这些内容原样整理给用户看，然后**明确提问“是否发布到 GitHub Release？”并结束这一轮，等用户回答**：

- 数据日期、有商品的网站数、在架商品数
- 和上一版 `data-latest` 相比新增 / 减少多少商品（摘要里有）
- 失败的网站（第 4 步的结果，以及摘要里的失败列表）和你修了哪些（附 PR 链接）
- 数据包大小、sha256
- 要发布到哪个仓库、哪些 tag（`data-<日期>` 和 `data-latest`）

规则：

- 只有用户在对话里**明确同意**（例如“发布”“可以”“yes”）才进入第 9 步。沉默、含糊或者只说“继续”但没有回答发布问题，都视为没有同意，再问一次。
- 用户不同意：不发布，告诉用户数据包留在本地的路径（`release summary` 最后一行），结束。
- 发布到哪个仓库也要用户确认：默认是 git `origin` 指向的仓库；用户要发到别的仓库时加 `--repo 拥有者/仓库名`。

## 9. 发布（仅在用户明确同意之后）

`release publish` 本身也会打印摘要并询问 y/N；你的命令行不是交互终端，它会拒绝。**用户已经在对话里明确同意**后，用 `--yes` 表示这份同意：

```
PY -m skideals release publish --yes
```

（用户指定了仓库就加 `--repo 拥有者/仓库名`。）命令会上传到 `data-<日期>` 和滚动的 `data-latest`，并打印下载链接。

## 10. 汇报

用简短中文告诉用户：

- 抓了多少网站、多少在架商品；和上一版相比的变化
- 失败的网站及原因（被拦截 / robots / 解析错误 / 网络），修了哪些（PR 链接），没修的为什么
- 质量检查发现的问题
- 数据包本地路径；如果发布了，给出 `data-latest` 的下载链接：
  `https://github.com/<仓库>/releases/download/data-latest/skideals-data.tar.gz`
