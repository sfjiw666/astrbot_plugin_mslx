"""AstrBot x MSLX 联动插件。

通过 MSLX 开服器的 astrbot-bridge 插件 REST API，实现在聊天平台中：
- 自然语言管理服务器（经 LLM 工具调用）：开服/关服/重启/查状态/查玩家/控制台指令/创建实例
- /mslx 指令组：不依赖 LLM 的快捷指令
- 实例生命周期事件轮询推送（开服/停服/崩溃 -> 指定会话）
"""

import asyncio

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register
from astrbot.api.web import error_response, json_response, request

from .mslx_client import (
    BridgeError,
    MslxClient,
    format_all_addresses,
    format_events,
    format_logs,
    format_server_address,
    format_server_detail,
    format_servers,
    format_tunnel,
    format_tunnels,
    resolve_server,
    resolve_tunnel,
    server_address_lines,
)

PLUGIN_NAME = "astrbot_plugin_mslx"

HELP_TEXT = """🤖 MSLX 开服器联动（astrbot_plugin_mslx）

指令用法（/mslx）：
  /mslx ping                 测试与 MSLX 的连接
  /mslx status [名称]        查询实例状态（留空查看全部）
  /mslx address [名称]       查询服务器公网地址（留空查看全部）
  /mslx tunnels [名称/ID]    查看隧道管理信息（留空查看全部）
  /mslx start <名称>         启动实例
  /mslx stop <名称>          停止实例
  /mslx restart <名称>       重启实例
  /mslx players <名称>       查看在线玩家
  /mslx logs <名称> [行数]   查看控制台日志
  /mslx cmd <名称> <指令>    发送控制台指令（管理员）
  /mslx create <名称>        创建新实例（管理员）

也可以直接用自然语言跟我说，例如：
  "看看现在哪个服务器开着" "帮我开一下生存服" "生存服的公网地址是多少"
  "看看隧道管理里有哪些隧道" "十分钟后关服怎么操作"
  （自然语言理解需要在 WebUI 配置好大语言模型提供商）"""


@register("astrbot_plugin_mslx", "astrbot-mslx", "与 MSLX 开服器联动，自然语言远程管理服务器。", "v1.1.2")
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
        reg(f"{p}/tunnels", self.api_tunnels, ["GET"], "隧道管理（含公网地址）")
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
                        "totalTunnels": host.get("totalTunnels", 0),
                        "runningTunnels": host.get("runningTunnels", 0),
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

    async def api_tunnels(self):
        try:
            tunnels = await self._client.list_tunnels()
            return json_response({"tunnels": tunnels})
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
            total_tunnels = host.get("totalTunnels", "?")
            running_tunnels = host.get("runningTunnels", "?")
            yield event.plain_result(
                f"🟢 MSLX 连接正常\n"
                f"实例总数：{total}，运行中：{running}\n"
                f"隧道总数：{total_tunnels}，运行中：{running_tunnels}\n"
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

    @mslx.command("address", alias={"地址", "公网", "addr"})
    async def mslx_address(self, event: AstrMessageEvent, name: str = ""):
        """查询服务器连接地址（内网穿透隧道），留空查看全部"""
        if self._cmd_guard(event):
            return
        try:
            yield event.plain_result(await self._server_address_text(name))
        except Exception as e:
            yield event.plain_result(self._err_text(e))

    @mslx.command("tunnels", alias={"隧道", "tunnel"})
    async def mslx_tunnels(self, event: AstrMessageEvent, name: str = ""):
        """查看隧道管理信息（公网地址 / 运行状态），可指定隧道名称或 ID"""
        if self._cmd_guard(event):
            return
        try:
            if name.strip():
                tunnel = await resolve_tunnel(self._client, name)
                yield event.plain_result(format_tunnel(tunnel))
            else:
                tunnels = await self._client.list_tunnels()
                yield event.plain_result(format_tunnels(tunnels))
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
    # 注意：以下方法必须 return/yield 字符串（工具数据会回传给 LLM，由 LLM 结合用户原话组织回答）；
    # 不要 yield event.plain_result()，否则 AstrBot 会把固定文案直接发给用户，LLM 拿不到数据。

    def _tool_err_text(self, e: Exception) -> str:
        return f"操作失败：{e}"

    def _tool_denied_text(self) -> str:
        return "权限不足：该操作仅管理员可用，当前用户不是管理员，无法执行。"

    async def _tunnels_hint(self) -> str:
        """没有匹配到隧道时，把隧道管理中的现有隧道附在结果里供 LLM 参考。"""
        try:
            tunnels = await self._client.list_tunnels()
        except Exception:
            return ""
        if not tunnels:
            return "\n\nMSLX 隧道管理中目前也没有任何隧道配置。"
        return (
            "\n\n当前 MSLX 隧道管理中的内网穿透隧道（可结合隧道名称/标签/本地端口判断是否对应用户所说的服务器）：\n"
            + format_tunnels(tunnels)
        )

    async def _server_address_text(self, server_name: str = "") -> str:
        name = (server_name or "").strip()
        if not name or name in ("全部", "所有", "所有实例", "全部实例"):
            servers = await self._client.list_servers()
            text = format_all_addresses(servers)
            if servers and not any(s.get("publicAddresses") for s in servers):
                text += await self._tunnels_hint()
            return text

        server = await resolve_server(self._client, name)
        detail = await self._client.server_detail(int(server["id"]))
        text = format_server_address(detail)
        if not server_address_lines(detail):
            text += await self._tunnels_hint()
        return text

    @filter.llm_tool(name="mslx_list_servers")
    async def tool_list_servers(self, event: AstrMessageEvent) -> str:
        """查看 MSLX 上全部 Minecraft 服务器实例的概览：名称、ID、运行状态、运行时长、在线人数、内网穿透隧道连接地址。
        当用户想了解有哪些服务器、哪个服务器开着、整体情况如何时调用。
        工具返回的是实时数据，请根据用户的具体问题和语气用自然语言回答，不要原样照搬固定格式。
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        try:
            servers = await self._client.list_servers()
            return format_servers(servers)
        except Exception as e:
            return self._tool_err_text(e)

    @filter.llm_tool(name="mslx_query_status")
    async def tool_query_status(self, event: AstrMessageEvent, server_name: str = "") -> str:
        """查询 MSLX 服务器实例的详细状态：是否运行中、已运行时长、在线玩家、EULA、内存、内网穿透隧道连接地址等。
        当用户想了解某台或全部服务器的运行情况、配置详情、是否正常时调用。
        工具返回的是实时数据，请根据用户的问题用自然语言提炼回答，不要原样照搬固定格式。

        Args:
            server_name(string): 服务器实例名称（支持名称、ID、标签模糊匹配）；用户没有指明具体服务器、或想看全部时留空或填"全部"
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        try:
            name = (server_name or "").strip()
            if not name or name in ("全部", "所有", "所有实例", "全部实例"):
                servers = await self._client.list_servers()
                return format_servers(servers)
            server = await resolve_server(self._client, name)
            detail = await self._client.server_detail(int(server["id"]))
            return format_server_detail(detail)
        except Exception as e:
            return self._tool_err_text(e)

    @filter.llm_tool(name="mslx_start_server")
    async def tool_start_server(self, event: AstrMessageEvent, server_name: str) -> str:
        """启动指定的 Minecraft 服务器实例（需要管理员权限）。
        当用户要求开服、启动服务器、开机时调用。
        返回的是执行结果，请用自然语言告知用户结果。

        Args:
            server_name(string): 要启动的服务器实例名称（支持名称、ID、标签模糊匹配）
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        if not self._is_admin(event):
            return self._tool_denied_text()
        try:
            server = await resolve_server(self._client, server_name)
            message = await self._client.start(int(server["id"]), wait_seconds=20)
            return message
        except Exception as e:
            return self._tool_err_text(e)

    @filter.llm_tool(name="mslx_stop_server")
    async def tool_stop_server(self, event: AstrMessageEvent, server_name: str) -> str:
        """安全停止指定的 Minecraft 服务器实例（需要管理员权限）。
        当用户要求关服、停止服务器、关机时调用。
        返回的是执行结果，请用自然语言告知用户结果。

        Args:
            server_name(string): 要停止的服务器实例名称（支持名称、ID、标签模糊匹配）
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        if not self._is_admin(event):
            return self._tool_denied_text()
        try:
            server = await resolve_server(self._client, server_name)
            message = await self._client.stop(int(server["id"]), wait_seconds=30)
            return message
        except Exception as e:
            return self._tool_err_text(e)

    @filter.llm_tool(name="mslx_restart_server")
    async def tool_restart_server(self, event: AstrMessageEvent, server_name: str) -> str:
        """重启指定的 Minecraft 服务器实例（需要管理员权限）。
        当用户要求重启服务器、重开服务器时调用。
        返回的是执行结果，请用自然语言告知用户结果。

        Args:
            server_name(string): 要重启的服务器实例名称（支持名称、ID、标签模糊匹配）
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        if not self._is_admin(event):
            return self._tool_denied_text()
        try:
            server = await resolve_server(self._client, server_name)
            message = await self._client.restart(int(server["id"]), wait_seconds=30)
            return message
        except Exception as e:
            return self._tool_err_text(e)

    @filter.llm_tool(name="mslx_get_online_players")
    async def tool_get_online_players(self, event: AstrMessageEvent, server_name: str) -> str:
        """获取指定 Minecraft 服务器实例当前的在线玩家名单与人数。
        当用户问现在谁在玩、服里有没有人、在线人数多少时调用。
        工具返回的是实时数据，请根据用户的问题用自然语言回答，不要原样照搬固定格式。

        Args:
            server_name(string): 服务器实例名称（支持名称、ID、标签模糊匹配）
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        try:
            server = await resolve_server(self._client, server_name)
            detail = await self._client.server_detail(int(server["id"]))
            if not detail.get("running"):
                return f"实例 [{detail.get('name')}] 当前未运行，没有在线玩家。"
            players = detail.get("players") or []
            count = detail.get("onlinePlayers", len(players))
            if players:
                return f"实例 [{detail.get('name')}] 当前在线 {count} 人：{'、'.join(players)}"
            return f"实例 [{detail.get('name')}] 当前在线 {count} 人，暂时没有玩家。"
        except Exception as e:
            return self._tool_err_text(e)

    @filter.llm_tool(name="mslx_get_server_logs")
    async def tool_get_server_logs(self, event: AstrMessageEvent, server_name: str, lines: float = 30) -> str:
        """获取指定 Minecraft 服务器实例最近的控制台日志。
        当用户想查看服务器日志、报错、崩溃原因或最近控制台输出时调用。
        工具返回的是日志数据，请根据用户关注点用自然语言总结，不要原样照搬固定格式。

        Args:
            server_name(string): 服务器实例名称（支持名称、ID、标签模糊匹配）
            lines(number): 需要返回的日志行数，默认 30，最大 200
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        try:
            server = await resolve_server(self._client, server_name)
            data = await self._client.server_logs(int(server["id"]), lines=max(1, min(int(lines), 200)))
            return format_logs(data)
        except Exception as e:
            return self._tool_err_text(e)

    @filter.llm_tool(name="mslx_send_command")
    async def tool_send_command(self, event: AstrMessageEvent, server_name: str, command: str) -> str:
        """向指定 Minecraft 服务器实例的控制台发送指令（需要管理员权限）。
        当用户要求给服务器发指令、执行 say/tp/whitelist/op 等控制台命令时调用。
        返回的是执行结果，请用自然语言告知用户。

        Args:
            server_name(string): 服务器实例名称（支持名称、ID、标签模糊匹配）
            command(string): 要发送的控制台指令，例如 "say 大家好"、"whitelist add Steve"、"op Steve"
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        if not self._is_admin(event):
            return self._tool_denied_text()
        command = (command or "").strip()
        if not command:
            return "没有提供要发送的指令内容。"
        try:
            server = await resolve_server(self._client, server_name)
            message = await self._client.send_command(int(server["id"]), command)
            return message
        except Exception as e:
            return self._tool_err_text(e)

    @filter.llm_tool(name="mslx_create_server")
    async def tool_create_server(self, event: AstrMessageEvent, server_name: str) -> str:
        """在 MSLX 上创建一个新的 Minecraft 服务器实例（需要管理员权限）。
        当用户要求新建、创建服务器实例时调用。仅创建实例配置和目录，服务端核心文件需自行上传或在面板中配置。
        返回的是创建结果，请用自然语言告知用户。

        Args:
            server_name(string): 新实例的名称
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        if not self._is_admin(event):
            return self._tool_denied_text()
        try:
            data = await self._client.create_server({"name": (server_name or "").strip(), "agree_eula": True})
            return (
                f"实例 [{data.get('name')}] 创建成功（ID:{data.get('id')}），实例目录：{data.get('base_dir') or '-'}。"
                "目前只创建了实例配置和目录，服务端核心文件尚未上传，需要将核心文件放入该目录或在 MSLX 面板完善配置后才能启动。"
            )
        except Exception as e:
            return self._tool_err_text(e)

    @filter.llm_tool(name="mslx_get_server_address")
    async def tool_get_server_address(self, event: AstrMessageEvent, server_name: str = "") -> str:
        """获取 Minecraft 服务器的连接地址——即 MSLX 隧道管理中的内网穿透（FRP）隧道地址（域名/IP:端口）、备用地址以及 P2P 联机房间信息。
        重要：MSLX 上的服务器通常没有独立公网 IP，玩家只能通过「隧道管理」里的内网穿透隧道对外连接。
        只能根据本工具或 mslx_list_tunnels 返回的真实数据回答，绝对不要编造 IP、端口、域名、"临时公网地址"、"已生成公网地址"或类似内容。
        当用户询问服务器地址是什么、IP/端口是多少、怎么进服、怎么和朋友联机、有没有公网地址时调用；
        如果工具结果显示没有匹配到隧道，请如实告知用户当前没有可用的隧道地址，并说明可以在 MSLX 隧道管理中检查或绑定。
        工具返回的是实时数据，请结合用户的实际问题用自然语言回答，不要原样照搬固定格式。

        Args:
            server_name(string): 服务器实例名称（支持名称、ID、标签模糊匹配）；用户没有指明具体服务器、或想查看全部服务器地址时留空
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        try:
            return await self._server_address_text(server_name)
        except Exception as e:
            return self._tool_err_text(e)

    @filter.llm_tool(name="mslx_list_tunnels")
    async def tool_list_tunnels(self, event: AstrMessageEvent, query: str = "") -> str:
        """查看 MSLX 隧道管理中的内网穿透隧道（FRP）信息：隧道列表、运行状态、提供者、标签、隧道连接地址与 P2P 联机房间。
        当用户询问隧道、内网穿透、FRP、映射、隧道是否在运行、某个隧道详情，或想确认有哪些可用连接地址时调用。
        只能根据工具返回的真实数据回答，不要编造隧道、地址或端口。
        工具返回的是实时数据，请根据用户的问题用自然语言回答，不要原样照搬固定格式。

        Args:
            query(string): 隧道名称、ID 或标签（支持模糊匹配）；用户没有指明具体隧道、或想查看全部隧道时留空
        """
        if not self._session_allowed(event):
            return "当前会话未开放 MSLX 管理功能。"
        try:
            q = (query or "").strip()
            if q:
                tunnel = await resolve_tunnel(self._client, q)
                return format_tunnel(tunnel)
            tunnels = await self._client.list_tunnels()
            return format_tunnels(tunnels)
        except Exception as e:
            return self._tool_err_text(e)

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
