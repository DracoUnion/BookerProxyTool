#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""基于“纯真代理IP库”批量扫描代理，并保存到本地数据库。

scan.sh 的 Python 转写版，逻辑一致：

1. 把 纯真代理IP库.txt 中每行 (起始IP 结束IP 备注) 转成 `start-end` 形式
   的 IP 段（scan 子命令的 ip_segs 支持 `a-b` 区间与单个 IP）。
2. 将 IP 段分批，逐批调用本项目 `scan` 子命令并发探测可用代理。
3. 扫描结果写入同一个 SQLite 数据库（--db，默认 proxy.db）。

注意：纯真代理IP库覆盖整个 IPv4 地址空间（约 42.9 亿个 IP），直接
全量扫描不现实。请通过 --max-ips 等参数限定扫描范围。

配置既可用命令行参数，也可用同名环境变量（大写、下划线分隔）覆盖，例如：
    MAX_IPS=500000 THREADS=200 python scan.py
"""

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

# 7z 可执行文件的候选路径（Windows / Git Bash 常见位置）。
SEVENZ_CANDIDATES = (
    '7z', '7za',
    '/d/Program Files/7z/7z',
    '/d/Program Files/Nox/bin/7za',
)


def env_default(name, fallback):
    "从环境变量读取默认值，缺省则用 fallback。"
    return os.environ.get(name, fallback)


def build_parser():
    "构建命令行解析器，默认值取自同名环境变量。"
    p = argparse.ArgumentParser(
        description='基于纯真代理IP库批量扫描代理并入库（scan.sh 的 Python 版）',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument('--ipdb-7z', default=env_default('IPDB_7Z', 'doc/纯真代理IP库.7z'),
                   help='7z 压缩包路径（相对仓库根）')
    p.add_argument('--ipdb-txt', default=env_default('IPDB_TXT', ''),
                   help='已解压的 txt 路径；留空则自动从 7z 解压')
    p.add_argument('--work-dir', default=env_default('WORK_DIR', '.tmp_scan'),
                   help='中间文件目录')
    p.add_argument('--max-ips', type=int, default=int(env_default('MAX_IPS', '0')),
                   help='最多扫描多少个 IP；0=不限（建议先小量试跑）')
    p.add_argument('-p', '--ports', default=env_default('PORTS', '8080,3128,1080,8888,108,8000'),
                   help='扫描端口，逗号分隔，支持 a-b 区间')
    p.add_argument('--proto', default=env_default('PROTO', 'http'),
                   help='代理协议：http/https/socks4/socks5/socks5h')
    p.add_argument('-t', '--threads', type=int, default=int(env_default('THREADS', '100')),
                   help='并发线程数')
    p.add_argument('--timeout', type=float, default=float(env_default('TIMEOUT', '6')),
                   help='单个请求超时（秒）')
    p.add_argument('-u', '--url', default=env_default('URL', 'https://www.baidu.com'),
                   help='可用性检测站点')
    p.add_argument('--db', default=env_default('DB', 'proxy.db'),
                   help='结果数据库文件')
    p.add_argument('--batch', type=int, default=int(env_default('BATCH', '800')),
                   help='每次 scan 调用的 IP 段数量（命令行长度限制）')
    p.add_argument('--cli-env', default=env_default('CLI_ENV', ''),
                   help='显式指定命令行入口（如 "python -m BookerProxyTool"）；留空自动探测')
    return p


def log(msg):
    "打印日志到 stderr。"
    print(f'[scan.py] {msg}', file=sys.stderr)


def die(msg):
    "打印错误并退出。"
    log(f'错误: {msg}')
    sys.exit(1)


def resolve_cli(cli_env):
    "探测命令行入口，返回 argv 列表（可能含多个词）。"
    if cli_env:
        return cli_env.split()
    if importlib.util.find_spec('BookerProxyTool') is not None:
        return [sys.executable, '-m', 'BookerProxyTool']
    if shutil.which('BookerProxyTool'):
        return ['BookerProxyTool']
    die('未找到 BookerProxyTool 命令行入口。请先安装项目依赖（pip install -e .），'
        '或用 --cli-env 指定。')


def find_sevenz():
    "探测 7z 可执行文件，找不到返回空串。"
    for cand in SEVENZ_CANDIDATES:
        if shutil.which(cand) or (os.path.sep in cand and os.access(cand, os.X_OK)):
            return cand
    return ''


def ensure_txt(ipdb_7z, ipdb_txt, work_dir, sevenz):
    "确保解压后的 txt 存在，返回其路径。"
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)

    txt = Path(ipdb_txt) if ipdb_txt else work / '纯真代理IP库.txt'
    if txt.is_file():
        return txt

    if not sevenz or not Path(ipdb_7z).is_file():
        die(f'找不到 IP 库文件 {txt}，且无法从 7z 解压（7z={sevenz or "无"}, 包={ipdb_7z}）。')

    log(f'从 7z 解压 IP 库到 {txt} ...')
    subprocess.run([sevenz, 'e', '-y', f'-o{work}', ipdb_7z],
                   check=True, stdout=subprocess.DEVNULL)

    # 7z 解压后文件名可能与存档内不一致，再找一遍 txt
    if not txt.is_file():
        found = next(iter(sorted(work.glob('*.txt'))), None)
        if found is None:
            die('7z 解压后未找到 .txt 文件。')
        txt = found
    return txt


def parse_ranges(src, dst, max_ips):
    "把 IP 库每行转成 `start-end` 段写入 dst，返回 (写入段数, 写入IP数, 是否截断)。"
    import ipaddress

    def is_ip(s):
        try:
            ipaddress.ip_address(s)
            return True
        except ValueError:
            return False

    written_rows = written_ips = 0
    truncated = False
    with open(src, 'r', encoding='gbk', errors='replace') as fin, \
            open(dst, 'w', encoding='utf-8') as fout:
        for line in fin:
            parts = line.split()
            if len(parts) < 2 or not is_ip(parts[0]) or not is_ip(parts[1]):
                continue
            a = int(ipaddress.ip_address(parts[0]))
            b = int(ipaddress.ip_address(parts[1]))
            if a > b:
                a, b = b, a
            n = b - a + 1
            if max_ips > 0 and written_ips + n > max_ips:
                truncated = True
                break
            fout.write(f'{parts[0]}-{parts[1]}\n')
            written_rows += 1
            written_ips += n
    return written_rows, written_ips, truncated


def run_scan_batch(cli, ranges, args):
    "调用一次 scan 子命令扫描一批 IP 段。"
    cmd = [*cli, 'scan', *ranges,
           '-p', args.ports, '--proto', args.proto,
           '-t', str(args.threads), '--timeout', str(args.timeout),
           '-u', args.url, '--db', args.db]
    return subprocess.run(cmd).returncode


def main():
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

    args = build_parser().parse_args()
    if args.batch <= 0:
        die('--batch 必须为正整数。')

    cli = resolve_cli(args.cli_env)
    log(f'使用 CLI: {" ".join(cli)}')

    sevenz = find_sevenz()
    txt = ensure_txt(args.ipdb_7z, args.ipdb_txt, args.work_dir, sevenz)
    log(f'IP 库文件: {txt}')

    # 转换为 `start-end` IP 段列表
    ranges_file = Path(args.work_dir) / 'ranges.txt'
    log(f'解析 IP 库，生成 IP 段列表（max-ips={args.max_ips or "无限制"}）...')
    n_rows, n_ips, truncated = parse_ranges(txt, ranges_file, args.max_ips)
    log(f'写入 {n_rows} 个 IP 段，共 {n_ips:,} 个 IP' + ('（已截断）' if truncated else ''))
    if n_rows == 0:
        die('未生成任何 IP 段，请检查 IP 库或 --max-ips 设置。')

    n_batches = (n_rows + args.batch - 1) // args.batch
    log(f'共 {n_rows} 个 IP 段，每批 {args.batch} 个，约需 {n_batches} 次 scan 调用。')

    # 分批调用 scan 子命令
    batch = []
    batch_no = 0
    with open(ranges_file, 'r', encoding='utf-8') as fin:
        for line in fin:
            line = line.strip()
            if not line:
                continue
            batch.append(line)
            if len(batch) < args.batch:
                continue
            batch_no += 1
            log(f'第 {batch_no} 批：扫描 {len(batch)} 个 IP 段 ...')
            if run_scan_batch(cli, batch, args) != 0:
                log(f'警告：第 {batch_no} 批 scan 退出非零码，继续下一批')
            batch = []
        if batch:  # 尾批
            batch_no += 1
            log(f'第 {batch_no} 批（尾批）：扫描 {len(batch)} 个 IP 段 ...')
            if run_scan_batch(cli, batch, args) != 0:
                log('警告：尾批 scan 退出非零码')

    log(f'全部完成。结果已保存到数据库：{args.db}')


if __name__ == '__main__':
    main()