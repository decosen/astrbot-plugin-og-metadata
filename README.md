# astrbot_plugin_og_metadata

> **注意：本仓库的代码尚未经过人工审查，内容由 AI 生成。使用前请务必审查其行为。**
>
> **Notice: This codebase has not been manually reviewed and is AI-generated. Audit its behaviour before use.**

AstrBot 插件：监听消息中的链接，抓取 Open Graph 信息并回复链接预览卡片（标题 + 简介 + 预览图）。

## 安装

将本仓库克隆到 AstrBot 的插件目录：

```bash
cd ASTRBOT_PATH/data/plugins
git clone https://github.com/decosen/astrbot-plugin-og-metadata.git
```

然后在 WebUI 的插件页重载插件。

## 使用

无需指令。消息中包含 `http(s)` 链接时自动触发：

- 默认会解析消息中的**前 3 个链接**（可配置，0 表示全部），并把所有卡片合并到一条回复里，减少刷屏；
- 同一会话内，相同链接在去重时间窗口（默认 30 秒）内再次出现时不会重复解析，避免链接被反复刷屏；不同会话互不影响；
- 回复会引用触发预览的原消息，每条卡片包含标题、简介和预览图：
  ```
  [引用原消息]
  📄 页面标题
  页面简介……
  [预览图]
  ```

## 配置

在 WebUI 插件页可配置：每条消息最多解析的链接数（默认 3，0 表示全部）、去重时间窗口、抓取超时、页面大小上限、是否发送预览图、预览图大小上限、简介长度、标题长度、忽略的域名、User-Agent、是否允许抓取内网地址等。详见 `_conf_schema.json`。

## 实现说明

- 链接末尾的中文标点会自动去除，且成对的括号会保留（如 `.../Foo_(bar)`、`.../x[y]`）；
- 回复通过 OneBot 的 reply 段引用触发预览的原消息；拿不到消息 ID 时退化为普通消息；
- 重定向由插件手动跟随，每一跳都会重新校验目标地址；只有 301 / 302 / 303 / 307 / 308 会被跟随，其它 3xx（如 304）直接视为无内容；
- 预览图由插件下载后以字节发送，避免平台侧下载失败导致整条消息发送失败；仅接受 JPEG / PNG / GIF / WebP 位图，图片下载失败时只省略图片，文字卡片照常发送；
- `Referer` 等请求头会先做百分号编码 / IDNA 转换，页面地址含中文路径或中文域名时也不会因编码失败丢掉整张卡片；
- 多个链接并发抓取（最多 5 个），单个链接失败不影响其它卡片；DNS 解析同样受抓取超时约束；
- 默认拒绝抓取回环 / 内网 / 保留 / 组播地址（SSRF 防护），确有需要可在配置中开启 `allow_private_addresses`；
- SSRF 校验与连接绑定：域名会先解析成公网 IP，请求直接发往该 IP，Host 头和 TLS 证书校验仍使用原域名（IDN 域名会自动转成 punycode），请求过程中不再二次解析，避免 DNS rebinding 在校验与连接之间换掉地址；
- 链接去重按「会话 + 链接」记录，适合多群同时使用的场景；抓取失败的链接不会占用去重窗口，用户重发即可重试；
- 目前优先适配 OneBot（aiocqhttp）；QQ 官方机器人单条消息的文字 / 图片数量限制已在代码中预留，待后续适配。

## 开发

- 依赖见 `requirements.txt`（httpx、beautifulsoup4）；本地开发可用 `uv sync` 安装 `pyproject.toml` 中的依赖与开发工具
- 测试：`pytest`；安装了 AstrBot 时使用真实 API，未安装时由 `tests/conftest.py` 注入最小桩，因此仓库自带的 `.venv` 也能直接跑
- 提交前使用 `ruff format` 和 `ruff check`
- 调试：修改代码后在 WebUI 插件页点击「重载插件」
- 本仓库不应包含 AstrBot 运行时的 `data/` 目录：按官方文档，持久化数据应存放在 AstrBot 的 `data` 目录（插件内可用 `StarTools.get_data_dir()` 获取 `data/plugin_data/<插件名>`），而不是插件自身目录

## 许可

[MIT](LICENSE)
