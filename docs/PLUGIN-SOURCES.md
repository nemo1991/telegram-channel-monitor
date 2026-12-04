# 插件源与远程安装（3.0.1）

本文描述「添加源 → 从源下载安装插件」的现行契约。3.0.0 的插件系统只支持
entry-points 与本地目录两种**发现通道**；3.0.1 在其之上增加一条**分发通道**：
源提供索引与 zip 包，宿主下载后落到本地目录通道，之后的行为（发现 ≠ 启用、
热切换、配置、生命周期）与 3.0.0 完全一致。插件契约版本仍是
`PLUGIN_API_VERSION=3.0.0`，没有因为 3.0.1 而提高。

## 1. 三种入口

| 入口 | 位置 | 能做什么 |
|---|---|---|
| 设置页第 8 页签 | 设置 → 插件管理（「已安装插件」/「插件源」两个子页） | 添加/删除源、刷新索引、浏览远端插件、安装/卸载、启停、KV 配置 |
| CLI | `tgmon-cli plugin …` | 同一套能力，适合脚本与无 GUI 环境 |
| 手工 | `<user_data_dir>/plugins/<id>/` | 直接放 `plugin.py` + `plugin.toml`（3.0.0 起就支持） |

CLI 子命令一览（写操作均需 `--yes`）：

```bash
tgmon-cli plugin list                          # 已发现插件 + 状态
tgmon-cli plugin sources                       # 已添加的源
tgmon-cli plugin source-add 官方 https://example.com/plugins --yes
tgmon-cli plugin source-remove 官方 --yes
tgmon-cli plugin refresh                       # 抓取所有源索引
tgmon-cli plugin remote --json                 # 远端可安装插件
tgmon-cli plugin install demo --yes            # 安装（默认不启用）
tgmon-cli plugin enable demo --yes             # 热启用（即时生效）
tgmon-cli plugin disable demo --yes
tgmon-cli plugin uninstall demo --yes
tgmon-cli plugin config-get demo count
tgmon-cli plugin config-set demo count 42 --yes
```

插件管理不需要 Telegram 登录：CLI 用 `skip_ready=True` 装配后端，GUI 用
bootstrap 时已激活的宿主单例。

## 2. 源索引格式（`index.json`）

一个源 = 一个 HTTPS URL（例如 `https://example.com/plugins`），宿主自动拼接
`/index.json`。索引 schema 支持 `1`（3.0.1 旧格式）与 `2`（3.0.2 签名格式，
见本节末「schema 2 签名」）。下面是 schema 1（无签名，向后兼容）：

```json
{
  "schema": 1,
  "name": "示例插件源",
  "plugins": [
    {
      "id": "demo",
      "name": "演示插件",
      "version": "1.2.0",
      "description": "一句话说明",
      "min_app_version": "3.0.0",
      "capabilities": ["events"],
      "artifact": {
        "url": "https://example.com/plugins/demo-1.2.0.zip",
        "sha256": "<64 位十六进制>",
        "size": 4096
      }
    }
  ]
}
```

约束：

- **只接受 HTTPS**。`http://`、相对路径、无主机名的 URL 一律拒绝；重定向到
  明文 HTTP 也会被拦下。
- `id` 必须匹配 `^[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*$`，
  因为它同时是安装目录名、启用清单 key 与配置命名空间。
- `artifact.sha256` 必填且为 64 位十六进制；`size` 可选，仅作提示（SHA256
  才是权威校验）。
- 任何条目不合法 → **整个索引拒绝**（fail closed），避免列表缺项让用户误判。
- `min_app_version` 与插件包内的 `plugin.toml` 双重门禁；索引声明所需的宿主
  版本高于当前 `PLUGIN_API_VERSION` 时直接拒绝安装。

### schema 2 签名（3.0.2 阶段 A）

schema 1 的 `artifact.sha256` 与 zip 来自同一个源，只能保证「下载内容与索引声明
一致」，无法证明「索引本身可信」。schema 2 增加 Ed25519 签名建立信任根：
**公钥 → 索引 → hash → zip → 代码**。

```json
{
  "schema": 2,
  "name": "官方插件源",
  "plugins": [ /* 与 schema 1 相同的条目 */ ],
  "signature": {
    "algorithm": "ed25519",
    "key_id": "tgmon-2026-12",
    "value": "<base64 编码的 64 字节 Ed25519 签名>"
  }
}
```

规则：

- **签名覆盖的字节**：索引 JSON 去掉顶层 `signature` 字段后，按 key 字典序排序、
  紧凑分隔符（无多余空白）、`ensure_ascii=False`、UTF-8 编码。发布端与宿主共用
  `tgmonitor.plugins.trust.canonical_index_bytes()`，规则漂移会导致验签失败。
- **验签算法**：只接受 `ed25519`；`key_id` 必须在宿主编译进来的公钥表
  （`plugins/trust.py:TRUSTED_KEYS`）里；签名必须是合法 base64 且解码后 64 字节。
- **fail closed**：签名缺失、算法不支持、key_id 未知、base64 非法、验签不匹配
  → 整个索引拒绝（记在源结果上，不影响其它源）。
- **schema 1 仍兼容**：第三方源可继续用无签名的 schema 1；带签名的 schema 2
  宿主会自动验签。内置官方源在后续阶段会固定要求签名，届时收到 schema 1
  视为降级攻击并拒绝。
- **密钥轮换**：`TRUSTED_KEYS` 可同时保留新旧两个 key_id 一个版本周期，之后移除旧项。

> 当前状态（阶段 A）：验签框架与 schema 2 解析已实现，`tgmon-2026-12` 公钥已
> 编译进 `TRUSTED_KEYS`，带签名的 schema 2 索引会正常验签。密钥轮换时新增一对
> key_id 与公钥即可，无需改其它代码。

### 来源身份与多源冲突（3.0.2 阶段 B）

索引顶层与插件条目都可带可选的 `publisher` 字段（源声明的发布者名）。它**只是
声明值，未经密码学证明**；真正的身份证据是承载该索引的源验签通过后得到的
`signer_key_id`。UI / CLI 把两者分开呈现——显示「发布者 X」绝不等于「已验证」。

- **多源同 id 一律报错**：同一 id 被两个及以上源声明时，`find_remote` 抛
  `RegistryConflictError`，宿主拒绝安装。「先出现的源优先」已废弃：攻击者把
  恶意源排在官方源前面即可静默投毒的入口被堵死。
- **显式选源是唯一解析路径**：CLI `plugin install <id> --source <源名>`；GUI
  在「插件源」页选中具体来源行再安装。`installed.json` 同时写入 `publisher` /
  `source_url` / `signer_key_id` 快照，删源后仍可追溯。
- **第三方未签名源**：`verified=false`，UI 标「未验证」，不阻止安装但明确提示风险。

## 3. 插件包（zip）

zip 内必须含 `plugin.py` + `plugin.toml`，支持两种布局：

```
demo.zip                 demo.zip
├── plugin.py            └── demo/
├── plugin.toml              ├── plugin.py
                             └── plugin.toml
```

其它嵌套层级拒绝。包内 `plugin.toml` 的 `id` 必须与索引条目一致（防止
「装 A 得到 B」），版本兼容性再校验一次。

## 4. 安全边界

插件是**可信进程内代码，无沙箱**。源协议只降低分发摩擦，不改变这一点：
只添加你信任的源、只启用你信任的插件。实现侧强制：

| 防护 | 规则 |
|---|---|
| 传输 | HTTPS only，连接/读取超时 30s |
| 容量 | 索引 ≤ 1 MiB，zip ≤ 50 MiB，解压总量 ≤ 200 MiB，条目 ≤ 500 |
| 完整性 | SHA256 强制比对（先于 size），不匹配直接拒绝 |
| 路径 | 拒绝绝对路径、`..`、反斜杠、符号链接；解压后二次校验仍落在目标目录内 |
| 原子性 | 先解压到隐藏 staging 目录，成功才原子替换；旧版本先备份，失败自动回滚 |
| 失败隔离 | 单个源抓取失败只记在该源结果上；安装失败保留已装版本 |
| 缓存降级 | 抓取失败的源保留上次成功快照并标 `stale`，UI 显示「暂时不可用·旧快照」；不从 stale 快照更新。快照持久化到 `remote_cache.json`，CLI 每子命令独立进程也能列出远端插件 |
| 更新锁源 | `plugin update` 只从已装记录锁定的来源（源名 + URL）更新；校验版本递增与签名者一致，拒绝跨源 / 换签名者 / 降级 |

### 内置官方源与强制验签（3.0.2 阶段 D）

宿主内置一个官方源常量：`https://tgmon-plugins.tiarea.cn`（名称「tgmonitor 官方」）。
对**指向该 URL 的源**（按 URL 判定，不按可伪造的名称），宿主在抓取索引时
**自动强制验签**（`require_signature=True`）：带 `tgmon-2026-12` 签名的 schema 2
索引正常信任；无签名的 schema 1 索引被当作降级攻击拒绝。此行为是协议层默认，
调用方无法绕过。第三方源仍可添加，签名可选，UI/CLI 标「未验证」（见阶段 B）。

官方源（静态站点）部署在 Cloudflare Pages，由 GitHub Actions 从本仓库 `plugins/<id>/`
构建：校验 `plugin.toml` → 可复现打包（固定时间戳/顺序/压缩）→ 计算 SHA256 →
生成 schema 2 索引 → 用 protected environment 里的 Ed25519 私钥签名 → 部署。
发布脚本 `scripts/build_plugin_registry.py` 直接复用宿主的 `canonical_index_bytes()`
与 `PluginIndex.from_bytes(require_signature=True)` 做自验，**产物索引必须能被宿主
解析器验过才会落盘**，杜绝发布端与宿主验签规则漂移。发布流水线见
`.github/workflows/plugin-registry.yml`。

### 更新的来源锁定（3.0.2）

`plugin update <id>` **不接受 `--source`**：更新只认安装时记录在 `installed.json`
里的来源（名称 + URL）。若允许更新时改源，攻击者只需诱导用户添加一个含同名插件
的恶意源、再点「更新」，就能把已装插件替换成恶意包——这会绕过阶段 B 的多源冲突
闸门。更新依次检查四道闸门，任一不满足即拒绝且不动已装版本：

1. 存在已装记录且记有来源；
2. 源名与 URL 都与安装时一致（同名换 URL 视为换源）；
3. 源本次抓取成功（stale 旧快照不得用于更新）；
4. 远端版本更高；已验签插件的新索引必须由**同一 key_id** 验签，防「已验证 →
   未验证 / 换签名者」降级。

更新复用安装路径的 SHA256 + zip-slip 防护与原子替换回滚。代码落盘后需**重启应用**
才生效（Python 模块无法真卸载）。

## 5. 状态与文件

`<user_data_dir>/plugins/` 下的文件分工：

| 文件 | 作用 |
|---|---|
| `sources.json` | 已添加的源（name + url） |
| `remote_cache.json` | 上次成功抓取的索引**原始字节** + 抓取状态（`error` / `stale`）；加载时重新验签，篡改缓存伪造不了 verified |
| `installed.json` | 已安装插件的版本 / 来源 / 包校验和（供更新提示） |
| `enabled.json` | 启用清单（**唯一启用真源**，安装后默认不写入） |
| `config.json` | 按插件 id 隔离的 KV 配置 |
| `<id>/` | 插件目录（本地目录发现通道直接识别） |

安装 ≠ 启用：下载完成只让插件出现在「已发现」列表（状态「已停用」），
需要用户显式启用。卸载会先热停用（停任务/退订/注销能力）再删目录与记录。
已安装插件的**代码更新需要重启**——Python 模块无法真卸载（与 3.0.0 一致）。
