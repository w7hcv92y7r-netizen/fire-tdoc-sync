#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REGION="${SCF_REGION:-ap-shanghai}"
FUNC="fire-tdoc-sync"

: "${TDOC_OAUTH_ACCESS_TOKEN:?请先导出腾讯文档 OAuth token}"
: "${WB_APP_KEY:?请先导出 WB_APP_KEY}"
: "${WB_ACCESS_KEY:?请先导出 WB_ACCESS_KEY}"

cp "$ROOT/tdoc_sync_worker.py" "$ROOT/scf/"
(cd "$ROOT/scf" && zip -q -r "$ROOT/fire-tdoc-sync-scf.zip" main_handler.py tdoc_sync_worker.py)

ZIP_B64="$(base64 < "$ROOT/fire-tdoc-sync-scf.zip" | tr -d '\n')"
ENV_JSON="$(python3 -c '
import json,os
keys=["TDOC_OAUTH_ACCESS_TOKEN","TDOC_REFRESH_TOKEN","TDOC_OAUTH_TOKEN_URL","TDOC_OAUTH_CLIENT_ID","TDOC_OAUTH_CLIENT_SECRET","WB_APP_KEY","WB_ACCESS_KEY","WB_API_BASE"]
print(json.dumps({"Variables":[{"Key":k,"Value":os.environ[k]} for k in keys if os.environ.get(k)]},ensure_ascii=False))
')"

tccli scf CreateFunction \
  --region "$REGION" \
  --FunctionName "$FUNC" \
  --Runtime Python3.10 \
  --Handler main_handler.main_handler \
  --Timeout 90 \
  --MemorySize 128 \
  --Code "{\"ZipFile\":\"$ZIP_B64\"}" \
  --Environment "$ENV_JSON" || \
tccli scf UpdateFunctionCode \
  --region "$REGION" \
  --FunctionName "$FUNC" \
  --Handler main_handler.main_handler \
  --ZipFile "$ZIP_B64"

tccli scf CreateTrigger \
  --region "$REGION" \
  --FunctionName "$FUNC" \
  --TriggerName tdoc-5min \
  --Type timer \
  --TriggerDesc '{"cron":"0 */5 * * * *"}' \
  --Enable open || echo "触发器已存在或创建失败，请在控制台触发管理确认 cron=0 */5 * * * *"

echo "SCF 部署脚本执行完成，请在控制台确认函数与定时触发器状态。"
