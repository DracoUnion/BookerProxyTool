# 变更日志

## 2026.10.14.0

* 新增 `node` 子命令：通过 SSH + Paramiko 管理远程抓取节点
  - `node add`：节点配置（密码不落库，支持 `--key-file` / `--password-env`），`--test` 检查 SSH 连通与远程前置条件
  - `node list [--check]`：节点列表 / 并发实时状态（running/stopped/not_deployed/unreachable）
  - `node start / stop / restart`：上传源码、初始化 venv、启停远程 worker（SIGTERM→SIGKILL、PID 归属校验防误杀、日志轮转）
  - `node result [--import]`：取回远程结果，按 `(ip, port, protocol)` 去重导入本地库
* 新增 `RemoteNode` ORM 模型与 `remote_nodes` 表；`db.bulk_upsert_proxies` 批量去重导入
* 新增 `remote/` 包：`ssh.py`（Paramiko 封装）、`deploy.py`（打包上传/venv 初始化）、`task.py`（生命周期）、`worker.py`（远程调度器，周期复用 `crawl`/`scan` CLI，结果行级去重追加）
* 新增依赖 `paramiko>=3.4`；新增文档 `doc/node.md` 与单元测试 `tests/test_node.py`

## 2026.10.13.0

* 首个版本：实现 `scan`、`crawl`、`forward`、`test`、`click` 五个子命令
* `scan`：扫描 IP 段 × 端口组合，检测可用代理入库
* `crawl`：用 requests/camoufox 抓取页面，按正则提取代理入库
* `forward`：Flask + CONNECT 隧道的本地代理服务，随机转发到库中代理
* `test`：检测库中代理，成功保留并更新延迟，失败删除
* `click`：用库中所有代理访问指定网站若干次
* 基于 SQLite + SQLAlchemy 的代理库