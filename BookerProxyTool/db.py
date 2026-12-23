#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""数据库会话与常用增删查操作。"""

import os
from os import path
from contextlib import contextmanager
from datetime import datetime

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from .model import Base, Proxy, RemoteNode

# 默认数据库文件（sqlite）位于当前工作目录。
DEFAULT_DB = path.join(os.getcwd(), 'proxy.db')
_engine = None
_Session = None

# 远程节点支持的任务类型。
NODE_TASKS = ('crawl', 'scan', 'crawl+scan')


def init_db(dbpath=DEFAULT_DB):
    """初始化引擎并建表，返回 sessionmaker。"""
    global _engine, _Session
    _engine = create_engine(f'sqlite:///{dbpath}', future=True)
    Base.metadata.create_all(_engine)
    _Session = sessionmaker(bind=_engine, future=True)
    return _Session


@contextmanager
def get_session(dbpath=DEFAULT_DB):
    """上下文管理器，进入时打开会话，退出时提交（异常则回滚）。"""
    if _Session is None:
        init_db(dbpath)
    sess = _Session()
    try:
        yield sess
        sess.commit()
    except Exception:
        sess.rollback()
        raise
    finally:
        sess.close()


def add_proxy(sess, proto, host, port, **kw):
    """插入一个代理，已存在则更新其附加字段并返回，否则新建。

    返回 (proxy, created)：created 为 True 表示新建，False 表示更新。
    """
    p = sess.execute(
        select(Proxy).where(
            Proxy.proto == proto, Proxy.host == host, Proxy.port == port
        )
    ).scalar_one_or_none()
    if p is not None:
        for k, v in kw.items():
            if hasattr(p, k):
                setattr(p, k, v)
        return p, False
    p = Proxy(proto=proto, host=host, port=port, **kw)
    sess.add(p)
    return p, True


def all_proxies(sess):
    "取出全部代理。"
    return sess.execute(select(Proxy)).scalars().all()


def count_proxies(sess):
    "统计代理数量。"
    return sess.query(Proxy).count()


def delete_proxy(sess, p):
    "删除一个代理。"
    sess.delete(p)


def delete_proxies(sess, ps):
    "批量删除代理。"
    for p in ps:
        sess.delete(p)


def add_node(sess, name, host, port=22, user='root', password_env=None,
             key_file=None, remote_dir='~/bookerproxy', python='python3',
             task='crawl', interval=300, script_args='', force=False):
    """添加远程节点。

    同名节点默认拒绝（抛 ValueError），force=True 时先删后建。
    注意：密码不落库，只记录 password_env（环境变量名）或 key_file（私钥路径）。
    """
    if task not in NODE_TASKS:
        raise ValueError(f'不支持的任务类型：{task}（支持 {" / ".join(NODE_TASKS)}）')
    existing = get_node(sess, name)
    if existing is not None:
        if not force:
            raise ValueError(f'节点已存在：{name}（需要覆盖时使用 force）')
        sess.delete(existing)
        sess.flush()
    n = RemoteNode(name=name, host=host, port=port, user=user,
                   password_env=password_env, key_file=key_file,
                   remote_dir=remote_dir, python=python, task=task,
                   interval=interval, script_args=script_args)
    sess.add(n)
    sess.flush()
    return n


def get_node(sess, name):
    "按名字取节点，不存在返回 None。"
    return sess.execute(
        select(RemoteNode).where(RemoteNode.name == name)
    ).scalar_one_or_none()


def list_nodes(sess, names=None):
    "列出全部节点，或只列出给定的名字（按名字排序）。"
    q = select(RemoteNode).order_by(RemoteNode.name)
    if names:
        q = q.where(RemoteNode.name.in_(names))
    return sess.execute(q).scalars().all()


def update_node(sess, name, **fields):
    """更新节点字段；id/name/created_at 不允许改。节点不存在抛 ValueError。"""
    n = get_node(sess, name)
    if n is None:
        raise ValueError(f'节点不存在：{name}')
    for k, v in fields.items():
        if k in ('id', 'name', 'created_at'):
            continue
        setattr(n, k, v)
    n.updated_at = datetime.now()
    sess.flush()
    return n


def delete_node(sess, name):
    "删除节点，返回是否删掉了记录。"
    n = get_node(sess, name)
    if n is None:
        return False
    sess.delete(n)
    sess.flush()
    return True


def bulk_upsert_proxies(sess, proxies, **kw):
    """批量 upsert 代理，按 (proto, host, port) 去重。

    proxies 为 (proto, host, port) 序列（批内重复只保留首个），
    kw 中的附加字段会写入全部记录。
    返回 (inserted, updated, skipped)：新入库 / 已存在且更新 / 已存在且跳过。
    """
    seen = []
    d = {}
    for k in proxies:
        t = tuple(k)
        if t not in d:
            d[t] = True
            seen.append(t)
    inserted = updated = skipped = 0
    for proto, host, port in seen:
        _, created = add_proxy(sess, proto, host, port, **kw)
        if created:
            inserted += 1
        elif kw:
            updated += 1
        else:
            skipped += 1
    return inserted, updated, skipped
