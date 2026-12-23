#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""pytest 根配置：保证 import 走源码目录，避免用到过期的 site-packages 副本。"""

import os
import sys

_REPO = os.path.dirname(os.path.abspath(__file__))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
