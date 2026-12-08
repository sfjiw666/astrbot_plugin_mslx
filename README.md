<div align="center">
  <img src="./logo.png" width="128" alt="astrbot_plugin_mslx" />
  <h1>astrbot_plugin_mslx</h1>
  <p><i>AstrBot x MSLX 联动插件（AstrBot 端）</i></p>
</div>

---

AstrBot x MSLX 联动插件（AstrBot 端）。配合 MSLX 开服器侧的 `mslx-plugin-astrbot-bridge` 插件使用，
在聊天平台（QQ / Telegram / 微信 / 飞书 / 钉钉 / Discord 等 AstrBot 支持的任意平台）中通过
**自然语言** 或 **指令** 远程管理 MSLX 上的 Minecraft 服务器。

**开发商**：梦创 ｜ **QQ 交流群**：167017318（问题反馈、功能建议、交流围观均可）

## 功能

- 🗣 **自然语言管理**：注册一组 LLM 工具，配置好大模型后，直接说"帮我开一下生存服""看看哪个服务器开着""给生存服发个 say 大家好"，机器人自动理解并执行
- ⚡ **快捷指令**：`/mslx` 指令组，不依赖 LLM 也可用
  - `/mslx ping` 连接测试
  - `/mslx status [名称]` 查询状态（留空 = 全部）
  - `/mslx start <名称> [等待秒数]` 启动
  - `/mslx stop <名称> [等待秒数]` 停止
  - `/mslx restart <名称> [等待秒数]` 重启
  - `/mslx players <名称>` 在线玩家
  - `/mslx logs <名称> [行数]` 控制台日志
  - `/mslx cmd <名称> <指令>` 发送控制台指令（管理员）
  - `/mslx create <名称>` 创建实例（管理员）
- 📢 **事件推送**：MSLX 侧实例启动 / 停止 / 崩溃事件，自动推送到指定会话
- 🔐 **权限控制**：管理员列表、会话白名单；敏感操作（开关服、指令、创建）仅管理员可执行
- 🖥 **WebUI 可视化面板**：在 AstrBot WebUI 插件详情页打开「MSLX 服务器管理」视图，即可
  查看桥接连接状态、实例列表与运行时长/在线玩家，点击按钮执行 启动/停止/重启/强杀、
  查看控制台日志、发送控制台指令，并浏览最近的开服/停服/崩溃事件（亮暗主题自适应）
- 🛡 **安全**：所有请求走 MSLX 侧桥接令牌鉴权，MSLX 面板可查看完整操作审计日志

## 安装

1. 将本目录放入 AstrBot 的 `data/plugins/` 下（或通过 AstrBot 插件市场 / 仓库安装）
2. 在 MSLX 上安装 `mslx-plugin-astrbot-bridge` 插件（见其 README）
3. 在 MSLX 面板「AstrBot 联动」页面复制 **桥接地址** 与 **桥接令牌**
4. 在 AstrBot WebUI 中配置本插件：
   - `mslx_base_url`：MSLX 面板地址，如 `http://192.168.1.10:36090`
   - `bridge_token`：桥接令牌
5. 重载插件，私聊机器人发送 `/mslx ping` 验证

## WebUI 可视化面板

AstrBot WebUI → 插件页 → 本插件详情 → 打开「**MSLX 服务器管理**」视图：

- **连接信息**：面板地址、令牌配置状态、桥接连通性、实例总数与运行数、事件推送状态
- **服务器实例**：卡片式列表（状态/运行时长/在线玩家），一键 启动 / 停止 / 重启 / 强杀（危险操作需二次确认）
- **控制台指令**：选择实例后直接发送 `say`、`whitelist` 等控制台指令
- **最近事件**：来自 MSLX 的事件流（开服/停服/崩溃），30 秒自动刷新

说明：

- WebUI 面板操作不受聊天端 `allowed_sessions` 会话白名单限制——能进入 AstrBot WebUI 的账号即视为管理员
- WebUI 的操作同样经过 MSLX 侧令牌鉴权、指令屏蔽规则与审计日志
- 视图特性需要较新版本的 AstrBot（不支持时插件会自动跳过 WebUI 注册，不影响聊天指令）

## 自然语言使用前提

在 AstrBot WebUI 的「模型提供商」中配置好聊天模型（任何支持 Function Calling 的模型均可），
之后无需任何指令前缀，直接对话即可触发工具。

## 配置项

| 配置 | 说明 |
| --- | --- |
| `mslx_base_url` | MSLX 面板地址（桥接子节点时填子节点地址） |
| `bridge_token` | 桥接令牌，与 MSLX 插件设置页一致 |
| `request_timeout` | API 超时（秒），默认 30 |
| `admin_ids` | 管理员用户 ID 列表；**留空 = 所有人可执行敏感操作（自用模式）** |
| `allowed_sessions` | 会话白名单（unified_msg_origin）；留空 = 全部会话可用 |
| `enable_event_push` | 是否启用事件推送 |
| `push_targets` | 推送目标会话列表 |
| `poll_interval_seconds` | 事件轮询间隔（秒），默认 60 |

## 安全建议

- 公开群聊使用时，务必填写 `admin_ids`，避免任何人开关服务器
- 在 MSLX 侧可配置：IP 白名单、速率限制、控制台指令屏蔽规则（如屏蔽 `op`）、关闭"允许控制台指令/允许删除实例"开关
- MSLX 面板的「操作审计」可随时追溯机器人每一次操作
