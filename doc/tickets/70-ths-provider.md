# 70: 同花顺社区 Provider（浏览器后端 + cookie 预热 + 降级）

**What to build:** 补齐第二个站，实现票 67 留的 `BrowserTransport` 占位，让同花顺个股吧的帖子以同一套
`SocialPost` 模型落库。浏览器后端要能同时支持本地有头调试与服务器无头运行。

**Blocked by:** 67（Transport 契约、`SocialPost` 模型、`runner` 编排）

**Status:** 部分通过。公开热榜可用，浏览器 DOM 路径仍待独立验收。

### 最新公开接口复核

在未配置自定义接口的环境中，对 000001.SZ 执行单页采集。首次 dry-run 抓取 8 帖、28 条评论。
再次运行时在独立 PostgreSQL 库写入 7 帖，7 个不同的 post_id，正文均非空，平台为 ths。
两次为独立的实时请求。默认 discover 先走公开热榜，不能把这组数据计作浏览器 DOM 成功。
下文旧版“不可达”结论只适用于当时的页面路径。未更改默认采集开关。
**Triage:** ready-for-agent

## 背景

实测（2026-11-27）：`t.10jqka.com.cn/guba/{code}/` 返回 200、41KB，但**HTML 里没有帖子数据**——
Vue 2 + axios 渲染，列表由 XHR 填充；常见路径盲猜（`api/guba/list`、`api/post/list`）均 404。
同花顺还有 `hexin-v` 风控令牌。

明确的技术红线：**不逆向 `hexin-v` 生成算法**。做法是用真实浏览器正常访问一次，
把产生的 cookie 注入 HTTP 会话（「以普通访客方式访问」），过期再预热。
逆向算法一旦改版就全废，且属于规避技术措施，不值得为个人研究平台承担这个维护成本。

维护成本预估是淘股吧的约 3 倍，故排在 P1，不与基座同批交付。

## 改动点

### 1. `transport.py` 实现 `BrowserTransport`

- 新增可选依赖 `playwright`（放进 `pyproject.toml` 的可选组，不在主依赖里）；
  未安装时该 Provider 直接报「不可用」并记 `failed`，**不影响淘股吧链路**。
- `headless` 由配置控制：本地默认 `false`（有头可调试），服务器默认 `true`。
- 统一暴露 `get(url) -> Response` 与 `session_cookies()`，与 `HttpTransport` 同接口，
  `build_providers` 无需感知用的是哪个后端。
- **cookie 预热**：启动或 403/302 登录页时，浏览器访问首页 → 导出 cookie → 注入
  `HttpTransport` 会话；预热次数写进 `social_fetch_attempt.detail`。

### 2. `providers/ths.py`

两条路径，运行时自动降级：

- **快路径**：本地有头调试时录制一次 XHR，把接口路径固化进配置，走 `HttpTransport`。
- **兜底路径**：快路径 404 / 结构变化时，用 `BrowserTransport` 打开 guba 页，
  等待帖子列表节点渲染完成，从 DOM 抽取。

DOM 选择器与接口路径**集中放在一个配置字典**里，改版时只改这里，不动解析主逻辑。

### 3. 限速与熔断

单域名 QPS **0.2**（淘股吧 0.5 的 2.5 倍保守），间隔 4–8s 随机抖动；
采集窗口沿用票 67 的 `08:00–23:30`；连续 5 次 `blocked` 熔断**本站点**本轮，
剩余目标记 `skipped`，不把整批标成失败。

### 4. `runner.py` 接入

`build_providers(platform='ths')` 纳入编排；`target_kind='quotes'` 复用同一套
断点与幂等逻辑；`error_kind` 增加 `browser_unavailable` 与 `cookie_stale` 两类便于排查。

### 5. 契约测试

`tests/social/fixtures/ths_guba_000001.html`（SPA 骨架）+ 录制的一份 XHR 响应体，
经 `Transport` 注入，**不触网**。DOM 抽取路径用本地静态 fixture 页加载，不请求真实站点。

## 非目标

- 不登录、不复用账号 cookie（用户明确只用公开页面）。
- 不抓评论区（风控最严，收益不明确）。
- 不做多账号会话池、代理轮换、验证码识别。
- 不做实时盘中采集。

## 验收

- [ ] 无头模式下，至少 1 只个股能取到 ≥ 1 页帖子并落库，`platform='ths'`。
- [ ] 快路径接口失效时自动回落浏览器，日志与 `detail` 里能看到降级原因。
- [ ] 移除 Playwright 后，淘股吧 discover 任务仍全绿（可选依赖隔离）。
- [ ] 人为返回 403 触发 cookie 预热，预热成功后同批任务继续，不整批中断。
- [ ] 连续 5 次 `blocked` 熔断生效，`social_fetch_attempt` 里剩余目标为 `skipped`。
- [ ] 全部测试跑 fixture，断网可过。

## 实现（2026-11-27）

- 12 个离线契约测试 `tests/test_ticket70_ths.py`（DOM 兜底、快路径、降级、cookie 预热、
  `browser_unavailable` 隔离、0.2 QPS、工厂装配）；票 67–70 合计 58 passed，ruff / pyright 0 error。
- `transport.py` 新增具体 `BrowserTransport`：Playwright 可选依赖，缺失时抛
  `TransportError(kind="browser_unavailable")`；`prewarm()` 正常访问首页导出 cookie，
  `HttpTransport.set_cookies()` 注入会话，**不逆向 hexin-v**。
- `providers/ths.py`：`api_url` 快路径 JSON → 失败自动回落浏览器 DOM；403/302 触发一次预热重试；
  选择器集中在 `DEFAULT_SELECTORS`；页面既无帖子节点也无空吧标记时记 `parse` 而不是静默 `empty`。
- `pyproject.toml` 新增可选组 `browser = ["playwright>=1.40"]`（主依赖不变）；
  配置新增 `social_ths_api_url` / `headless` / `wait_selector` / `browser_channel`。

### 站点实测结论（2026-11-27 二次复核，勿重复排查）

- `t.10jqka.com.cn/newcircle/post/getPostList/` 带 `fid=6` 返回 `errorCode:-1 未登录`，
  不带 fid 返回 `-10001 无权限访问` → **公开不登录场景没有可直接复用的列表接口**。
- 沙箱内 `playwright install chromium` 下载挂起 35 分钟无产出（CDN 返回 307 但传输卡住），
  已清理挂起进程；**该二进制不必要** —— 本机 `/Applications/Google Chrome.app` 可用，
  `channel="chrome"` 无头实测启动/渲染正常，浏览器本身不是瓶颈。
- 用系统 Chrome 无头真实访问 `https://t.10jqka.com.cn/guba/{code}/`，
  000001 / 300308 / 600410 三只（含页面「最热个股」榜首）均返回 200、渲染后 HTML ≈148KB，
  标题与行情组件正常；但 `postlist-box` / `postlist-content` 容器内容**为空**，
  页面文案「暂时还没有帖子 / 未登录」，并出现 `post-list-kong`、`no-list-title` 占位。
- **关键证据**：上述页面 `xhr`/`fetch` 请求数为 **0**（唯一异步请求是
  `xfer.10jqka.com.cn/femonitor/api/sendevent` 监控上报）；控制台有
  `Cannot read properties of undefined (reading 'editor')` 与证书错误。
  即**未登录态前端根本不发起帖子列表请求**，不是「接口路径没找到」或「选择器待校正」。
- 结论：在用户明确「不登录、只用公开页面」的约束下，同花顺股吧**没有可采集的帖子数据**。
  真实容器 class 已记录如上，但帖子节点 class 无从获得（列表为空）；
  `DEFAULT_SELECTORS` 仍是约定值，仅在将来有登录态 / 结构变化时才有校正意义。

### 未达成验收（判定为不可达，非待办）

- 票面验收「无头模式下至少 1 只个股取到 ≥ 1 页帖子并落库」**判定为公开场景不可达**：
  不是环境或选择器问题，而是站点在未登录态不返回列表数据。离线 fixture 全绿仅证明
  解析与降级逻辑正确，**不证明线上可用**，这一点必须在交付里说清。
- 因此本票交付定位为「可复用的浏览器 Transport + 降级框架 + 离线契约」，
  ths Provider **不纳入默认编排**：`social_platforms` 默认空、`social_crawl_enabled=False`，
  不会误跑产生误导性的 empty 健康度记录。
- 若将来放宽约束，前置条件是用户自行提供登录态并重新录制 XHR；届时再启用
  `QUANT_SOCIAL_THS_API_URL` 或按真实 DOM 校正 `DEFAULT_SELECTORS`。在此之前**不建议**
  再花时间尝试录制接口或下载浏览器二进制。

### 与票面描述的偏差

- 系统已装 Google Chrome，故 `BrowserTransport` 优先用 `channel="chrome"` 复用本机浏览器，
  不强依赖 `playwright install chromium`（沙箱内该下载卡住，已确认不必要）。
- 票面「本地有头调试录制 XHR 后启用快路径」经实测不成立：未登录态无 XHR 可录。
