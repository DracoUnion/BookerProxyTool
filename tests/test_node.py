#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""node 子命令单元测试（不依赖真实 SSH，mock paramiko / SFTP）。

覆盖任务书第 10 节要求：
- RemoteNode CRUD 与唯一约束
- node 二级参数解析（含 --password-env / --task 校验）
- 状态解析函数（running/stopped/not_deployed/unreachable）
- stop 命令字符串生成与 shlex.quote 转义
- PID 校验逻辑（cmdline 匹配/不匹配）
- result --import 解析与去重（临时 SQLite）
- 错误路径：认证失败、文件缺失、venv 初始化失败、部分节点失败退出码
- 并发执行时单节点异常不影响其他节点
"""

import argparse
import shlex
from types import SimpleNamespace

import pytest

from BookerProxyTool import db, node
from BookerProxyTool.remote import deploy, ssh, task


# ---------------------------------------------------------------- helpers


def fresh_db(tmp_path):
    """初始化临时 SQLite，返回 (session, dbpath)。"""
    p = str(tmp_path / 't.db')
    sessionmaker = db.init_db(p)
    return sessionmaker(), p


class FakeSFTP:
    def __init__(self, files=None):
        self.files = dict(files or {})

    def get(self, remote, local):
        with open(local, 'wb') as f:
            f.write(self.files[remote])

    def put(self, local, remote):
        with open(local, 'rb') as f:
            self.files[remote] = f.read()

    def close(self):
        pass


class FakeConn:
    """可脚本化 exec_cmd 响应的假连接（替代 paramiko.SSHClient）。"""

    def __init__(self, responder=None, files=None, home='/home/user'):
        self.exec_cmds = []
        self._responder = responder
        self._sftp = FakeSFTP(files)
        self._home = home

    def sftp_home(self):
        return self._home

    def sftp_path(self, p):
        return p if not p.startswith('~') else self._home + p[1:]

    def exec_cmd(self, cmd, timeout=60):
        self.exec_cmds.append(cmd)
        if self._responder:
            return self._responder(cmd)
        return (0, '', '')

    def sftp_put(self, local, remote):
        self._sftp.put(local, self.sftp_path(remote))

    def sftp_get(self, remote, local):
        self._sftp.get(self.sftp_path(remote), local)

    def close(self):
        pass


def make_parser():
    "复刻 __main__ 的解析器构造，注册 node 子命令。"
    p = argparse.ArgumentParser(prog='BookerProxyTool')
    subs = p.add_subparsers()
    node.reg_subparser(subs)
    return p


def mk_node(**kw):
    base = dict(name='w', host='1.2.3.4', port=22, user='root',
                password_env=None, key_file=None, remote_dir='~/bookerproxy',
                python='python3', task='crawl', interval=300, script_args='')
    base.update(kw)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------- CRUD


def test_remote_node_crud_and_unique(tmp_path):
    sess, _ = fresh_db(tmp_path)
    n = db.add_node(sess, 'w1', 'h1')
    assert n.name == 'w1' and n.host == 'h1'
    # 唯一约束：同名默认拒绝
    with pytest.raises(ValueError):
        db.add_node(sess, 'w1', 'h2')
    # force 覆盖
    db.add_node(sess, 'w1', 'h9', force=True)
    assert db.get_node(sess, 'w1').host == 'h9'
    # list / update / delete
    db.add_node(sess, 'w2', 'h3')
    assert [x.name for x in db.list_nodes(sess)] == ['w1', 'w2']
    assert [x.name for x in db.list_nodes(sess, names=['w2'])] == ['w2']
    db.update_node(sess, 'w1', task='scan')
    assert db.get_node(sess, 'w1').task == 'scan'
    assert db.delete_node(sess, 'w2') is True
    assert db.delete_node(sess, 'w2') is False
    assert [x.name for x in db.list_nodes(sess)] == ['w1']
    sess.close()


def test_add_node_rejects_bad_task(tmp_path):
    sess, _ = fresh_db(tmp_path)
    with pytest.raises(ValueError):
        db.add_node(sess, 'x', 'h', task='bogus')
    sess.close()


def test_bulk_upsert_dedup_and_counts(tmp_path):
    sess, _ = fresh_db(tmp_path)
    # 批内重复只算一次；无 kw 时已存在记 skipped
    ins, upd, skip = db.bulk_upsert_proxies(
        sess, [('http', '1.1.1.1', 80), ('http', '1.1.1.1', 80),
               ('socks5', '2.2.2.2', 1080)])
    assert (ins, upd, skip) == (2, 0, 0)
    # 再次导入已存在键 + 带 kw：记 updated
    ins, upd, skip = db.bulk_upsert_proxies(
        sess, [('http', '1.1.1.1', 80)], source='node:w1')
    assert (ins, upd, skip) == (0, 1, 0)
    # 去重键为 (proto, host, port)：不同 proto 是新记录
    ins, upd, skip = db.bulk_upsert_proxies(sess, [('https', '1.1.1.1', 80)])
    assert ins == 1
    sess.close()


# ---------------------------------------------------------------- 参数解析


def test_node_add_argparse():
    p = make_parser()
    a = p.parse_args(['node', 'add', '--name', 'w', '--host', 'h',
                     '--password-env', 'BPT_PW', '--task', 'scan',
                     '--interval', '60'])
    assert a.node_action == 'add'
    assert a.name == 'w' and a.host == 'h'
    assert a.password_env == 'BPT_PW' and a.task == 'scan' and a.interval == 60


def test_node_add_task_choice_rejected():
    p = make_parser()
    with pytest.raises(SystemExit):
        p.parse_args(['node', 'add', '--name', 'w', '--host', 'h',
                      '--task', 'bogus'])


def test_node_result_import_flag():
    p = make_parser()
    a = p.parse_args(['node', 'result', 'w1', '--import', '--print'])
    assert a.node_action == 'result'
    assert a.import_ is True and a.print_ is True
    assert a.names == ['w1']


def test_node_stop_timeout_default_is_stop_wait():
    p = make_parser()
    a = p.parse_args(['node', 'stop', 'w1'])
    # stop 的 --timeout 语义是 SIGTERM 等待秒数（默认 10），非 SSH 连接超时
    assert a.timeout == node.DEFAULT_STOP_TIMEOUT
    # stop 解析器仍带认证参数，且不与等待超时冲突
    assert hasattr(a, 'strict_host_key')


def test_node_bare_shows_help():
    p = make_parser()
    a = p.parse_args(['node'])
    assert a.node_action is None
    assert callable(a.func)


# ---------------------------------------------------------------- 状态解析


def test_parse_status_output_running():
    out = "STATE=running\nPID=1234\nLINES=1080\n"
    assert task.parse_status_output(out) == \
        {'state': 'running', 'pid': 1234, 'lines': 1080}


def test_parse_status_output_other_states():
    assert task.parse_status_output("STATE=not_deployed\n")['state'] \
        == 'not_deployed'
    assert task.parse_status_output("STATE=stopped\n") == \
        {'state': 'stopped', 'pid': None, 'lines': None}
    assert task.parse_status_output("")['state'] == 'unknown'
    # unreachable 由调用方（list --check 捕获 SSH 异常）产出，
    # task 层状态枚举只含 4 种：
    for s in ('not_deployed', 'stopped', 'running', 'unknown'):
        assert task.parse_status_output(f'STATE={s}\n')['state'] == s
    # 脏数据不崩溃
    bad = task.parse_status_output("PID=abc\nLINES=xyz\n")
    assert bad['pid'] is None and bad['lines'] is None


# ---------------------------------------------------------------- 转义 / PID 校验


def test_q_tilde_and_quoting():
    # ~ 展开交给 shell（$HOME 前缀 + 原样保留 /），其余按 shlex.quote 处理
    assert ssh.q('~/bookerproxy') == '$HOME/bookerproxy'
    assert ssh.q('~/my dir') == '$HOME' + shlex.quote('/my dir')
    assert ssh.q('~/') == '$HOME/'
    assert ssh.q('/abs/path') == '/abs/path'
    assert shlex.quote('a b') == ssh.q('a b')  # 含空格必须被引号包裹


def test_pid_cmdline_match():
    marker = task.WORKER_MARKER
    assert task.pid_cmdline_matches(f'python -m {marker} --task crawl')
    assert not task.pid_cmdline_matches('nginx: master process')
    assert not task.pid_cmdline_matches('')
    assert not task.pid_cmdline_matches(None)


def test_stop_command_string_generation_and_quote():
    "stop 生成的远程命令必须把含空格路径正确 shlex.quote。"
    n = mk_node(remote_dir='~/bp x')
    conn = FakeConn(responder=lambda c: (0, '', ''))
    ok, msg = task.stop_node(conn, n, timeout=1)
    assert ok is True and '未在运行' in msg
    joined = ' ;; '.join(conn.exec_cmds)
    # 路径含空格：必须整体带引号出现，不能按词拆分
    assert f"$HOME{shlex.quote('/bp x/task.pid')}" in joined
    assert any(c.startswith('cat ') for c in conn.exec_cmds)
    assert any(c.startswith('rm -f') for c in conn.exec_cmds)


# ---------------------------------------------------------------- stop 行为


def _stop_responder(kind):
    if kind == 'sigterm':
        seq = iter([0, 0, 1])  # 初始存活 / 轮询1存活 / 轮询2死亡
        marker = task.WORKER_MARKER

        def r(cmd):
            if cmd.startswith('cat '):
                return (0, '1234\n', '')
            if 'cmdline' in cmd and 'tr ' in cmd:
                return (0, f'python -m {marker} --task crawl', '')
            if cmd.startswith('test -d /proc/'):
                return (next(seq), '', '')
            return (0, '', '')
        return r
    if kind == 'mismatch':
        def r(cmd):
            if cmd.startswith('cat '):
                return (0, '1234\n', '')
            if 'cmdline' in cmd and 'tr ' in cmd:
                return (0, 'nginx: master process', '')
            return (0, '', '')
        return r
    # noid：pid 文件为空
    def r(cmd):
        if cmd.startswith('cat '):
            return (0, '', '')
        return (0, '', '')
    return r


def test_stop_sigterm_success(monkeypatch):
    monkeypatch.setattr(task.time, 'sleep', lambda *_: None)
    conn = FakeConn(responder=_stop_responder('sigterm'))
    ok, msg = task.stop_node(conn, mk_node(), timeout=10)
    assert ok is True and 'SIGTERM' in msg
    assert any('kill -TERM' in c for c in conn.exec_cmds)
    assert not any('kill -KILL' in c for c in conn.exec_cmds)
    assert any('rm -f' in c for c in conn.exec_cmds)  # 清理 pid 文件


def test_stop_sigkill_on_timeout(monkeypatch):
    monkeypatch.setattr(task.time, 'sleep', lambda *_: None)
    seq = iter([0, 0, 1])  # 初始存活 / 轮询存活 / KILL 后死亡
    marker = task.WORKER_MARKER

    def r(cmd):
        if cmd.startswith('cat '):
            return (0, '1234\n', '')
        if 'cmdline' in cmd and 'tr ' in cmd:
            return (0, f'python -m {marker}', '')
        if cmd.startswith('test -d /proc/'):
            return (next(seq), '', '')
        return (0, '', '')

    conn = FakeConn(responder=r)
    ok, msg = task.stop_node(conn, mk_node(), timeout=1)
    assert ok is True and 'SIGKILL' in msg
    assert any('kill -KILL' in c for c in conn.exec_cmds)


def test_stop_pid_mismatch_does_not_kill(monkeypatch):
    monkeypatch.setattr(task.time, 'sleep', lambda *_: None)
    conn = FakeConn(responder=_stop_responder('mismatch'))
    ok, msg = task.stop_node(conn, mk_node(), timeout=10)
    assert ok is True
    assert '不匹配' in msg
    # 关键安全属性：PID 不归属 worker 时绝不发送 kill
    assert not any('kill -' in c for c in conn.exec_cmds)
    assert any('rm -f' in c for c in conn.exec_cmds)  # 仅清理 pid 文件


def test_stop_no_pidfile(monkeypatch):
    monkeypatch.setattr(task.time, 'sleep', lambda *_: None)
    conn = FakeConn(responder=_stop_responder('noid'))
    ok, msg = task.stop_node(conn, mk_node(), timeout=10)
    assert ok is True and '未在运行' in msg
    assert not any('kill -' in c for c in conn.exec_cmds)


# ---------------------------------------------------------------- result 导入


def test_parse_proxy_line_rules():
    assert task.parse_proxy_line('1.2.3.4:8080') == ('http', '1.2.3.4', 8080)
    assert task.parse_proxy_line('socks5://5.6.7.8:1080') == \
        ('socks5', '5.6.7.8', 1080)
    assert task.parse_proxy_line('1.2.3.4:0') is None       # 端口 0 非法
    assert task.parse_proxy_line('1.2.3.4:70000') is None   # 越界
    assert task.parse_proxy_line('garbage') is None
    assert task.parse_proxy_line('1.2.3.4:80', default_proto='socks5') \
        == ('socks5', '1.2.3.4', 80)


def test_result_import_parse_and_dedup(tmp_path):
    lines = [
        '1.2.3.4:8080',            # -> http
        'socks5://5.6.7.8:1080',   # -> socks5
        'http://1.2.3.4:8080',     # 与第 1 行同键
        'socks5://5.6.7.8:1080',   # 批内重复
        'not-a-proxy',             # 非法
        '999.1.1.1:99999',         # 端口越界 -> 非法
    ]
    data = '\n'.join(lines).encode('utf-8')
    remote = '/home/user/bookerproxy/output/proxies.txt'
    conn = FakeConn(files={remote: data},
                    responder=lambda c: (0, 'EXISTS\n', '')
                    if c.startswith('test -f ') else (0, '', ''))
    _, dbpath = fresh_db(tmp_path)
    res = task.fetch_result(conn, mk_node(name='w'),
                            output_dir=str(tmp_path), do_import=True,
                            dbpath=dbpath)
    assert res['lines'] == 2      # 去重后 2 个有效代理
    assert res['bad'] == 2       # 2 行非法
    assert res['imported'] == (2, 0, 0)
    # 本地文件保存了原始内容（含非法行，供人工排查）
    with open(res['file'], encoding='utf-8') as f:
        assert len([l for l in f if l.strip()]) == len(lines)
    # 库中确实有两个代理
    sess2, _ = fresh_db(tmp_path)
    assert db.count_proxies(sess2) == 2
    sess2.close()


def test_result_missing_remote_file(tmp_path):
    outdir = tmp_path / 'fetched'
    outdir.mkdir()
    conn = FakeConn(responder=lambda c: (0, '', ''))  # 不返回 EXISTS
    with pytest.raises(task.ResultMissing):
        task.fetch_result(conn, mk_node(name='w'), output_dir=str(outdir))
    # 不得创建空文件
    assert not list(outdir.iterdir())


# ---------------------------------------------------------------- 错误路径


def test_auth_failure_raises_runtimeerror(monkeypatch):
    import paramiko

    class _Client:
        def set_missing_host_key_policy(self, policy):
            pass

        def load_system_host_keys(self):
            pass

        def connect(self, **kw):
            raise paramiko.AuthenticationException('auth failed')

        def close(self):
            pass

    monkeypatch.setattr(ssh.paramiko, 'SSHClient', lambda: _Client())
    with pytest.raises(RuntimeError) as ei:
        ssh.NodeConn.connect('h', 22, 'root', password='x')
    assert '认证失败' in str(ei.value)


def test_missing_key_file_raises(tmp_path, monkeypatch):
    key = str(tmp_path / 'no_such_key.pem')
    with pytest.raises(FileNotFoundError):
        ssh.load_key(key)


def test_venv_init_failure_returns_error(monkeypatch):
    def boom(conn, node_, reinstall=False, timeout=600):
        raise deploy.DeployError('venv 初始化失败：pip not found')

    monkeypatch.setattr(deploy, 'ensure_venv', boom)
    monkeypatch.setattr(deploy, 'upload_source', lambda c, d, timeout=600: None)
    monkeypatch.setattr(task, 'get_status', lambda c, n_:
                        {'state': 'stopped', 'pid': None, 'lines': None})
    conn = FakeConn()
    ok, msg, pid = task.start_node(conn, mk_node())
    assert ok is False and pid is None and 'venv 初始化失败' in msg
    assert not any('nohup' in c for c in conn.exec_cmds)


def test_start_skip_when_running(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(deploy, 'upload_source', lambda c, d, timeout=600: None)
    monkeypatch.setattr(deploy, 'ensure_venv', lambda c, n, **k: False)
    monkeypatch.setattr(task, 'get_status', lambda c, n_:
                        {'state': 'running', 'pid': 4321, 'lines': 5})
    ok, msg, pid = task.start_node(conn, mk_node())
    assert ok is True and pid == 4321 and '跳过' in msg
    assert not any('nohup' in c for c in conn.exec_cmds)


def test_start_launch_failure_reports_log_tail(monkeypatch):
    "worker 1 秒内退出 → 返回失败并附日志尾部。"
    monkeypatch.setattr(deploy, 'upload_source', lambda c, d, timeout=600: None)
    monkeypatch.setattr(deploy, 'ensure_venv', lambda c, n, **k: False)
    monkeypatch.setattr(task, 'get_status', lambda c, n_:
                        {'state': 'stopped', 'pid': None, 'lines': None})

    def r(cmd):
        if cmd.startswith('nohup'):
            return (0, 'START_FAILED\n', '')
        if cmd.startswith('tail '):
            return (0, 'worker crash: ModuleNotFoundError\n', '')
        return (0, '', '')

    conn = FakeConn(responder=r)
    ok, msg, pid = task.start_node(conn, mk_node())
    assert ok is False and pid is None
    assert 'worker 启动后 1 秒内退出' in msg
    assert 'worker crash' in msg  # 日志尾部已附带


# ---------------------------------------------------------------- 并发隔离


def test_run_nodes_isolates_failures():
    "单节点异常不影响其他节点；结果保持输入顺序。"
    n1, n2, n3 = mk_node(name='a'), mk_node(name='b'), mk_node(name='c')

    def fn(n):
        if n.name == 'b':
            raise RuntimeError('boom')
        return f'ok-{n.name}'

    res = node._run_nodes([n1, n2, n3], fn, workers=2)
    assert [n.name for n, _ in res] == ['a', 'b', 'c']
    ok_map = {n.name: ok for n, (ok, _) in res}
    assert ok_map == {'a': True, 'b': False, 'c': True}
    for n, (ok, val) in res:
        if n.name == 'b':
            assert isinstance(val, RuntimeError)
        else:
            assert val == f'ok-{n.name}'


def test_finish_exit_code():
    "全部成功不退出；有失败时退出码 1。"
    node._finish(0, 3)
    with pytest.raises(SystemExit) as ei:
        node._finish(2, 3)
    assert ei.value.code == 1


def test_start_handle_forwards_args_not_typeerror(tmp_path, monkeypatch, capsys):
    "回归：_run_action 必须把 args 传给 fn（曾漏传导致 TypeError 而非连接错误）。"
    sess, dbpath = fresh_db(tmp_path)
    with db.get_session(dbpath) as s2:
        db.add_node(s2, 'dead', '127.0.0.1', port=1)  # 提交落盘
    sess.close()

    def fail(node_, args):
        raise RuntimeError('SSH 连接失败（模拟）')

    monkeypatch.setattr(node, '_start_one', fail)
    args = argparse.Namespace(
        names=['dead'], workers=2, db=dbpath, reinstall=False, no_upload=False,
        timeout=5, verbose=False, key_file=None, password=None,
        password_env=None, strict_host_key=False)
    with pytest.raises(SystemExit) as ei:
        node.start_handle(args)
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert '1/1 个节点失败' in err
    assert 'TypeError' not in err
    assert 'SSH 连接失败' in err
