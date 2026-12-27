"""腾讯云 SCF 入口：main_handler(event, context)。

部署时与 tdoc_sync_worker.py 一起打包到函数根目录；环境变量同 GitHub Actions。
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.dirname(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import tdoc_sync_worker  # noqa: E402


def main_handler(event, context):
    try:
        res = tdoc_sync_worker.run([])
        return {"statusCode": 200, "body": json.dumps(res, ensure_ascii=False)}
    except Exception as exc:
        msg = str(exc)
        print("[tdoc-sync] ERROR: " + msg, flush=True)
        return {"statusCode": 500, "body": json.dumps({"error": msg, "action": "STOP_ON_ERROR"}, ensure_ascii=False)}
