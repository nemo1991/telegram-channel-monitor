# 3.0.2 插件生态规划：现状审视、问题清单与在线发布平台

> **历史文档**（点时间快照，2026-12-03 自 `docs/` 归档到 `docs/history/`；原文写于
> 2026-12-01，状态 Proposed）。阶段 A~D 已全部落地并完成首次真实发布，本文件描述的是
> 当时的规划，其中的路径 / 参数 / 措辞可能已与实现有出入。现状以
> [`../PLUGIN-SOURCES.md`](../PLUGIN-SOURCES.md) /
> [`../PLUGIN-DEVELOPMENT.md`](../PLUGIN-DEVELOPMENT.md) /
> [`../AGENTS.md`](../AGENTS.md) 为准；索引见 `docs/README.md`。
>
> **已知与实现的出入**：第 3.3 节写 detached signature（产物 `index.json.sig`），
> 而第 3.4 节的 schema 草案与最终实现均为**内联 `signature` 字段**（去该字段后的
> 规范化字节签名）。安全属性等价，以 3.4 节与 `PLUGIN-SOURCES.md` 为准。

---

## 〇、执行摘要

3.0.0/3.0.1 的插件系统**骨架是健康的**：协议/发现/生命周期三层分离、发现≠启用、
安装≠启用、失败隔离、原子安装回滚、allowlist 防门面腐烂——这些都不该推翻。

但 3.0.1 的「插件源」在信任模型上有一个**根本性自相矛盾**：它用 `artifact.sha256`
做完整性校验，而哈希值就写在**与 zip 包同一个源**的 `index.json` 里。HTTPS 只保证
"连的是这个域名"，不保证"这个域名的内容可信"。一旦源被攻破或作者作恶，攻击者同时
改包和哈希，校验全部通过，而插件是**进程内无沙箱代码**。这等同于 apt 不加 GPG 签名、
只校验"下载文件与下载页写的一致"。

据此，3.0.2 的核心不是加功能，而是**补信任根 + 建发布平台**：

1. **签名索引**（最高优先级）：Ed25519 detached signature，公钥编译进宿主，建立
   `公钥 → index → hash → zip → 代码` 的完整信任链。
2. **在线发布平台**：GitHub Actions 自动校验/打包/签名，Cloudflare Pages 托管静态
   index + zip + 浏览站点，宿主内置官方源供一键订阅。
3. **补齐半成品**：`update` 动作、缓存降级、来源身份、schema 演进机制。

---

## 一、现状审视：哪些设计是合理的

先明确不该动的部分，避免"重构冲动"误伤已经正确的决策。

| 设计 | 判断 | 理由 |
|---|---|---|
| `registry.py` / `loader.py` / `host.py` 平级分层 | ✅ 合理 | 协议、发现、生命周期职责单一；零 Qt/UI，`tests/test_architecture.py` AST 守护 |
| 发现≠启用、安装≠启用 | ✅ 合理 | 装了坏插件也能进应用，`enabled.json` 是唯一启用真源 |
| 四文件真源分离（`sources` / `installed` / `enabled` / `config`） | ✅ 合理 | 来源、版本、启用、配置互不污染，避免状态机漂移 |
| 原子替换 + 失败回滚（`.install-*` staging / `.backup-*`） | ✅ 合理 | 覆盖安装失败保留旧版本，符合可恢复性要求 |
| zip-slip / 符号链接 / 绝对路径 / 大小上限防护 | ✅ 合理 | 外部不可信输入的边界守得很扎实 |
| 窄门面 + allowlist 守护（`PluginApi` / `PluginContext` / `SchedulerView`） | ✅ 合理 | 防"门面腐烂成第二个 god facade"，治理门禁有意设置 |
| `PLUGIN_API_VERSION` 与营销版本解耦 | ✅ 合理 | SPI 契约版本不该随 UI 版本号漂移 |
| 失败隔离（逐插件降级） | ✅ 合理 | 单插件失败不拖垮启动/暂停/恢复/退出 |

**结论**：这是一套经过深思的系统，下面的问题都是"在一套好骨架上补缺口"，不是推倒重来。

---

## 二、问题清单（按严重程度）

### P0-1 · 信任模型自相矛盾：哈希与包同源，校验形同虚设

**证据**：`registry.py`

- `PluginSource.index_url`（:211）拼出索引 URL；`Artifact.from_dict`（:102）只校验
  `url` 是 HTTPS，不要求与源同域。
- `PluginIndex.from_bytes`（:164）从索引里读 `sha256`；`_verify_archive`（:405）用它
  比对下载的包。
- `http_get`（:261）只做 HTTPS + 重定向终检，无签名验证。

**为什么不合理**：SHA256 回答的是"下载内容是否与索引声明一致"，但索引和声明都来自
同一个可能被攻破的源。威胁模型里，源运营者被社会工程、域名过期被抢注、CDN 被投毒、
作者账号被盗——任一发生时，攻击者把恶意 zip 和对应哈希一起写进索引，宿主全盘接受。
而插件是**进程内可信代码、无沙箱**（ADR-001 决策 1），能读写用户 session、数据库、
媒体文件。当前防护强度与所授予的权限严重不匹配。

**建议**：对索引做 detached signature，公钥编译进宿主；验签通过后才信任其中的哈希。
详见第四节。

### P0-2 · 无发布者身份：多源同 id 静默取先者，可抢注/投毒

**证据**：`registry.py:find_remote`（:613）"先出现的源优先"；`discover_all`
（`loader.py:182`）"本地目录优先"；`RemotePlugin` 无 `publisher` / `signer` 字段；
`installed.json` 只记 `source` 名与 `artifact_url`。

**为什么不合理**：用户添加的源里若有一个包含热门插件 id 的恶意版本，且排在官方源前面，
`install` 会静默装到它。用户无法从 UI 判断"这个 demo 是谁发布的"。删除源后已装插件
继续运行，来源不可追溯。

**建议**：引入 `publisher` 命名空间（id 形如 `publisher.name` 或显式字段）+ 签名者身份；
多源同 id **报错并让用户选**，不再静默取先者。

### P1-1 · 更新链路是半成品：有检测、无动作

**证据**：`registry.py:update_available`（:624）已实现版本比较，`installed.json` 注释
写"供更新提示"；但 `PluginHost`（`host.py`）无 `update` 方法，`tgmon-cli plugin` 的
12 个动作无 `update`，UI 无更新提示。

**为什么不合理**：用户看到新版本只能手动 `uninstall` + `install`（且代码更新需重启）。
有检测能力却不接成人机闭环，等于功能烂尾。

**建议**：`plugin update <id>` + UI"有更新"角标；更新时校验新旧签名者一致，复用现有
安装/回滚路径。

### P1-2 · 索引缓存"降级展示"的承诺与实现相反

**证据**：`host.py:fetch_remote`（:553）注释写"全失败保留上次成功缓存还是覆盖？这里选择
**覆盖**"；而 `PLUGIN-SOURCES.md` §4 写"单个源抓取失败只记在该源结果上"。

**为什么不合理**：断网或源临时 5xx 时，用户点"刷新"看到的是空列表 + 错误，而非上次
成功的快照。这与文档承诺的降级行为相反，用户会误以为插件全部下架。

**建议**：只有抓取成功的源才替换缓存；失败源保留旧快照并标 `error`，UI 区分"暂时不可用"
与"确实为空"。

### P1-3 · "发现≠启用"的边界比文档承诺的更弱

**证据**：`loader.py:_load_local_module`（:116）在 `discover_local` 阶段就调用
`spec.loader.exec_module(module)`（:127），即 `plugin.py` 顶层代码**在发现时已执行**；
`refresh_discovered`（`host.py:399`）与安装后都会重跑发现。

**为什么不合理**：文档说"装了坏插件也能进应用"，这对 `activate()` 抛错成立，但对顶层
恶意代码不成立——只放进目录、不启用，顶层代码照样运行。安全承诺与实现保护有落差。

**建议**：至少在文档明确警告"模块顶层 import 即执行"；中期评估把顶层执行推迟到显式
`enable` 时（把发现阶段改为只读 `plugin.toml` 元数据 + 延迟加载 factory）。

### P1-4 · 源 URL 无限信任，缺身份呈现

**证据**：`PluginSource.from_dict`（:196）只校验 HTTPS + 主机名 + 名称字符，任何 HTTPS
URL 都可添加。

**为什么不合理**：钓鱼指引用户添加恶意源时，UI 无从提示"这个源是谁的、签名是否可信"。
P0-1 的签名能从根本上缓解，但 UI 仍需呈现源身份。

**建议**：源条目支持可选 `signer` 字段；首次添加弹确认，显示域名 + 签名者；内置官方源
标记为"已验证"。

### P2-1 · 索引 schema 严格相等，无演进机制

**证据**：`PluginIndex.from_bytes`（:175）`payload.get("schema") != INDEX_SCHEMA` 直接拒绝。

**问题**：加一个可选字段（如 `publisher`）若升 schema 到 2，所有 3.0.1 宿主会全盘拒绝
整个源，无法灰度。

**建议**：宿主支持 `SUPPORTED_SCHEMAS = (1, 2)`；站点同时发布兼容视图；新增字段一律
可选，不改主版本号 Unless 破坏性变更。

### P2-2 · 无条件请求，刷新全量下载

**证据**：`http_get`（:261）每次 GET 全量（上限 1 MiB），无 `ETag` / `If-Modified-Since`。

**建议**：发布平台支持 `ETag`，宿主缓存并按条件请求刷新。

### P2-3 · 版本门禁对预发布版处理粗糙

**证据**：`parse_version("3.0.0rc1")` → `(3, 0, 0)`，与正式版相等。

**建议**：影响面小，记录即可；若要严谨，可引入 PEP 440 子集解析（需评估是否值得新增依赖）。

---

## 三、目标架构：在线发布平台

### 3.1 总体形态

```
作者提交（tag / PR）
   │
   ▼
GitHub Actions：校验 plugin.toml → 打包 zip → 计算 sha256 → 生成 index.json
   │              → Ed25519 签名 → 部署
   ▼
Cloudflare Pages：静态托管 index.json + index.json.sig + <id>-<version>.zip + 浏览站点
   │
   ▼
宿主：内置官方源 URL + 内置公钥 → 拉取索引 → 验签 → 校验 hash → 下载 → 安装
```

**关键原则**：发布平台只生产**静态产物**，不引入服务端状态。信任根在密码学签名，
不在"我们托管了这个域名"。

### 3.2 方案对比（满足至少两个方案的 trade-off 分析）

#### 方案 A：纯静态站点（推荐）

GitHub Actions 生成全部产物，Cloudflare Pages 仅托管静态文件。

| 维度 | 评价 |
|---|---|
| 运维成本 | 极低：无服务器、无数据库、无 secret（除签名私钥） |
| 可审计性 | 极高：每次发布是 git tag + CI run，产物可复现 |
| 信任根 | 清晰：Ed25519 签名，公钥随宿主分发 |
| 能力边界 | 无动态搜索/下载统计/评论/审核队列；审核靠 PR review |
| 成本 | 免费额度内 |

#### 方案 B：Cloudflare Workers + KV/R2 动态注册中心

Worker 提供提交 API、审核队列、搜索、统计；产物存 R2，元数据存 KV/D1。

| 维度 | 评价 |
|---|---|
| 能力 | 强：搜索、统计、版本管理、审核流、下架 |
| 运维成本 | 高：多一套后端 + secret + 数据迁移要维护 |
| 信任面 | 大：服务端被攻破可绕过签名流程签发产物 |
| 与现有架构契合度 | 低：项目以"零服务端、可离线"为设计前提 |

**决策：采用方案 A 起步**。理由：项目是桌面单机应用，核心价值是"用户可验证地拿到
插件"，不是"运营一个市场"。静态产物 + 签名已完整覆盖订阅需求；统计/评论等动态能力
若后续需要，可在不破坏 schema 的前提下叠加 Worker（方案 A → B 平滑演进）。

### 3.3 签名方案细节

- **算法**：Ed25519（短签名、快速、无参数争议）。对 `index.json` 的**规范化字节**
  做 detached signature，产物为 `index.json.sig`。
- **规范化**：签名前按 JSON key 排序、去无关空白、UTF-8 编码。规范化规则写进
  `PLUGIN-SOURCES.md` schema 2 章节，避免签名/验签两端漂移。
- **公钥分发**：编译进宿主常量（如 `plugins/trust.py`），支持多 `key_id` 以便轮换。
- **私钥保管**：GitHub Actions Secret + protected environment + tag 触发；任何
  repo write 权限者不能绕过 environment approval 直接签。
- **信任链**：`内置公钥 → 验证索引签名 → 信任索引内 hash → 校验 zip hash → 加载代码`。
  任一环失败即拒绝安装。
- **第三方源**：签名是**可选**的；未签名源在 UI 明确标"未验证来源"，不阻止添加，
  但官方源强制验签。

### 3.4 index schema 2 草案

```json
{
  "schema": 2,
  "name": "tgmonitor 官方插件源",
  "publisher": "tgmonitor",
  "updated_at": "2026-12-01T00:00:00Z",
  "plugins": [
    {
      "id": "demo",
      "name": "演示插件",
      "version": "1.2.0",
      "description": "一句话说明",
      "min_api_version": "3.0.0",
      "capabilities": ["events"],
      "publisher": "community",
      "license": "MIT",
      "homepage": "https://example.com/p/demo",
      "artifact": {
        "url": "https://plugins.example.com/demo-1.2.0.zip",
        "sha256": "<64 位十六进制>",
        "size": 4096
      }
    }
  ],
  "signature": {
    "algorithm": "ed25519",
    "key_id": "official-2026-01",
    "value": "<base64 签名，覆盖除 signature 字段外的规范化字节>"
  }
}
```

兼容策略：宿主同时接受 schema 1 和 2；站点在 `/index.json`（schema 2）与
`/v1/index.json`（schema 1 兼容视图）双发布，让 3.0.1 用户平滑过渡。

### 3.5 发布流水线（GitHub Actions）

触发：插件仓库 push tag `plugin/<id>/v<version>`，或 monorepo 的 release PR 合并。

步骤：

1. 解析 `plugin.toml`，校验 id / 版本 / `min_api_version` / capabilities 白名单。
2. 构建 zip（固定平铺布局 `plugin.py` + `plugin.toml`），确保可复现。
3. 计算 sha256 / size，追加到索引草稿。
4. 用 Secret 中的私钥对规范化索引签名，产出 `index.json.sig`。
5. 部署到 Cloudflare Pages（wrangler action + `CLOUDFLARE_API_TOKEN` Secret）。
6. 发布后跑 smoke test：宿主侧集成测试用真实 URL 拉取、验签、安装一个 canary 插件。

审核：Plugin 提交走 Pull Request，CI 必跑 `plugin-contract` job 与新增的
`plugin-package` job（打包/签名/验签自测）；合并需 review。

---

## 四、分阶段落地计划（3.0.2）

每个阶段是可独立评审的 PR，顺序不可倒置。沿用现有协作约定：分支 → 全套 pytest +
ruff + format --check + mypy → PR → CI 全绿 → squash merge。

| 阶段 | 内容 | 主要新文件/改动 | 门禁 |
|---|---|---|---|
| A | 信任根：`plugins/trust.py` 验签；schema 2 解析 + 兼容视图 | `registry.py` / `manifest.py` / `host.py` | `test_plugin_registry.py` 增验签用例；junit 关键守护 +N |
| B | 来源身份：`publisher` 字段、多源同 id 报错、UI 显示签名状态 | `registry.py` / `plugin_manager_page.py` / `cli/plugin.py` | 抢注/投毒场景测试 |
| C | 更新闭环：`plugin update`、UI 更新角标、缓存降级修正 | `host.py` / `cli/plugin.py` / UI | CLI 动作数 +1 同步 `CLI_SUBCOMMANDS`/`_DISPATCH` 与 CI 守护 |
| D | 发布平台：站点模板 + Actions 流水线 + 文档 | `.github/workflows/plugin-registry.yml` / `site/` / `docs/PLUGIN-SOURCES.md` schema 2 章节 | 端到端 smoke test |
| E | 文档与发版：`ADR-003`、用户文档、CHANGELOG、6 处版本 bump | 文档族 + `pyproject.toml` 等 | 发版 PR → tag → CI |

**契约版本**：本轮新增的是**分发与信任**能力，`PLUGIN_API_VERSION` 保持 `3.0.0` 不变
（未改 SPI 表面）；营销版本升 3.0.2。与 3.0.1 的处理方式一致。

---

## 五、风险与明确不做的事

- **不引入沙箱**：进程内可信代码的定位不变；签名解决"来源可信"，不解决"恶意作者"。
  文档继续明确"只启用你信任的插件"。
- **不做动态市场（本轮）**：统计/评论/评分是方案 B 的范畴，不进 3.0.2。
- **不做插件代码热更新**：Python 模块不可真卸载，代码改动仍需重启；`update` 只更新
  磁盘产物并在 UI 提示重启。
- **密钥泄露是最大残余风险**：缓解靠 protected environment + tag 触发 + 轮换机制，
  但无法归零；`SECURITY.md` 应补充私钥轮换流程。

---

## 六、决策记录与待执行项

**2026-12-01 已确认**（与本文默认假设一致，无需调整方案）：

1. **网站形态 = 静态索引 + 浏览页**：采用第三节方案 A（Cloudflare Pages 静态托管
   index + zip + 浏览/搜索页，宿主内置官方源订阅）。不做评分/评论等动态市场能力。
2. **托管形态 = 单仓库 monorepo**：在本仓库 `plugins/<id>/` 集中管理，PR 审核后打 tag
   发布；签名密钥与 CI 模板集中管理。
3. **本轮范围 = 仅规划**：本文件即本轮交付，不改生产代码、不开分支/PR。进入阶段 A
   另行安排。

**待执行（进入实施前需人工准备）**：

- Cloudflare 账号、Pages 项目名、自定义域名（如 `plugins.<project>.com`）。
- Ed25519 密钥对生成；私钥写入 GitHub Actions Secret + protected environment；
  公钥编译进宿主 `plugins/trust.py`。
- 委托执行时按第四节 A→E 顺序逐阶段开分支、跑全套门禁、提 PR。
