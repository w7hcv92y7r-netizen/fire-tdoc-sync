#!/usr/bin/env python3
"""把 .secrets.env 中的 TDOC_* 凭据写入 GitHub Actions Secrets 并触发一次同步。"""
import base64
import json
import pathlib
import urllib.error
import urllib.request
from nacl.public import PublicKey, SealedBox

ROOT = pathlib.Path(__file__).resolve().parent
REPO = "w7hcv92y7r-netizen/fire-tdoc-sync"
API = "https://api.github.com"


def load_env():
    env = {}
    for line in (ROOT / ".secrets.env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def api(method, path, token, body=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8")
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        raise RuntimeError("HTTP %s %s: %s" % (e.code, path, raw[:300]))


def main():
    env = load_env()
    token = env["GITHUB_TOKEN"]
    st, pk = api("GET", "/repos/%s/actions/secrets/public-key" % REPO, token)
    public_key = PublicKey(base64.b64decode(pk["key"]))
    key_id = pk["key_id"]
    names = ["TDOC_OAUTH_ACCESS_TOKEN", "TDOC_OAUTH_OPEN_ID", "TDOC_OAUTH_CLIENT_ID"]
    for name in names:
        val = env.get(name, "")
        if not val:
            raise SystemExit("缺少 " + name)
        sealed = SealedBox(public_key).encrypt(val.encode("utf-8"))
        api("PUT", "/repos/%s/actions/secrets/%s" % (REPO, name), token,
            {"encrypted_value": base64.b64encode(sealed).decode("ascii"), "key_id": key_id})
        print("SECRET_OK", name)
    try:
        st, _ = api("POST", "/repos/%s/actions/workflows/469860799/dispatches" % REPO, token,
                    {"ref": "main"})
        print("WORKFLOW_DISPATCH_OK", st)
    except RuntimeError as exc:
        print("WORKFLOW_DISPATCH_SKIP: 手动触发需要 PAT 的 Actions 写权限；"
              "工作流每 5 分钟自动运行，或到 Actions 页点 Run workflow。", str(exc)[:160])


if __name__ == "__main__":
    main()
