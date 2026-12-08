"""AstrBot x MSLX 联动插件。

通过 MSLX 开服器的 astrbot-bridge 插件 REST API，实现在聊天平台中：
- 自然语言管理服务器（经 LLM 工具调用）：开服/关服/重启/查状态/查玩家/控制台指令/创建实例
- /mslx 指令组：不依赖 LLM 的快捷指令
- 实例生命周期事件轮询推送（开服/停服/崩溃 -> 指定会话）
"""

import asyncio

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, MessageEventResult, filter
from astrbot.api.star import Context, Star, register
from astrbot.api.web import error_response, json_response, request

from .mslx_client import (
    BridgeError,
    MslxClient,
    format_events,
    format_logs,
    format_server_detail,
    format_servers,
    resolve_server,
)

PLUGIN_NAME = "astrbot_plugin_mslx"

HELP_TEXT = """🤖 MSLX 开服器联动（astrbot_plugin_mslx）

指令用法（/mslx）：
  /mslx ping                 测试与 MSLX 的连接
  /mslx status [名称]        查询实例状态（留空查看全部）
  /mslx start <名称>         启动实例
  /mslx stop <名称>          停止实例
  /mslx restart <名称>       重启实例
  /mslx players <名称>       查看在线玩家
  /mslx logs <名称> [行数]   查看控制台日志
  /mslx cmd <名称> <指令>    发送控制台指令（管理员）
  /mslx create <名称>        创建新实例（管理员）

也可以直接用自然语言跟我说，例如：
  "看看现在哪个服务器开着" "帮我开一下生存服" "十分钟后关服怎么操作"
  （自然语言理解需要在 WebUI 配置好大语言模型提供商）"""


@register("astrbot_plugin_mslx", "astrbot-mslx", "与 MSLX 开服器联动，自然语言远程管理服务器。", "v1.0.0")
class MslxPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._client = MslxClient(
            base_url=str(config.get("mslx_base_url", "")),
            token=str(config.get("bridge_token", "")),
            timeout=int(config.get("request_timeout", 30) or 30),
        )
        self._push_task: asyncio.Task | None = None
        self._push_warned = False
        self._register_web_apis()

    # ==================== WebUI 可视化视图后端 API ====================

    def _register_web_apis(self):
        """注册插件可视化视图的后端 API（需要支持该特性的 AstrBot 版本）。"""
        reg = getattr(self.context, "register_web_api", None)
        if not callable(reg):
            logger.warning("[mslx] 当前 AstrBot 版本不支持插件可视化视图，WebUI 功能未注册")
            return
        p = f"/{PLUGIN_NAME}"
        reg(f"{p}/status", self.api_status, ["GET"], "桥接连接状态与宿主概览")
        reg(f"{p}/servers", self.api_servers, ["GET"], "实例列表")
        reg(f"{p}/servers/<server_id>", self.api_server_detail, ["GET"], "实例详情")
        reg(f"{p}/servers/<server_id>/start", self.api_server_start, ["POST"], "启动实例")
        reg(f"{p}/servers/<server_id>/stop", self.api_server_stop, ["POST"], "停止实例")
        reg(f"{p}/servers/<server_id>/restart", self.api_server_restart, ["POST"], "重启实例")
        reg(f"{p}/servers/<server_id>/kill", self.api_server_kill, ["POST"], "强制终止实例")
        reg(f"{p}/servers/<server_id>/logs", self.api_server_logs, ["GET"], "控制台日志")
        reg(f"{p}/servers/<server_id>/command", self.api_server_command, ["POST"], "发送控制台指令")
        reg(f"{p}/events", self.api_events, ["GET"], "最近实例事件")
        logger.info("[mslx] WebUI 可视化视图 API 已注册")

    def _api_fail(self, e: Exception):
        if isinstance(e, BridgeError):
            code = e.status if 400 <= e.status < 600 else 502
            return error_response(str(e), status_code=code)
        logger.error(f"[mslx] WebUI 接口异常: {e}")
        return error_response(f"操作失败：{e}", status_code=500)

    async def api_status(self):
        try:
            base_url = str(self.config.get("mslx_base_url", "")).strip()
            token_set = bool(str(self.config.get("bridge_token", "")).strip())
            data = {
                "configured": bool(base_url and token_set),
                "base_url": base_url,
                "token_set": token_set,
                "event_push": bool(self.config.get("enable_event_push", False)),
                "push_targets": len(self.config.get("push_targets") or []),
                "admin_ids": len(self.config.get("admin_ids") or []),
            }
            if data["configured"]:
                try:
                    ping = await self._client.ping()
                    data["bridge"] = {"ok": True, "pluginVersion": ping.get("pluginVersion"),
                                      "nodeMode": ping.get("nodeMode")}
                    host = await self._client.host()
                    data["host"] = {
                        "totalInstances": host.get("totalInstances", 0),
                        "runningInstances": host.get("runningInstances", 0),
                        "startingInstances": host.get("startingInstances", 0),
                    }
                except BridgeError as e:
                    data["bridge"] = {"ok": False, "error": str(e)}
            else:
                data["bridge"] = {"ok": False, "error": "尚未配置面板地址或桥接令牌"}
            return json_response(data)
        except Exception as e:
            return self._api_fail(e)

    async def api_servers(self):
        try:
            servers = await self._client.list_servers()
            return json_response({"servers": servers})
        except Exception as e:
            return self._api_fail(e)

    async def api_server_detail(self, server_id: str):
        try:
            detail = await self._client.server_detail(int(server_id))
            return json_response(detail)
        except Exception as e:
            return self._api_fail(e)

    async def api_server_start(self, server_id: str):
        try:
            body = await self._safe_json_body()
            wait = max(0, min(int(body.get("wait_seconds", 20) or 0), 180))
            message = await self._client.start(int(server_id), wait_seconds=wait)
            logger.info(f"[mslx][WebUI] 启动实例 {server_id}: {message}")
            return json_response({"message": message})
        except Exception as e:
            return self._api_fail(e)

    async def api_server_stop(self, server_id: str):
        try:
            body = await self._safe_json_body()
            wait = max(0, min(int(body.get("wait_seconds", 30) or 0), 180))
            message = await self._client.stop(int(server_id), wait_seconds=wait)
            logger.info(f"[mslx][WebUI] 停止实例 {server_id}: {message}")
            return json_response({"message": message})
        except Exception as e:
            return self._api_fail(e)

    async def api_server_restart(self, server_id: str):
        try:
            body = await self._safe_json_body()
            wait = max(0, min(int(body.get("wait_seconds", 30) or 0), 180))
            message = await self._client.restart(int(server_id), wait_seconds=wait)
            logger.info(f"[mslx][WebUI] 重启实例 {server_id}: {message}")
            return json_response({"message": message})
        except Exception as e:
            return self._api_fail(e)

    async def api_server_kill(self, server_id: str):
        try:
            message = await self._client.kill(int(server_id))
            logger.warning(f"[mslx][WebUI] 强制终止实例 {server_id}: {message}")
            return json_response({"message": message})
        except Exception as e:
            return self._api_fail(e)

    async def api_server_logs(self, server_id: str):
        try:
            lines = request.query.get("lines", 50, type=int)
            lines = max(1, min(lines, 500))
            data = await self._client.server_logs(int(server_id), lines=lines)
            return json_response(data)
        except Exception as e:
            return self._api_fail(e)

    async def api_server_command(self, server_id: str):
        try:
            body = await self._safe_json_body()
            command = str(body.get("command", "")).strip()
            if not command:
                return error_response("请输入要发送的指令", status_code=400)
            message = await self._client.send_command(int(server_id), command)
            logger.info(f"[mslx][WebUI] 发送控制台指令到 {server_id}: {command}")
            return json_response({"message": message})
        except Exception as e:
            return self._api_fail(e)

    async def api_events(self):
        try:
            data = await self._client.events(0)
            events = data.get("events") or []
            return json_response({"events": events[-30:], "latestId": data.get("latestId", 0)})
        except Exception as e:
            return self._api_fail(e)

    async def _safe_json_body(self) -> dict:
        """读取 JSON 请求体；视图的 apiPost 可能不携带 body。"""
        try:
            body = await request.json(default={})
            return body if isinstance(body, dict) else {}
        except Exception:
            return {}

    # ==================== 生命周期 ====================

    async def initialize(self):
        await self._client.ensure_session()
        logger.info("[mslx] 插件已加载")
        if bool(self.config.get("enable_event_push", False)):
            self._push_task = asyncio.create_task(self._event_push_loop())

    async def terminate(self):
        if self._push_task:
            self._push_task.cancel()
            try:
                await self._push_task
            except (asyncio.CancelledError, Exception):
                pass
            self._push_task = None
        await self._client.close()
        logger.info("[mslx] 插件已卸载")

    # ==================== 权限与会话控制 ====================

    def _session_allowed(self, event: AstrMessageEvent) -> bool:
        allowed = self.config.get("allowed_sessions") or []
        return not allowed or event.unified_msg_origin in allowed

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        admins = [str(a) for a in (self.config.get("admin_ids") or [])]
        if not admins:
            return True  # 未配置管理员列表 = 单人自用模式
        return str(event.get_sender_id()) in admins

    def _deny_admin(self) -> str:
        return "⛔ 该操作属于敏感操作，仅管理员可用。请联系服主在插件配置「管理员用户 ID」中添加你。"

    def _err_text(self, e: Exception) -> str:
        if isinstance(e, BridgeError):
            return f"❌ {e}"
        return f"❌ 操作失败：{e}"

    # ==================== /mslx 指令组 ====================

    @filter.command_group("mslx")
    def mslx(self):
        """MSLX 开服器联动指令组"""

    def _cmd_guard(self, event: AstrMessageEvent):
        """指令通用守卫：会话白名单。返回值非 None 时应直接 return。"""
        if not self._session_allowed(event):
            event.stop_event()
            return "session_denied"
        return None

    @mslx.command("help", alias={"帮助"})
    async def mslx_help(self, event: AstrMessageEvent):
        """查看 MSLX 联动插件帮助"""
        if self._cmd_guard(event):
            return
        yield event.plain_result(HELP_TEXT)

    @mslx.command("ping")
    async def mslx_ping(self, event: AstrMessageEvent):
        """测试与 MSLX 桥接 API 的连接"""
        if self._cmd_guard(event):
            return
        try:
            await self._client.ping()
            host = await self._client.host()
            total = host.get("totalInstances", "?")
            running = host.get("runningInstances", "?")
            yield event.plain_result(
                f"🟢 MSLX 连接正常\n"
                f"实例总数：{total}，运行中：{running}\n"
                f"面板地址：{self.config.get('mslx_base_url')}"
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @mslx.command("status", alias={"状态", "list"})
    async def mslx_status(self, event: AstrMessageEvent, name: str = ""):
        """查询实例状态，留空查看全部"""
        if self._cmd_guard(event):
            return
        try:
            if name.strip():
                server = await resolve_server(self._client, name)
                detail = await self._client.server_detail(int(server["id"]))
                yield event.plain_result(format_server_detail(detail))
            else:
                servers = await self._client.list_servers()
                yield event.plain_result(format_servers(servers))
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @mslx.command("start", alias={"开机", "开服"})
    async def mslx_start(self, event: AstrMessageEvent, name: str, wait_seconds: int = 20):
        """启动指定实例"""
        if self._cmd_guard(event):
            return
        if not self._is_admin(event):
            yield event.plain_result(self._deny_admin())
            return
        try:
            server = await resolve_server(self._client, name)
            wait = max(0, min(int(wait_seconds), 180))
            message = await self._client.start(int(server["id"]), wait_seconds=wait)
            yield event.plain_result(f"🚀 {message}")
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @mslx.command("stop", alias={"关服", "关机"})
    async def mslx_stop(self, event: AstrMessageEvent, name: str, wait_seconds: int = 30):
        """停止指定实例"""
        if self._cmd_guard(event):
            return
        if not self._is_admin(event):
            yield event.plain_result(self._deny_admin())
            return
        try:
            server = await resolve_server(self._client, name)
            wait = max(0, min(int(wait_seconds), 180))
            message = await self._client.stop(int(server["id"]), wait_seconds=wait)
            yield event.plain_result(f"🛑 {message}")
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @mslx.command("restart", alias={"重启"})
    async def mslx_restart(self, event: AstrMessageEvent, name: str, wait_seconds: int = 30):
        """重启指定实例"""
        if self._cmd_guard(event):
            return
        if not self._is_admin(event):
            yield event.plain_result(self._deny_admin())
            return
        try:
            server = await resolve_server(self._client, name)
            wait = max(0, min(int(wait_seconds), 180))
            message = await self._client.restart(int(server["id"]), wait_seconds=wait)
            yield event.plain_result(f"🔄 {message}")
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @mslx.command("players", alias={"玩家"})
    async def mslx_players(self, event: AstrMessageEvent, name: str):
        """查看实例在线玩家"""
        if self._cmd_guard(event):
            return
        try:
            server = await resolve_server(self._client, name)
            detail = await self._client.server_detail(int(server["id"]))
            if not detail.get("running"):
                yield event.plain_result(
                    f"⚪ 实例 [{detail.get('name')}] 当前未运行，没有在线玩家。"
                )
                return
            players = detail.get("players") or []
            count = detail.get("onlinePlayers", len(players))
            if players:
                yield event.plain_result(
                    f"👤 实例 [{detail.get('name')}] 在线 {count} 人：{'、'.join(players)}"
                )
            else:
                yield event.plain_result(f"👤 实例 [{detail.get('name')}] 在线 {count} 人，暂时没有人。")
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @mslx.command("logs", alias={"日志"})
    async def mslx_logs(self, event: AstrMessageEvent, name: str, lines: int = 30):
        """查看实例控制台日志"""
        if self._cmd_guard(event):
            return
        try:
            server = await resolve_server(self._client, name)
            data = await self._client.server_logs(int(server["id"]), lines=max(1, min(int(lines), 200)))
            yield event.plain_result(format_logs(data))
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @mslx.command("cmd", alias={"指令"})
    async def mslx_cmd(self, event: AstrMessageEvent):
        """发送控制台指令：/mslx cmd <名称> <指令>"""
        if self._cmd_guard(event):
            return
        if not self._is_admin(event):
            yield event.plain_result(self._deny_admin())
            return

        text = event.message_str.strip().lstrip("/")
        tokens = text.split(maxsplit=3)
        # message_str 可能带或不带指令组名前缀（如 "/mslx cmd ..." 与 "cmd ..."），统一归一化
        if tokens and tokens[0].lower() == "mslx":
            tokens = tokens[1:]
        if len(tokens) < 3 or tokens[0].lower() not in ("cmd", "指令"):
            yield event.plain_result("用法：/mslx cmd <服务器名称> <控制台指令>\n例如：/mslx cmd 生存服 say 大家好")
            return
        name, command = tokens[1], tokens[2].strip()
        if not command:
            yield event.plain_result("请输入要发送的控制台指令。")
            return
        try:
            server = await resolve_server(self._client, name)
            message = await self._client.send_command(int(server["id"]), command)
            yield event.plain_result(f"✅ {message}")
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @mslx.command("create", alias={"创建"})
    async def mslx_create(self, event: AstrMessageEvent, name: str):
        """创建新实例：/mslx create <名称>"""
        if self._cmd_guard(event):
            return
        if not self._is_admin(event):
            yield event.plain_result(self._deny_admin())
            return
        try:
            data = await self._client.create_server(
                {
                    "name": name.strip(),
                    "agree_eula": True,
                    "auto_start": False,
                }
            )
            yield event.plain_result(
                f"📦 实例 [{data.get('name')}] 创建成功（ID:{data.get('id')}）\n"
                f"目录：{data.get('base_dir') or '-'}\n"
                f"请将服务端核心放入该目录（默认识别 {data.get('core')}），"
                f"也可在 MSLX 面板完善 Java/内存等配置后用 /mslx start {data.get('name')} 启动。"
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    # ==================== 自然语言 LLM 工具 ====================

    @filter.llm_tool(name="mslx_list_servers")
    async def tool_list_servers(self, event: AstrMessageEvent) -> MessageEventResult:
        """列出 MSLX 上全部服务器实例及其运行状态摘要。"""
        if not self._session_allowed(event):
            yield event.plain_result("当前会话未开放 MSLX 管理功能。")
            return
        try:
            servers = await self._client.list_servers()
            yield event.plain_result(format_servers(servers))
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @filter.llm_tool(name="mslx_query_status")
    async def tool_query_status(self, event: AstrMessageEvent, server_name: str = "") -> MessageEventResult:
        """查询 MSLX 服务器实例的详细状态：是否运行中、已运行时长、在线玩家、EULA 等。

        Args:
            server_name(string): 服务器实例名称（支持名称、ID、标签模糊匹配）；留空或为"全部"时列出所有实例状态
        """
        if not self._session_allowed(event):
            yield event.plain_result("当前会话未开放 MSLX 管理功能。")
            return
        try:
            name = (server_name or "").strip()
            if not name or name in ("全部", "所有", "所有实例", "全部实例"):
                servers = await self._client.list_servers()
                yield event.plain_result(format_servers(servers))
            else:
                server = await resolve_server(self._client, name)
                detail = await self._client.server_detail(int(server["id"]))
                yield event.plain_result(format_server_detail(detail))
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @filter.llm_tool(name="mslx_start_server")
    async def tool_start_server(self, event: AstrMessageEvent, server_name: str) -> MessageEventResult:
        """启动指定的 Minecraft 服务器实例（需要管理员权限）。

        Args:
            server_name(string): 要启动的服务器实例名称（支持模糊匹配）
        """
        if not self._session_allowed(event):
            yield event.plain_result("当前会话未开放 MSLX 管理功能。")
            return
        if not self._is_admin(event):
            yield event.plain_result(self._deny_admin())
            return
        try:
            server = await resolve_server(self._client, server_name)
            message = await self._client.start(int(server["id"]), wait_seconds=20)
            yield event.plain_result(f"🚀 {message}")
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @filter.llm_tool(name="mslx_stop_server")
    async def tool_stop_server(self, event: AstrMessageEvent, server_name: str) -> MessageEventResult:
        """安全停止指定的 Minecraft 服务器实例（需要管理员权限）。

        Args:
            server_name(string): 要停止的服务器实例名称（支持模糊匹配）
        """
        if not self._session_allowed(event):
            yield event.plain_result("当前会话未开放 MSLX 管理功能。")
            return
        if not self._is_admin(event):
            yield event.plain_result(self._deny_admin())
            return
        try:
            server = await resolve_server(self._client, server_name)
            message = await self._client.stop(int(server["id"]), wait_seconds=30)
            yield event.plain_result(f"🛑 {message}")
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @filter.llm_tool(name="mslx_restart_server")
    async def tool_restart_server(self, event: AstrMessageEvent, server_name: str) -> MessageEventResult:
        """重启指定的 Minecraft 服务器实例（需要管理员权限）。

        Args:
            server_name(string): 要重启的服务器实例名称（支持模糊匹配）
        """
        if not self._session_allowed(event):
            yield event.plain_result("当前会话未开放 MSLX 管理功能。")
            return
        if not self._is_admin(event):
            yield event.plain_result(self._deny_admin())
            return
        try:
            server = await resolve_server(self._client, server_name)
            message = await self._client.restart(int(server["id"]), wait_seconds=30)
            yield event.plain_result(f"🔄 {message}")
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @filter.llm_tool(name="mslx_get_online_players")
    async def tool_get_online_players(self, event: AstrMessageEvent, server_name: str) -> MessageEventResult:
        """获取指定服务器实例当前的在线玩家名单。

        Args:
            server_name(string): 服务器实例名称（支持模糊匹配）
        """
        if not self._session_allowed(event):
            yield event.plain_result("当前会话未开放 MSLX 管理功能。")
            return
        try:
            server = await resolve_server(self._client, server_name)
            detail = await self._client.server_detail(int(server["id"]))
            if not detail.get("running"):
                yield event.plain_result(f"⚪ 实例 [{detail.get('name')}] 当前未运行，没有在线玩家。")
                return
            players = detail.get("players") or []
            count = detail.get("onlinePlayers", len(players))
            text = (
                f"👤 实例 [{detail.get('name')}] 在线 {count} 人：{'、'.join(players)}"
                if players
                else f"👤 实例 [{detail.get('name')}] 在线 {count} 人，暂时没有人。"
            )
            yield event.plain_result(text)
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @filter.llm_tool(name="mslx_get_server_logs")
    async def tool_get_server_logs(self, event: AstrMessageEvent, server_name: str, lines: float = 30) -> MessageEventResult:
        """获取指定服务器实例最近的控制台日志。

        Args:
            server_name(string): 服务器实例名称（支持模糊匹配）
            lines(number): 需要返回的日志行数，默认 30，最大 200
        """
        if not self._session_allowed(event):
            yield event.plain_result("当前会话未开放 MSLX 管理功能。")
            return
        try:
            server = await resolve_server(self._client, server_name)
            data = await self._client.server_logs(int(server["id"]), lines=max(1, min(int(lines), 200)))
            yield event.plain_result(format_logs(data))
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @filter.llm_tool(name="mslx_send_command")
    async def tool_send_command(self, event: AstrMessageEvent, server_name: str, command: str) -> MessageEventResult:
        """向指定服务器实例的控制台发送指令（需要管理员权限）。

        Args:
            server_name(string): 服务器实例名称（支持模糊匹配）
            command(string): 要发送的控制台指令，例如 "say 大家好"、"whitelist add Steve"、"op Steve"
        """
        if not self._session_allowed(event):
            yield event.plain_result("当前会话未开放 MSLX 管理功能。")
            return
        if not self._is_admin(event):
            yield event.plain_result(self._deny_admin())
            return
        command = (command or "").strip()
        if not command:
            yield event.plain_result("请提供要发送的指令内容。")
            return
        try:
            server = await resolve_server(self._client, server_name)
            message = await self._client.send_command(int(server["id"]), command)
            yield event.plain_result(f"✅ {message}")
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @filter.llm_tool(name="mslx_create_server")
    async def tool_create_server(self, event: AstrMessageEvent, server_name: str) -> MessageEventResult:
        """在 MSLX 上创建一个新的服务器实例（需要管理员权限）。仅创建实例配置和目录，服务端核心文件需自行上传或在面板中配置。

        Args:
            server_name(string): 新实例的名称
        """
        if not self._session_allowed(event):
            yield event.plain_result("当前会话未开放 MSLX 管理功能。")
            return
        if not self._is_admin(event):
            yield event.plain_result(self._deny_admin())
            return
        try:
            data = await self._client.create_server({"name": (server_name or "").strip(), "agree_eula": True})
            yield event.plain_result(
                f"📦 实例 [{data.get('name')}] 创建成功（ID:{data.get('id')}）\n"
                f"目录：{data.get('base_dir') or '-'}\n请将服务端核心放入该目录，或在 MSLX 面板完善配置。"
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    # ==================== 事件推送 ====================

    async def _load_cursor(self):
        try:
            saved = await self.get_kv_data("event_cursor", None)
            return int(saved) if saved is not None else None
        except Exception:
            return None

    async def _save_cursor(self, cursor: int):
        try:
            await self.put_kv_data("event_cursor", int(cursor))
        except Exception:
            pass

    async def _event_push_loop(self):
        """轮询 MSLX 事件流并推送到目标会话。"""
        try:
            cursor = await self._load_cursor()
            if cursor is None:
                try:
                    data = await self._client.events(0)
                    cursor = int(data.get("latestId") or 0)  # 首次启动只推新事件
                except BridgeError:
                    cursor = 0
                await self._save_cursor(cursor)
            logger.info(f"[mslx] 事件推送已启动，轮询间隔 {self.config.get('poll_interval_seconds', 60)}s，游标 {cursor}")

            while True:
                interval = int(self.config.get("poll_interval_seconds", 60) or 60)
                await asyncio.sleep(max(30, interval))
                try:
                    data = await self._client.events(cursor)
                except BridgeError as e:
                    logger.debug(f"[mslx] 拉取事件失败（稍后重试）: {e}")
                    continue

                events = data.get("events") or []
                if events:
                    targets = [str(t).strip() for t in (self.config.get("push_targets") or []) if str(t).strip()]
                    if not targets:
                        if not self._push_warned:
                            self._push_warned = True
                            logger.warning("[mslx] 已启用事件推送，但尚未配置推送目标会话（push_targets）")
                    else:
                        for text in format_events(events):
                            for umo in targets:
                                try:
                                    await self.context.send_message(umo, MessageChain().message(text))
                                except Exception as ex:
                                    logger.warning(f"[mslx] 推送到会话 {umo} 失败: {ex}")

                    max_id = max(int(e.get("id", 0)) for e in events)
                    if max_id > cursor:
                        cursor = max_id
                        await self._save_cursor(cursor)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[mslx] 事件推送循环异常退出: {e}")
