#!/usr/bin/env python3
"""消防风险态势图 · 腾讯文档定时增量采集器（纯标准库，GitHub Actions / 腾讯云 SCF 通用）。

链路：腾讯文档 -> 本采集器 -> REST POST api_inbox -> 数据库触发器自动消费 -> 页面 12 秒轮询可见。
不改业务表、不依赖页面打开；多端并行运行时由 180 秒投递租约 + 四分支幂等保证不重复。

必需环境变量：
  WB_APP_KEY        业务接口 key（calb_live_...）
  WB_ACCESS_KEY     发布访问头（x-wb-webapp-access-key: wbpk_...）
  TDOC_OAUTH_ACCESS_TOKEN   腾讯文档 OAuth access_token（云端运行必需）
可选环境变量：
  WB_API_BASE       默认 https://fire-maint-log-17239.app.workbuddy.host/.cloud/database/rest/v1
  TDOC_API_BASE     默认 https://docs.qq.com
  TDOC_OAUTH_OPEN_ID / TDOC_OAUTH_CLIENT_ID   官方 OpenAPI 三元组鉴权头（Access-Token/Client-Id/Open-Id）
  TDOC_OAUTH_TOKEN_URL / TDOC_OAUTH_CLIENT_ID / TDOC_OAUTH_CLIENT_SECRET  有 refresh_token 时自动续期
  TDOC_REFRESH_TOKEN
  SYNC_LEASE_SEC    多端投递租约秒数，默认 180
  DRY_RUN           =1 时只计算增量不投递

本机调试可用 --transport local-cli 委托本机腾讯文档插件读取（不导出票据）。
"""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))
DEFAULT_WB_API_BASE = "https://fire-maint-log-17239.app.workbuddy.host/.cloud/database/rest/v1"
DEFAULT_TDOC_API_BASE = "https://docs.qq.com"
TDOC_PATHS = {
    "tencent-docs": "/openapi/mcp",
    "sheet-mcp": "/api/v6/sheet/mcp",
}
CORE_DOCS = {
    "KezrzbPRYTcl": "2026年消防维保测试记录",
    "KbYDKSsNlmrl": "建筑消防备品备件台账",
}
EXCLUDED_DOCS = {"KOyDhjtFbOvm"}
SHEET_MAINT = ("KezrzbPRYTcl", "7prkfy", 200, 26)
SHEET_SPARE = ("KbYDKSsNlmrl", "BB08J2", 207, 25)
SHEET_USE = ("KbYDKSsNlmrl", "nag3l4", 204, 25)
DEPT_CODES = {"LOG", "QA", "SUP", "EHS"}
BASELINE_DATASETS = ("api_maint", "api_spare", "api_spare_use")


class SyncError(RuntimeError):
    pass


def log(msg):
    print("[tdoc-sync] " + str(msg), flush=True)


def http_json(url, payload=None, headers=None, timeout=90):
    hdrs = {"Accept": "application/json, text/event-stream"}
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise SyncError("HTTP %s %s: %s" % (exc.code, url, detail))
    except Exception as exc:
        raise SyncError("请求失败 %s: %s" % (url, exc))
    if not raw.strip():
        return {"_status": status}
    try:
        return json.loads(raw)
    except ValueError:
        for line in reversed(raw.splitlines()):
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        raise SyncError("无法解析响应: " + raw[:300])


def unwrap_mcp(resp):
    if isinstance(resp, dict) and resp.get("error"):
        raise SyncError("MCP 错误: %s" % resp["error"])
    result = resp.get("result", {}) if isinstance(resp, dict) else {}
    sc = result.get("structuredContent")
    if sc is not None:
        if isinstance(sc, dict) and sc.get("error"):
            raise SyncError("工具错误: %s" % sc["error"])
        return sc
    content = result.get("content", [])
    if content and content[0].get("type") == "text":
        parsed = json.loads(content[0]["text"])
        if isinstance(parsed, dict) and parsed.get("error"):
            raise SyncError("工具错误: %s" % parsed["error"])
        return parsed
    return result


class TDocClient:
    def __init__(self, transport="http", token="", api_base=DEFAULT_TDOC_API_BASE, local_py=""):
        self.transport = transport
        self.token = token
        self.api_base = api_base.rstrip("/")
        self.local_py = local_py
        self.local_dir = os.path.dirname(local_py) if local_py else ""

    def refresh_token_if_needed(self):
        """若提供 OAuth 刷新凭据，按腾讯文档开放平台 /oauth/v2/token 续期 access_token。"""
        refresh = os.environ.get("TDOC_REFRESH_TOKEN", "").strip()
        cid = os.environ.get("TDOC_OAUTH_CLIENT_ID", "").strip()
        secret = os.environ.get("TDOC_OAUTH_CLIENT_SECRET", "").strip()
        if not (refresh and cid and secret):
            return
        token_url = os.environ.get("TDOC_OAUTH_TOKEN_URL", "").strip() or (
            self.api_base.rstrip("/") + "/oauth/v2/token")
        query = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": cid,
            "client_secret": secret,
        })
        try:
            res = http_json(token_url + "?" + query, timeout=30)
            if res.get("access_token"):
                self.token = str(res["access_token"])
                if res.get("refresh_token"):
                    os.environ["TDOC_REFRESH_TOKEN"] = str(res["refresh_token"])
                if res.get("user_id"):
                    os.environ["TDOC_OAUTH_OPEN_ID"] = str(res["user_id"])
                log("OAuth access_token 已续期")
            else:
                raise SyncError("OAuth 续期响应缺少 access_token: %s" % str(res)[:200])
        except Exception as exc:
            raise SyncError("OAuth 续期失败: %s" % exc)

    def _rest_headers(self):
        return {
            "Access-Token": self.token,
            "Client-Id": os.environ.get("TDOC_OAUTH_CLIENT_ID", "").strip(),
            "Open-Id": os.environ.get("TDOC_OAUTH_OPEN_ID", "").strip(),
        }

    def _call_rest(self, service, tool, arguments):
        """腾讯文档官方 OpenAPI（REST）实现，使用三元组鉴权头。"""
        base = self.api_base.rstrip("/")
        hdrs = self._rest_headers()
        fid = str(arguments.get("file_id", ""))
        if tool == "manage.folder_list":
            res = http_json(base + "/openapi/drive/v2/folders", headers=hdrs)
            if res.get("ret") not in (0, None):
                raise SyncError("folder_list 失败: %s" % str(res)[:200])
            items = []
            for it in (res.get("data") or {}).get("list", []):
                items.append({
                    "id": str(it.get("ID", "")).split("$")[-1],
                    "modify_time": int(float(it.get("lastModifyTime") or 0) * 1000),
                })
            return {"list": items}
        if tool == "manage.query_file_info":
            res = http_json(base + "/openapi/drive/v2/files/" + fid + "/metadata", headers=hdrs)
            if res.get("ret") not in (0, None):
                raise SyncError("query_file_info 失败: %s" % str(res)[:200])
            d = res.get("data") or {}
            return {
                "last_modify_time": int(float(d.get("lastModifyTime") or 0) * 1000),
                "last_modify_name": d.get("lastModifyName", ""),
                "title": d.get("title", ""),
            }
        if tool == "sheet.get_sheet_info":
            res = http_json(base + "/openapi/spreadsheet/v3/files/" + fid + "?concise=1", headers=hdrs)
            return {"sheets": [
                {"sheet_id": p.get("sheetId"), "sheet_name": p.get("title"),
                 "row_count": p.get("rowCount", 0), "col_count": p.get("columnCount", 0)}
                for p in res.get("properties", [])
            ]}
        if tool == "get_cell_data":
            sid = str(arguments.get("sheet_id", ""))
            sr = int(arguments.get("start_row", 0))
            sc = int(arguments.get("start_col", 0))
            er = int(arguments.get("end_row", 0))
            ec = int(arguments.get("end_col", 0))
            def col_letter(n):
                s = ""
                while True:
                    s = chr(65 + n % 26) + s
                    n = n // 26 - 1
                    if n < 0:
                        break
                return s
            rng = "%s%d:%s%d" % (col_letter(sc), sr + 1, col_letter(ec), er + 1)
            url = "%s/openapi/spreadsheet/v3/files/%s/%s/%s" % (base, fid, sid, rng)
            res = http_json(url, headers=hdrs)
            if res.get("ret") not in (0, None) or res.get("code") not in (0, None):
                raise SyncError("get_cell_data 失败: %s" % str(res)[:200])
            gd = res.get("gridData") or (res.get("data") or {}).get("gridData") or {}
            rows = []
            for row in gd.get("rows", []):
                vals = []
                for v in row.get("values", []):
                    cv = v.get("cellValue") or {}
                    if "text" in cv:
                        vals.append(cv.get("text") or "")
                    elif "number" in cv:
                        num = cv["number"]
                        vals.append(str(int(num)) if isinstance(num, float) and num.is_integer() else str(num))
                    else:
                        vals.append("")
                rows.append(vals)
            buf = io.StringIO()
            csv.writer(buf, lineterminator="\n").writerows(rows)
            return {"csv_data": buf.getvalue()}
        raise SyncError("REST 不支持的工具: %s.%s" % (service, tool))

    def call(self, service, tool, arguments):
        if self.transport == "http":
            return self._call_rest(service, tool, arguments)
        if self.transport == "local-cli":
            if not (self.local_py and os.path.isfile(self.local_py)):
                raise SyncError("local-cli 模式缺少 tencentdocs.py")
            cmd = [sys.executable, self.local_py, "tdoc_call", service, tool,
                   json.dumps(arguments, ensure_ascii=False)]
            proc = subprocess.run(cmd, cwd=self.local_dir, capture_output=True, text=True, timeout=180)
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            if proc.returncode != 0 or not lines:
                raise SyncError("本地票据调用失败: %s" % (proc.stderr.strip() or proc.stdout.strip())[:300])
            return unwrap_mcp(json.loads(lines[-1]))
        if not self.token:
            raise SyncError("缺少 TDOC_OAUTH_ACCESS_TOKEN，云端运行必须配置腾讯文档长期票据")
        url = self.api_base + TDOC_PATHS[service]
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": tool, "arguments": arguments}}
        headers = {"Authorization": "Bearer " + self.token}
        cid = os.environ.get("TDOC_OAUTH_CLIENT_ID", "").strip()
        oid = os.environ.get("TDOC_OAUTH_OPEN_ID", "").strip()
        if cid and oid:
            headers.update({"Access-Token": self.token, "Client-Id": cid, "Open-Id": oid})
        resp = http_json(url, payload=payload, headers=headers)
        return unwrap_mcp(resp)


class CloudClient:
    def __init__(self, base, access_key):
        self.base = base.rstrip("/")
        self.headers = {"x-wb-webapp-access-key": access_key}

    def get(self, table, query=""):
        url = self.base + "/" + table + ("?" + query if query else "")
        return http_json(url, headers=self.headers)

    def post_inbox(self, body):
        return http_json(self.base + "/api_inbox", payload=body, headers=self.headers)


def norm(v):
    return re.sub(r"\s+", " ", str(v if v is not None else "").strip())


def ms_to_dt(ms):
    return datetime.fromtimestamp(int(ms) / 1000, tz=CST)


def parse_iso(s):
    """兼容 Python 3.10：fromisoformat 只接受 3 位或 6 位小数秒，云端时间戳可能为 1~6 位。"""
    text = str(s).strip().replace("Z", "+00:00")
    m = re.match(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?((?:[+-]\d{2}:\d{2})?)$", text)
    if m:
        head, frac, tz = m.group(1), m.group(2) or "", m.group(3) or ""
        text = head + ("." + (frac + "000000")[:6] if frac else "") + tz
    return datetime.fromisoformat(text)


def read_csv(client, doc_id, sheet_id, end_row, end_col):
    data = client.call("sheet-mcp", "get_cell_data", {
        "file_id": doc_id, "sheet_id": sheet_id,
        "start_row": 0, "start_col": 0, "end_row": end_row, "end_col": end_col,
        "return_csv": True,
    })
    csv_text = data.get("csv_data") or ""
    if not csv_text.strip():
        raise SyncError("读取表格为空: %s/%s" % (doc_id, sheet_id))
    # 腾讯文档单元格内可能含裸 \r，统一换行后再交给 csv，避免解析中断（norm 会把空白归一）
    clean = csv_text.replace("\r\n", "\n").replace("\r", "\n")
    return list(csv.reader(io.StringIO(clean, newline="")))


def cell(row, idx):
    return norm(row[idx]) if idx < len(row) else ""


def get_baseline(cloud):
    meta = cloud.get("api_meta", "select=dataset,updated_at")
    times = [parse_iso(r["updated_at"]) for r in meta
             if r.get("dataset") in BASELINE_DATASETS and r.get("updated_at")]
    if not times:
        raise SyncError("无法从 api_meta 取得同步基线")
    return max(times)


def check_changes(client, baseline):
    folder = client.call("tencent-docs", "manage.folder_list", {})
    by_id = {item.get("id"): item for item in folder.get("list", [])}
    docs = []
    for fid, title in CORE_DOCS.items():
        info = client.call("tencent-docs", "manage.query_file_info", {"file_id": fid})
        last_ms = int(info["last_modify_time"])
        folder_ms = int(by_id.get(fid, {}).get("modify_time", last_ms))
        changed = max(last_ms, folder_ms) > baseline.timestamp() * 1000 + 1500
        docs.append({
            "file_id": fid, "title": title,
            "last_modify_time": ms_to_dt(last_ms).isoformat(timespec="seconds"),
            "folder_modify_time": ms_to_dt(folder_ms).isoformat(timespec="seconds"),
            "changed": changed,
            "last_modify_name": info.get("last_modify_name", ""),
        })
    changed_ids = [d["file_id"] for d in docs if d["changed"]]
    log("变更门控: baseline=%s changed=%s" % (baseline.isoformat(), changed_ids or "无"))
    return docs, changed_ids


def parse_spares(rows):
    out = {}
    for idx, row in enumerate(rows):
        if idx < 2:
            continue
        seq = cell(row, 0)
        if not re.fullmatch(r"\d+", seq):
            continue
        out[seq] = {
            "seq": seq,
            "name": cell(row, 2),
            "model": cell(row, 3),
            "cur_qty": cell(row, 8),
        }
    return out


def parse_uses(rows):
    out = []
    for idx, row in enumerate(rows):
        if idx < 2:
            continue
        item = cell(row, 0)
        if not item:
            continue
        qty = cell(row, 2)
        use_date = cell(row, 3)
        if not (qty and use_date):
            continue
        out.append({
            "item": item,
            "model": cell(row, 1),
            "qty": qty,
            "use_date": use_date,
            "place": cell(row, 4) or "/",
            "fault": cell(row, 5) or "/",
            "note": cell(row, 6),
        })
    return out


def parse_tests(rows):
    out = {}
    for idx, row in enumerate(rows):
        if idx < 2:
            continue
        test_date = cell(row, 0)
        project = cell(row, 1)
        if not (test_date and project):
            continue
        out[idx] = {
            "row_idx": idx,
            "test_date": test_date,
            "project": project,
            "scene": cell(row, 2),
            "result": cell(row, 4),
            "plan": cell(row, 5) or "NA",
            "checker": cell(row, 6),
        }
    return out


def use_signature(rec):
    return tuple(norm(rec.get(k) or "") for k in ("item", "model", "qty", "use_date", "place", "fault", "note"))


def test_signature(rec):
    return tuple(norm(rec.get(k) or "") for k in ("test_date", "project", "scene", "result", "plan", "checker"))


def is_open_test(rec):
    text = " ".join(str(rec.get(k) or "") for k in ("result", "plan", "scene"))
    closed = ("已恢复" in text or "已更换" in text or "已修复" in text or "故障恢复" in text
              or "已解决" in text or "已完成" in text)
    open_hint = ("待检查" in text or "待更换" in text or "待处理" in text or "未恢复" in text
                 or "未完成" in text or "跟进" in text)
    if open_hint:
        return True
    if closed:
        return False
    return norm(rec.get("plan")) not in ("", "NA", "/")


def extract_codes(text, known_codes):
    found = []
    for code in known_codes:
        pattern = r"(?<![A-Z0-9])" + re.escape(code) + r"(?![A-Z0-9])"
        if re.search(pattern, text, flags=re.IGNORECASE):
            if code not in found:
                found.append(code)
    return found


def build_payload(client, cloud, changed_docs, force=False):
    buildings = cloud.get("api_building", "select=code,ring")
    known_codes = sorted({r["code"] for r in buildings if r.get("code")} | DEPT_CODES,
                         key=len, reverse=True)
    ring_map = {r["code"]: (r.get("ring") or "A") for r in buildings if r.get("code")}

    cloud_tests = cloud.get("tdoc_tests", "select=test_id,month,sheet_id,row_idx,test_date,project,scene,result,plan,checker,codes,is_open")
    cloud_maints = cloud.get("api_maint", "select=test_id,month,test_date,project,scene,result,plan,checker,codes,ring,is_open,is_done")
    cloud_spares = cloud.get("api_spare", "select=seq,name,model,std_qty,cur_qty,gap")
    cloud_uses = cloud.get("api_spare_use", "select=use_key,item,model,qty,use_date,place,fault,note")

    payload = {"batch_key": datetime.now(CST).strftime("%Y%m%d-%H%M%S") + "-%d" % (time.time() % 1000),
               "tdoc_tests": [], "maints": [], "spares": [], "spare_uses": []}

    # 备件库存：按 seq 比对 cur_qty，"/" 或空白不算缺口（由触发器计算 gap）
    if force or "KbYDKSsNlmrl" in changed_docs:
        doc_spares = parse_spares(read_csv(client, *SHEET_SPARE))
        cloud_spare_map = {str(r["seq"]): r for r in cloud_spares if r.get("seq") is not None}
        for seq, rec in doc_spares.items():
            old = cloud_spare_map.get(seq)
            if old is None or norm(old.get("cur_qty")) != rec["cur_qty"]:
                payload["spares"].append(rec)

        doc_uses = parse_uses(read_csv(client, *SHEET_USE))
        cloud_use_sigs = {use_signature(r) for r in cloud_uses}
        existing_keys = {str(r.get("use_key") or "") for r in cloud_uses}
        seen = set()
        for rec in doc_uses:
            sig = use_signature(rec)
            if sig in cloud_use_sigs or sig in seen:
                continue
            seen.add(sig)
            digest = hashlib.md5("|".join(sig).encode("utf-8")).hexdigest()[:12] + "_1"
            while digest in existing_keys:
                digest = hashlib.md5((digest + "|" + "|".join(sig)).encode("utf-8")).hexdigest()[:12] + "_1"
            existing_keys.add(digest)
            payload["spare_uses"].append(dict(rec, use_key=digest))

    # 维保测试记录：按 row_idx 与内容签名双重比对，兼容文档重排
    if force or "KezrzbPRYTcl" in changed_docs:
        doc_tests = parse_tests(read_csv(client, *SHEET_MAINT))
        # 必须按 (sheet_id, row_idx) 匹配：不同月份工作表的同一行号不是同一条记录，
        # 否则新增行会误复用旧月份 id 并覆盖原记录（如 12月 row23 覆盖 11月 T115）。
        by_row = {(str(r.get("sheet_id") or ""), r.get("row_idx")): r
                  for r in cloud_tests if r.get("row_idx") is not None}
        cloud_sigs = {test_signature(r) for r in cloud_tests}
        max_tid = max([int(m.group(1)) for r in cloud_tests
                       for m in [re.fullmatch(r"T(\d+)", str(r.get("test_id") or ""))] if m] or [0])
        for idx, rec in sorted(doc_tests.items()):
            sig = test_signature(rec)
            if sig in cloud_sigs:
                continue
            old = by_row.get((SHEET_MAINT[1], idx))
            if old and test_signature(old) == sig:
                continue
            tid = str(old.get("test_id") or "") if old else ""
            if not tid:
                max_tid += 1
                tid = "T%d" % max_tid
            codes = extract_codes(rec["project"] + " " + rec["scene"], known_codes)
            is_open = is_open_test(rec)
            ring = ring_map.get(codes[0], "A") if codes else "A"
            payload["tdoc_tests"].append({
                "test_id": tid, "month": "12月", "sheet_id": SHEET_MAINT[1],
                "row_idx": idx, "test_date": rec["test_date"], "project": rec["project"],
                "scene": rec["scene"], "result": rec["result"], "plan": rec["plan"],
                "checker": rec["checker"], "codes": json.dumps(codes, ensure_ascii=False),
                "is_open": is_open, "doc_result": rec["result"],
            })
            payload["maints"].append({
                "test_id": tid, "month": "12月", "test_date": rec["test_date"],
                "project": rec["project"], "scene": rec["scene"], "result": rec["result"],
                "plan": rec["plan"], "checker": rec["checker"], "codes": "、".join(codes),
                "ring": ring, "is_open": is_open, "is_done": not is_open,
            })
    return payload


def has_recent_delivery(cloud, lease_sec, baseline, max_doc_ms):
    """双端并发租约：先看 api_inbox 留痕，再看同步基线是否已推进（API 只读受 RLS 限制时兜底）。"""
    try:
        rows = cloud.get("api_inbox", "select=id,action,status,created_at&order=id.desc&limit=10")
        if isinstance(rows, list):
            now = datetime.now(timezone.utc)
            for r in rows:
                if r.get("action") != "tdoc_incremental_sync" or r.get("status") != "applied":
                    continue
                ts = r.get("created_at")
                if not ts:
                    continue
                try:
                    dt = parse_iso(ts)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if (now - dt).total_seconds() <= lease_sec:
                        return "inbox:%s" % r["id"]
                except Exception:
                    pass
    except Exception:
        pass
    if baseline.timestamp() * 1000 + 1500 >= max_doc_ms:
        return "baseline:%s" % baseline.isoformat()
    return ""


def run(args=None):
    ap = argparse.ArgumentParser(description="腾讯文档 -> api_inbox 定时增量采集器")
    ap.add_argument("--transport", choices=("http", "local-cli"), default="http")
    ap.add_argument("--local-py", default="")
    ap.add_argument("--dry-run", action="store_true", default=os.environ.get("DRY_RUN") == "1")
    ap.add_argument("--force", action="store_true", help="跳过变更门控，强制计算全量差异")
    args = ap.parse_args(args)

    wb_base = os.environ.get("WB_API_BASE", DEFAULT_WB_API_BASE)
    wb_key = os.environ.get("WB_ACCESS_KEY", "").strip()
    app_key = os.environ.get("WB_APP_KEY", "").strip()
    if not wb_key or not app_key:
        raise SyncError("缺少 WB_ACCESS_KEY 或 WB_APP_KEY")

    cloud = CloudClient(wb_base, wb_key)
    client = TDocClient(
        transport=args.transport,
        token=os.environ.get("TDOC_OAUTH_ACCESS_TOKEN", "").strip(),
        api_base=os.environ.get("TDOC_API_BASE", DEFAULT_TDOC_API_BASE),
        local_py=args.local_py,
    )
    client.refresh_token_if_needed()

    baseline = get_baseline(cloud)
    docs, changed = check_changes(client, baseline)
    result = {"baseline": baseline.isoformat(), "docs": docs, "changed_docs": changed,
              "action": "STOP_NO_WRITE", "post": None}
    if not changed and not args.force:
        return result

    payload = build_payload(client, cloud, changed, force=args.force)
    counts = {k: len(v) for k, v in payload.items() if isinstance(v, list)}
    result["diff_counts"] = counts
    if not any(counts[k] for k in ("tdoc_tests", "maints", "spares", "spare_uses")):
        result["note"] = "文档已修改但内容无实质差异，幂等跳过"
        return result
    if args.dry_run:
        result["action"] = "DRY_RUN"
        return result

    lease_sec = int(os.environ.get("SYNC_LEASE_SEC", "180"))
    max_doc_ms = max(int(parse_iso(d["last_modify_time"]).timestamp() * 1000) for d in docs)
    lease = has_recent_delivery(cloud, lease_sec, baseline, max_doc_ms)
    if lease and not args.force:
        result["action"] = "SKIP_RECENT_DELIVERY"
        result["lease"] = lease
        return result

    body = {"app_key": app_key, "action": "tdoc_incremental_sync",
            "payload": json.dumps(payload, ensure_ascii=False)}
    res = cloud.post_inbox(body)
    inbox_id = res.get("id") if isinstance(res, dict) else None
    status = "POST_ACCEPTED"
    detail = ""
    try:
        inbox = cloud.get("api_inbox", "select=id,status,result&order=id.desc&limit=1")
        if isinstance(inbox, list) and inbox:
            latest = inbox[0]
            if not inbox_id or int(latest.get("id", 0)) == int(inbox_id):
                status = str(latest.get("status") or status).upper()
                detail = str(latest.get("result") or "")
    except Exception:
        pass
    if status == "POST_ACCEPTED" or status in ("FAILED", "REJECTED"):
        new_baseline = get_baseline(cloud)
        if new_baseline > baseline:
            status = "APPLIED"
            detail = "由 api_meta 基线推进确认触发器已消费"
        elif status in ("FAILED", "REJECTED"):
            raise SyncError("触发器处理失败: %s" % detail)
    result["post"] = {"inbox_id": inbox_id, "status": status, "result": detail}
    if status != "APPLIED":
        raise SyncError("投递状态未确认: %s" % json.dumps(result["post"], ensure_ascii=False))
    result["action"] = "APPLIED"
    return result


def main():
    try:
        res = run()
        log(json.dumps(res, ensure_ascii=False))
        return 0
    except Exception as exc:
        log("ERROR: " + str(exc))
        print(json.dumps({"error": str(exc), "action": "STOP_ON_ERROR"}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
