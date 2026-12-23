# node：远程节点管理

`node` 子命令通过 SSH + Paramiko 管理多台远程 Linux 主机（节点），在节点上后台
运行 `worker` 周期调用现有 `crawl` / `scan` 抓取逻辑，并在本地取回结果、可选导入
本地 `proxy.db`。

**设计原则**：`node` 不重复实现抓取，只负责远程部署、调度、生命周期与结果回收。

## 命令一览

```
BookerProxyTool node add     --name NAME --host HOST [options]
BookerProxyTool node list    [NAMES...] [--check] [--workers N]
BookerProxyTool node start   [NAMES...|all] [--workers N] [--reinstall] [--no-upload]
BookerProxyTool node stop    [NAMES...|all] [--workers N] [--timeout N]
BookerProxyTool node restart [NAMES...|all] [--workers N] [--stop-timeout N]
BookerProxyTool node result  [NAMES...|all] [--output-dir DIR] [--print] [--import]
```

`NAMES` 留空或传 `all` 表示全部节点。所有命令可用 `--db` 指定存放节点配置与
代理的 SQLite 文件（默认当前目录 `proxy.db`）。

退出码：`0` 全部成功；`1` 部分/全部节点失败（stderr 有汇总）；`2` 参数/配置
错误（未知节点名、非法任务类型等）。并发执行时单节点失败不影响其他节点。

## 节点配置（remote_nodes 表）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `name` | - | 节点唯一名称 |
| `host` / `port` | - / 22 | SSH 地址 |
| `user` | `root` | SSH 用户 |
| `password_env` | - | **保存密码的环境变量名（不存明文密码）** |
| `key_file` | - | 本地私钥路径 |
| `remote_dir` | `~/bookerproxy` | 远程工作目录 |
| `python` | `python3` | 远程解释器 |
| `task` | `crawl` | `crawl` / `scan` / `crawl+scan` |
| `interval` | `300` | worker 周期（秒） |
| `script_args` | `""` | 透传给 crawl/scan 的参数 |

## node add

添加节点配置；`--test` 会额外做 SSH 连通与远程前置检查。

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--name` / `--host` | 必填 | 节点名 / 主机地址 |
| `--port` / `--user` | 22 / root | SSH 端口 / 用户 |
| `--password-env` | - | 密码环境变量名（推荐） |
| `--password` | - | 明文密码，**仅当次连接测试使用，不落库** |
| `--key-file` | - | 本地私钥路径 |
| `--remote-dir` / `--python` | `~/bookerproxy` / `python3` | 远程目录 / 解释器 |
| `--task` / `--interval` | `crawl` / 300 | 任务类型 / 周期 |
| `--script-args` | `""` | 传给 crawl/scan 的参数 |
| `--test` | 关 | 添加后检查 SSH 连通与远程前置条件 |
| `--force` | 关 | 覆盖同名节点 |

`--test` 检查项：SSH 认证、Python ≥ 3.8、`python -m venv`（含 pip/ensurepip）、
`tar`/`nohup`/`bash`、`remote_dir` 可写。缺项会逐条列出并非零退出。

## node list

不带 `--check` 只读数据库输出配置表；带 `--check` 并发 SSH 查询实时状态：

```
NAME    HOST       STATE         PID    LINES   LAST_CHECK
w1      1.2.3.4:22 running      12345  1080    2026-12-24 10:00:00
w3      9.9.9.9:22 unreachable            2026-12-24 10:00:01
  └─ w3：SSH 连接失败：SSH 连接超时：9.9.9.9:22
```

状态枚举：`running` / `stopped` / `not_deployed` / `unreachable` / `unknown`。

## node start / stop / restart

**start**：确保远程目录 → 上传并解压本地源码到 `remote_dir/src/` → 首次创建
`.venv` 并 `pip install -e src`（之后复用，editable 安装改码即生效）→ 若已运行
则**跳过并报告** → 日志简单轮转（`worker.log` 超 10MB 时 `.1/.2/.3` 保留 3 份）
→ `nohup` 启动 worker、写 `task.pid` → 1 秒后确认存活并返回 PID；失败时打印
日志尾部。`--reinstall` 强制重建 venv，`--no-upload` 跳过上传（调试用）。

**stop**：读 `task.pid` 并校验 `/proc/$pid/cmdline` 包含
`BookerProxyTool.remote.worker`（防 PID 复用误杀）；先 `SIGTERM`，等待
`--timeout`（默认 10 秒）仍存活则 `SIGKILL`；清理 `task.pid`。节点不可达或
未运行给出明确提示，不视为致命错误。

**restart**：无条件停止后完整启动（含上传与 venv 检查）。停止成功但启动失败时
报错并保留现场日志，不回滚。

## node result

下载远程 `output/proxies.txt` 到 `--output-dir`（默认 `./fetched`，文件名
`<name>_proxies.txt`），输出保存路径与行数；`--print` 同时打印内容；`--import`
解析并批量导入本地 `proxy.db`（按 `(ip, port, protocol)` 去重，来源标记
`node:<name>`），输出 `新增 / 更新 / 跳过` 数量。

解析规则：`protocol://ip:port` 取协议；`ip:port` 默认 `http`；非法行跳过并计数。
远程文件缺失时报错（不创建空文件），提示先 `start` 或检查 `--task` 是否产出。

## 远程目录结构

```
~/bookerproxy/
├── src/                 上传并解压的 BookerProxyTool 源码
├── .venv/               远程虚拟环境（editable 安装 BookerProxyTool）
├── .venv/.ready         venv 初始化完成标记
├── logs/worker.log      worker 标准输出/错误（.1/.2/.3 轮转）
├── output/proxies.txt   抓取结果（行级去重后追加）
├── proxy.db             远程代理库（worker 调用 crawl/scan 的 --db）
└── task.pid             worker 主进程 PID
```

## 远程前置条件

- Linux/POSIX，`bash`、`tar`、`nohup`
- `python3` ≥ 3.8，且 `python3 -m venv` 可用（Debian/Ubuntu 需装
  `python3-venv`、`python3-pip`）
- 首次 `start` 需远程可联网安装依赖（`pip install -e src` 拉取
  setuptools 等）；无网环境请提前在节点装好依赖或使用离线 wheel（后续迭代）

## 安全说明

1. **密码不落盘**：DB 只存 `password_env`（环境变量名）或 `key_file`；
   `--password` 仅当次使用。日志/异常/进程命令行均不出现明文密码。
2. **凭证解析顺序**：`--key-file` 优先于密码；密码依次取 `--password`、
   `--password-env`（CLI 覆盖优先于节点配置）指向的环境变量、交互输入。
3. **Host Key**：默认 `AutoAddPolicy`（首次自动信任），仅适合**可信内网**；
   `--strict-host-key` 启用后载入系统 host keys 并拒绝未知主机。
4. **命令注入防护**：远程命令参数一律 `shlex.quote` 转义；`~` 路径转成
   `$HOME/...` 交 shell 展开。
5. **PID 校验**：stop 前校验 `/proc/$pid/cmdline` 包含 worker 标识，避免误杀
   复用 PID 的无关进程。
6. 建议 `proxy.db` 文件权限 `600`。

## 示例

```bash
# 1. 添加节点并测试连通与远程前置条件（密码放环境变量）
export BPT_W1_PW='xxx'
BookerProxyTool node add --name w1 --host 1.2.3.4 --user root \
    --password-env BPT_W1_PW --task crawl --interval 300 \
    --script-args "https://example.com/proxies -t 100" --test

# 2. 查看全部节点实时状态
BookerProxyTool node list --check

# 3. 启动全部节点（并发 10）
BookerProxyTool node start all --workers 10

# 4. 取回全部节点结果并导入本地库
BookerProxyTool node result all --import
```

## 故障排查

| 现象 | 处理 |
| --- | --- |
| `SSH 认证失败` | 检查 user/密码环境变量/私钥；`node add --test` 会明确报原因 |
| `缺少 tar/nohup/bash`、`python -m venv 不可用` | 在节点安装 `tar`、`python3-venv`、`python3-pip`（Debian/Ubuntu） |
| `远程目录不可写` | 检查 `remote_dir` 权限，或 `node add` 时换目录 |
| `venv 初始化失败` | 看 stderr 尾部（多为 pip 拉包超时/无网）；`node restart --reinstall` 重建 |
| `task.pid 存在但进程不存在` | 视为 stale，stop 会自动清理 |
| `远程结果文件不存在` | 先 `node start`；确认 `--task`/`--script-args` 确实能产出代理 |
| `worker 启动后 1 秒内退出` | 启动报错会附日志尾部；`logs/worker.log` 看具体 traceback |
| 上传/安装超时 | 默认 600s；带宽不足可先手动预置 `.venv`，再用 `--no-upload` 调试 |

## 已知限制（首版）

- 仅支持 POSIX/Linux 远程主机（Windows 远程暂不支持）。
- 无分布式任务队列/中央调度；多节点各自独立抓取，结果按 `node result` 按需取回。
- 每节点 `start` 各自上传源码包，无共享 artifact 缓存（节点多时带宽开销大）。
- 不做节点分组、标签、多租户权限；无 Vault/KMS 密码托管。
