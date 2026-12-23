#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""远程 worker：周期性调用现有 crawl/scan 逻辑，结果导出到统一结果文件。

运行在远程节点上（由 node start 通过 nohup 拉起）：
    .venv/bin/python -m BookerProxyTool.remote.worker \
        --task crawl --interval 300 --output output/proxies.txt \
        --db proxy.db --script-args "https://example.com ..."

设计原则：不重复实现抓取，直接子进程调用现有
`BookerProxyTool crawl/scan` CLI；worker 只负责调度、导出与结果去重。
"""

import argparse
import os
import shlex
import signal
import subprocess
import sys
import time

from .. import db

_stop = {'flag': False}


def _on_term(signum, frame):
    "SIGTERM/SIGINT：置位停止标志，完成当前轮后退出。"
    _stop['flag'] = True


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog='BookerProxyTool.remote.worker',
        description='远程抓取 worker：周期调用 crawl/scan 并导出结果')
    p.add_argument('--task', default='crawl',
                   choices=['crawl', 'scan', 'crawl+scan'],
                   help='任务类型，默认 crawl')
    p.add_argument('--interval', type=int, default=300,
                   help='轮次间隔秒数，默认 300')
    p.add_argument('--output', default='output/proxies.txt',
                   help='结果文件路径，默认 output/proxies.txt')
    p.add_argument('--db', default='proxy.db',
                   help='远程代理库文件，默认 proxy.db')
    p.add_argument('--script-args', default='',
                   help='透传给 crawl/scan 的额外参数（字符串）')
    p.add_argument('--once', action='store_true',
                   help='只执行一轮后退出（调试用）')
    return p.parse_args(argv)


def run_round(args):
    """执行一轮任务（子进程调用现有 CLI），随后导出结果。返回本轮新增行数。"""
    tasks = ['crawl', 'scan'] if args.task == 'crawl+scan' else [args.task]
    extra = shlex.split(args.script_args)
    for task in tasks:
        cmd = [sys.executable, '-m', 'BookerProxyTool', task, *extra,
               '--db', args.db]
        print(f'[{task}] 开始：{" ".join(cmd[4:])}', flush=True)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True)
        except Exception as e:
            print(f'[{task}] 调用失败：{e}', flush=True)
            continue
        if r.stdout:
            print(r.stdout, flush=True)
        if r.stderr:
            print(r.stderr, file=sys.stderr, flush=True)
        if r.returncode != 0:
            print(f'[{task}] CLI 退出码 {r.returncode}', flush=True)
    return export_new_proxies(args)


def export_new_proxies(args):
    """把远程库中可用代理导出到结果文件（行级去重后追加）。

    每行格式 `proto://host:port`；已存在的行不重复写入。
    返回本轮新增的行数。
    """
    with db.get_session(args.db) as sess:
        rows = [(p.proto, p.host, p.port) for p in db.all_proxies(sess)]
    existing = set()
    if os.path.exists(args.output):
        with open(args.output, 'r', encoding='utf-8') as f:
            existing = set(l.strip() for l in f if l.strip())
    out_dir = os.path.dirname(os.path.abspath(args.output))
    os.makedirs(out_dir, exist_ok=True)
    n_new = 0
    with open(args.output, 'a', encoding='utf-8') as f:
        for proto, host, port in rows:
            line = f'{proto}://{host}:{port}'
            if line not in existing:
                f.write(line + '\n')
                existing.add(line)
                n_new += 1
    return n_new


def main(argv=None):
    args = parse_args(argv)
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    interval = max(1, args.interval)
    print(f'worker 启动：task={args.task} interval={interval}s '
          f'db={args.db} pid={os.getpid()}', flush=True)
    while not _stop['flag']:
        n_new = run_round(args)
        print(f'本轮完成，结果文件新增 {n_new} 行（{args.output}）', flush=True)
        if args.once:
            break
        left = interval
        while left > 0 and not _stop['flag']:
            time.sleep(1)
            left -= 1
    print('worker 退出', flush=True)


if __name__ == '__main__':
    main()
