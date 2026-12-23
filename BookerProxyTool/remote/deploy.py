#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""远程部署：本地源码打包、上传解压、远程 venv 初始化、前置条件检查。

远程目录结构（默认 ~/bookerproxy）：
    src/                 上传并解压的 BookerProxyTool 源码
    .venv/               远程虚拟环境（首次初始化，editable 安装）
    .venv/.ready         初始化完成标记
    logs/worker.log      worker 标准输出/错误（start 前做简单轮转）
    output/proxies.txt   抓取结果（行级去重后追加）
    task.pid             worker 主进程 PID
"""

import io
import os
import shlex
import tarfile
import tempfile
from os import path

from . import ssh

PKG = 'BookerProxyTool'
TAR_NAME = 'bookerproxy-src.tar.gz'


class DeployError(RuntimeError):
    """远程部署失败（上传/解压/venv 初始化）。"""


def project_root():
    """本地项目根（包含 pyproject.toml 的目录，即包的父目录）。"""
    pkg_dir = path.dirname(path.abspath(__file__))   # .../BookerProxyTool/remote
    return path.dirname(path.dirname(pkg_dir))


def make_source_tarball():
    """把本地源码打包为 tar.gz，返回字节串。

    内容：BookerProxyTool 包全量（排除 __pycache__/*.pyc）
    + 项目根 pyproject.toml（远程 pip install -e 需要打包元数据）。
    """
    root = project_root()
    tool_dir = path.join(root, PKG)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        for dirpath, dirnames, filenames in os.walk(tool_dir):
            dirnames[:] = [d for d in dirnames if d != '__pycache__']
            for fn in sorted(filenames):
                if fn.endswith('.pyc'):
                    continue
                full = path.join(dirpath, fn)
                arc = PKG + '/' + path.relpath(full, tool_dir).replace(os.sep, '/')
                tf.add(full, arcname=arc, recursive=False)
        pyproject = path.join(root, 'pyproject.toml')
        if path.exists(pyproject):
            tf.add(pyproject, arcname='pyproject.toml', recursive=False)
    return buf.getvalue()


def upload_source(conn, remote_dir, timeout=600):
    """打包本地源码并上传解压到 remote_dir/src/。失败抛 DeployError。"""
    root = project_root()
    if not path.exists(path.join(root, 'pyproject.toml')):
        raise DeployError(
            '项目根缺少 pyproject.toml：请在源码检出目录（含 pyproject.toml）'
            '下运行 node start，远程 pip install -e 依赖该文件')
    data = make_source_tarball()
    tmp = tempfile.NamedTemporaryFile(suffix='.tar.gz', delete=False)
    try:
        with open(tmp.name, 'wb') as f:
            f.write(data)
        rd = ssh.q(remote_dir)
        rc, _, err = conn.exec_cmd(
            f'mkdir -p {rd}/src {rd}/logs {rd}/output', timeout=60)
        if rc != 0:
            raise DeployError(f'无法创建远程目录：{err.strip()[:300]}')
        tar_remote = f'{remote_dir}/{TAR_NAME}'
        conn.sftp_put(tmp.name, tar_remote)
        qtar = ssh.q(tar_remote)
        rc, _, err = conn.exec_cmd(
            f'tar -xzf {qtar} -C {rd}/src && rm -f {qtar}', timeout=timeout)
        if rc != 0:
            raise DeployError(f'远程解压失败：{err.strip()[:500]}')
    finally:
        os.unlink(tmp.name)


def ensure_venv(conn, node, reinstall=False, timeout=600):
    """初始化/复用远程 venv，成功（重建）时写 .venv/.ready 标记。

    返回 True 表示执行了（重新）构建，False 表示找到 ready 标记直接复用。
    editable 安装：venv 建好后改源码无需重装，重启 worker 即生效。
    """
    rd = node.remote_dir
    ready = f'{rd}/.venv/.ready'
    if not reinstall:
        rc, out, _ = conn.exec_cmd(f'test -f {ssh.q(ready)} && echo READY')
        if out.strip() == 'READY':
            return False
    pyq = shlex.quote(node.python)
    pipq = ssh.q(f'{rd}/.venv/bin/pip')
    rc, _, err = conn.exec_cmd(
        f'rm -rf {ssh.q(rd + "/.venv")} && {pyq} -m venv {ssh.q(rd + "/.venv")} '
        f'&& {pipq} install -e {ssh.q(rd + "/src")}',
        timeout=timeout)
    if rc != 0:
        raise DeployError(f'venv 初始化失败：{err.strip()[:800]}')
    conn.exec_cmd(f'touch {ssh.q(ready)}')
    return True


def preflight_check(conn, node, timeout=30):
    """检查远程前置条件，返回缺失项列表（空列表 = 全部通过）。

    检查项：解释器版本 ≥ 3.8、venv（含 pip/ensurepip）、tar、nohup、
    remote_dir 可写。
    """
    issues = []
    py = shlex.quote(node.python)
    rd = ssh.q(node.remote_dir)

    rc, out, err = conn.exec_cmd(
        f'{py} -c "import sys;print(sys.version_info[0]*100+sys.version_info[1])"',
        timeout=timeout)
    if rc != 0:
        issues.append(f'{node.python} 不可用：{err.strip()[:120] or "未知原因"}')
    else:
        try:
            v = int(out.strip())
            if v < 308:
                issues.append(f'{node.python} 版本过低：'
                              f'{v // 100}.{v % 100}（需要 >= 3.8）')
        except ValueError:
            issues.append(f'{node.python} 版本无法解析：{out.strip()!r}')

    rc, _, err = conn.exec_cmd(
        f'{py} -m venv {ssh.q(node.remote_dir + "/.venv.preflight")} '
        f'&& rm -rf {ssh.q(node.remote_dir + "/.venv.preflight")}',
        timeout=timeout)
    if rc != 0:
        issues.append('python -m venv / pip 不可用'
                      f'（Debian/Ubuntu 请安装 python3-venv、python3-pip）：'
                      f'{err.strip()[:120]}')

    rc, out, _ = conn.exec_cmd('command -v tar nohup bash >/dev/null 2>&1 '
                               '&& echo OK || echo MISS')
    if out.strip() != 'OK':
        issues.append('缺少 tar / nohup / bash')

    rc, _, err = conn.exec_cmd(
        f'mkdir -p {rd} && touch {rd}/.wtest && rm -f {rd}/.wtest',
        timeout=timeout)
    if rc != 0:
        issues.append(f'远程目录不可写：{node.remote_dir}（{err.strip()[:120]}）')

    return issues
