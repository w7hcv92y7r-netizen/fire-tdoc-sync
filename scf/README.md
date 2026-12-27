# 腾讯云 SCF 定时投递部署

与 GitHub Actions 使用同一份采集器，双端互为备份；每 5 分钟触发一次。

## 打包
在本目录执行（把 worker 一起打进 zip）：
```bash
cd ..
cp tdoc_sync_worker.py scf/
cd scf
zip -q -r ../fire-tdoc-sync-scf.zip main_handler.py tdoc_sync_worker.py
```

## 控制台部署
1. 腾讯云控制台 → 云函数 SCF → 函数服务 → 新建 → 自定义创建。
2. 地域建议「上海」，环境「默认」，函数名称 `fire-tdoc-sync`，运行环境 `Python3.10`，执行方法 `main_handler.main_handler`，超时 90 秒，内存 128MB。
3. 代码上传方式选「本地上传 zip 包」，上传 `fire-tdoc-sync-scf.zip`。
4. 环境变量逐项填写：
   - `TDOC_OAUTH_ACCESS_TOKEN`（必需）
   - `WB_APP_KEY` = `calb_live_6225853f912c25b357c6b4420bcd9ec2`
   - `WB_ACCESS_KEY` = `wbpk_2qz57eaXSA6LuVVlUECJrJ_A5KvJut6K5hnIjxp7AfD27FuY5CkcWWy`
   - 如支持 OAuth 续期，再加 `TDOC_REFRESH_TOKEN` / `TDOC_OAUTH_TOKEN_URL` / `TDOC_OAUTH_CLIENT_ID` / `TDOC_OAUTH_CLIENT_SECRET`
5. 触发管理 → 新建触发器 → 触发方式「定时触发」，cron 表达式 `0 */5 * * * * *`（SCF 为 7 位 cron：秒 分 时 日 月 周 年，北京时间每 5 分钟），勾选「启用」。
6. 点击「测试」执行一次，查看日志中的 `[tdoc-sync]` 摘要，确认 `action` 为 `STOP_NO_WRITE` 或 `APPLIED`。

## 命令行部署（可选，需安装 tccli 并配置 SecretId/SecretKey）
```bash
bash deploy.sh
```
脚本会打包 zip 并调用 `tccli scf CreateFunction` / `CreateTrigger`；参数以本机 `tccli scf --help` 为准。

## 验收
关闭 WorkBuddy、合上电脑，修改腾讯文档一格库存，5 分钟内手机端页面自动刷新可见；数据库 `api_inbox` 出现新的 `applied` 记录，`api_clients.call_count` 递增。
