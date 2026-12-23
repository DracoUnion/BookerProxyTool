#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""node 子命令：通过 SSH + Paramiko 管理远程抓取节点。

二级动作：add / list / start / stop / restart / result。
复用现有 crawl/scan 抓取逻辑，node 只负责远程部署、调度、生命周期与结果回收。
退出码：0 全部成功；1 部分（或全部）节点失败；2 参数/配置错误（argparse 默认）。
"""

import argparse
import logging
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from . import db
from .remote import deploy, task, ssh

DEFAULT_SSH_TIMEOUT = 15
DEFAULT_WORKERS = 10
DEFAULT_STOP_TIMEOUT = 10
DEFAULT_OUTPUT_DIR = 'fetched'


def _setup_verbose(args):
    "--verbose 时把本工具相关日志调到 DEBUG（不用 -v，顶层 -v 是版本）。"
    if not getattr(args, 'verbose', False):
        return
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr,
        format='%(name)s:%(levelname)s: %(message)s')
    logging.getLogger('BookerProxyTool').setLevel(logging.DEBUG)


def _open_conn(node, args, ssh_timeout=DEFAULT_SSH_TIMEOUT):
    """按节点配置 + CLI 覆盖参数建立 SSH 连接。

    凭证解析顺序（ssh.resolve_password）：key_file > --password >
    password_env 环境变量（CLI 覆盖优先于节点配置）> 交互输入。
    """
    return ssh.NodeConn.connect(
        node.host, node.port, node.user,
        key_file=getattr(args, 'key_file', None) or node.key_file,
        password=getattr(args, 'password', None),
        password_env=getattr(args, 'password_env', None) or node.password_env,
        timeout=ssh_timeout,
        strict_host_key=getattr(args, 'strict_host_key', False))


def _select_nodes(sess, names):
    """解析 NAMES 参数：留空或含 all 表示全部节点；未知名字退出码 2。"""
    if not names or 'all' in names:
        return db.list_nodes(sess)
    nodes = db.list_nodes(sess, names=names)
    found = {n.name for n in nodes}
    missing = [x for x in names if x not in found]
    if missing:
        print(f'[node] 节点不存在：{", ".join(missing)}', file=sys.stderr)
        sys.exit(2)
    return nodes


def _run_nodes(nodes, fn, workers):
    """节点级并发执行 fn(node)，返回 [(node, (ok, result|exception))]。

    保持节点输入顺序输出；单节点异常不影响其他节点。
    """
    out = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(fn, n): n for n in nodes}
        for fut in as_completed(futs):
            n = futs[fut]
            try:
                out[n.name] = (True, fut.result())
            except Exception as e:
                out[n.name] = (False, e)
    return [(n, out[n.name]) for n in nodes]


def _finish(n_fail, n_total):
    "有失败节点时汇总到 stderr 并以退出码 1 结束。"
    if n_fail:
        print(f'[node] {n_fail}/{n_total} 个节点失败', file=sys.stderr)
        sys.exit(1)


def _print_table(rows, details=()):
    "打印对齐表格；details 为 (前缀行) 附在表后。"
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for i, r in enumerate(rows):
        print('  '.join(r[j].ljust(widths[j]) for j in range(len(r))).rstrip())
        if i == 0:
            print('  '.join('-' * w for w in widths))
    for d in details:
        print(f'  └─ {d}')


# ---------------------------------------------------------------- add


def add_handle(args):
    with db.get_session(args.db) as sess:
        try:
            node = db.add_node(
                sess, name=args.name, host=args.host, port=args.port,
                user=args.user, password_env=args.password_env,
                key_file=args.key_file, remote_dir=args.remote_dir,
                python=args.python, task=args.task, interval=args.interval,
                script_args=args.script_args, force=args.force)
        except ValueError as e:
            print(f'[node] {e}', file=sys.stderr)
            sys.exit(1)
        print(f'[node] 已添加 {node.name} -> {node.host}:{node.port}')
        if args.test:
            _test_node(node, args)


def _test_node(node, args):
    "node add --test：测试 SSH 连通与远程前置条件，缺项列出并非零退出。"
    try:
        conn = _open_conn(node, args, ssh_timeout=args.timeout)
    except Exception as e:
        print(f'[{node.name}] 连接失败：{e}', file=sys.stderr)
        sys.exit(1)
    print(f'[{node.name}] SSH 连接成功（{node.user}@{node.host}:{node.port}）')
    try:
        issues = deploy.preflight_check(conn, node, timeout=args.timeout)
    finally:
        conn.close()
    if issues:
        print(f'[{node.name}] 远程前置检查未通过：')
        for i in issues:
            print(f'  - {i}', file=sys.stderr)
        sys.exit(1)
    print(f'[{node.name}] 远程前置检查通过')


# ---------------------------------------------------------------- list


def list_handle(args):
    _setup_verbose(args)
    with db.get_session(args.db) as sess:
        nodes = _select_nodes(sess, args.names)
        if not nodes:
            print('[node] 尚无节点，先用 node add 创建', file=sys.stderr)
            return
        if not args.check:
            _print_table([
                ('NAME', 'HOST', 'USER', 'TASK', 'REMOTE_DIR'),
                *[(n.name, f'{n.host}:{n.port}', n.user,
                    n.task, n.remote_dir) for n in nodes],
            ])
            return
        results = _run_nodes(nodes, lambda n: _check_one(n, args),
                             args.workers)
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        rows = [('NAME', 'HOST', 'STATE', 'PID', 'LINES', 'LAST_CHECK')]
        details = []
        n_fail = 0
        for node, (ok, res) in results:
            if ok:
                state = res['state']
                pid = '-' if res.get('pid') is None else str(res['pid'])
                lines = '-' if res.get('lines') is None else str(res['lines'])
                reason = res.get('reason', '')
            else:
                state, pid, lines, reason = 'unreachable', '-', '-', str(res)
            if state in ('unreachable', 'unknown') or not ok:
                n_fail += 1
            rows.append((node.name, f'{node.host}:{node.port}',
                         state, pid, lines, now))
            if reason:
                details.append(f'{node.name}：{reason}')
        _print_table(rows, details)
    _finish(n_fail, len(nodes))


def _check_one(node, args):
    "并发状态查询单元：SSH 失败 → unreachable，不影响其他节点。"
    try:
        conn = _open_conn(node, args, ssh_timeout=args.timeout)
    except Exception as e:
        return {'state': 'unreachable', 'pid': None, 'lines': None,
                'reason': f'SSH 连接失败：{e}'}
    try:
        res = task.get_status(conn, node)
        res['reason'] = ''
        return res
    except Exception as e:
        return {'state': 'unreachable', 'pid': None, 'lines': None,
                'reason': f'状态查询失败：{e}'}
    finally:
        conn.close()


# ---------------------------------------------------------------- start / stop / restart


def start_handle(args):
    _run_action(args, _start_one, label='启动')


def stop_handle(args):
    _run_action(args, _stop_one, label='停止')


def restart_handle(args):
    _run_action(args, _restart_one, label='重启')


def _run_action(args, fn, label):
    "start/stop/restart 公共流程：选节点 → 并发执行 → 输出 → 退出码。"
    _setup_verbose(args)
    with db.get_session(args.db) as sess:
        nodes = _select_nodes(sess, args.names)
        if not nodes:
            print(f'[node] 尚无节点，先用 node add 创建', file=sys.stderr)
            sys.exit(1)
        results = _run_nodes(nodes, lambda n: fn(n, args), args.workers)
        n_fail = 0
        for node, (ok, res) in results:
            if ok:
                print(f'[{node.name}] {res}')
            else:
                n_fail += 1
                print(f'[{node.name}] {label}失败：{res}', file=sys.stderr)
    _finish(n_fail, len(nodes))


def _start_one(node, args):
    "start：部署并启动。已运行则跳过并报告（返回 message，异常上抛）。"
    conn = _open_conn(node, args, ssh_timeout=args.timeout)
    try:
        ok, msg, pid = task.start_node(
            conn, node, reinstall=args.reinstall, no_upload=args.no_upload)
        if not ok:
            raise RuntimeError(msg)
        return msg
    finally:
        conn.close()


def _stop_one(node, args):
    "stop：优雅停止（SIGTERM → 超时 SIGKILL），校验 PID 归属。"
    conn = _open_conn(node, args)
    try:
        ok, msg = task.stop_node(conn, node, timeout=args.timeout)
        if not ok:
            raise RuntimeError(msg)
        return msg
    finally:
        conn.close()


def _restart_one(node, args):
    "restart：无条件停止后完整启动（含上传、venv 检查）。"
    conn = _open_conn(node, args, ssh_timeout=args.timeout)
    try:
        ok, msg, pid = task.restart_node(
            conn, node, reinstall=args.reinstall, no_upload=args.no_upload,
            stop_timeout=args.stop_timeout)
        if not ok:
            raise RuntimeError(msg)
        return msg
    finally:
        conn.close()


# ---------------------------------------------------------------- result


def result_handle(args):
    _setup_verbose(args)
    with db.get_session(args.db) as sess:
        nodes = _select_nodes(sess, args.names)
        if not nodes:
            print('[node] 尚无节点，先用 node add 创建', file=sys.stderr)
            sys.exit(1)
        results = _run_nodes(nodes, lambda n: _result_one(n, args),
                             args.workers)
        n_fail = 0
        for node, (ok, res) in results:
            if ok:
                print(f'[{node.name}] 取回 {res["lines"]} 行（非法 {res["bad"]} 行）'
                      f' -> {res["file"]}')
                if args.print_:
                    with open(res['file'], 'r', encoding='utf-8') as f:
                        sys.stdout.write(f.read())
                if res.get('imported'):
                    ins, upd, skip = res['imported']
                    print(f'[{node.name}] 导入完成：新增 {ins}，更新 {upd}，'
                          f'跳过 {skip}（按 ip/port/protocol 去重）')
            else:
                n_fail += 1
                print(f'[{node.name}] 取回失败：{res}', file=sys.stderr)
    _finish(n_fail, len(nodes))


def _result_one(node, args):
    "result：下载结果文件，可选 --import 导入本地库。"
    conn = _open_conn(node, args, ssh_timeout=args.timeout)
    try:
        return task.fetch_result(
            conn, node, output_dir=args.output_dir,
            do_import=args.import_, dbpath=args.db)
    finally:
        conn.close()


# ---------------------------------------------------------------- 解析器注册


def _add_auth_args(p, with_timeout=True, timeout_help='SSH 连接超时（秒），默认 15'):
    p.add_argument('--password', default=None,
                   help='SSH 明文密码，仅当次使用不落库（不推荐，优先密钥/环境变量）')
    p.add_argument('--password-env', default=None,
                   help='保存 SSH 密码的环境变量名（覆盖节点配置）')
    p.add_argument('--key-file', default=None,
                   help='本地私钥路径（覆盖节点配置，优先于密码）')
    p.add_argument('--strict-host-key', action='store_true',
                   help='启用严格 Host Key 校验（拒绝未知主机）')
    if with_timeout:
        p.add_argument('--timeout', type=int, default=DEFAULT_SSH_TIMEOUT,
                       help=timeout_help)
    p.add_argument('--verbose', action='store_true', help='输出 DEBUG 日志')


def _reg_add(sp):
    p = sp.add_parser('add', help='添加远程节点配置')
    p.add_argument('--name', required=True, help='节点唯一名称')
    p.add_argument('--host', required=True, help='主机地址（IP 或域名）')
    p.add_argument('--port', type=int, default=22, help='SSH 端口，默认 22')
    p.add_argument('--user', default='root', help='SSH 用户，默认 root')
    p.add_argument('--password', default=None,
                   help='明文密码，仅当次连接测试使用，不落库（不推荐）')
    p.add_argument('--password-env', default=None,
                   help='保存密码的环境变量名（推荐）')
    p.add_argument('--key-file', default=None, help='本地私钥路径')
    p.add_argument('--remote-dir', default='~/bookerproxy',
                   help='远程工作目录，默认 ~/bookerproxy')
    p.add_argument('--python', default='python3',
                   help='远程 Python 解释器，默认 python3')
    p.add_argument('--task', default='crawl', choices=list(db.NODE_TASKS),
                   help='远程任务类型，默认 crawl')
    p.add_argument('--interval', type=int, default=300,
                   help='worker 周期（秒），默认 300')
    p.add_argument('--script-args', default='',
                   help='透传给 crawl/scan 的额外参数，如 "https://example.com -t 10"')
    p.add_argument('--test', action='store_true',
                   help='添加后测试 SSH 连通与远程前置条件')
    p.add_argument('--timeout', type=int, default=DEFAULT_SSH_TIMEOUT,
                   help='SSH 连接超时（秒），默认 15')
    p.add_argument('--strict-host-key', action='store_true',
                   help='启用严格 Host Key 校验')
    p.add_argument('--force', action='store_true', help='覆盖同名节点')
    p.add_argument('--db', default=db.DEFAULT_DB, help='数据库文件路径')
    p.set_defaults(func=add_handle)


def _reg_list(sp):
    p = sp.add_parser('list', help='列出节点；--check 并发查询实时状态')
    p.add_argument('names', nargs='*', help='节点名，缺省为全部')
    p.add_argument('--check', action='store_true', help='并发 SSH 查询状态')
    p.add_argument('--workers', type=int, default=DEFAULT_WORKERS,
                   help='并发节点数，默认 10')
    p.add_argument('--db', default=db.DEFAULT_DB, help='数据库文件路径')
    _add_auth_args(p)
    p.set_defaults(func=list_handle)


def _reg_start(sp):
    p = sp.add_parser('start', help='上传源码、初始化 venv 并启动远程 worker')
    p.add_argument('names', nargs='*', help="节点名，缺省或 all 表示全部")
    p.add_argument('--workers', type=int, default=DEFAULT_WORKERS,
                   help='并发节点数，默认 10')
    p.add_argument('--reinstall', action='store_true',
                   help='强制重建远程 venv')
    p.add_argument('--no-upload', action='store_true',
                   help='跳过源码上传（调试用）')
    p.add_argument('--db', default=db.DEFAULT_DB, help='数据库文件路径')
    _add_auth_args(p)
    p.set_defaults(func=start_handle)


def _reg_stop(sp):
    p = sp.add_parser('stop', help='优雅停止远程 worker（SIGTERM 超时后 SIGKILL）')
    p.add_argument('names', nargs='*', help="节点名，缺省或 all 表示全部")
    p.add_argument('--workers', type=int, default=DEFAULT_WORKERS,
                   help='并发节点数，默认 10')
    p.add_argument('--timeout', type=int, default=DEFAULT_STOP_TIMEOUT,
                   help='SIGTERM 后等待秒数，超时 SIGKILL，默认 10')
    p.add_argument('--db', default=db.DEFAULT_DB, help='数据库文件路径')
    _add_auth_args(p, with_timeout=False)
    p.set_defaults(func=stop_handle)


def _reg_restart(sp):
    p = sp.add_parser('restart', help='无条件停止后完整启动（含上传与 venv 检查）')
    p.add_argument('names', nargs='*', help="节点名，缺省或 all 表示全部")
    p.add_argument('--workers', type=int, default=DEFAULT_WORKERS,
                   help='并发节点数，默认 10')
    p.add_argument('--stop-timeout', type=int, default=DEFAULT_STOP_TIMEOUT,
                   help='停止等待秒数，默认 10')
    p.add_argument('--reinstall', action='store_true',
                   help='强制重建远程 venv')
    p.add_argument('--no-upload', action='store_true',
                   help='跳过源码上传（调试用）')
    p.add_argument('--db', default=db.DEFAULT_DB, help='数据库文件路径')
    _add_auth_args(p)
    p.set_defaults(func=restart_handle)


def _reg_result(sp):
    p = sp.add_parser('result', help='取回远程结果，可选导入本地代理库')
    p.add_argument('names', nargs='*', help="节点名，缺省或 all 表示全部")
    p.add_argument('--output-dir', default=DEFAULT_OUTPUT_DIR,
                   help='本地保存目录，默认 ./fetched')
    p.add_argument('--print', dest='print_', action='store_true',
                   help='同时打印结果内容')
    p.add_argument('--import', dest='import_', action='store_true',
                   help='导入本地 proxy.db（按 ip/port/protocol 去重）')
    p.add_argument('--workers', type=int, default=DEFAULT_WORKERS,
                   help='并发节点数，默认 10')
    p.add_argument('--db', default=db.DEFAULT_DB, help='数据库文件路径')
    _add_auth_args(p)
    p.set_defaults(func=result_handle)


def reg_subparser(subparsers):
    p = subparsers.add_parser(
        'node',
        help='管理远程节点：SSH 部署 / 启停 worker / 取回结果',
        description=(
            '通过 SSH + Paramiko 管理远程抓取节点。'
            'node 只负责远程部署、调度、生命周期与结果回收，'
            '抓取逻辑复用现有 crawl/scan 子命令。详见 doc/node.md。'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sp = p.add_subparsers(dest='node_action', metavar='action')
    _reg_add(sp)
    _reg_list(sp)
    _reg_start(sp)
    _reg_stop(sp)
    _reg_restart(sp)
    _reg_result(sp)
    p.set_defaults(func=lambda a: p.print_help())
