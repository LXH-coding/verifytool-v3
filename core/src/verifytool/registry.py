"""可插拔注册表：parser / extractor / validator 按名注册，新增能力不改比对逻辑。"""
from __future__ import annotations

from typing import Any, Callable


class Registry:
    """极简注册表。支持 ``@reg.register("key")`` 装饰器或 ``reg.add("key", fn)``。"""

    def __init__(self, name: str):
        self.name = name
        self._items: dict[str, Any] = {}
        self._order: list[str] = []

    def register(self, key: str):
        def deco(fn):
            self.add(key, fn)
            return fn
        return deco

    def add(self, key: str, fn: Any) -> None:
        if key not in self._items:
            self._order.append(key)
        self._items[key] = fn

    def get(self, key: str) -> Any:
        return self._items.get(key)

    def __contains__(self, key: str) -> bool:
        return key in self._items

    def keys(self) -> list[str]:
        return list(self._order)

    def items(self) -> list[tuple[str, Any]]:
        return [(k, self._items[k]) for k in self._order]

    def clear(self) -> None:
        self._items.clear()
        self._order.clear()


# 全局注册表实例（各模块导入时注册）
PARSERS = Registry("parser")
EXTRACTORS = Registry("extractor")
VALIDATORS = Registry("validator")
