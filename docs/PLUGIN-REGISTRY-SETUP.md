# 插件发布平台：维护者准备清单与操作指南

> **配套文档**：[`history/PLUGIN-REGISTRY-PLAN-3.0.2.md`](history/PLUGIN-REGISTRY-PLAN-3.0.2.md)（3.0.2 规划，已归档）。
> 本文件只列**需要你（维护者）人工准备**的事项——账号、密钥、域名、GitHub 配置。
> 代码与流水线由后续阶段 A~E 实现，不在本清单内。
>
> 状态：**准备步骤已完成**（域名 `tgmon-plugins.tiarea.cn`、key_id `tgmon-2026-12`、
> 公钥已编译进宿主、Cloudflare Pages 项目名 `tgmon-plugins`、4 个 GitHub Secret
> 与 protected environment `plugin-registry-release` 均已配置）。规划阶段 A~D 的代码
> 已落地；本清单保留为**日后轮换密钥 / 迁移环境时的操作手册**。

---

## 〇、一分钟总览

你要准备的只有四类东西,按顺序做:

| 顺序 | 事项 | 产物 | 阻塞后续 |
|---|---|---|---|
| 1 | 定域名方案 | 一个 HTTPS 源地址 | 3 |
| 2 | 生成 Ed25519 密钥对 | 私钥(PEM) + 公钥(PEM) + key_id | 4 |
| 3 | Cloudflare 账号 + API Token | token + account_id + Pages 项目名 | 4 |
| 4 | GitHub 仓库配置 | 4 个 Secret + 1 个 protected environment | 阶段 D 部署 |

**明确不需要准备**:服务器/虚拟机、数据库、Telegram `api_id/api_hash`(插件管理走
`skip_ready=True`,3.0.1 已确立)、PyPI 账号、域名购买(可用 Pages 免费子域)。

---

## 一、定域名方案

两个选项,**只影响用户看到的源地址,不影响代码与 schema**:

- **A. 免费子域(推荐起步)**:Cloudflare Pages 自动分配 `https://<project>.pages.dev`。
  零成本、零 DNS 操作,几分钟可用。
- **B. 自有域名**:如 `https://plugins.example.com`,需域名已接入 Cloudflare 并配 CNAME。

建议**先用 A 跑通全流程,稳定后再切 B**——切换只需改宿主内置的官方源 URL 常量,
用户重新添加一次源即可。

- [ ] 已决定域名方案,记下计划中的源地址: `____________________`

---

## 二、生成 Ed25519 签名密钥对

这是整个信任根的核心。**私钥只在 CI 签名时用,公钥编译进宿主**,任何人拿到公钥都
只能验签、不能签名。

### 2.1 生成命令(macOS/Linux,系统自带 openssl)

```bash
mkdir -p ~/.config/tgmonitor-release && cd ~/.config/tgmonitor-release

# 生成私钥(PKCS#8 PEM);设一个强 passphrase 更安全,但 CI 需要能非交互读取——
# 本方案选择无 passphrase,靠 GitHub Secret + protected environment 保护。
openssl genpkey -algorithm ed25519 -out signing-key.pem

# 导出公钥
openssl pkey -in signing-key.pem -pubout -out signing-public.pem

# 记录指纹(便于日后核对公钥是否被换)
openssl pkey -pubin -in signing-public.pem -outform DER | sha256sum

# 查看公钥(PEM 全文,后面填进宿主 trust.py)
cat signing-public.pem
```

Windows 用户:用 Git Bash 或 WSL 执行上述命令,效果相同。

### 2.2 三个产物的去向

| 产物 | 去向 | 保密级别 |
|---|---|---|
| `signing-key.pem` | GitHub Secret `PLUGIN_SIGNING_KEY` | **绝密**:绝不进仓库、聊天、邮件、截图 |
| `signing-public.pem` | 编译进 `src/tgmonitor/plugins/trust.py` | 公开 |
| `signing-key.pem` 的两份离线备份 | 密码管理器 + 加密 U 盘/离线介质 | **绝密** |

### 2.3 定 key_id

key_id 是公钥的逻辑名,写进索引的 `signature.key_id`,供日后轮换。建议带年份与序号:

```
tgmon-2026-12
```

轮换预案:生成新密钥 → 用新 key_id 重签全部索引 → 新公钥随新版本宿主发布 →
旧公钥保留一个版本周期后移除。**私钥丢失无法恢复,只能轮换并重签全部产物**。

- [ ] 私钥已生成, fingerprints 已记录
- [ ] 公钥 PEM 全文已保存
- [ ] 私钥已做两份离线备份
- [ ] key_id 已确定: `____________________`

---

## 三、Cloudflare 准备

### 3.1 账号

注册/登录 [Cloudflare Dashboard](https://dash.cloudflare.com)(免费)。

### 3.2 创建 Pages 项目(手动,不连 Git)

路径:`Workers & Pages` → `Create` → `Pages` → `Upload assets` → 项目名填 `tgmon-plugins`（**必须与其后 Secret `CLOUDFLARE_PAGES_PROJECT` 的值完全一致**,否则 wrangler 找不到项目）。

**选"手动上传"而非"连接 Git"**:产物由 GitHub Actions 用 wrangler 上传,不需要
Pages 反向连仓库(连 Git 会让 Pages 自己去 build,与我们的签名流程冲突)。

先随便上传一个占位 `index.html` 完成创建即可,后续由流水线覆盖。

- [ ] Pages 项目已创建,项目名: `____________________`

### 3.3 创建最小权限 API Token

路径:`My Profile` → `API Tokens` → `Create Custom Token`。

| 字段 | 值 |
|---|---|
| Token name | `tgmonitor-plugin-registry` |
| Permissions | `Account` → `Cloudflare Pages` → `Edit`(仅此一项) |
| Account Resources | Include → 只选你的账号(**不要选 All accounts**) |
| TTL | 建议设 90 天并加日历提醒轮换;或长期配合 Secret 保护 |

若用自有域名(B 方案),再加一条:`Zone` → `DNS` → `Edit`,resource 限定该域名。

创建后立即复制 token(只显示一次)。

### 3.4 记录 Account ID

Dashboard 右侧栏 `Account ID`,或进 Pages 项目后 URL 里的 32 位十六进制串。

- [ ] API Token 已创建并保存
- [ ] Account ID 已记录: `____________________`

---

## 四、GitHub 仓库配置

### 4.1 四个 Secret

路径:仓库 `Settings` → `Secrets and variables` → `Actions` → `New repository secret`。

| Secret 名 | 值 | 来源 |
|---|---|---|
| `PLUGIN_SIGNING_KEY` | `signing-key.pem` **全文**(含 `BEGIN`/`END` 行,原样粘贴) | 二、2.1 |
| `CLOUDFLARE_API_TOKEN` | API Token | 三、3.3 |
| `CLOUDFLARE_ACCOUNT_ID` | Account ID | 三、3.4 |
| `CLOUDFLARE_PAGES_PROJECT` | 项目名 `tgmon-plugins`(与三、3.2 完全一致) | 三、3.2 |

> GitHub Secret 支持多行文本,PEM 全文直接粘贴即可,无需 base64 或转义。

- [ ] 4 个 Secret 已全部添加(名称对,值不可见是正常的)

### 4.2 Protected environment(强烈建议)

作用:签名私钥是最高价值资产,即使有人拿到 repo write 权限,也不能绕过审批直接发布。

路径:`Settings` → `Environments` → `New environment`,名 `plugin-registry-release`:

| 配置项 | 值 | 理由 |
|---|---|---|
| Required reviewers | 至少 1 人(你或另一维护者) | 签名发布需人工审批 |
| Deployment branches and tags | Selected branches and tags → **必须放行 `plugins-v*` tag**(可同时含 `main`) | 防任意分支触发签名 |

> **关键**:发布 workflow 由 `plugins-v*` **tag** 触发,不是分支 push。若这里只放行
> `main` 分支而漏了 tag 规则,首次打 tag 时部署会被 environment 门禁拦截(任务永久
> 停在运行中等待审批)。放行规则里要有能匹配 `plugins-v*` 的 tag 模式,例如选
> "All tags" 或显式添加 `plugins-v*` 通配。
>
> 后续流水线会声明 `environment: plugin-registry-release`,从而受上述规则保护。
> 若把 4 个 Secret 放在 **Environment secrets**(而非 repository secrets),作用域更小、
> 更安全,但注意 repository-level 的其他 job 就读不到了——阶段 D 实现时会统一处理。

- [ ] Environment 已创建,required reviewers 已启用

### 4.3 分支保护(已有可跳过)

项目约定 `main` 禁直推已落实。建议给以下两个路径加 CODEOWNERS,防止绕过审阅:

```
/.github/workflows/plugin-registry.yml  @<你的 GitHub 用户名>
/src/tgmonitor/plugins/trust.py         @<你的 GitHub 用户名>
```

- [ ] CODEOWNERS 已配置(可选但推荐)

---

## 五、本地工具(仅调试需要,可选)

| 工具 | 用途 | 安装 |
|---|---|---|
| `openssl` | 生成/核对密钥 | 系统自带,二、已用 |
| Node.js 18+ / `npx wrangler` | 本地预览 Pages 部署 | `npx wrangler pages dev dist/` |

CI 里的签名与部署在 Actions 完成,你本地**不需要**装 `cryptography` 做签名。

---

## 六、技术前提(已落实)

`cryptography` 已从 `moto` 的传递依赖提升为**直接运行时依赖**(`>=50.0`),
`tgmonitor.spec` 已收集其子模块(含 `_rust` 扩展),三平台打包由 CI `build.yml`
验证。这打破了 3.0.1「零新增依赖」的约束,换来 P0 级的来源认证能力。

- [x] `cryptography` 已提升为运行时依赖并完成三平台打包验证

---

## 七、最终自检清单

全部打勾即可进入阶段 A:

- [ ] `openssl pkey -pubin -in signing-public.pem -noout -text` 能正常显示公钥(公钥有效)
- [ ] 私钥指纹已记录,两份离线备份完成
- [ ] key_id 已确定
- [ ] Cloudflare Pages 项目存在且可访问
- [ ] API Token 按最小权限创建,Account ID 已记录
- [ ] GitHub 4 个 Secret 已添加
- [ ] Protected environment 已创建并配 reviewers
- [ ] 域名方案已定(先用 pages.dev 也可)
- [ ] 已知悉 `cryptography` 依赖增量

自检通过后,把上述**非机密**的值(source 地址、Pages 项目名、account_id、key_id)
发我即可开始阶段 A;**私钥原文永远不要发给我或贴进任何对话/工单**。
