#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Paramiko SSH/SFTP 封装：连接、执行远程命令、文件上传下载。

安全约定（详见 doc/node.md）：
- 密码不持久化：凭证按 key_file > --password > password_env 环境变量
  > 交互输入（getpass）的顺序解析；
- 默认 Host Key 策略为 AutoAddPolicy（面向可信内网）；
  strict_host_key=True 时载入系统 host keys 并拒绝未知主机；
- 远程命令参数一律经 q() / shlex.quote 转义，防命令注入。
"""

import getpass
import os
import shlex
import sys
from os import path

try:
    import paramiko
except ImportError:  # paramiko 为可选依赖，缺了只影响 node 功能
    paramiko = None

DEFAULT_TIMEOUT = 15

# worker 进程 cmdline 中的标识串，stop 前校验 PID 用（防 PID 复用误杀）。
WORKER_MARKER = 'BookerProxyTool.remote.worker'

# 私钥候选类（按常见程度排序；新版 paramiko 可能缺失其中个别类）。
_KEY_CLASSES = ('Ed25519Key', 'ECDSAKey', 'RSAKey', 'DSSKey')


def q(s):
    """把远程路径转义为可放进 shell 命令的写法。

    以 `~` 开头的路径转成 `$HOME<转义余下部分>`，交给 shell 运行时展开
    （shlex.quote 会把 ~ 原样引起来导致展开失效）；其余按 shlex.quote 处理。
    """
    if s.startswith('~'):
        rest = s[1:]
        return '$HOME' + (shlex.quote(rest) if rest else '')
    return shlex.quote(s)


def load_key(file):
    """加载本地私钥文件，依次尝试常见密钥类。"""
    if paramiko is None:
        raise RuntimeError('paramiko 未安装，请先执行 pip install paramiko')
    p = path.abspath(file)
    if not path.exists(p):
        raise FileNotFoundError(f'私钥文件不存在：{file}')
    for name in _KEY_CLASSES:
        cls = getattr(paramiko, name, None)
        if cls is None:
            continue
        try:
            return cls.from_private_key_file(p)
        except Exception:
            continue
    raise ValueError(f'无法解析私钥文件：{file}')


def _interactive(prompt):
    "非 TTY 下读不到密码则报错，TTY 下用 getpass 交互输入。"
    if not sys.stdin.isatty():
        raise RuntimeError(
            f'无法获取 SSH 密码：未提供参数/环境变量，且当前非交互环境（{prompt}）')
    return getpass.getpass(prompt)


def resolve_password(key_file=None, password=None, password_env=None,
                     base_prompt='SSH 密码: '):
    """解析登录凭证，返回 (pkey, password)。

    顺序：key_file > password > password_env 环境变量 > 交互输入。
    全部缺省时返回 (None, None)，交由 SSH 客户端尝试 agent/默认密钥。
    """
    if key_file:
        return load_key(key_file), None
    if password:
        return None, password
    if password_env:
        pwd = os.environ.get(password_env)
        if pwd:
            return None, pwd
        return None, _interactive(f'[{password_env}] {base_prompt}')
    if sys.stdin.isatty():
        return None, getpass.getpass(base_prompt)
    return None, None


class NodeConn:
    """单个节点的 SSH 连接（每节点独立一条，SFTP 不跨节点共享）。"""

    def __init__(self, client):
        self.client = client

    @classmethod
    def connect(cls, host, port=22, user='root', key_file=None,
                password=None, password_env=None, timeout=DEFAULT_TIMEOUT,
                strict_host_key=False):
        """连接节点，返回 NodeConn；认证/连接失败抛 RuntimeError。"""
        if paramiko is None:
            raise RuntimeError('paramiko 未安装，请先执行 pip install paramiko')
        pkey, pwd = resolve_password(key_file, password, password_env)
        client = paramiko.SSHClient()
        if strict_host_key:
            client.load_system_host_keys()
            client.set_missing_host_key_policy(paramiko.RejectPolicy())
        else:
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(hostname=host, port=port, username=user,
                           password=pwd, pkey=pkey, timeout=timeout)
        except paramiko.AuthenticationException:
            raise RuntimeError(
                f'SSH 认证失败：请检查用户/密码/密钥（{user}@{host}:{port}）')
        except paramiko.BadHostKeyException as e:
            raise RuntimeError(f'Host Key 校验失败（strict 模式）：{e}')
        except paramiko.SSHException as e:
            raise RuntimeError(f'SSH 连接失败：{host}:{port}（{e}）')
        except OSError as e:  # socket.timeout / 连接拒绝 / 网络不可达
            raise RuntimeError(f'SSH 连接失败：{host}:{port}（{e}）')
        return cls(client)

    def exec_cmd(self, cmd, timeout=60):
        """执行远程命令，返回 (rc, stdout, stderr)。"""
        _, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode('utf-8', 'replace')
        err = stderr.read().decode('utf-8', 'replace')
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

    def sftp_home(self):
        """解析远程用户 home 目录（SFTP 不展开 ~，需要先取真实路径）。"""
        if not hasattr(self, '_home'):
            _, out, _ = self.exec_cmd('printf "%s" "$HOME"', timeout=30)
            self._home = out.strip() or '/'
        return self._home

    def sftp_path(self, remote_path):
        "把 ~ 开头的 SFTP 路径解析为绝对路径。"
        if not remote_path.startswith('~'):
            return remote_path
        return self.sftp_home() + remote_path[1:]

    def sftp_put(self, local, remote):
        "上传本地文件到远程路径。"
        sftp = self.client.open_sftp()
        try:
            sftp.put(local, self.sftp_path(remote))
        finally:
            sftp.close()

    def sftp_get(self, remote, local):
        "下载远程文件到本地路径。"
        sftp = self.client.open_sftp()
        try:
            sftp.get(self.sftp_path(remote), local)
        finally:
            sftp.close()

    def close(self):
        try:
            self.client.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
