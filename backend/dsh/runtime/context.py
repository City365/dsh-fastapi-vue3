"""Cordis-equivalent Python plugin runtime: Context, reversible effects, DI, and waterfalls.

Mirrors the runtime mechanics of ``@deepseek-ai/cordis`` in Python + asyncio:
- ``ctx.effect(cleanup)`` registers reversible work unwound in LIFO order on dispose.
- ``ctx.provide(key, service)`` / ``ctx.inject(deps, fn)`` activate dependent scopes
  automatically when all dependencies become available and dispose them when withdrawn.
- ``ctx.on`` / ``ctx.emit`` / ``ctx.serial`` / ``ctx.waterfall`` provide broadcast,
  serial async, and delegating waterfall extension points.
- ``ctx.plugin(fn, config)`` mounts a plugin into a child scope that can be hot-reloaded.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
import inspect
import logging
from typing import Any

_LOG = logging.getLogger("dsh.runtime")

Disposer = Callable[[], None]
AsyncDisposer = Callable[[], Awaitable[None] | None]


@dataclass
class _InjectionWatcher:
    deps: tuple[str, ...]
    callback: Callable[["Context"], Any]
    parent: "Context"
    active_scope: "Context | None" = None


class Context:
    """Hierarchical plugin context owning services, events, scopes, and effects."""

    def __init__(
        self,
        *,
        parent: "Context | None" = None,
        isolated_services: Iterable[str] = (),
        label: str = "root",
    ) -> None:
        self._parent = parent
        self._root: Context = parent._root if parent is not None else self
        self._label = label
        self._isolated: frozenset[str] = frozenset(isolated_services)
        self._services: dict[str, Any] = {}
        self._listeners: dict[str, list[Callable[..., Any]]] = {}
        self._waterfalls: dict[str, list[Callable[..., Any]]] = {}
        self._effects: list[tuple[str, AsyncDisposer]] = []
        self._children: list[Context] = []
        self._watchers: list[_InjectionWatcher] = []
        self._disposed = False
        if parent is not None:
            parent._children.append(self)

    @property
    def root(self) -> "Context":
        """The root context of this plugin tree."""
        return self._root

    @property
    def disposed(self) -> bool:
        """Whether this scope has been disposed."""
        return self._disposed

    @property
    def label(self) -> str:
        """Human-readable scope label for diagnostics."""
        return self._label

    # -- scoping & effects ------------------------------------------------

    def fork(self, *, label: str = "scope", isolate: Iterable[str] = ()) -> "Context":
        """Create a child scope whose lifecycle is bound to this context."""
        if self._disposed:
            raise RuntimeError(f"cannot fork disposed context {self._label!r}")
        return Context(parent=self, isolated_services=isolate, label=label)

    def effect(self, cleanup: AsyncDisposer, label: str = "effect") -> Disposer:
        """Register a reversible cleanup callback run when this scope disposes.

        Also accepts a setup-style registration: pass the disposer returned by
        a registry directly to ``ctx.effect(disposer)``.
        """
        if self._disposed:
            # Already disposed: unwind immediately so no registration leaks.
            self._invoke_cleanup(label, cleanup)
            return lambda: None
        entry = (label, cleanup)
        self._effects.append(entry)

        def cancel() -> None:
            if entry in self._effects:
                self._effects.remove(entry)
                self._invoke_cleanup(label, cleanup)

        return cancel

    def plugin(
        self,
        plugin_fn: Callable[..., Any],
        config: Any = None,
        *,
        label: str | None = None,
        isolate: Iterable[str] = (),
    ) -> "Context":
        """Mount one plugin callable into a dedicated child scope."""
        scope = self.fork(label=label or getattr(plugin_fn, "__name__", "plugin"), isolate=isolate)
        params = inspect.signature(plugin_fn).parameters
        if len(params) >= 2:
            result = plugin_fn(scope, config)
        else:
            result = plugin_fn(scope)
        if inspect.isawaitable(result):
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(result)
                scope.effect(lambda: task.cancel() if not task.done() else None, f"{scope.label}:task")
            except RuntimeError:
                pass
        return scope

    async def dispose_async(self) -> None:
        """Dispose this scope, all children, and all effects in reverse (LIFO) order."""
        if self._disposed:
            return
        self._disposed = True
        if self._parent is not None and self in self._parent._children:
            self._parent._children.remove(self)

        # Dispose children newest-first.
        for child in reversed(list(self._children)):
            await child.dispose_async()
        self._children.clear()

        # Cancel watchers owned by this scope.
        for watcher in list(self._watchers):
            if watcher in self._root._watchers:
                self._root._watchers.remove(watcher)
            if watcher.active_scope is not None:
                await watcher.active_scope.dispose_async()
                watcher.active_scope = None
        self._watchers.clear()

        # Unwind effects in LIFO order.
        for label, cleanup in reversed(self._effects):
            try:
                res = cleanup()
                if inspect.isawaitable(res):
                    await res
            except (Exception, SystemExit, asyncio.CancelledError):  # noqa: BLE001 - teardown isolates each effect
                _LOG.exception("effect cleanup failed (%s)", label)
        self._effects.clear()

        # Withdraw services provided by this scope.
        withdrawn = list(self._services.keys())
        self._services.clear()
        for key in withdrawn:
            self._notify_service_change(key)

    def dispose(self) -> None:
        """Synchronous dispose for non-async callers; schedules async cleanups when needed."""
        if self._disposed:
            return
        self._disposed = True
        if self._parent is not None and self in self._parent._children:
            self._parent._children.remove(self)

        for child in reversed(list(self._children)):
            child.dispose()
        self._children.clear()

        for watcher in list(self._watchers):
            if watcher in self._root._watchers:
                self._root._watchers.remove(watcher)
            if watcher.active_scope is not None:
                watcher.active_scope.dispose()
                watcher.active_scope = None
        self._watchers.clear()

        for label, cleanup in reversed(self._effects):
            self._invoke_cleanup(label, cleanup)
        self._effects.clear()

        withdrawn = list(self._services.keys())
        self._services.clear()
        for key in withdrawn:
            self._notify_service_change(key)

    def _invoke_cleanup(self, label: str, cleanup: AsyncDisposer) -> None:
        try:
            res = cleanup()
            if inspect.isawaitable(res):
                try:
                    asyncio.get_running_loop().create_task(res)
                except RuntimeError:
                    pass
        except (Exception, SystemExit, asyncio.CancelledError):  # noqa: BLE001 - teardown isolates each effect
            _LOG.exception("effect cleanup failed (%s)", label)

    # -- service DI -------------------------------------------------------

    def _owner_for_service(self, key: str) -> "Context":
        """Locate the realm owning ``key`` (nearest isolating ancestor or root)."""
        cursor: Context | None = self
        while cursor is not None:
            if key in cursor._isolated:
                return cursor
            cursor = cursor._parent
        return self._root

    def provide(self, key: str, service: Any) -> Disposer:
        """Register a service into the owning realm and activate waiting injectors."""
        if self._disposed:
            raise RuntimeError(f"cannot provide service {key!r} on disposed context")
        owner = self._owner_for_service(key)
        owner._services[key] = service
        self._notify_service_change(key)

        def withdraw() -> None:
            if owner._services.get(key) is service:
                del owner._services[key]
                self._notify_service_change(key)

        return self.effect(withdraw, f"service:{key}")

    def get(self, key: str, default: Any = None) -> Any:
        """Resolve a service by walking up the scope chain."""
        cursor: Context | None = self
        while cursor is not None:
            if key in cursor._services:
                return cursor._services[key]
            if key in cursor._isolated:
                return default
            cursor = cursor._parent
        return default

    def has(self, key: str) -> bool:
        """Return whether ``key`` is currently provided in this scope."""
        return self.get(key) is not None

    def inject(self, deps: Sequence[str], callback: Callable[["Context"], Any]) -> Disposer:
        """Activate ``callback`` in a child scope whenever every service in ``deps`` is present."""
        watcher = _InjectionWatcher(deps=tuple(deps), callback=callback, parent=self)
        self._watchers.append(watcher)
        if self._root is not self:
            self._root._watchers.append(watcher)
        self._evaluate_watcher(watcher)

        def dispose_watcher() -> None:
            if watcher in self._watchers:
                self._watchers.remove(watcher)
            if watcher in self._root._watchers:
                self._root._watchers.remove(watcher)
            if watcher.active_scope is not None:
                watcher.active_scope.dispose()
                watcher.active_scope = None

        return self.effect(dispose_watcher, f"inject:{','.join(deps)}")

    def _evaluate_watcher(self, watcher: _InjectionWatcher) -> None:
        if watcher.parent.disposed:
            return
        ready = all(watcher.parent.has(dep) for dep in watcher.deps)
        if ready and watcher.active_scope is None:
            scope = watcher.parent.fork(label=f"inject({','.join(watcher.deps)})")
            watcher.active_scope = scope
            try:
                result = watcher.callback(scope)
                if inspect.isawaitable(result):
                    try:
                        task = asyncio.get_running_loop().create_task(result)
                        scope.effect(lambda: task.cancel() if not task.done() else None, "inject:task")
                    except RuntimeError:
                        pass
            except Exception:  # noqa: BLE001
                _LOG.exception("inject callback failed for deps %s", watcher.deps)
                scope.dispose()
                watcher.active_scope = None
        elif not ready and watcher.active_scope is not None:
            active = watcher.active_scope
            watcher.active_scope = None
            active.dispose()

    def _notify_service_change(self, key: str) -> None:
        for watcher in list(self._root._watchers):
            if key in watcher.deps:
                self._evaluate_watcher(watcher)

    # -- events & waterfalls ----------------------------------------------

    def on(self, event: str, listener: Callable[..., Any]) -> Disposer:
        """Subscribe to a broadcast or serial event; automatically removed on dispose."""
        bucket = self._root._listeners.setdefault(event, [])
        bucket.append(listener)

        def remove() -> None:
            if listener in bucket:
                bucket.remove(listener)

        return self.effect(remove, f"on:{event}")

    def emit(self, event: str, *args: Any, **kwargs: Any) -> None:
        """Synchronously broadcast an event to every registered listener."""
        for listener in tuple(self._root._listeners.get(event, ())):
            try:
                listener(*args, **kwargs)
            except Exception:  # noqa: BLE001 - isolate listener failures
                _LOG.exception("event listener failed for %s", event)

    async def serial(self, event: str, *args: Any, **kwargs: Any) -> None:
        """Run every listener for ``event`` sequentially in registration order."""
        for listener in tuple(self._root._listeners.get(event, ())):
            res = listener(*args, **kwargs)
            if inspect.isawaitable(res):
                await res

    def waterfall_on(self, event: str, listener: Callable[..., Awaitable[Any]]) -> Disposer:
        """Register a Cordis-style waterfall interceptor (must call ``await next()`` to delegate)."""
        bucket = self._root._waterfalls.setdefault(event, [])
        bucket.append(listener)

        def remove() -> None:
            if listener in bucket:
                bucket.remove(listener)

        return self.effect(remove, f"waterfall:{event}")

    async def waterfall(
        self,
        event: str,
        payload: Any,
        *,
        terminal: Callable[[Any], Awaitable[Any] | Any],
    ) -> Any:
        """Run waterfall interceptors for ``event``, ending at ``terminal(payload)``.

        Each interceptor has signature ``async def fn(payload, next)``. Calling
        ``await next()`` (or ``await next(modified_payload)``) delegates down the
        chain; returning without calling ``next`` short-circuits the chain.
        """
        chain = list(self._root._waterfalls.get(event, ()))

        async def dispatch(index: int, current: Any) -> Any:
            if index >= len(chain):
                res = terminal(current)
                return await res if inspect.isawaitable(res) else res

            interceptor = chain[index]

            async def call_next(override: Any = _SENTINEL) -> Any:
                next_payload = current if override is _SENTINEL else override
                return await dispatch(index + 1, next_payload)

            res = interceptor(current, call_next)
            return await res if inspect.isawaitable(res) else res

        return await dispatch(0, payload)


_SENTINEL = object()
