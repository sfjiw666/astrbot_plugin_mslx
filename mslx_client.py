"""MSLX 桥接 API 客户端与格式化工具。

负责与 mslx-plugin-astrbot-bridge 的 REST API 通信：
- 统一鉴权（X-Bridge-Token）
- 错误归一化（BridgeError）
- 服务器名称模糊解析
- 面向聊天展示的格式化输出
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

import aiohttp

# 实例状态码 -> (文案, emoji)
STATUS_TEXT = {
    0: ("未启动", "⚪"),
    1: ("启动中", "🟡"),
    2: ("运行中", "🟢"),
    3: ("停止中", "🟠"),
    4: ("重启中", "🔄"),
}


class BridgeError(Exception):
    """桥接 API 调用异常。status 为 HTTP 状态码（网络异常时为 0）。"""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class MslxClient:
    """MSLX 桥接 API 客户端（aiohttp 异步实现）。"""

    def __init__(self, base_url: str, token: str, timeout: int = 30):
        base = (base_url or "").strip().rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            base = "http://" + base
        self._base = base
        self._token = (token or "").strip()
        self._timeout = aiohttp.ClientTimeout(total=max(5, int(timeout)))
        self._session: Optional[aiohttp.ClientSession] = None

    # ---------- 生命周期 ----------

    async def ensure_session(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ---------- 基础请求 ----------

    @property
    def configured(self) -> bool:
        return bool(self._base and self._token)

    async def _request(self, method: str, path: str, payload: Any = None,
                       extra_timeout: int = 0) -> dict:
        if not self.configured:
            raise BridgeError("尚未配置 MSLX 面板地址或桥接令牌，请先在插件配置中填写")
        await self.ensure_session()

        url = self._base + path
        headers = {"X-Bridge-Token": self._token}
        timeout = self._timeout
        if extra_timeout > 0:
            timeout = aiohttp.ClientTimeout(total=max(self._timeout.total or 30, extra_timeout))

        try:
            async with self._session.request(
                method, url, headers=headers, json=payload, timeout=timeout
            ) as resp:
                text = await resp.text()
                try:
                    body = json.loads(text) if text else {}
                except json.JSONDecodeError:
                    body = {}
                if resp.status != 200:
                    message = body.get("message") if isinstance(body, dict) else None
                    raise BridgeError(message or f"HTTP {resp.status}", status=resp.status)
                return body if isinstance(body, dict) else {"code": 200, "data": body}
        except aiohttp.ClientError as e:
            raise BridgeError(f"无法连接 MSLX（{e}），请检查面板地址与网络", status=0) from e
        except asyncio.TimeoutError as e:
            raise BridgeError("请求超时，请检查网络或调大超时时间", status=0) from e

    async def get(self, path: str, extra_timeout: int = 0) -> dict:
        return await self._request("GET", path, extra_timeout=extra_timeout)

    async def post(self, path: str, payload: Any = None, extra_timeout: int = 0) -> dict:
        return await self._request("POST", path, payload=payload, extra_timeout=extra_timeout)

    async def delete(self, path: str, extra_timeout: int = 0) -> dict:
        return await self._request("DELETE", path, extra_timeout=extra_timeout)

    # ---------- 业务 API ----------

    async def ping(self) -> dict:
        return (await self.get("/api/plugin/mslx-plugin-astrbot-bridge/bridge/ping")).get("data") or {}

    async def host(self) -> dict:
        return (await self.get("/api/plugin/mslx-plugin-astrbot-bridge/bridge/host")).get("data") or {}

    async def list_servers(self) -> list:
        data = (await self.get("/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers")).get("data")
        return data if isinstance(data, list) else []

    async def server_detail(self, server_id: int) -> dict:
        data = (
            await self.get(f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}")
        ).get("data")
        return data or {}

    async def server_logs(self, server_id: int, lines: int = 50) -> dict:
        return (
            await self.get(
                f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/logs?lines={int(lines)}"
            )
        ).get("data") or {}

    async def start(self, server_id: int, wait_seconds: int = 0, skip_eula: bool = False) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/start",
            {"skip_eula": skip_eula, "wait_seconds": int(wait_seconds)},
            extra_timeout=int(wait_seconds) + 15,
        )
        return body.get("message") or "启动指令已下发"

    async def stop(self, server_id: int, wait_seconds: int = 0) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/stop",
            {"wait_seconds": int(wait_seconds)},
            extra_timeout=int(wait_seconds) + 15,
        )
        return body.get("message") or "停止指令已下发"

    async def restart(self, server_id: int, wait_seconds: int = 0) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/restart",
            {"wait_seconds": int(wait_seconds)},
            extra_timeout=int(wait_seconds) + 15,
        )
        return body.get("message") or "重启指令已下发"

    async def kill(self, server_id: int) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/kill"
        )
        return body.get("message") or "已强制终止"

    async def send_command(self, server_id: int, command: str) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}/command",
            {"command": command},
        )
        return body.get("message") or "指令已发送"

    async def create_server(self, payload: dict) -> dict:
        body = await self.post(
            "/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers", payload
        )
        return body.get("data") or {}

    async def delete_server(self, server_id: int, delete_files: bool = False) -> str:
        body = await self.delete(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{server_id}"
            f"?deleteFiles={'true' if delete_files else 'false'}"
        )
        return body.get("message") or "实例已删除"

    async def events(self, since_id: int = 0) -> dict:
        return (
            await self.get(
                f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/events?sinceId={int(since_id)}"
            )
        ).get("data") or {}

    async def chat_events(self, since_id: int = 0, limit: int = 200) -> dict:
        return (
            await self.get(
                f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/chat"
                f"?sinceId={int(since_id)}&limit={int(limit)}"
            )
        ).get("data") or {}

    async def send_chat(self, server_id: int, sender: str, message: str) -> str:
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{int(server_id)}/chat",
            {"sender": sender, "message": message},
        )
        return body.get("message") or "群聊消息已发送到服务器"

    async def worldedit_info(self, server_id: int) -> dict:
        data = (
            await self.get(
                f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{int(server_id)}/worldedit"
            )
        ).get("data")
        return data or {}

    async def worldedit_exec(
        self,
        server_id: int,
        commands: list,
        world: str = "",
        delay_ms: int = 100,
        wait_ms: int = 400,
    ) -> dict:
        payload: dict[str, Any] = {
            "commands": [str(c) for c in commands],
            "delay_ms": int(delay_ms),
            "wait_ms": int(wait_ms),
        }
        if world:
            payload["world"] = str(world)
        body = await self.post(
            f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/servers/{int(server_id)}/worldedit/exec",
            payload,
            extra_timeout=15,
        )
        return body.get("data") or {}

    async def list_tunnels(self) -> list:
        data = (await self.get("/api/plugin/mslx-plugin-astrbot-bridge/bridge/tunnels")).get("data")
        return data if isinstance(data, list) else []

    async def tunnel_detail(self, tunnel_id: int) -> dict:
        data = (
            await self.get(
                f"/api/plugin/mslx-plugin-astrbot-bridge/bridge/tunnels/{int(tunnel_id)}"
            )
        ).get("data")
        return data or {}


# ---------- 名称解析 ----------


async def resolve_server(client: MslxClient, name: str) -> Any:
    """按名称/ID 模糊解析实例。

    匹配成功返回实例 dict；无法唯一确定时抛出带候选列表的 BridgeError。
    """
    servers = await client.list_servers()
    if not servers:
        raise BridgeError("MSLX 上还没有任何服务器实例")

    query = (name or "").strip()
    if not query:
        raise BridgeError("请指定服务器名称，例如：生存服。当前有：" + format_server_names(servers))

    # 1. 精确 ID
    if query.isdigit():
        for s in servers:
            if str(s.get("id")) == query:
                return s

    lowered = query.lower()

    # 2. 精确名称（忽略大小写）
    exact = [s for s in servers if str(s.get("name", "")).lower() == lowered]
    if len(exact) == 1:
        return exact[0]

    # 3. 子串匹配（名称与标签）
    fuzzy = [
        s
        for s in servers
        if lowered in str(s.get("name", "")).lower()
        or any(lowered in str(t).lower() for t in s.get("tags", []) or [])
    ]
    if len(fuzzy) == 1:
        return fuzzy[0]
    if len(fuzzy) > 1:
        raise BridgeError(
            "匹配到多个实例，请更具体一些：" + format_server_names(fuzzy)
        )
    raise BridgeError("没有找到匹配的实例。当前有：" + format_server_names(servers))


async def resolve_tunnel(client: MslxClient, query: str) -> Any:
    """按名称/ID/标签模糊解析隧道，返回隧道 dict。"""
    tunnels = await client.list_tunnels()
    if not tunnels:
        raise BridgeError("MSLX 上还没有任何隧道配置")

    q = (query or "").strip()
    if not q:
        raise BridgeError("请指定隧道名称或 ID。当前有：" + format_tunnel_names(tunnels))

    if q.isdigit():
        for t in tunnels:
            if str(t.get("id")) == q:
                return t

    lowered = q.lower()
    exact = [t for t in tunnels if str(t.get("name", "")).lower() == lowered]
    if len(exact) == 1:
        return exact[0]

    fuzzy = [
        t
        for t in tunnels
        if lowered in str(t.get("name", "")).lower()
        or any(lowered in str(tag).lower() for tag in (t.get("tags") or []))
    ]
    if len(fuzzy) == 1:
        return fuzzy[0]
    if len(fuzzy) > 1:
        raise BridgeError("匹配到多个隧道，请更具体一些：" + format_tunnel_names(fuzzy))
    raise BridgeError("没有找到匹配的隧道。当前有：" + format_tunnel_names(tunnels))


def format_tunnel_names(tunnels: list) -> str:
    return "、".join(f"{t.get('name') or '-'}(ID:{t.get('id')})" for t in tunnels)


# ---------- 格式化 ----------


def _usable_address(address: Any) -> bool:
    """过滤配置缺失时的占位地址（未知/Unknown/?）。"""
    if address is None:
        return False
    s = str(address).strip()
    if not s or "未知" in s or s.lower().startswith("unknown"):
        return False
    return not (s.endswith(":?") or s.endswith(":-"))


def _is_p2p_proxy(proxy: dict) -> bool:
    if proxy.get("isP2P") is not None:
        return bool(proxy.get("isP2P"))
    return "xtcp" in str(proxy.get("type", "")).lower()


def _proxy_lines(
    proxy: dict,
    tunnel_name: str = "",
    tunnel_running: Any = None,
    show_local: bool = False,
) -> list:
    """将隧道代理格式化为展示行（内网穿透隧道连接地址 / P2P 联机房间）。"""
    main = str(proxy.get("remoteAddressMain") or "").strip()
    backup = str(proxy.get("remoteAddressBackup") or "").strip()

    suffix_parts = []
    if tunnel_name:
        suffix_parts.append(f"隧道「{tunnel_name}」")
    if proxy.get("matchedBy") == "port":
        suffix_parts.append("按本地端口匹配")
    if tunnel_running is True:
        suffix_parts.append("运行中")
    elif tunnel_running is False:
        suffix_parts.append("未运行")
    suffix = f"（{'，'.join(suffix_parts)}）" if suffix_parts else ""

    if _is_p2p_proxy(proxy):
        room = proxy.get("proxyName") or "-"
        return [f"  🎮 联机房间（P2P）：房间 {room}，密钥 {main or '-'}{suffix}"]

    if not _usable_address(main):
        if _usable_address(backup):
            main, backup = backup, ""
        else:
            return []

    lines = [f"  🌐 {main}{suffix}"]
    if backup and backup != main and _usable_address(backup):
        lines.append(f"     备用地址：{backup}")
    local = str(proxy.get("localAddress") or "").strip()
    if show_local and local and local != "-":
        lines.append(f"     本地地址：{local}")
    return lines


def server_address_lines(server_detail: dict) -> list:
    """从实例详情中提取内网穿透隧道连接地址/P2P 信息行（兼容旧版桥接）。"""
    lines = []
    addresses = server_detail.get("addresses")
    if isinstance(addresses, list) and addresses:
        for a in addresses:
            if not isinstance(a, dict):
                continue
            lines.extend(
                _proxy_lines(
                    a,
                    tunnel_name=str(a.get("tunnelName") or ""),
                    tunnel_running=a.get("tunnelRunning"),
                )
            )
        return lines

    # 旧版桥接没有 addresses 字段时退回 publicAddresses
    for addr in server_detail.get("publicAddresses") or []:
        if _usable_address(addr):
            lines.append(f"  🌐 {addr}")
    return lines


def format_server_names(servers: list) -> str:
    return "、".join(f"{s.get('name')}(ID:{s.get('id')})" for s in servers)


def status_label(status: Any) -> str:
    try:
        text, icon = STATUS_TEXT.get(int(status), ("未知", "❓"))
    except (TypeError, ValueError):
        return "未知 ❓"
    return f"{icon} {text}"


def format_uptime(seconds: Any) -> str:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "未知"
    if total <= 0:
        return "-"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if minutes and not days:
        parts.append(f"{minutes}分钟")
    return "".join(parts) or "刚刚"


def format_servers(servers: list) -> str:
    if not servers:
        return "📭 MSLX 上还没有任何服务器实例。"
    lines = ["📋 MSLX 实例列表："]
    running = 0
    for s in servers:
        is_running = bool(s.get("running"))
        if is_running:
            running += 1
        players = s.get("onlinePlayers") or 0
        player_text = f" · 👤{players}" if is_running else ""
        uptime = (
            f" · 已运行 {format_uptime(s.get('uptimeSeconds'))}" if is_running else ""
        )
        addr_line = ""
        addrs = [str(a) for a in (s.get("publicAddresses") or []) if _usable_address(a)]
        if addrs:
            addr_line = f"\n    🌐 隧道地址：{' / '.join(addrs)}"
        lines.append(
            f"  {status_label(s.get('status'))} {s.get('name')} (ID:{s.get('id')})"
            f"{uptime}{player_text}{addr_line}"
        )
    lines.append(f"\n共 {len(servers)} 个实例，其中 {running} 个运行中。")
    return "\n".join(lines)


def format_server_detail(d: dict) -> str:
    if not d:
        return "未获取到实例信息。"
    running = bool(d.get("running"))
    lines = [
        f"🖥 {d.get('name')} (ID:{d.get('id')})",
        f"状态：{status_label(d.get('status'))}",
        f"核心：{d.get('core') or '-'}",
    ]
    if d.get("tags"):
        lines.append(f"标签：{'、'.join(d.get('tags'))}")
    mem = []
    if d.get("minMemoryMb"):
        mem.append(f"最{int(d['minMemoryMb'])}MB")
    if d.get("maxMemoryMb"):
        mem.append(f"最{int(d['maxMemoryMb'])}MB")
    if mem:
        lines.append(f"内存：{' / '.join(mem)}")
    lines.append(f"EULA：{'已同意' if d.get('eulaAgreed') else '未同意（首次启动前需要同意）'}")
    addr_lines = server_address_lines(d)
    if addr_lines:
        lines.append("连接地址（内网穿透隧道）：")
        lines.extend(addr_lines)
    elif d.get("bindFrpId"):
        lines.append(f"连接地址：已绑定隧道 {d.get('bindFrpId')}，暂未解析到地址")
    elif "bindFrpId" in d:
        lines.append("连接地址：未匹配到内网穿透隧道")
    if running:
        lines.append(f"已运行：{format_uptime(d.get('uptimeSeconds'))}")
        players = d.get("players") or []
        if players:
            lines.append(f"在线玩家({len(players)})：{'、'.join(players)}")
        else:
            lines.append("在线玩家：无")
    else:
        lines.append(f"目录：{d.get('base_dir') or d.get('base') or '-'}")
    return "\n".join(lines)


def format_server_address(d: dict) -> str:
    """格式化单个实例的连接地址查询结果（内网穿透隧道地址）。"""
    if not d:
        return "未获取到实例信息。"
    name = d.get("name") or "-"
    lines = server_address_lines(d)
    if lines:
        return (
            f"🌐 实例 [{name}] 的连接地址（来自 MSLX 隧道管理的内网穿透隧道）：\n"
            + "\n".join(lines)
        )

    bind_frp_id = d.get("bindFrpId")
    if bind_frp_id:
        return (
            f"📭 实例 [{name}] 绑定了隧道 {bind_frp_id}，但暂未解析到可用的连接地址。\n"
            "可能原因：隧道配置非 TOML 格式、配置文件缺失，或隧道已被删除。"
            "MSLX 服务器本身没有独立公网 IP，对外连接需要依赖隧道管理中的内网穿透隧道。"
            "可在 MSLX 面板「隧道管理」中检查，也可查看 /mslx tunnels 获取全部隧道信息。"
        )
    return (
        f"📭 实例 [{name}] 没有绑定隧道，按服务器端口也未匹配到隧道，暂无内网穿透连接地址。\n"
        "MSLX 服务器本身没有独立公网 IP，玩家需要通过隧道管理中的内网穿透隧道地址连接。"
        "可在 MSLX 面板「隧道管理」中查看现有隧道，并在实例设置中绑定对应隧道。"
    )


def format_all_addresses(servers: list) -> str:
    """格式化实例列表的内网穿透连接地址总览。"""
    if not servers:
        return "📭 MSLX 上还没有任何服务器实例。"
    lines = ["🌐 MSLX 服务器连接地址（来自内网穿透隧道）："]
    for s in servers:
        addrs = [str(a) for a in (s.get("publicAddresses") or []) if _usable_address(a)]
        head = f"  {status_label(s.get('status'))} {s.get('name')} (ID:{s.get('id')})："
        if addrs:
            lines.append(head + " / ".join(addrs))
        elif s.get("bindFrpId"):
            lines.append(head + f"已绑定隧道 {s.get('bindFrpId')}，暂未解析到地址")
        else:
            lines.append(head + "未匹配到内网穿透隧道")
    return "\n".join(lines)


def format_tunnels(tunnels: list) -> str:
    """格式化隧道管理列表。"""
    if not tunnels:
        return "📭 MSLX 上还没有任何隧道配置。"
    running_count = sum(1 for t in tunnels if t.get("running"))
    lines = [f"🚇 MSLX 隧道列表（共 {len(tunnels)} 个，运行中 {running_count} 个）："]
    for t in tunnels:
        icon = "🟢" if t.get("running") else "⚪"
        tags = t.get("tags") or []
        tag_text = f" · 标签：{'、'.join(str(x) for x in tags)}" if tags else ""

        addrs = [str(a) for a in (t.get("publicAddresses") or []) if _usable_address(a)]
        p2p_rooms = []
        for p in t.get("proxies") or []:
            if isinstance(p, dict) and _is_p2p_proxy(p):
                p2p_rooms.append(str(p.get("proxyName") or "-"))

        if addrs:
            addr_text = " / ".join(addrs)
        elif p2p_rooms:
            addr_text = f"P2P 联机房间 {'、'.join(p2p_rooms)}"
        elif t.get("parseMessage"):
            addr_text = f"暂无地址（{t.get('parseMessage')}）"
        else:
            addr_text = "暂无地址"

        lines.append(
            f"  {icon} {t.get('name') or '-'} (ID:{t.get('id')})"
            f" · {t.get('service') or '-'} · {addr_text}{tag_text}"
        )
    return "\n".join(lines)


def format_tunnel(d: dict) -> str:
    """格式化单个隧道详情。"""
    if not d:
        return "未获取到隧道信息。"
    running = bool(d.get("running"))
    lines = [
        f"🚇 隧道 [{d.get('name') or '-'}] (ID:{d.get('id')})",
        f"状态：{'🟢 运行中' if running else '⚪ 未运行'}",
        f"提供者：{d.get('service') or '-'}",
        f"配置格式：{d.get('configType') or '-'}",
    ]
    tags = d.get("tags") or []
    if tags:
        lines.append(f"标签：{'、'.join(str(t) for t in tags)}")

    proxy_lines = []
    for p in d.get("proxies") or []:
        if isinstance(p, dict):
            proxy_lines.extend(_proxy_lines(p, show_local=True))
    if proxy_lines:
        lines.append("连接信息：")
        lines.extend(proxy_lines)
    elif d.get("parseMessage"):
        lines.append(f"连接信息：暂无（{d.get('parseMessage')}）")
    else:
        lines.append("连接信息：暂无（配置中未找到 proxies/visitors）")
    return "\n".join(lines)


def format_logs(data: dict) -> str:
    logs = data.get("logs") or []
    name = data.get("name", "")
    if not logs:
        return f"📭 实例 [{name}] 暂无控制台日志。"
    lines = [f"📜 实例 [{name}] 最近 {len(logs)} 行日志：", "─────────────"]
    lines.extend(str(l) for l in logs)
    return "\n".join(lines)


def format_events(events: list) -> list:
    """将桥接事件格式化为多条聊天消息（每个事件一条）。"""
    icons = {
        "server_started": "🟢 开服",
        "server_stopped": "🔴 停服",
        "server_crashed": "💥 崩溃",
    }
    messages = []
    for e in events:
        icon = icons.get(e.get("type"), "📢 事件")
        messages.append(f"【MSLX 通知】{icon} {e.get('message', '')}（{e.get('time', '')}）")
    return messages
