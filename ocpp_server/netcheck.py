"""Windows 防火墙检测与一键放行

检测（免管理员）：
    - 通过 HNetCfg.FwPolicy2 COM 枚举 profile 开关与入站 TCP 规则
    - 判断 8000/9000 端口是否存在覆盖本程序的 Allow 规则
    - 检查是否存在针对本程序的 Block 规则（Block 优先于 Allow）

放行（UAC 提权）：
    - ShellExecuteExW("runas") 调 netsh 添加入站 Allow 规则
    - 规则按 program 限定为当前 exe，只放行指定端口

局限：
    - 防火墙丢包在进程侧没有任何信号，只能做"规则是否存在"的间接判断
"""

from __future__ import annotations

import ctypes
import json
import logging
import platform
import shutil
import subprocess
import sys
from ctypes import wintypes
from typing import Any

logger = logging.getLogger(__name__)

IS_WINDOWS = platform.system() == "Windows"

# NET_FW_PROFILE2_*
PROFILE_NAMES = {1: "Domain", 2: "Private", 4: "Public"}

# 检测脚本（纯 ASCII，避免控制台编码问题）
_PS_SCRIPT = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'Stop'
$fw = New-Object -ComObject HNetCfg.FwPolicy2
$profiles = [ordered]@{
  Domain  = [bool]$fw.FirewallEnabled(1)
  Private = [bool]$fw.FirewallEnabled(2)
  Public  = [bool]$fw.FirewallEnabled(4)
}
$rules = New-Object System.Collections.ArrayList
foreach ($r in $fw.Rules) {
  try {
    if (-not $r.Enabled) { continue }
    if ([int]$r.Direction -ne 1) { continue }
    $p = [int]$r.Protocol
    if ($p -ne 6 -and $p -ne 256) { continue }
    [void]$rules.Add([pscustomobject]@{
      name     = [string]$r.Name
      action   = [int]$r.Action
      proto    = $p
      ports    = [string]$r.LocalPorts
      program  = [string]$r.ApplicationName
      profiles = [int]$r.Profiles
    })
  } catch { }
}
[pscustomobject]@{ profiles = $profiles; rules = $rules } | ConvertTo-Json -Compress -Depth 6
"""


def _powershell_exe() -> str | None:
    exe = shutil.which("powershell")
    if exe:
        return exe
    fallback = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    import os
    if os.path.exists(fallback):
        return fallback
    return None


def _run_powershell(script: str, timeout: int = 20) -> str | None:
    exe = _powershell_exe()
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            timeout=timeout,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
    except Exception as e:
        logger.debug(f"powershell 调用失败: {e}")
        return None
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    if not out:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        logger.debug(f"powershell 无输出, rc={proc.returncode}, err={err[:300]}")
        return None
    return out


def _port_covered(ports_str: str, port: int) -> bool:
    """规则端口字段是否覆盖指定端口。空串/'*'/'Any' 视为全部端口"""
    s = (ports_str or "").strip()
    if not s or s == "*" or s.lower() == "any":
        return True
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            try:
                lo, hi = part.split("-", 1)
                if int(lo) <= port <= int(hi):
                    return True
            except ValueError:
                continue
        else:
            try:
                if int(part) == port:
                    return True
            except ValueError:
                continue
    return False


def _program_matches(rule_program: str, exe_path: str) -> bool:
    """规则程序字段是否匹配目标 exe（空 = 任意程序）"""
    rp = (rule_program or "").strip().strip('"')
    if not rp:
        return True
    try:
        import os
        return os.path.normcase(os.path.normpath(rp)) == os.path.normcase(os.path.normpath(exe_path))
    except Exception:
        return rp.lower() == exe_path.lower()


def _exe_path() -> str:
    return sys.executable


def check(ports: list[int] | None = None) -> dict[str, Any]:
    """检测防火墙状态与端口放行情况（阻塞调用，需放线程里跑）"""
    ports = ports or [8000, 9000]
    result: dict[str, Any] = {
        "platform": platform.system(),
        "supported": IS_WINDOWS,
        "exe": _exe_path(),
        "ports": {str(p): {"allowed": False, "rule": None} for p in ports},
        "profiles": {},
        "enabled_profiles": [],
        "firewall_on": False,
        "block_rules": [],
        "status": "unsupported",
        "message": "",
    }
    if not IS_WINDOWS:
        result["message"] = "非 Windows 平台，跳过防火墙检查"
        return result

    raw = _run_powershell(_PS_SCRIPT)
    if not raw:
        result["status"] = "unknown"
        result["message"] = "无法读取防火墙配置（PowerShell 调用失败）"
        return result

    try:
        data = json.loads(raw)
        profiles = data.get("profiles") or {}
        rules = data.get("rules") or []
    except Exception as e:
        logger.debug(f"防火墙检测输出解析失败: {e}")
        result["status"] = "unknown"
        result["message"] = "防火墙配置解析失败"
        return result

    result["profiles"] = {k: bool(v) for k, v in profiles.items()}
    enabled_mask = 0
    for bit, name in PROFILE_NAMES.items():
        if result["profiles"].get(name):
            enabled_mask |= bit
            result["enabled_profiles"].append(name)
    result["firewall_on"] = enabled_mask != 0

    exe = result["exe"]

    # 查找 Block 规则（针对本程序）
    block_rules = []
    for r in rules:
        try:
            if int(r.get("action", 1)) != 0:
                continue
            prog = str(r.get("program") or "")
            if prog and _program_matches(prog, exe):
                block_rules.append({"name": str(r.get("name") or ""), "program": prog})
        except Exception:
            continue
    result["block_rules"] = block_rules

    if not result["firewall_on"]:
        # 防火墙全关：不可能被拦
        for p in ports:
            result["ports"][str(p)]["allowed"] = True
        result["status"] = "off"
        result["message"] = "防火墙未启用，不会拦截连接"
        return result

    # 查找覆盖端口的 Allow 规则
    for p in ports:
        best = None
        for r in rules:
            try:
                if int(r.get("action", 1)) != 1:
                    continue
                if int(r.get("profiles", 7)) & enabled_mask == 0:
                    continue
                if not _program_matches(str(r.get("program") or ""), exe):
                    continue
                if not _port_covered(str(r.get("ports") or ""), p):
                    continue
                best = {"name": str(r.get("name") or ""), "program": str(r.get("program") or ""),
                        "ports": str(r.get("ports") or "")}
                break
            except Exception:
                continue
        if best:
            result["ports"][str(p)]["allowed"] = True
            result["ports"][str(p)]["rule"] = best

    missing = [p for p in ports if not result["ports"][str(p)]["allowed"]]

    if block_rules:
        result["status"] = "blocked"
        names = "、".join(x["name"] for x in block_rules[:3])
        result["message"] = f"检测到阻止规则「{names}」，Block 优先于 Allow，需先删除该规则"
    elif missing:
        result["status"] = "warning"
        result["message"] = (
            f"防火墙已开启（{('/'.join(result['enabled_profiles']))}），"
            f"端口 {'/'.join(map(str, missing))} 未找到放行规则，可能被拦截"
        )
    else:
        result["status"] = "ok"
        result["message"] = "防火墙已开启，端口已有放行规则"

    return result


# ---------- 放行（UAC 提权） ----------

SEE_MASK_NOCLOSEPROCESS = 0x00000040
ERROR_CANCELLED = 1223


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", ctypes.c_ulong),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIcon", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def _run_elevated(file: str, params: str, timeout_ms: int = 120000) -> dict[str, Any]:
    """以管理员权限运行命令（触发 UAC），等待结束并返回结果"""
    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = file
    sei.lpParameters = params
    sei.nShow = 0  # SW_HIDE：netsh 无窗口

    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    ok = shell32.ShellExecuteExW(ctypes.byref(sei))
    if not ok:
        err = ctypes.get_last_error()
        cancelled = err == ERROR_CANCELLED
        return {
            "ok": False,
            "cancelled": cancelled,
            "code": err,
            "message": "已取消提权（UAC 被拒绝）" if cancelled else f"提权失败（错误码 {err}）",
        }

    try:
        kernel32.WaitForSingleObject(sei.hProcess, timeout_ms)
        exit_code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(exit_code))
        kernel32.CloseHandle(sei.hProcess)
        code = exit_code.value
        return {
            "ok": code == 0,
            "cancelled": False,
            "code": code,
            "message": "放行成功" if code == 0 else f"netsh 执行失败（退出码 {code}）",
        }
    except Exception as e:
        return {"ok": False, "cancelled": False, "code": -1, "message": f"等待执行失败: {e}"}


def add_allow_rule(ports: list[int] | None = None, exe_path: str | None = None) -> dict[str, Any]:
    """添加入站放行规则（UAC 提权，阻塞调用）"""
    ports = ports or [8000, 9000]
    exe = exe_path or _exe_path()
    if not IS_WINDOWS:
        return {"ok": False, "cancelled": False, "code": -1, "message": "非 Windows 平台"}

    rule_name = f"OCPP 1.6 CSMS ({','.join(map(str, ports))})"
    local_port = ",".join(map(str, ports))
    params = (
        f'advfirewall firewall add rule name="{rule_name}" '
        f"dir=in action=allow protocol=TCP localport={local_port} "
        f'program="{exe}" profile=any enable=yes'
    )
    logger.info(f"请求 UAC 提权添加防火墙规则: {params}")
    return _run_elevated("netsh", params)
