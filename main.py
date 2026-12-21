"""AstrBot x MSLX 联动插件。

通过 MSLX 开服器的 astrbot-bridge 插件 REST API，实现在聊天平台中：
- 自然语言管理服务器（经 LLM 工具调用）：开服/关服/重启/查状态/查玩家/控制台指令/创建实例
- /mslx 指令组：不依赖 LLM 的快捷指令
- 实例生命周期事件轮询推送（开服/停服/崩溃 -> 指定会话）
- 服务器内玩家聊天转发到对应群聊（由 enable_chat_relay 开关控制）
"""

import asyncio
import json
import time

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
  /mslx umo                  查看当前会话 UMO（配置聊天转发路由用）
  /mslx chatstatus           查看聊天双向转发状态与诊断信息

玩家聊天转发：在 WebUI 插件配置中开启「启用玩家聊天转发」并配置「聊天转发目标」后，
服务器内玩家的聊天（<玩家昵称> 对话内容）会实时转发到对应群聊；
对应群聊中的普通消息（非机器人指令/@机器人）也会转发到服务器游戏内聊天。

也可以直接用自然语言跟我说，例如：
  "看看现在哪个服务器开着" "帮我开一下生存服" "生存服的公网地址是多少"
  "看看隧道管理里有哪些隧道" "十分钟后关服怎么操作"
  （自然语言理解需要在 WebUI 配置好大语言模型提供商）"""


@register("astrbot_plugin_mslx", "astrbot-mslx", "与 MSLX 开服器联动，自然语言远程管理服务器。", "v1.3.1")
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
        self._chat_relay_task: asyncio.Task | None = None
        self._chat_relay_stats = {
            "last_poll_time": None,
            "last_poll_error": None,
            "last_fetch_count": 0,
            "last_chat_id": 0,
            "forwarded_to_group": 0,
            "forwarded_to_game": 0,
            "last_to_game_error": None,
        }
        self._chat_last_warned_error: str | None = None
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
                "chat_relay": bool(self.config.get("enable_chat_relay", False)),
                "chat_relay_routes": len(self.config.get("chat_relay_routes") or []),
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
        # 聊天转发循环常驻运行，由 enable_chat_relay 开关在每次轮询时动态控制
        self._chat_relay_task = asyncio.create_task(self._chat_relay_loop())

    async def terminate(self):
        if self._push_task:
            self._push_task.cancel()
            try:
                await self._push_task
            except (asyncio.CancelledError, Exception):
                pass
            self._push_task = None
        if self._chat_relay_task:
            self._chat_relay_task.cancel()
            try:
                await self._chat_relay_task
            except (asyncio.CancelledError, Exception):
                pass
            self._chat_relay_task = None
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

    @mslx.command("umo")
    async def mslx_umo(self, event: AstrMessageEvent):
        """查看当前会话 UMO（配置玩家聊天转发路由用）"""
        if self._cmd_guard(event):
            return
        enabled = "已开启" if bool(self.config.get("enable_chat_relay", False)) else "未开启"
        yield event.plain_result(
            f"当前会话 UMO：{event.unified_msg_origin}\n"
            f"玩家聊天转发开关：{enabled}\n"
            "配置方法：在 AstrBot WebUI 本插件配置的「聊天转发目标」中添加一项，格式：服务器名称或ID=上面这串 UMO\n"
            "例如：生存服=" + str(event.unified_msg_origin)
        )

    @staticmethod
    def _version_tuple(version: str) -> tuple:
        parts = []
        for seg in str(version or "").strip().lstrip("vV").split("."):
            digits = ""
            for ch in seg:
                if ch.isdigit():
                    digits += ch
                else:
                    break
            parts.append(int(digits) if digits else 0)
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts[:3])

    @mslx.command("chatstatus", alias={"转发状态"})
    async def mslx_chatstatus(self, event: AstrMessageEvent):
        """查看玩家聊天双向转发状态与诊断信息"""
        if self._cmd_guard(event):
            return
        enabled = bool(self.config.get("enable_chat_relay", False))
        raw = self.config.get("chat_relay_routes") or []
        routes = self._parse_chat_routes()
        umo = str(event.unified_msg_origin)
        specific, has_wildcard = self._server_keys_for_umo(umo)

        lines = [
            "💬 聊天双向转发状态",
            f"总开关（enable_chat_relay）：{'✅ 已开启' if enabled else '❌ 未开启（请在插件配置中打开）'}",
            f"当前会话 UMO：{umo}",
        ]
        if specific or has_wildcard:
            target = "、".join(specific) if specific else "未指定具体服务器"
            if has_wildcard:
                target += "（含通配符默认目标）"
            lines.append(f"当前会话路由：✅ 已匹配 → {target}")
        else:
            lines.append("当前会话路由：❌ 未匹配（此群消息不会转发到游戏）")

        raw_count = len(raw) if isinstance(raw, (list, dict)) else 0
        if routes:
            lines.append(f"已解析路由（{len(routes)} 条）：")
            for key, target_umo in routes[:10]:
                lines.append(f"  · {key} → {target_umo}")
            if len(routes) > 10:
                lines.append(f"  · … 共 {len(routes)} 条")
        else:
            lines.append(
                f"已解析路由：❌ 无（原始配置 {raw_count} 项）；请填写：服务器名或ID=UMO，"
                "或直接填写 UMO（将作为所有服务器的默认目标）"
            )

        ping_ok = False
        try:
            ping = await self._client.ping()
            ver = str(ping.get("pluginVersion") or "未知")
            ping_ok = True
            lines.append(f"MSLX 桥接插件版本：{ver}")
            if self._version_tuple(ver) < (1, 2, 0):
                lines.append(
                    "⚠️ 桥接插件版本过低：游戏→群需要 >= 1.2.0，群→游戏需要 >= 1.3.0，"
                    "请更新 MSLX 端 DLL 并重启 MSLX"
                )
            elif self._version_tuple(ver) < (1, 3, 0):
                lines.append("⚠️ 桥接插件版本 < 1.3.0：暂不支持群→游戏方向，请更新 MSLX 端 DLL 并重启 MSLX")
        except Exception as e:
            lines.append(f"❌ 无法连接 MSLX 桥接：{e}")

        if ping_ok:
            try:
                data = await self._client.chat_events(0, 1)
                cur = int(data.get("currentId") or 0)
                lines.append(f"玩家聊天流：✅ 可读取（桥接启动以来已捕获 {cur} 条玩家聊天）")
                msgs = data.get("messages") or []
                if msgs and isinstance(msgs[0], dict):
                    m = msgs[0]
                    preview = str(m.get("message") or "")
                    if len(preview) > 30:
                        preview = preview[:30] + "…"
                    lines.append(
                        f"最早捕获示例：[{m.get('instanceName') or m.get('instanceId')}] "
                        f"<{m.get('player')}> {preview}"
                    )
                if cur == 0:
                    lines.append(
                        "⏳ 尚未捕获到玩家聊天：请确认服务器正在运行，且玩家聊天会输出到控制台"
                        "（标准格式 <玩家名> 消息）"
                    )
            except BridgeError as e:
                extra = (
                    "（桥接插件版本可能过低，聊天接口需 >= 1.2.0 并重启 MSLX）"
                    if e.status in (404, 405)
                    else ""
                )
                lines.append(f"❌ 无法读取玩家聊天流：{e}{extra}")

        stats = self._chat_relay_stats
        lines.append(
            f"游戏→群轮询：{stats.get('last_poll_time') or '尚未轮询'}，"
            f"最近拉取 {stats.get('last_fetch_count', 0)} 条，"
            f"累计发送到群 {stats.get('forwarded_to_group', 0)} 次"
        )
        if stats.get("last_poll_error"):
            lines.append(f"最近轮询错误：{stats['last_poll_error']}")
        lines.append(f"群→游戏累计发送：{stats.get('forwarded_to_game', 0)} 次")
        if stats.get("last_to_game_error"):
            lines.append(f"最近群→游戏错误：{stats['last_to_game_error']}")
        lines.append("提示：@机器人、/ 开头的指令、机器人自己的消息不会从群转发到游戏；服务器未运行也不会发送。")
        yield event.plain_result("\n".join(lines))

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

    # ==================== 玩家聊天转发 ====================

    async def _load_chat_cursor(self) -> dict:
        try:
            saved = await self.get_kv_data("chat_relay_cursor", None)
            if isinstance(saved, dict):
                return dict(saved)
            if isinstance(saved, str) and saved.strip():
                data = json.loads(saved)
                return data if isinstance(data, dict) else {}
        except Exception:
            pass
        return {}

    async def _save_chat_cursor(self, state: dict):
        try:
            await self.put_kv_data("chat_relay_cursor", json.dumps(state))
        except Exception:
            pass

    def _parse_chat_routes(self) -> list:
        """解析聊天转发路由：支持 "服务器名或ID=UMO"；只填 UMO 时按通配符 * 处理。"""
        raw = self.config.get("chat_relay_routes") or []
        pairs = []
        if isinstance(raw, dict):
            pairs = [(str(k), str(v)) for k, v in raw.items()]
        else:
            for item in raw:
                if item is None:
                    continue
                text = str(item).replace("＝", "=").strip().strip('"\'')
                if not text:
                    continue

                server_key, umo = None, None
                for sep in ("=", "->", "|"):
                    if sep in text:
                        server_key, umo = text.split(sep, 1)
                        break
                if server_key is None:
                    if text.count(":") >= 2 and " " not in text:
                        # 只配置了 UMO：作为所有服务器的默认目标
                        server_key, umo = "*", text
                    else:
                        parts = text.rsplit(None, 1)
                        if len(parts) == 2 and parts[1].count(":") >= 2:
                            server_key, umo = parts[0], parts[1]

                if server_key is None:
                    continue
                pairs.append((server_key, umo))

        routes = []
        for server_key, umo in pairs:
            key = server_key.strip().strip('"\'').lower()
            target = umo.strip().strip('"\'')
            if key and target:
                routes.append((key, target))
        return routes

    def _chat_targets_for(self, msg: dict, routes: list) -> list:
        server_name = str(msg.get("instanceName") or "").strip().lower()
        server_id = str(msg.get("instanceId") or "").strip().lower()
        specific, wildcard = [], []
        for key, umo in routes:
            if key in ("*", "all", "全部", "所有"):
                if umo not in wildcard:
                    wildcard.append(umo)
            elif (server_name and key == server_name) or (server_id and key == server_id):
                if umo not in specific:
                    specific.append(umo)
        return specific or wildcard

    async def _forward_chat_message(self, msg: dict, routes: list):
        targets = self._chat_targets_for(msg, routes)
        if not targets:
            return
        player = str(msg.get("player") or "")
        content = str(msg.get("message") or "")
        if not player or not content:
            return
        server = str(msg.get("instanceName") or "").strip()
        if not server:
            server = f"实例 {msg.get('instanceId', '')}".strip()
        # 保留玩家昵称与对话内容原文，不做裁剪或改写
        text = f"【{server}】<{player}> {content}"
        for umo in targets:
            try:
                await self.context.send_message(umo, MessageChain().message(text))
                self._chat_relay_stats["forwarded_to_group"] += 1
            except Exception as ex:
                logger.warning(f"[mslx] 转发玩家聊天到会话 {umo} 失败: {ex}")

    async def _chat_relay_tick(self, state: dict, needs_baseline: bool) -> bool:
        """执行一次聊天拉取与转发，返回下一次是否需要重新同步基线位置。"""
        self._chat_relay_stats["last_poll_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if needs_baseline:
            data = await self._client.chat_events(0, 1)
            state.clear()
            state.update(
                {
                    "streamId": str(data.get("streamId") or ""),
                    "lastId": int(data.get("currentId") or data.get("latestId") or 0),
                }
            )
            await self._save_chat_cursor(state)
            self._chat_relay_stats["last_fetch_count"] = 0
            self._chat_relay_stats["last_chat_id"] = int(state["lastId"])
            return False

        routes = self._parse_chat_routes()
        last_id = int(state.get("lastId") or 0)
        data = await self._client.chat_events(last_id)
        stream_id = str(data.get("streamId") or "")
        if stream_id and stream_id != state.get("streamId"):
            # 桥接/宿主重启后消息序号重新计数：从当前新流的开头重新拉取
            state.clear()
            state.update({"streamId": stream_id, "lastId": 0})
            data = await self._client.chat_events(0)
            stream_id = str(data.get("streamId") or stream_id)
            state["streamId"] = stream_id

        messages = data.get("messages") or []
        if messages:
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                if routes:
                    await self._forward_chat_message(msg, routes)
                msg_id = int(msg.get("id") or 0)
                if msg_id > int(state.get("lastId") or 0):
                    state["lastId"] = msg_id
            await self._save_chat_cursor(state)
        self._chat_relay_stats["last_fetch_count"] = len(messages)
        self._chat_relay_stats["last_chat_id"] = int(state.get("lastId") or 0)
        return False

    # ==================== 群聊 -> 游戏内 转发 ====================

    def _server_keys_for_umo(self, umo: str) -> tuple:
        """根据群聊 UMO 反查聊天路由：返回 (指定服务器键列表, 是否有通配符路由)。"""
        specific, has_wildcard = [], False
        for key, target in self._parse_chat_routes():
            if target != umo:
                continue
            if key in ("*", "all", "全部", "所有"):
                has_wildcard = True
            elif key not in specific:
                specific.append(key)
        return specific, has_wildcard

    async def _resolve_route_servers(self, keys: list, include_all_if_wildcard: bool = False) -> list:
        servers = await self._client.list_servers()
        if not servers:
            return []

        matched, seen = [], set()

        def add(server: dict):
            try:
                sid = int(server.get("id"))
            except (TypeError, ValueError):
                return
            if sid not in seen:
                seen.add(sid)
                matched.append(server)

        for key in keys:
            k = str(key or "").strip().lower()
            if not k:
                continue
            if k.isdigit():
                hit = [s for s in servers if str(s.get("id")) == k]
                if hit:
                    add(hit[0])
                continue
            exact = [s for s in servers if str(s.get("name") or "").lower() == k]
            if len(exact) == 1:
                add(exact[0])
                continue
            if len(exact) > 1:
                logger.warning(f"[mslx] 聊天转发路由中的服务器名 '{key}' 匹配到多个实例，请改用实例 ID")
                continue
            fuzzy = [
                s for s in servers
                if k in str(s.get("name") or "").lower()
                or any(k in str(tag).lower() for tag in (s.get("tags") or []))
            ]
            if len(fuzzy) == 1:
                add(fuzzy[0])
            elif len(fuzzy) > 1:
                logger.warning(f"[mslx] 聊天转发路由中的服务器 '{key}' 匹配到多个实例，请改用实例 ID")

        if matched:
            return matched
        if include_all_if_wildcard:
            return list(servers)
        return []

    async def _relay_group_message_to_servers(self, event: AstrMessageEvent):
        if not bool(self.config.get("enable_chat_relay", False)):
            return

        # 忽略机器人自己发送的消息
        try:
            if str(event.get_self_id()) == str(event.get_sender_id()):
                return
        except Exception:
            pass
        # 发给机器人的消息（@机器人、唤醒前缀、回复机器人）不转发到游戏内
        if bool(getattr(event, "is_at_or_wake_command", False)):
            return

        content = str(getattr(event, "message_str", "") or "")
        if not content.strip():
            return
        if content.lstrip().startswith("/"):
            return

        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo:
            return
        specific, has_wildcard = self._server_keys_for_umo(umo)
        if not specific and not has_wildcard:
            return

        servers = await self._resolve_route_servers(specific, has_wildcard)
        if not servers:
            return

        sender = ""
        try:
            sender = str(event.get_sender_name() or "").strip()
        except Exception:
            pass
        if not sender:
            try:
                sender = str(event.get_sender_id() or "").strip()
            except Exception:
                pass
        sender = " ".join(sender.split()) or "群友"

        for server in servers:
            sid = int(server.get("id"))
            name = server.get("name") or sid
            try:
                await self._client.send_chat(sid, sender, content)
                self._chat_relay_stats["forwarded_to_game"] += 1
                self._chat_relay_stats["last_to_game_error"] = None
            except BridgeError as e:
                if e.status == 409:
                    self._chat_relay_stats["last_to_game_error"] = f"实例 [{name}] 未运行"
                    logger.debug(f"[mslx] 实例 [{name}] 未运行，群聊消息未转发到游戏内")
                else:
                    hint = (
                        "（请确认 MSLX 端桥接插件已更新到 v1.3.0+ 并重启 MSLX）"
                        if e.status in (404, 405)
                        else ""
                    )
                    self._chat_relay_stats["last_to_game_error"] = f"{e}{hint}"
                    logger.warning(f"[mslx] 转发群聊消息到实例 [{name}] 失败: {e}{hint}")

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_message_relay(self, event: AstrMessageEvent):
        """群消息监听：受 enable_chat_relay 开关控制，将对应群聊的消息转发到游戏内聊天。"""
        try:
            await self._relay_group_message_to_servers(event)
        except Exception as e:
            self._chat_relay_stats["last_to_game_error"] = str(e)
            logger.warning(f"[mslx] 处理群聊转发异常: {e}")

    async def _chat_relay_loop(self):
        """轮询 MSLX 玩家聊天并转发到对应群聊，由 enable_chat_relay 开关控制。"""
        state = await self._load_chat_cursor()
        needs_baseline = True
        warned_no_routes = False
        logger.info("[mslx] 玩家聊天转发循环已启动")
        try:
            while True:
                interval = int(self.config.get("chat_relay_poll_interval_seconds", 3) or 3)
                await asyncio.sleep(max(2, interval))
                if not bool(self.config.get("enable_chat_relay", False)):
                    # 关闭期间不转发，并在下次开启时从最新位置开始，避免补发关闭期间的旧消息
                    needs_baseline = True
                    continue

                routes = self._parse_chat_routes()
                if not routes:
                    if not warned_no_routes:
                        warned_no_routes = True
                        logger.warning("[mslx] 已启用玩家聊天转发，但尚未配置聊天转发目标（chat_relay_routes）")
                else:
                    warned_no_routes = False

                try:
                    needs_baseline = await self._chat_relay_tick(state, needs_baseline)
                    self._chat_relay_stats["last_poll_error"] = None
                    self._chat_last_warned_error = None
                except BridgeError as e:
                    self._chat_relay_stats["last_poll_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    self._chat_relay_stats["last_poll_error"] = str(e)
                    hint = (
                        "（请确认 MSLX 端桥接插件已更新到 v1.2.0+ 并重启 MSLX）"
                        if e.status in (404, 405)
                        else ""
                    )
                    if self._chat_last_warned_error != str(e):
                        self._chat_last_warned_error = str(e)
                        logger.warning(f"[mslx] 拉取玩家聊天失败: {e}{hint}")
                except Exception as e:
                    self._chat_relay_stats["last_poll_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    self._chat_relay_stats["last_poll_error"] = str(e)
                    if self._chat_last_warned_error != str(e):
                        self._chat_last_warned_error = str(e)
                        logger.warning(f"[mslx] 玩家聊天转发异常: {e}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[mslx] 玩家聊天转发循环异常退出: {e}")
