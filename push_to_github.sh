#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$ROOT/.secrets.env" ]; then
  set -a
  . "$ROOT/.secrets.env"
  set +a
fi
: "${GITHUB_TOKEN:?请先导出具有 repo 权限的 GitHub Personal Access Token，或填入 .secrets.env}"
REPO="${GITHUB_REPO:-fire-tdoc-sync}"
USER="$(curl -sS -H "Authorization: Bearer $GITHUB_TOKEN" https://api.github.com/user | python3 -c 'import sys,json; print(json.load(sys.stdin)["login"])')"

HTTP="$(curl -sS -o /tmp/gh_create_repo.json -w '%{http_code}' \
  -X POST https://api.github.com/user/repos \
  -H "Authorization: Bearer $GITHUB_TOKEN" \
  -H "Accept: application/vnd.github+json" \
  -d "{\"name\":\"$REPO\",\"private\":true,\"auto_init\":false,\"description\":\"消防风险态势图 · 腾讯文档定时增量同步\"}")"
if [ "$HTTP" != "201" ]; then
  echo "仓库创建返回 ${HTTP}（若已存在可继续推送）: $(cat /tmp/gh_create_repo.json)"
fi

cd "$ROOT"
rm -rf .git
git init -q
git checkout -q -b main
git add .
git -c user.name="fire-tdoc-sync" -c user.email="sync@local" commit -q -m "Add dual-runner Tencent Docs incremental sync"
git remote add origin "https://x-access-token:${GITHUB_TOKEN}@github.com/${USER}/${REPO}.git"
git push -q -u origin main
echo "已推送到 https://github.com/${USER}/${REPO}"
echo "下一步：在该仓库 Settings > Secrets and variables > Actions 添加 TDOC_OAUTH_ACCESS_TOKEN"
