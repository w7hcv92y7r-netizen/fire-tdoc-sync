# 消防风险态势图 · 腾讯文档定时同步（GitHub Actions + 腾讯云 SCF 双端）

两路定时采集器并行运行，互为备份；共用同一份 `tdoc_sync_worker.py`，均只向 `api_inbox` 投递增量，由数据库触发器 `trg_api_inbox_auto_consume` 同毫秒自动消费，无需打开页面，手机端/桌面端 12 秒轮询可见。

## 链路
腾讯文档（KezrzbPRYTcl 维保测试记录 / KbYDKSsNlmrl 备品备件台账）
→ 变更门控（比对 `api_meta.updated_at`）
→ 全量读子表、与云端四表逐行比对算增量
→ REST POST `api_inbox`（`tdoc_incremental_sync`）
→ 数据库触发器幂等落库 → 页面轮询

双端防重复：`SYNC_LEASE_SEC=180` 租约 + 同步基线门控 + 触发器四分支幂等。

## 环境变量

| 变量 | 说明 | 必需 |
|---|---|---|
| `TDOC_OAUTH_ACCESS_TOKEN` | 腾讯文档 OAuth bearer token | 是（云端） |
| `TDOC_REFRESH_TOKEN` / `TDOC_OAUTH_TOKEN_URL` / `TDOC_OAUTH_CLIENT_ID` / `TDOC_OAUTH_CLIENT_SECRET` | 有刷新端点时自动续期 access_token | 否 |
| `WB_APP_KEY` | `calb_live_6225853f912c25b357c6b4420bcd9ec2` | 是 |
| `WB_ACCESS_KEY` | `wbpk_2qz57eaXSA6LuVVlUECJrJ_A5KvJut6K5hnIjxp7AfD27FuY5CkcWWy` | 是 |
| `WB_API_BASE` | 默认 `https://fire-maint-log-17239.app.workbuddy.host/.cloud/database/rest/v1` | 否 |

`WB_*` 是页面公开访问凭据，权限仅限 POST `api_inbox`，无法直写业务表（已验证 401/42501）。

## GitHub Actions 部署
1. 新建私有仓库 `fire-tdoc-sync`，把本目录文件推送上去（含 `.github/workflows/sync.yml`）。
2. Settings → Secrets and variables → Actions → New repository secret，添加 `TDOC_OAUTH_ACCESS_TOKEN`（如支持刷新，再添加其余 `TDOC_*`）。
3. Actions 页签启用 workflow，点「Run workflow」手动验证一次，之后每 5 分钟（UTC `*/5 * * * *`）自动运行。

## 腾讯云 SCF 部署
见 `scf/README.md`。

## 本机验证（使用宿主票据，不导出 token）
```bash
WB_APP_KEY=... WB_ACCESS_KEY=... python3 tdoc_sync_worker.py \
  --transport local-cli \
  --local-py <tencentdocs.py 绝对路径> --force --dry-run
```
`--dry-run` 只算差异不投递；去掉 `--dry-run` 即真实投递。
