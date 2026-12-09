"""标准测试流程：导入用例 -> 执行 -> 导出结果与 trace。

用法：
    python tools/run_suite.py                       # 跑库里全部用例
    python tools/run_suite.py --xlsx 资料/xxx.xlsx  # 先导入该文件再跑
    python tools/run_suite.py --cases SCP-01,SCP-02 # 只跑指定用例
    python tools/run_suite.py --cp 629745028883 --timeout 60

产物（默认 资料/测试结果/<xlsx名或 all>_<时间>/）：
    汇总.xlsx     —— 结果汇总 + 报文明细两个 sheet
    trace/        —— 每条未通过用例的执行 trace（事件 + 报文）
    manifest.json —— 本次执行的原始结果
"""

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from mcp import ClientSession                                    # noqa: E402
from mcp.client.streamable_http import streamable_http_client    # noqa: E402

from services.xlsx_writer import build_xlsx                      # noqa: E402

TYPE_CN = {2: "CALL", 3: "CALLRESULT", 4: "CALLERROR", 0: "其他"}
POLL_SECONDS = 3


def payload(result):
    sc = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if sc:
        return sc
    for c in result.content:
        text = getattr(c, "text", None)
        if text:
            try:
                return json.loads(text)
            except Exception:
                return {"text": text}
    return {}


def import_cases(base: str, path: str, ca: str | None = None) -> None:
    with open(path, "rb") as f:
        data = f.read()
    r = httpx.post(f"{base}/api/test/cases/import",
                   params={"filename": os.path.basename(path)}, content=data, timeout=180,
                   verify=ca or True)
    r.raise_for_status()
    print(f"[导入] {os.path.basename(path)} -> {r.json()}")


async def run_cases(base: str, cp: str, only: list[str], timeout_s: float, cap_s: float,
                    ca: str | None = None) -> list[dict]:
    out: list[dict] = []
    # 管理界面开了 HTTPS 时，MCP 传输也要信任那张证书
    http_client = httpx.AsyncClient(verify=ca or True) if ca else None
    async with streamable_http_client(f"{base}/mcp/", http_client=http_client) as streams:
        async with ClientSession(streams[0], streams[1]) as s:
            await s.initialize()
            cases = payload(await s.call_tool("list_cases", {}))["cases"]
            ids = [c["case_id"] for c in cases if not only or c["case_id"] in only]
            total = len(ids)
            print(f"[执行] 用例 {total} 条，充电桩 {cp}")
            for i, cid in enumerate(ids, 1):
                t0, res = time.time(), {}
                for _ in range(3):                       # 单飞冲突时稍等重试
                    res = payload(await s.call_tool(
                        "run_case", {"case_id": cid, "charge_box_id": cp, "timeout_s": timeout_s}))
                    if not (res.get("error") and "进行中" in str(res.get("error"))):
                        break
                    await asyncio.sleep(6)
                deadline = time.time() + cap_s
                while res.get("status") == "running" and res.get("run_id") and time.time() < deadline:
                    await asyncio.sleep(POLL_SECONDS)
                    res = payload(await s.call_tool("get_run", {"run_id": res["run_id"]}))
                rec = {"case_id": cid, "status": res.get("status"), "run_id": res.get("run_id"),
                       "note": res.get("note"), "error": res.get("error"),
                       "failures": res.get("failures"), "elapsed": round(time.time() - t0, 1)}
                out.append(rec)
                print(f"  [{i}/{total}] {cid} {rec['status']} {rec['elapsed']}s")
    if http_client is not None:
        await http_client.aclose()
    return out


def export(base: str, results: list[dict], out_dir: str, ca: str | None = None) -> None:
    os.makedirs(out_dir, exist_ok=True)
    summary = [["编号", "用例名称", "状态", "耗时(s)", "判定来源", "备注"]]
    msgs = [["编号", "序号", "时间", "方向", "类型", "动作", "报文原文"]]
    with httpx.Client(timeout=60, verify=ca or True) as h:
        for r in results:
            if not r.get("run_id"):
                summary.append([r["case_id"], "", r.get("status") or "未执行", r["elapsed"], "",
                                r.get("error") or ""])
                continue
            d = h.get(f"{base}/api/test/runs/{r['run_id']}").json()
            summary.append([r["case_id"], d.get("case_name", ""), d.get("status", ""),
                            r["elapsed"], d.get("verdict_source", ""), (d.get("note") or "")[:300]])
            m = h.get(f"{base}/api/test/runs/{r['run_id']}/messages",
                      params={"page": 1, "page_size": 500}).json()
            for x in m.get("messages", []):
                msgs.append([r["case_id"], x.get("seq"),
                             (x.get("ts_iso") or "")[:19].replace("T", " "),
                             "平台→桩" if x.get("direction") == "OUT" else "桩→平台",
                             TYPE_CN.get(x.get("msg_type"), x.get("msg_type")),
                             x.get("action", ""), x.get("raw", "")])

    path = os.path.join(out_dir, "汇总.xlsx")
    open(path, "wb").write(build_xlsx([
        {"name": "结果汇总", "rows": summary, "widths": [10, 34, 10, 9, 12, 90]},
        {"name": "报文明细", "rows": msgs, "widths": [10, 6, 20, 10, 11, 22, 100]},
    ]))

    bad = [r for r in results if r.get("status") != "passed" and r.get("run_id")]
    if bad:
        tdir = os.path.join(out_dir, "trace")
        os.makedirs(tdir, exist_ok=True)
        with httpx.Client(timeout=60, verify=ca or True) as h:
            for r in bad:
                data = h.get(f"{base}/api/test/runs/{r['run_id']}/trace",
                             params={"format": "xlsx"}).content
                open(os.path.join(tdir, f"{r['case_id']}_{r['status']}.xlsx"), "wb").write(data)

    open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8").write(
        json.dumps(results, ensure_ascii=False, indent=2))
    print(f"[导出] {out_dir}（汇总.xlsx、trace/{len(bad)} 份、manifest.json）")


async def main_async(args) -> int:
    if args.xlsx:
        import_cases(args.base, args.xlsx, args.ca)
    only = [c.strip() for c in (args.cases or "").split(",") if c.strip()]
    results = await run_cases(args.base, args.cp, only, args.timeout, args.cap, args.ca)

    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    tag = os.path.splitext(os.path.basename(args.xlsx))[0] if args.xlsx else "all"
    out_dir = args.out or os.path.join(ROOT, "资料", "测试结果", f"{tag}_{stamp}")
    export(args.base, results, out_dir, args.ca)

    passed = sum(1 for r in results if r.get("status") == "passed")
    print(f"\n[完成] 共 {len(results)} 条：通过 {passed}，"
          f"失败 {sum(1 for r in results if r.get('status') == 'failed')}，"
          f"跳过 {sum(1 for r in results if r.get('status') == 'skipped')}，"
          f"异常 {sum(1 for r in results if r.get('status') == 'abnormal')}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="标准测试流程：导入 → 执行 → 导出")
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--cp", default="629745028883", help="充电桩 ID")
    ap.add_argument("--xlsx", help="用例文件；给了就先导入")
    ap.add_argument("--cases", help="只跑这些编号，逗号分隔")
    ap.add_argument("--timeout", type=float, default=40, help="单条同步等待上限（秒）")
    ap.add_argument("--cap", type=float, default=300, help="单条总时长上限（秒）")
    ap.add_argument("--out", help="导出目录")
    ap.add_argument("--ca", default=os.environ.get("OCPP_CA_FILE") or None,
                    help="管理界面是自签 HTTPS 时，指定要信任的证书路径")
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
