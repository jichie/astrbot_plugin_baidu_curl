<div align="center">

<img src="./logo.png" alt="百度网盘直链下载助手 Logo" width="128" />

# 百度网盘直链下载助手

**发送百度网盘分享链接，自动按需转存、提取直链、生成 cURL 命令或推送至 Motrix 不限速下载**

[![Version](https://img.shields.io/badge/version-v8.7.0-blue.svg)](./CHANGELOG.md)
[![AstrBot](https://img.shields.io/badge/AstrBot-Plugin-7c3aed.svg)](https://github.com/AstrBotDevs/AstrBot)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab.svg)](./requirements.txt)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](./LICENSE)

[🌐 网页版联动](#-网页版直链提取联动) · [✨ 核心特性](#-核心特性) · [📋 前置依赖](#-前置依赖) · [📦 安装方法](#-安装方法) · [⚙️ 配置说明](#️-配置说明) · [🚀 使用指南](#-使用指南) · [🔧 工作原理](#-工作原理) · [🐛 常见问题](#-常见问题)

</div>

---

## 🌐 网页版直链提取联动

> [!NOTE]
> **配套网页端项目：[baidu-directlink-web](https://github.com/jichie/baidu-directlink-web)** — 仓库地址：https://github.com/jichie/baidu-directlink-web

本插件自 `v8.7.0` 起已内置与网页版直链提取站（`baidu-directlink-web`）的联动能力，适合**在不暴露百度凭证的前提下，把一次性提取能力安全地分享给朋友或临时用户**：

- **🎫 聊天一键发码**：在 `allow_sessions` 白名单会话中发送 `/bdl [数量] [备注]` 或包含「生成验证码」的消息，插件调用网站 Bot API（`POST /api/bot/otp`，`X-API-Key` 鉴权）生成一次性提取验证码并附带登录入口发回会话。
- **📋 状态随时查询**：发送 `/bdl查询`（或 `/bdl 查询`）即可查看最近 10 个验证码的码值、状态（`未用` / `已用` / `已过期`）与过期时间。
- **🔒 凭证隔离、用完即废**：百度 `BDUSS` Cookie 完全由网站端持有，验证码单次提取后自动失效，有效降低凭证泄露风险。
- **🚀 网页端直连下载**：用户打开网页 → 选择「验证码登录」→ 粘贴验证码即可自主完成分享链接解析与文件选择，并支持一键推送至 Motrix / aria2 满速下载或直接通过 API 下载（≤100MB）。
- **⚙️ 内外网分离**：支持通过 `web_base_url` 走内网调用 Bot API、通过 `web_site_url` 下发外网访问入口，配置修改后热更新即时生效。

> 详细配置见 [直链站验证码配置](#5-直链站验证码配置可选)，指令用法见 [直链站一次性验证码](#6-直链站一次性验证码)。

---

## ✨ 核心特性

- **📦 内置 Cookie 转存**：直接使用百度网盘 Cookie 完成转存，无需部署额外的第三方转存服务。
- **🔗 提取直链与生成命令**：集成 OpenList 自动刷新 `access_token`（1 小时缓存 + 过期自动重试），通过 `filemetas` API 提取直链并生成完整 `cURL` 下载命令（支持关闭命令仅输出裸直链）。
- **📂 智能多文件与目录浏览**：先列出分享内容、选定后再转存，节省网盘空间；支持阿拉伯数字、中文数字及范围混选（如 `1-4 7-9`、`一到四`），超大分享可开启**目录浏览模式**逐级进入文件夹挑选。
- **🚀 推送至 Motrix 下载器**：支持 `link_only` / `push_only` / `link_and_push` 三种模式；通过 aria2 JSON-RPC 推送时自动携带 `User-Agent: pan.baidu.com` 与 `BDUSS` Cookie，会员账号可实现不限速下载。
- **📁 自动整理与过期清理**：基于 `server_mtime`（300 秒窗口）精准匹配本次转存文件并处理重名副本；自动将 `sharelink` 与日期目录整理至 `save_dir`、清理空目录，并支持按保留时长清理过期文件。
- **🔒 安全隔离与配置热更新**：`allow_sessions` 与 `push_whitelist` 双重独立白名单；等待选择或推送确认时静默放行普通聊天；面板保存或修改配置后无需重启即刻生效。
- **🎫 直链站一次性验证码**：内置 `baidu-directlink-web` Bot API 联动，支持 `/bdl`、`/bdl查询` 及「生成验证码」触发，会话白名单统一跟随 `allow_sessions`。

---

## 📋 前置依赖

| 组件 / 凭证 | 是否必需 | 用途说明 | 获取 / 项目地址 |
| :--- | :---: | :--- | :--- |
| **AstrBot** | 必需 | 插件运行宿主环境 | [AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot) |
| **百度网盘 Cookie** | 必需 | 内置转存及 Motrix 推送鉴权（自动提取 `BDUSS` / `STOKEN`） | 登录 [pan.baidu.com](https://pan.baidu.com) 获取 |
| **OpenList / AList** | 必需（提取直链） | 挂载百度网盘以获取并刷新 `access_token`、移动目录 | [AlistGo/alist](https://github.com/AlistGo/alist) |
| **Motrix（aria2 RPC）** | 可选 | 接收直链推送进行后台高速下载 | [Motrix](https://motrix.app/) |
| **baidu-directlink-web** | 可选 | 配套网页版直链提取站，提供一次性验证码 Bot API（`/bdl` 联动） | [jichie/baidu-directlink-web](https://github.com/jichie/baidu-directlink-web) |

> [!TIP]
> **如何获取百度网盘 Cookie？**
> 1. 使用浏览器登录网页版 [pan.baidu.com](https://pan.baidu.com)。
> 2. 按 `F12` 打开开发者工具，切换到 **Network（网络）** 面板并刷新页面。
> 3. 点击任意发往 `pan.baidu.com` 的请求，在 **Request Headers** 中找到 `Cookie` 并复制完整字符串。
> 4. 将完整字符串粘贴至插件配置项 `baidu_cookies`，插件会自动解析其中的 `BDUSS` 和 `STOKEN`。

---

## 📦 安装方法

### 方式一：通过 AstrBot 面板安装（推荐）

1. 打开 AstrBot 管理面板，进入 **插件管理 → 安装插件**。
2. 输入本仓库地址：`https://github.com/jichie/astrbot_plugin_baidu_curl` 或上传项目压缩包。
3. 安装完成后，按照下方 [配置说明](#️-配置说明) 填写必要参数即可使用。

### 方式二：手动安装

```bash
# 进入 AstrBot 的 plugins 目录
cd /path/to/AstrBot/data/plugins

# 克隆本仓库
git clone https://github.com/jichie/astrbot_plugin_baidu_curl.git

# 安装 Python 依赖（需 curl_cffi >= 0.7.0）
pip install -r astrbot_plugin_baidu_curl/requirements.txt
```

安装后重启 AstrBot 或在面板中重载插件。

---

## ⚙️ 配置说明

在 AstrBot 管理面板中打开本插件设置，所有配置均支持 **热更新**（v8.6.1+ 保存后下一次交互即生效，无需重载插件）。

> [!CAUTION]
> **安全警告（必读）**
> - **`allow_sessions` 默认为空**：为防止网盘凭证泄露，留空时会拦截所有会话请求，请仅添加可信的群号或用户 ID。
> - **直链包含 `access_token`**：该凭证有效期约 30 天且可操作整个网盘。群聊场景强烈建议将 `push_mode` 设为 `push_only` 配合 `push_whitelist` 使用，避免直链暴露在聊天记录中。

### 1. 基础与权限配置

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :---: | :---: | :--- |
| `baidu_cookies` | `string` | `""` | **必填**。浏览器完整百度网盘 Cookie 字符串（自动提取 `BDUSS`、`STOKEN`） |
| `allow_sessions` | `list` | `[]` | **必填**。允许触发插件的会话 `session_id` 白名单；留空则全部禁用 |
| `save_dir` | `string` | `"/来自Bot"` | 转存及自动整理后的目标目录 |
| `show_curl_command` | `bool` | `true` | 是否输出完整 `cURL` 下载命令；关闭时仅输出文件名与直链 URL |

### 2. OpenList 与文件清理配置

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :---: | :---: | :--- |
| `openlist_url` | `string` | `""` | OpenList 服务地址，如 `http://192.168.1.100:5244` |
| `openlist_user` | `string` | `""` | OpenList 登录用户名 |
| `openlist_pass` | `string` | `""` | OpenList 登录密码 |
| `openlist_pan_path` | `string` | `"/百度"` | 百度网盘在 OpenList 中的挂载路径 |
| `file_retention_hours` | `int` | `0` | `save_dir` 内文件的保留时长（小时），超出自动删除；`0` 表示禁用清理 |

### 3. 文件选择与浏览模式配置

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :---: | :---: | :--- |
| `enable_file_selection` | `bool` | `true` | 分享包含多个文件时是否先列出清单供用户选择；关闭则全部转存提取 |
| `folder_browse_threshold` | `int` | `0` | 目录浏览模式触发阈值。`0` 为关闭（始终平铺列出）；设为 `N`（最小生效值 `2`）表示文件数超过 `N` 时进入逐级目录浏览模式 |

### 4. Motrix 下载器推送配置

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :---: | :---: | :--- |
| `push_mode` | `string` | `"link_only"` | 推送模式：`link_only`（只提取直链）/ `push_only`（提取后自动推送）/ `link_and_push`（输出直链后询问确认） |
| `push_whitelist` | `list` | `[]` | 推送功能独立白名单（与 `allow_sessions` 隔离），留空则所有会话均禁止推送 |
| `motrix_rpc_url` | `string` | `""` | Motrix aria2 JSON-RPC 地址，如 `http://127.0.0.1:16800/jsonrpc`；留空禁用推送 |
| `motrix_rpc_token` | `string` | `""` | Motrix RPC 密钥（**非本机 RPC 强烈建议设置**，防止 `BDUSS` 明文经过网络） |
| `motrix_download_dir` | `string` | `""` | Motrix 下载保存目录（如 `/downloads`）；留空则使用 Motrix 默认目录 |

### 5. 直链站验证码配置（可选）

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :---: | :---: | :--- |
| `web_base_url` | `string` | `""` | `baidu-directlink-web` 站点地址（如 `http://192.168.1.100:9600`）；留空则禁用验证码功能 |
| `web_api_key` | `string` | `""` | 网站 `config.json` 中的 `bot_api_key`，用于调用 Bot API 的 `X-API-Key` 鉴权 |
| `web_site_url` | `string` | `""` | 回复给用户的登录入口地址；留空时默认使用 `web_base_url`（适合内网调 API、外网访问入口场景） |

> [!NOTE]
> 验证码功能的会话权限**统一跟随 `allow_sessions` 白名单**，不再单独配置白名单。

---

## 🚀 使用指南

### 1. 发送分享链接

直接在允许的会话中发送百度网盘分享链接（支持带提取码的常见格式，如 `提取码:`、`密码:`、`pwd=` 等）：

```text
https://pan.baidu.com/s/1xxxxxxx 提取码:xxxx
```

> [!NOTE]
> 为避免与其他影视转存插件冲突，消息若以 `电影`、`电视剧`、`动漫`、`综艺`、`纪录片`、`movie`、`tv`、`anime`、`动画`、`转存` 开头，本插件会自动跳过。

### 2. 多文件选择（平铺模式）

当开启 `enable_file_selection` 且分享包含多个文件（未达到目录浏览阈值）时，插件会先获取文件列表等待选择，**仅转存选中的文件**：

```text
📂 共 5 个文件，请选择要转存并提取直链的文件：

1. file1.flac（30.0MB）
2. file2.mp3（8.2MB）
3. file3.jpg（512.0KB）
4. file4.pdf（12.4MB）
5. file5.zip（128.0MB）

💡 回复数字选择（多个用空格/逗号分隔，如 1 3）
💡 支持范围：1-4、7-9（中间隔着的也行），也可写 1到4、一到四
💡 回复 0 或 all 选择全部
⏱️ 120秒内有效
```

| 指令格式 | 示例 | 说明 |
| :--- | :--- | :--- |
| **单选 / 多选** | `1` / `1 3` / `1,3` / `1、3` | 空格、逗号、顿号均可分隔 |
| **连续范围** | `1-4` / `1~4` / `1到4` / `1至4` | 支持多段范围与单数混写，如 `1-3 5` |
| **中文数字** | `一到四` / `一至三` / `二十三` | 支持零〇一二两三四五六七八九十百，可与阿拉伯数字混写 |
| **全选** | `0` / `all` / `全部` / `所有` | 选中分享内的全部文件 |
| **打断 / 超时** | 发送新分享链接 / 超过 120 秒 | 发送新链接自动取消上次选择；120 秒超时静默清理，无关消息静默放行 |

### 3. 目录浏览模式（大分享推荐）

设置 `folder_browse_threshold`（例如 `10`）后，遇到超大分享会自动切换为逐级文件夹浏览，避免长列表刷屏：

```text
📂 根目录（分享共 42 个文件）

1. 📁 无损专辑（18 个文件）
2. 📁 MV合集（23 个文件）
3. 📄 曲目清单.txt（4.2KB）

💡 回复数字：选中/取消该项；数字加 / 或 d：进入文件夹（如 1/）
💡 1-4 7-9 范围混选；回复 0 或 all 选中本层全部；再发一次可取消
💡 回复 取消 或 清空：清空全部已选项
💡 选好后回复 ok 或 完成：开始转存
⏱️ 120秒内有效
```

| 浏览指令 | 说明 |
| :--- | :--- |
| `数字/` 或 `数字d` | 进入对应编号的文件夹（如 `1/` 或 `1d`） |
| `b` / `back` / `返回` / `上级` | 返回上一级目录 |
| `r` / `root` / `根目录` | 直接回到根目录（保留已选项） |
| `数字` / `范围` / `0` / `all` | 选中或取消当前层项目（文件或整个文件夹均可，支持再次发送取消） |
| `取消` / `cancel` / `清空` / `重选` | 清空全部已选项，保持当前浏览位置 |
| `ok` / `完成` / `确认` / `转存` | 确认并开始批量转存所选文件与文件夹 |

### 4. 输出示例与 cURL 格式

<details>
<summary>点击展开完整输出与 cURL 命令说明</summary>

**聊天输出示例：**

```text
🔍 surl=xxxxxxx 提取码=xxxx
📋 获取分享文件列表...
📦 转存中...
✅ 转存成功！
📁 /来自Bot
📄 文件名.flac
🔑 刷新百度 token...
🔗 获取百度直链...
📁 移动文件夹到 /来自Bot...
🔧 cURL 命令:

📄 文件名.flac:
curl -L -o "文件名.flac" -H "User-Agent:pan.baidu.com" "https://d.pcs.baidu.com/file/xxx..."

✅ sharelink 文件夹已移动到 /来自Bot
```

**生成的 cURL 命令格式：**

```bash
curl -L -o "文件名.mp4" -H "User-Agent:pan.baidu.com" "https://d.pcs.baidu.com/file/xxx?...&access_token=xxx"
```

- `-L`：自动跟随重定向。
- `-o`：指定保存的文件名。
- `-H "User-Agent:pan.baidu.com"`：大文件（`>20MB`）及会员不限速下载必需的请求头。

</details>

### 5. 推送到 Motrix 下载器

1. 打开 **Motrix → 设置 → 进阶设置 → RPC 服务**，开启 RPC 服务（默认端口 `16800`）。
2. 在插件中配置 `motrix_rpc_url`（如 `http://127.0.0.1:16800/jsonrpc`）、`motrix_rpc_token`（如已设置）以及目标会话的 `push_whitelist`。
3. 按需选择 `push_mode`：

| 模式 | 行为说明 |
| :--- | :--- |
| `link_only` | 仅提取直链并输出结果，不触发推送 |
| `push_only` | 提取直链后自动推送到 Motrix（适合群聊场景隐藏敏感直链，或配合 `show_curl_command: false` 使用） |
| `link_and_push` | 输出直链后询问是否推送；仅识别 `y`（推送）或 `n`（跳过），60 秒内有效，超时静默作废 |

> [!NOTE]
> **会员不限速原理**：插件通过 `aria2.addUri` 推送任务时，会自动写入固定 `User-Agent: pan.baidu.com` 与当前 `BDUSS` Cookie，使下载器以与终端 `cURL` 完全一致的鉴权请求百度直链，从而实现网盘会员不限速下载。

### 6. 直链站一次性验证码

配置 `web_base_url` 与 `web_api_key` 后，在 `allow_sessions` 允许的会话中可使用以下指令：

| 指令 / 触发词 | 作用 |
| :--- | :--- |
| `/bdl` | 生成 1 个一次性提取验证码 |
| `/bdl 3` | 生成 3 个（范围 1–10） |
| `/bdl 3 张三用` | 生成 3 个并附备注「张三用」（最长 100 字符） |
| `/bdl 张三用` | 生成 1 个并附备注「张三用」 |
| `/bdl查询` 或 `/bdl 查询` | 查看最近 10 个验证码（码 / 未用·已用·已过期 / 过期时间） |
| 消息包含「生成验证码」 | 等价 `/bdl`，支持带数量与备注（如「生成验证码 2 李四用」） |

---

## 🔧 工作原理

```mermaid
flowchart LR
    A[发送分享链接] --> B[解析 surl 与提取码]
    B --> C[读取分享页文件列表]
    C --> D{开启多文件选择?}
    D -- 是 --> E[平铺选择 / 目录浏览模式]
    D -- 否 / 单文件 --> F[Cookie 转存选中文件]
    E --> F
    F --> G[server_mtime 时间过滤扫描]
    G --> H[OpenList 刷新 access_token]
    H --> I[filemetas API 获取直链]
    I --> J[整理目录至 save_dir 并清理过期文件]
    J --> K{push_mode 分流}
    K -- link_only --> L[输出直链 / cURL]
    K -- push_only --> M[推送至 Motrix RPC]
    K -- link_and_push --> N[输出并等待 y/n 确认推送]
```

1. **解析与列出**：识别百度网盘分享链接及提取码，利用内置 Cookie 读取分享文件树（不提前转存）。
2. **转存与扫描**：仅转存用户选中的文件/目录；通过 `server_mtime`（300 秒窗口）与重名副本兜底策略精确锁定本次转存文件。
3. **鉴权与提链**：登录 OpenList 获取并缓存 `access_token`（1 小时 TTL，失效自动重试），调用百度 `filemetas` 接口提取下载直链。
4. **整理与清理**：将日期目录与 `sharelink` 文件夹移动至 `save_dir` 并清理空目录；若 `file_retention_hours > 0`，自动清理超出保留期的历史文件。
5. **输出或推送**：按 `show_curl_command`、`push_mode` 与 `push_whitelist` 规则输出 cURL 命令或向 Motrix 发送消毒后的文件名与高速下载任务。

---

## ⚠️ 注意事项

- **有效期限**：`access_token` 有效期约 30 天（插件通过 OpenList 自动刷新），单条提取直链有效期约 8 小时。
- **Cookie 维护**：`BDUSS` / `STOKEN` 存在过期或风控失效可能，失效时从浏览器重新获取并更新 `baidu_cookies` 即可（热更新立即生效）。
- **挂载要求**：OpenList 中必须已正确挂载对应的百度网盘账号，且 `openlist_pan_path` 需与实际挂载路径完全一致。

---

## 🐛 常见问题

<details>
<summary><b>Q1: 更新 Cookie 后插件仍然提示 Cookie 已过期？</b></summary>

请升级至 **v8.6.1+**，该版本已修复配置热更新问题，在面板保存新的 `baidu_cookies` 后下一次请求即可生效。若仍报错，请确认复制的是登录态完整的 `Cookie` 请求头且未夹带多余换行。

</details>

<details>
<summary><b>Q2: 提示“无法解析分享页面”或转存失败？</b></summary>

1. 确认分享链接本身未失效、提取码正确。
2. v8.6.1 已适配百度网盘改版后的内联 JSON 分享页结构，若仍失败可检查 AstrBot 日志中的页面标题提示（如是否跳转登录页导致 Cookie 失效）。

</details>

<details>
<summary><b>Q3: 转存成功但直链提取失败 / 文件没有移动到指定目录？</b></summary>

- 检查 `openlist_url`、`openlist_user`、`openlist_pass` 是否填写正确，以及 AstrBot 容器能否连通 OpenList 地址。
- 检查 `openlist_pan_path` 是否与 OpenList 中实际的百度网盘挂载路径一致（默认 `/百度`）。

</details>

<details>
<summary><b>Q4: 选全部文件后提取到的直链数量少于预期，或目标目录已有同名文件怎么办？</b></summary>

v8.5.2+ 已支持识别百度自动生成的重命名副本（如 `文件名_时间戳.ext`），v8.5.3+ 已修复同名文件重复输出两条直链的问题，可确保每个选中文件稳定对应一条直链。

</details>

<details>
<summary><b>Q5: 群聊等待选择或确认推送时会影响其他人正常和机器人聊天吗？</b></summary>

不会。v8.5.0+ 已优化消息路由：等待文件选择或 `y/n` 推送确认期间，非指令消息会**静默放行**给其他插件与对话流程处理；超过 120 秒（选择）或 60 秒（推送确认）后也会静默自动清理状态。

</details>

---

## 📄 更新日志

近期主要更新（完整历史请查看 [CHANGELOG.md](./CHANGELOG.md)）：

- **v8.7.0 (2026-12-24)**：合并「百度直链站验证码助手」全部功能（`/bdl`、`/bdl查询`、「生成验证码」触发），新增 `web_base_url` / `web_api_key` / `web_site_url` 热更新配置，白名单统一跟随 `allow_sessions`。
- **v8.6.1 (2026-11-06)**：支持配置热更新（面板改 Cookie 即时生效）；兼容百度分享页改版后的内联 JSON 结构并优化解析日志。
- **v8.6.0 (2026-10-09)**：新增大分享**目录浏览模式**（`folder_browse_threshold`）；文件选择超时改为静默清理。
- **v8.5.4 ~ v8.5.5 (2026-10-09)**：文件选择支持范围（`1-4 7-9`）与中文数字（`一到四`）；推送确认仅认 `y`/`n` 且超时静默作废。
- **v8.5.0 ~ v8.5.3 (2026-10-03 ~ 10-09)**：优化 `share_info` 透传减少请求风控、支持重名副本识别与去重、等待状态静默放行无关消息、Motrix 推送文件名消毒及 `curl_cffi>=0.7.0` 依赖修正。

---

## 📜 许可证

本项目基于 [MIT License](./LICENSE) 开源。
