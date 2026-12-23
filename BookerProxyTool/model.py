#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""数据库模型。

使用 SQLAlchemy 声明式 ORM 定义代理表。主键为自增 id，
(proto, host, port) 组成唯一约束，保证同一个代理不会重复入库。
"""

from datetime import datetime

from sqlalchemy import (
    Column, Integer, String, Float, DateTime,
    UniqueConstraint,
)
from sqlalchemy.orm import declarative_base

Base = declarative_base()


class Proxy(Base):
    """一条代理记录。

    proto 为协议（http/https/socks4/socks5/socks5h），host:port 为地址，
    latency 为最近一次检测的耗时（秒），last_ok 为最近一次检测成功的时间。
    """

    __tablename__ = 'proxy'

    id = Column(Integer, primary_key=True)
    proto = Column(String(16), nullable=False, default='http')
    host = Column(String(64), nullable=False)
    port = Column(Integer, nullable=False)
    country = Column(String(64))
    anonymity = Column(String(16))
    source = Column(String(255))
    latency = Column(Float)
    last_ok = Column(DateTime)
    created = Column(DateTime, default=datetime.now)

    __table_args__ = (
        UniqueConstraint('proto', 'host', 'port', name='uq_proxy'),
    )

    def url(self):
        """返回 requests/camoufox 可直接使用的代理 URL。"""
        return f'{self.proto}://{self.host}:{self.port}'

    def __repr__(self):
        return f'<Proxy {self.url()}>'


class RemoteNode(Base):
    """一台可通过 SSH 登录的远程 Linux 主机配置。

    安全约束：不存明文密码。password_env 记录保存密码的环境变量名，
    key_file 记录本地私钥路径；运行时按 key_file > 密码 的顺序解析凭证。
    """

    __tablename__ = 'remote_nodes'

    id = Column(Integer, primary_key=True)
    name = Column(String(64), nullable=False, unique=True)
    host = Column(String(255), nullable=False)
    port = Column(Integer, nullable=False, default=22)
    user = Column(String(64), nullable=False, default='root')
    password_env = Column(String(64), nullable=True)
    key_file = Column(String(255), nullable=True)
    remote_dir = Column(String(255), nullable=False, default='~/bookerproxy')
    python = Column(String(64), nullable=False, default='python3')
    task = Column(String(32), nullable=False, default='crawl')
    interval = Column(Integer, nullable=False, default=300)
    script_args = Column(String(512), nullable=False, default='')
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    def __repr__(self):
        return f'<RemoteNode {self.name} {self.host}:{self.port}>'
