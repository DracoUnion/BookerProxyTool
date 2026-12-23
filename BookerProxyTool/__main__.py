#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import sys
import logging

from . import __version__
from . import scan, crawl, forward, test, click, node




def setup_debug_logging(args):
    """若 args.debug (--debug/-D) 开启，把所有 BookerProxyTool 子模块的 logger 调至 DEBUG 级别，
    并在根日志器上挂一个 stderr 处理器，以便调试输出可见。"""
    if not getattr(args, "debug", False):
        return

    import logging

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter("%(name)s:%(levelname)s: %(message)s"))
        root.addHandler(handler)

    prefix = "BookerProxyTool."
    for name, logger in logging.Logger.manager.loggerDict.items():
        if isinstance(logger, logging.Logger) and name.startswith(prefix):
            logger.setLevel(logging.DEBUG)
    logging.getLogger("BookerProxyTool").setLevel(logging.DEBUG)


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        prog='BookerProxyTool', description='iBooker 代理工具',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('-v', '--version', action='version',
                        version=f'BookerProxyTool version: {__version__}')
    parser.set_defaults(func=lambda x: parser.print_help())
    subparsers = parser.add_subparsers()

    scan.reg_subparser(subparsers)
    crawl.reg_subparser(subparsers)
    forward.reg_subparser(subparsers)
    test.reg_subparser(subparsers)
    click.reg_subparser(subparsers)
    node.reg_subparser(subparsers)

    args = parser.parse_args()
    setup_debug_logging(args)
    args.func(args)


if __name__ == '__main__':
    main()
