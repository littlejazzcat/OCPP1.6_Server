"""FastAPI 应用实例"""

import asyncio
import json
import time
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path

app = FastAPI(title="OCPP CSMS (1.6 / 2.0.1)", version="0.1.0")
logger = logging.getLogger("web")


# ==================== 统一异常出口 ====================
# 这些是“对端行为导致的失败”，不是服务端 bug：返回结构化 JSON，不要 500 堆栈。

@app.exception_handler(json.JSONDecodeError)
async def _bad_json(request: Request, exc: json.JSONDecodeError):
    return JSONResponse({"detail": f"请求体不是合法 JSON：{exc.msg}（位置 {exc.pos}）"},
                        status_code=400)


@app.exception_handler(asyncio.TimeoutError)
async def _peer_timeout(request: Request, exc):
    return JSONResponse({"detail": f"等待充电桩应答超时：{exc}"}, status_code=504)


def _register_ocpp_error_handler():
    """桩回的 CALLERROR / 应答不符合 schema —— 映射成 502 + 错误码"""
    from ocpp.exceptions import OCPPError

    @app.exception_handler(OCPPError)
    async def _ocpp_error(request: Request, exc: OCPPError):
        code = getattr(exc, "code", "") or type(exc).__name__
        logger.warning(f"{request.method} {request.url.path} 对端错误 {code}: {exc}")
        return JSONResponse({"detail": str(exc), "code": code}, status_code=502)


_register_ocpp_error_handler()


@app.middleware("http")
async def log_request_time(request: Request, call_next):
    start = time.time()
    response = await call_next(request)
    duration = (time.time() - start) * 1000
    # 只记录非 SSE 请求（SSE 请求不会结束）
    if request.url.path.startswith("/sse/"):
        logger.debug(f"{request.method} {request.url.path} [SSE]")
    else:
        logger.info(f"{request.method} {request.url.path} → {response.status_code} ({duration:.0f}ms)")
    return response


@app.middleware("http")
async def no_cache_html(request: Request, call_next):
    """防止浏览器缓存页面，确保切页总是重新请求"""
    response = await call_next(request)
    content_type = response.headers.get("content-type", "")
    if "text/html" in content_type:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.middleware("http")
async def mcp_access_guard(request: Request, call_next):
    """只拦 /mcp：默认仅本机可访问，远程按 OCPP_MCP_ACCESS 决定放行还是要求 token。
    页面与其它 API 不受影响。"""
    from .access import mcp_access_problem
    problem = mcp_access_problem(
        request.url.path,
        request.client.host if request.client else None,
        request.headers.get("authorization"))
    if problem == "unauthorized":
        return JSONResponse({"detail": "MCP 需要 Authorization: Bearer <token>"},
                            status_code=401, headers={"WWW-Authenticate": "Bearer"})
    if problem == "forbidden":
        return JSONResponse({"detail": "MCP 仅允许本机访问（OCPP_MCP_ACCESS=token/open 可放开）"},
                            status_code=403)
    return await call_next(request)


# 静态文件
static_dir = Path(__file__).parent.parent / "static"
static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
