# -*- coding: utf-8 -*-
"""shared-brain：给多个 AI 客户端用的共享长期记忆层。

三层结构：
  审计层   events.jsonl         只追加、可人工 grep、永不删改
  检索层   shared_brain.db       FTS5 关键词 + 向量语义 + RRF 融合 + 启发式重排
  散文层   archives 表           长文档按语义切块，补结构化事件覆盖不到的成段论述

治理纪律与协议见 docs/protocol.md。
"""

__version__ = "0.1.0"

from . import config  # noqa: F401
