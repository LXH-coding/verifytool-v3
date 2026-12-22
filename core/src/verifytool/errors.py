"""核心层共享异常。"""
from __future__ import annotations


class CancelledError(RuntimeError):
    """长任务被用户取消（RPC cancel / should_cancel 回调）。"""
