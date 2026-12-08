# Security Policy

## 运行环境与信任边界

- **本项目是本机进程。** MCP 服务器以 stdio 方式由本地客户端拉起，不监听网络端口、不做鉴权。
  **不要**把它改成 HTTP / SSE 暴露到局域网或公网——任何能连上的人都能读写你的全部记忆。
- 数据全部落在本地 `SB_DATA_DIR`（默认 `./data`）：`shared_brain.db`（SQLite 主库）与 `events.jsonl`（审计镜像）。
  该目录**不要**提交到版本库；`.gitignore` 已忽略 `data/`、`*.db`、`*.db-wal`、`*.db-shm`。
- `SB_ARCHIVE_SOURCES` 指向的文件会被**全文切块入库**并可被检索返回，请只指向你愿意被检索到的文档。

## 什么会被自动屏蔽

归档层在**入库前**与**检索返回前**各做一道脱敏（`shared_brain/archive.py` 的 `SCRUB_RULES`）：

| 类别 | 处理 |
|---|---|
| 私钥块（`-----BEGIN ... PRIVATE KEY-----`） | 屏蔽 |
| API key（`sk-…`）、GitHub 令牌（`ghp_` / `gho_` / `ghu_` / `ghs_` / `ghr_` / `github_pat_`）、AWS 访问密钥（`AKIA…`）、Slack 令牌（`xox?-…`） | 屏蔽 |
| 显式凭据赋值（`api_key=`、`access_token=`、`secret_key=`、`password=`、`passwd=`） | 屏蔽 |
| 身份证号（18 位，含出生日期与校验位形态） | 屏蔽 |
| **手机号 / 邮箱 / 固话** | **故意不屏蔽**——工作联络信息，屏蔽会让"搜投稿邮箱"这类查询失效 |
| 银行卡号、长 hash、样本号、经费号 | 不屏蔽（与科研编号无法区分，误伤代价高于收益） |

完整理由见 [`docs/protocol.md`](docs/protocol.md) §5。

**注意：事件流（`log_event` 写入的内容）不做自动脱敏。** 体检脚本会扫描事件流并在命中凭据/身份证时告警，
但不会替你改写——写入前请自行确认内容不含凭据。

## 已知风险与使用建议

- **只追加**：事件日志与归档层都不支持修改或删除。写错的内容只能追加一条 `correction` 说明，
  原文会永久留存。写入前请确认内容可以长期公开留存于本机数据目录。
- **联系方式会进索引**：若你的归档源含敏感联系方式（私人手机、私人邮箱），请先自行脱敏再接入。
- **`rebuild_vectors` 是全库唯一的 UPDATE 例外**，只改派生索引列 `vec`，不动事件内容；
  除此之外本项目不提供任何 UPDATE / DELETE 入口。
- **依赖未锁定上限**（见 `requirements.txt`）。升级 `mcp` 等依赖后，请先跑
  `python tests/smoke.py` 与 `python evals/run_eval.py --min-hit5 0.75 --min-abstain 0.75` 再发布。

## 报告安全问题

请**不要**在公开 Issue 里贴出真实凭据或私有语料片段。

- 一般问题：开 Issue（<https://github.com/zminlibra/shared-brain/issues>）
- 涉及凭据泄漏或隐私的问题：使用 GitHub 的私有安全通告（仓库 Security → Report a vulnerability），
  或直接联系仓库维护者。

## 支持版本

仅维护 `main` 分支（当前 v0.1.0）。历史提交不做补丁回补。
