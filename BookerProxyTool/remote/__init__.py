#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""远程节点支持模块：SSH 封装（ssh）、部署（deploy）、任务生命周期（task）、
远程 worker（worker，随包上传到远程主机运行）。

本包不强制导入 paramiko：ssh.py 内部延迟/可选导入，
缺少 paramiko 时其它子命令不受影响，只有 node 相关功能报错。
"""
