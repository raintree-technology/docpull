"""PEP 562 lazy re-exports shared by the package ``__init__`` modules."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from importlib import import_module
from typing import Any


def lazy_exports(
    package: str,
    namespace: dict[str, Any],
    exports: Mapping[str, tuple[str, str]],
    public: Iterable[str],
) -> tuple[Callable[[str], Any], Callable[[], list[str]]]:
    """Return module ``__getattr__``/``__dir__`` that import ``exports`` on first access."""
    public_names = frozenset(public)

    def getattr_(name: str) -> Any:
        target = exports.get(name)
        if target is None:
            raise AttributeError(f"module {package!r} has no attribute {name!r}")
        module_name, attribute_name = target
        value = getattr(import_module(module_name, package), attribute_name)
        namespace[name] = value
        return value

    def dir_() -> list[str]:
        return sorted(set(namespace) | public_names)

    return getattr_, dir_
