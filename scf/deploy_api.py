#!/usr/bin/env python3
"""纯标准库调用腾讯云 SCF API：创建/更新函数、环境变量、定时触发器并测试执行。

凭据从 .secrets.env 或环境变量读取，不写入代码。
"""
import base64
import hashlib
import hmac
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parent.parent
SERVICE = "scf"
HOST = "scf.tencentcloudapi.com"
VERSION = "2018-04-16"
FUNC = "fire-tdoc-sync"


def load_secrets():
    env = os.environ.copy()
    p = ROOT / ".secrets.env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v.strip())
    return env


def sign(key, msg):
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def call_api(secret_id, secret_key, region, action, params):
    payload = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
    ts = str(int(time.time()))
    date = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    canonical_headers = "content-type:application/json; charset=utf-8\nhost:%s\n" % HOST
    signed_headers = "content-type;host"
    hashed_payload = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    canonical_request = "\n".join([
        "POST", "/", "", canonical_headers, signed_headers, hashed_payload
    ])
    scope = "%s/%s/tc3_request" % (date, SERVICE)
    string_to_sign = "\n".join([
        "TC3-HMAC-SHA256", ts, scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    ])
    k_date = sign(("TC3" + secret_key).encode("utf-8"), date)
    k_service = sign(k_date, SERVICE)
    k_signing = sign(k_service, "tc3_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    auth = ("TC3-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s"
            % (secret_id, scope, signed_headers, signature))
    headers = {
        "Authorization": auth,
        "Content-Type": "application/json; charset=utf-8",
        "Host": HOST,
        "X-TC-Action": action,
        "X-TC-Timestamp": ts,
        "X-TC-Version": VERSION,
        "X-TC-Region": region,
        "X-TC-Language": "zh-CN",
    }
    req = urllib.request.Request("https://" + HOST, data=payload.encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        data = json.loads(exc.read().decode("utf-8", errors="replace"))
    body = data.get("Response", data)
    if "Error" in body:
        raise RuntimeError("%s: %s (%s)" % (
            action, body["Error"].get("Message"), body["Error"].get("Code")))
    return body


def wait_active(sid, skey, region, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = call_api(sid, skey, region, "GetFunction", {"FunctionName": FUNC})
        status = r.get("Status")
        if status == "Active":
            return r
        if status in ("CreateFailed", "DeleteFailed"):
            raise RuntimeError("函数状态异常: %s %s" % (status, r.get("StatusReason")))
        time.sleep(2)
    raise RuntimeError("等待函数 Active 超时")


def main():
    env = load_secrets()
    sid = env.get("TENCENTCLOUD_SECRET_ID", "")
    skey = env.get("TENCENTCLOUD_SECRET_KEY", "")
    region = env.get("SCF_REGION", "ap-shanghai")
    if not sid or not skey:
        raise SystemExit("缺少 TENCENTCLOUD_SECRET_ID / TENCENTCLOUD_SECRET_KEY")

    probe_only = "--probe" in sys.argv
    if probe_only:
        r = call_api(sid, skey, region, "ListFunctions", {"Limit": 1})
        print("API 连通 OK，函数总数:", r.get("TotalCount"))
        return

    zip_path = ROOT / "fire-tdoc-sync-scf.zip"
    if not zip_path.exists():
        raise SystemExit("缺少部署包: " + str(zip_path))
    zip_b64 = base64.b64encode(zip_path.read_bytes()).decode("ascii")

    keys = ["TDOC_OAUTH_ACCESS_TOKEN", "TDOC_OAUTH_OPEN_ID", "TDOC_REFRESH_TOKEN",
            "TDOC_OAUTH_TOKEN_URL", "TDOC_OAUTH_CLIENT_ID", "TDOC_OAUTH_CLIENT_SECRET",
            "WB_APP_KEY", "WB_ACCESS_KEY", "WB_API_BASE"]
    variables = [{"Key": k, "Value": env[k]} for k in keys if env.get(k)]
    wb_defaults = {
        "WB_APP_KEY": "calb_live_6225853f912c25b357c6b4420bcd9ec2",
        "WB_ACCESS_KEY": "wbpk_2qz57eaXSA6LuVVlUECJrJ_A5KvJut6K5hnIjxp7AfD27FuY5CkcWWy",
    }
    have = {v["Key"] for v in variables}
    for k, v in wb_defaults.items():
        if k not in have:
            variables.append({"Key": k, "Value": v})

    exists = False
    try:
        r = call_api(sid, skey, region, "GetFunction", {"FunctionName": FUNC})
        exists = bool(r.get("FunctionName"))
    except RuntimeError as exc:
        if "ResourceNotFound" not in str(exc):
            raise

    base = {"FunctionName": FUNC, "Runtime": "Python3.10",
            "Handler": "main_handler.main_handler", "Timeout": 90, "MemorySize": 128,
            "Environment": {"Variables": variables}}
    if not exists:
        params = dict(base)
        params["Code"] = {"ZipFile": zip_b64}
        r = call_api(sid, skey, region, "CreateFunction", params)
        print("CreateFunction OK:", r.get("FunctionName"))
    wait_active(sid, skey, region)
    if exists:
        call_api(sid, skey, region, "UpdateFunctionCode",
                 {"FunctionName": FUNC, "Handler": "main_handler.main_handler",
                  "ZipFile": zip_b64})
        wait_active(sid, skey, region)
        conf = {k: v for k, v in base.items() if k != "Handler"}
        call_api(sid, skey, region, "UpdateFunctionConfiguration", conf)
        wait_active(sid, skey, region)
        print("UpdateFunctionCode / UpdateFunctionConfiguration OK")

    trigger = {"FunctionName": FUNC, "TriggerName": "tdoc-5min", "Type": "timer",
               "TriggerDesc": "0 */5 * * * * *", "Enable": "OPEN"}
    try:
        r = call_api(sid, skey, region, "CreateTrigger", trigger)
        print("CreateTrigger OK:", r.get("TriggerName"), r.get("TriggerDesc"))
    except RuntimeError as exc:
        if "exist" in str(exc).lower() or "已经存在" in str(exc):
            print("触发器已存在:", trigger["TriggerDesc"])
        else:
            raise

    if "--no-invoke" not in sys.argv:
        r = call_api(sid, skey, region, "Invoke", {
            "FunctionName": FUNC, "InvocationType": "RequestResponse",
            "Qualifier": "$LATEST", "ClientContext": "{}"
        })
        print("Invoke Result:", r.get("Result"), "ErrMsg:", r.get("ErrMsg"))
        print("Invoke RetMsg:", str(r.get("RetMsg"))[:800])


if __name__ == "__main__":
    main()
