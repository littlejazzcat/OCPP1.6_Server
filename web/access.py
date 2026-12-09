"""MCP 端点访问控制（纯函数，便于单测）

三档模式（OCPP_MCP_ACCESS）：
  local（默认）：只允许本机回环地址访问 /mcp
  token        ：本机直通；远程必须带 Authorization: Bearer <OCPP_MCP_TOKEN>
  open         ：不限制（内网调试用，默认不用）
未知取值按 local 处理（fail-closed）。

Web 页面与其他 API 不受影响——只拦 /mcp 前缀。
"""

import hmac

from config import settings

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"}


def _norm_host(host: str | None) -> str:
    # IPv6 可能带 zone id，例如 fe80::1%eth0
    return (host or "").split("%")[0].strip().lower()


def mcp_access_problem(path: str, client_host: str | None,
                       auth_header: str | None) -> str | None:
    """返回 None 表示放行，否则返回 'forbidden' / 'unauthorized'。"""
    # 只拦真正的 MCP 挂载点：/mcp 与 /mcp/*，别把 /mcpx 这类无关路径一起拦掉
    if path != "/mcp" and not path.startswith("/mcp/"):
        return None
    host = _norm_host(client_host)
    if host in LOOPBACK_HOSTS:
        return None

    mode = (getattr(settings, "mcp_access", "local") or "local").strip().lower()
    if mode == "open":
        return None
    if mode == "token":
        token = (getattr(settings, "mcp_token", "") or "").strip()
        if token and auth_header and hmac.compare_digest(auth_header, f"Bearer {token}"):
            return None
        return "unauthorized"
    return "forbidden"
