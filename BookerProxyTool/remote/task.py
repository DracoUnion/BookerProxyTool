#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""远程任务生命周期：状态查询、启动/停止/重启、结果取回与导入。

远程约定（见 doc/node.md）：
- remote_dir/task.pid        worker 主进程 PID
- remote_dir/logs/worker.log worker 日志（start 前做简单轮转，保留 3 份）
- remote_dir/output/proxies.txt  结果文件，每行 ip:port 或 protocol://ip:port
"""

import os
import re
import shlex
import time
from os import path

from . import deploy, ssh
from .. import db, util

# 日志轮转阈值：worker.log 超过 10MB 时 start 前轮转（.1/.2/.3，保留最近 3 份）。
MAX_LOG_BYTES = 10 * 1024 * 1024
DEFAULT_STOP_TIMEOUT = 10
DEFAULT_TASK_TIMEOUT = 600

WORKER_MARKER = ssh.WORKER_MARKER


def pid_cmdline_matches(cmdline, marker=WORKER_MARKER):
    """判断进程 cmdline 是否包含 worker 标识（防 PID 复用误杀无关进程）。"""
    return marker in (cmdline or '')


def parse_status_output(out):
    """把 get_status 的远程输出解析为 dict（便于单测）。"""
    info = {'state': 'unknown', 'pid': None, 'lines': None}
    for line in (out or '').splitlines():
        if line.startswith('STATE='):
            info['state'] = line[len('STATE='):].strip()
        elif line.startswith('PID='):
            try:
                info['pid'] = int(line[len('PID='):].strip())
            except ValueError:
                pass
        elif line.startswith('LINES='):
            try:
                info['lines'] = int(line[len('LINES='):].strip())
            except ValueError:
                pass
    return info


def get_status(conn, node):
    """查询节点任务状态。

    返回 {'state': not_deployed|stopped|running|unknown, 'pid', 'lines'}。
    SSH 层面的不可达由调用方捕获异常后记为 unreachable。
    """
    rd = ssh.q(node.remote_dir)
    script = f'''
rd={rd}
if [ ! -d "$rd/src" ] && [ ! -d "$rd/.venv" ]; then
  echo "STATE=not_deployed"
  exit 0
fi
pid=""
if [ -f "$rd/task.pid" ]; then
  pid=$(cat "$rd/task.pid" 2>/dev/null)
fi
state="stopped"
if [ -n "$pid" ] && [ -d "/proc/$pid" ]; then
  cmd=$(tr '\\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null)
  case "$cmd" in
    *{WORKER_MARKER}*) state="running" ;;
  esac
fi
echo "STATE=$state"
if [ -n "$pid" ] && [ -d "/proc/$pid" ]; then
  echo "PID=$pid"
fi
if [ -f "$rd/output/proxies.txt" ]; then
  echo "LINES=$(wc -l < "$rd/output/proxies.txt" 2>/dev/null)"
fi
'''
    rc, out, _ = conn.exec_cmd(script, timeout=30)
    return parse_status_output(out)


def _rotate_log(conn, node, max_bytes=MAX_LOG_BYTES):
    "start 前对 worker.log 做简单轮转（超过阈值时 .2→.3 .1→.2 当前→.1）。"
    logq = ssh.q(node.remote_dir + '/logs/worker.log')
    script = f'''
if [ -f {logq} ]; then
  sz=$(stat -c %s {logq} 2>/dev/null || wc -c < {logq})
  if [ -n "$sz" ] && [ "$sz" -gt {max_bytes} ]; then
    rm -f {logq}.3
    [ -f {logq}.2 ] && mv {logq}.2 {logq}.3
    [ -f {logq}.1 ] && mv {logq}.1 {logq}.2
    mv {logq} {logq}.1
  fi
fi
true
'''
    conn.exec_cmd(script, timeout=30)


def start_node(conn, node, timeout=DEFAULT_TASK_TIMEOUT,
               reinstall=False, no_upload=False):
    """部署并启动远程 worker，返回 (ok, message, pid)。

    步骤：确保目录 → 上传源码（--no-upload 跳过）→ 检查/初始化 venv
    → 已运行则跳过 → 轮转日志 → nohup 启动 → 1 秒后确认存活。
    """
    rd = ssh.q(node.remote_dir)
    rc, _, err = conn.exec_cmd(
        f'mkdir -p {rd}/src {rd}/logs {rd}/output', timeout=60)
    if rc != 0:
        return False, f'无法创建远程目录：{err.strip()[:300]}', None

    if not no_upload:
        try:
            deploy.upload_source(conn, node.remote_dir, timeout=timeout)
        except deploy.DeployError as e:
            return False, f'源码上传失败：{e}', None
    try:
        deploy.ensure_venv(conn, node, reinstall=reinstall, timeout=timeout)
    except deploy.DeployError as e:
        return False, f'venv 初始化失败：{e}', None

    st = get_status(conn, node)
    if st['state'] == 'running':
        return True, f'已在运行（PID {st["pid"]}），跳过', st['pid']

    _rotate_log(conn, node)
    py = ssh.q(node.remote_dir + '/.venv/bin/python')
    logq = ssh.q(node.remote_dir + '/logs/worker.log')
    pidq = ssh.q(node.remote_dir + '/task.pid')
    launch = (
        f'nohup {py} -m BookerProxyTool.remote.worker '
        f'--task {shlex.quote(node.task)} --interval {int(node.interval)} '
        f'--output {ssh.q(node.remote_dir + "/output/proxies.txt")} '
        f'--db {ssh.q(node.remote_dir + "/proxy.db")} '
        f'--script-args {shlex.quote(node.script_args)} '
        f'>> {logq} 2>&1 & echo $! > {pidq}'
    )
    script = f'''{launch}
sleep 1
pid=$(cat {pidq})
if [ -n "$pid" ] && [ -d "/proc/$pid" ]; then
  echo "STARTED $pid"
else
  echo "START_FAILED"
fi
'''
    rc, out, err = conn.exec_cmd(script, timeout=timeout)
    for line in out.splitlines():
        if line.startswith('STARTED '):
            pid = int(line.split()[1])
            return True, f'已启动（PID {pid}）', pid
    _, tail = _log_tail(conn, node, 30)
    msg = f'worker 启动后 1 秒内退出。日志尾部：\n{tail}'
    if rc != 0:
        msg = f'启动命令执行失败（rc={rc}）：{err.strip()[:300] or msg}'
    return False, msg, None


def _log_tail(conn, node, n=30):
    "取远程日志尾部 n 行，返回 (rc, text)。"
    logq = ssh.q(node.remote_dir + '/logs/worker.log')
    rc, out, _ = conn.exec_cmd(f'tail -n {n} {logq} 2>/dev/null', timeout=30)
    return rc, out


def stop_node(conn, node, timeout=DEFAULT_STOP_TIMEOUT):
    """停止远程 worker：先校验 PID 归属，再 SIGTERM → 超时 SIGKILL。

    清理 task.pid；节点不可达/文件不存在时由调用方记为失败。
    返回 (ok, message)。
    """
    qpid = ssh.q(node.remote_dir + '/task.pid')
    rc, out, _ = conn.exec_cmd(f'cat {qpid} 2>/dev/null')
    pid = out.strip()
    if not pid:
        conn.exec_cmd(f'rm -f {qpid}')
        return True, '未在运行'
    qp = shlex.quote(pid)
    rc, _, _ = conn.exec_cmd(f'test -d /proc/{qp}')
    if rc != 0:
        conn.exec_cmd(f'rm -f {qpid}')
        return True, '未在运行（已清理失效 pid 文件）'
    _, cmdline, _ = conn.exec_cmd(
        f"tr '\\0' ' ' < /proc/{qp}/cmdline 2>/dev/null")
    if not pid_cmdline_matches(cmdline):
        conn.exec_cmd(f'rm -f {qpid}')
        return True, f'PID {pid} 不是 worker 进程（cmdline 不匹配），未杀进程，仅清理 pid 文件'
    conn.exec_cmd(f'kill -TERM {qp} 2>/dev/null')
    waited = 0
    while waited < timeout:
        time.sleep(1)
        waited += 1
        rc, _, _ = conn.exec_cmd(f'test -d /proc/{qp}')
        if rc != 0:
            conn.exec_cmd(f'rm -f {qpid}')
            return True, f'已停止（SIGTERM，等待 {waited}s）'
    conn.exec_cmd(f'kill -KILL {qp} 2>/dev/null')
    time.sleep(1)
    rc, _, _ = conn.exec_cmd(f'test -d /proc/{qp}')
    conn.exec_cmd(f'rm -f {qpid}')
    if rc != 0:
        return True, f'已停止（SIGKILL 强杀，等待 {timeout}s 后超时）'
    return False, f'强杀失败：进程 {pid} 仍存活，请人工检查（僵尸进程或权限不足）'


def restart_node(conn, node, timeout=DEFAULT_TASK_TIMEOUT,
                 reinstall=False, no_upload=False,
                 stop_timeout=DEFAULT_STOP_TIMEOUT):
    """无条件停止后完整启动（含上传、venv 检查）。返回 (ok, message, pid)。"""
    stop_ok, stop_msg = stop_node(conn, node, timeout=stop_timeout)
    ok, start_msg, pid = start_node(
        conn, node, timeout=timeout, reinstall=reinstall, no_upload=no_upload)
    msg = f'停止：{stop_msg}；启动：{start_msg}'
    if not stop_ok:
        msg = f'停止异常（{stop_msg}），仍尝试启动。' + msg
    return ok, msg, pid


class ResultMissing(RuntimeError):
    """远程结果文件不存在。"""


LINE_RE = re.compile(
    r'^(?:(?P<proto>[a-z][a-z0-9]*)://)?'
    r'(?P<host>\d{1,3}(?:\.\d{1,3}){3}):(?P<port>\d{1,5})$')


def parse_proxy_line(line, default_proto='http'):
    """解析一行结果，返回 (proto, host, port)；非法返回 None。

    `protocol://ip:port` 取协议；裸 `ip:port` 用 default_proto。
    """
    m = LINE_RE.match(line.strip())
    if not m:
        return None
    try:
        port = util.parse_port(m.group('port'))
    except ValueError:
        return None
    return m.group('proto') or default_proto, m.group('host'), port


def parse_proxy_file(filename, default_proto='http'):
    """解析结果文件，返回 (proxies, bad_lines)。

    proxies 为保持顺序去重后的 [(proto, host, port)]，bad_lines 为非法行数。
    """
    proxies = []
    seen = set()
    bad = 0
    with open(filename, 'r', encoding='utf-8', errors='replace') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            p = parse_proxy_line(line, default_proto)
            if p is None:
                bad += 1
                continue
            if p not in seen:
                seen.add(p)
                proxies.append(p)
    return proxies, bad


def fetch_result(conn, node, output_dir='fetched', do_import=False,
                 dbpath=None):
    """下载远程结果文件，可选导入本地 proxy.db。

    返回 dict：file（本地保存路径）/ lines（有效行数）/ bad（非法行数）/
    imported（(inserted, updated, skipped)，仅 do_import 时）。
    远程文件缺失抛 ResultMissing（不会创建空文件）。
    """
    remote_file = f'{node.remote_dir}/output/proxies.txt'
    rc, out, _ = conn.exec_cmd(f'test -f {ssh.q(remote_file)} && echo EXISTS')
    if out.strip() != 'EXISTS':
        raise ResultMissing(
            f'远程结果文件不存在：{remote_file}'
            f'（请先 node start，或检查 --task 是否产出结果）')
    os.makedirs(output_dir, exist_ok=True)
    local_file = path.join(output_dir, f'{node.name}_proxies.txt')
    conn.sftp_get(remote_file, local_file)
    proxies, bad = parse_proxy_file(local_file)
    result = {'file': local_file, 'lines': len(proxies), 'bad': bad}
    if do_import:
        with db.get_session(dbpath or db.DEFAULT_DB) as sess:
            ins, upd, skip = db.bulk_upsert_proxies(
                sess, proxies, source=f'node:{node.name}')
        result['imported'] = (ins, upd, skip)
    return result
