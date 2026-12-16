"""LLM service: adapter registry plus one normalized streaming call.

1:1 port of the parts of ``packages/llm/llm/src/index.ts`` that the port keeps:
route registration, the provider/model catalogue, exact-route resolution, and
the terminal-failure normalization every consumer relies on.

Deviation: the TypeScript service is a Cordis service with a ``llm/stream``
waterfall and prepared-call handles. The port has one registry and one
``stream()`` entry point; there is no middleware chain, so an adapter failure is
converted straight into the terminal ``finish`` chunk.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Protocol, runtime_checkable

from pydantic import TypeAdapter

from ..contracts.errors import HarnessError
from ..contracts.llm import (
    AbortedFinishReason,
    ErrorFinishReason,
    FinishChunk,
    GenerateOptions,
    LlmFailure,
    LlmModelInfo,
    LlmProviderInfo,
    LlmResolvedModelInfo,
    StreamChunk,
)
from .abort import is_aborted, signal_of

__all__ = ["LlmAdapter", "LlmRuntime"]

_STREAM_CHUNK: TypeAdapter[StreamChunk] = TypeAdapter(StreamChunk)


@runtime_checkable
class LlmAdapter(Protocol):
    """One provider backend that streams model calls.

    :param provider: route id this adapter serves, e.g. ``"deepseek"``.
    :param name: display name shown by catalog consumers.
    """

    provider: str
    name: str

    def list_models(self) -> list[LlmModelInfo]:
        """List the models this adapter advertises for its route.

        :returns: discoverable models in adapter-preferred order.
        """
        ...

    def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        """Stream one model call as raw chunks.

        :param options: the fully assembled request.
        :returns: chunk stream ending in a terminal ``finish`` chunk.
        """
        ...


@dataclass
class _Registration:
    """One adapter bound to one provider route."""

    adapter: Any
    provider: LlmProviderInfo


def _normalize_failure(error: BaseException, signal: Any) -> FinishChunk:
    """Convert one adapter failure into the stream protocol's terminal chunk.

    :param error: the failure thrown while dispatching or iterating.
    :param signal: the caller's cancellation handle.
    :returns: an ``aborted`` finish when the caller cancelled, else ``error``.
    """
    if isinstance(error, HarnessError):
        details = error.details if isinstance(error.details, dict) else {}
        failure = LlmFailure(
            message=error.message,
            code=error.code,
            status=details.get("status"),
            providerRetryAfterMs=details.get("providerRetryAfterMs"),
            requestId=details.get("requestId"),
            offloadImages=details.get("offloadImages"),
        )
    else:
        failure = LlmFailure(message=str(error) or error.__class__.__name__, code="LLM_ERROR")
    if is_aborted(signal) or failure.code == "ABORTED":
        return FinishChunk(reason=AbortedFinishReason(failure=failure))
    return FinishChunk(reason=ErrorFinishReason(failure=failure))


class LlmRuntime:
    """Adapter registry and model catalogue for the ported agent loop."""

    def __init__(self) -> None:
        self._adapters: dict[str, _Registration] = {}

    # -- registration -----------------------------------------------------

    def register(self, adapter: LlmAdapter) -> Callable[[], None]:
        """Register one adapter for its route (all-or-nothing).

        :param adapter: the backend that streams calls for :attr:`LlmAdapter.provider`.
        :returns: the disposer releasing exactly this registration.
        :raises HarnessError: ``INVALID_ADAPTER`` for an empty/invalid route,
            ``DUPLICATE_ADAPTER`` when another adapter already owns it.
        """
        providers = _routes_of(adapter)
        prepared: list[_Registration] = []
        for provider in providers:
            if not isinstance(provider, str) or provider == "":
                raise HarnessError("adapter provider names must be non-empty", "INVALID_ADAPTER")
            if provider in self._adapters:
                raise HarnessError(
                    f'an adapter for provider "{provider}" is already registered',
                    "DUPLICATE_ADAPTER",
                )
            prepared.append(_Registration(adapter=adapter, provider=_provider_info(adapter, provider)))

        for registration in prepared:
            self._adapters[registration.provider.id] = registration

        def dispose() -> None:
            for registration in prepared:
                current = self._adapters.get(registration.provider.id)
                if current is registration:
                    del self._adapters[registration.provider.id]

        return dispose

    # -- catalogue --------------------------------------------------------

    def list_providers(self) -> list[LlmProviderInfo]:
        """Describe every registered provider route.

        :returns: provider metadata in registration order.
        """
        return [
            LlmProviderInfo(id=registration.provider.id, name=registration.provider.name)
            for registration in self._adapters.values()
        ]

    def list_models(self) -> list[LlmResolvedModelInfo]:
        """Resolve every advertised model across all registered routes.

        :returns: resolved model metadata in provider then adapter order.
        :raises HarnessError: ``INVALID_CATALOG`` for invalid or duplicate entries.
        """
        resolved: list[LlmResolvedModelInfo] = []
        for provider, registration in self._adapters.items():
            seen: set[str] = set()
            for model in registration.adapter.list_models():
                dumped = model if isinstance(model, dict) else model.model_dump(by_alias=True)
                model_provider = dumped.get("provider")
                model_id = dumped.get("id")
                name = dumped.get("name")
                if (
                    model_provider != provider
                    or not isinstance(model_id, str)
                    or model_id == ""
                    or not isinstance(name, str)
                    or name == ""
                    or model_id in seen
                ):
                    raise HarnessError(
                        f'adapter returned invalid or duplicate model metadata for provider "{provider}"',
                        "INVALID_CATALOG",
                    )
                seen.add(model_id)
                resolved.append(self.resolve_model(provider, model_id))
        return resolved

    def resolve_model(self, provider: str, model: str) -> LlmResolvedModelInfo:
        """Resolve all metadata an adapter holds for one exact route.

        :param provider: registered provider route.
        :param model: exact model id.
        :returns: resolved model metadata; the adapter's own when it implements
            ``resolve_model``, else the catalogue entry or a bare identity.
        :raises HarnessError: ``NO_ADAPTER`` when the route is unregistered.
        """
        registration = self._registration(provider)
        resolve = getattr(registration.adapter, "resolve_model", None)
        if callable(resolve):
            resolved = resolve(provider, model)
            return resolved if isinstance(resolved, LlmResolvedModelInfo) else LlmResolvedModelInfo.model_validate(resolved)
        for candidate in registration.adapter.list_models():
            dumped = candidate if isinstance(candidate, dict) else candidate.model_dump(by_alias=True)
            if dumped.get("id") == model:
                return LlmResolvedModelInfo(
                    provider=provider,
                    id=model,
                    name=str(dumped.get("name") or model),
                    description=dumped.get("description"),
                    inputModalities=dumped.get("inputModalities"),
                )
        return LlmResolvedModelInfo(provider=provider, id=model, name=model)

    def adapter_for(self, provider: str) -> Any:
        """Read the adapter that owns one route.

        :param provider: provider route.
        :returns: the registered adapter instance.
        :raises HarnessError: ``NO_ADAPTER`` when the route is unregistered.
        """
        return self._registration(provider).adapter

    def has_provider(self, provider: str) -> bool:
        """Whether one route is currently registered.

        :param provider: provider route.
        :returns: ``True`` when an adapter owns the route.
        """
        return provider in self._adapters

    # -- streaming --------------------------------------------------------

    async def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        """Stream one model call with terminal-failure normalization.

        An adapter throw becomes ``finish{reason:{kind:'error'}}``; caller
        cancellation becomes ``finish{reason:{kind:'aborted'}}``. Neither is
        re-raised, so a consumer always observes a settled stream.

        :param options: the fully assembled request.
        :returns: the adapter's chunks, normalized and validated.
        """
        signal = signal_of(options)
        iterator: AsyncIterator[StreamChunk] | None = None
        try:
            adapter = self._registration(options.provider).adapter
            iterator = adapter.stream(options).__aiter__()
            while True:
                try:
                    chunk = await iterator.__anext__()
                except StopAsyncIteration:
                    return
                yield _coerce_chunk(chunk)
        except asyncio.CancelledError:
            yield FinishChunk(reason=AbortedFinishReason(failure=LlmFailure(message="stream cancelled", code="ABORTED")))
            return
        except BaseException as error:  # noqa: BLE001 - every adapter failure is terminal
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
            yield _normalize_failure(error, signal)
            return
        finally:
            closer = getattr(iterator, "aclose", None)
            if closer is not None:
                try:
                    await closer()
                except Exception:  # noqa: BLE001 - closing a settled generator is best-effort
                    pass

    # -- internals --------------------------------------------------------

    def _registration(self, provider: str) -> _Registration:
        """Resolve one route or fail with the documented code.

        :param provider: provider route.
        :returns: the live registration.
        :raises HarnessError: ``NO_ADAPTER`` when the route is unregistered.
        """
        registration = self._adapters.get(provider)
        if registration is None:
            raise HarnessError(f'no adapter registered for provider "{provider}"', "NO_ADAPTER")
        return registration


def _routes_of(adapter: Any) -> list[str]:
    """Read the routes one adapter declares.

    :param adapter: adapter instance; ``providers`` wins over ``provider``.
    :returns: the declared route list.
    """
    providers = getattr(adapter, "providers", None)
    if isinstance(providers, (list, tuple)) and providers:
        return [str(provider) for provider in providers]
    provider = getattr(adapter, "provider", None)
    return [provider] if isinstance(provider, str) else []


def _provider_info(adapter: Any, provider: str) -> LlmProviderInfo:
    """Read one route's display metadata from its adapter.

    :param adapter: adapter instance.
    :param provider: provider route.
    :returns: detached provider metadata.
    :raises HarnessError: ``INVALID_ADAPTER`` when the adapter metadata disagrees.
    """
    info = getattr(adapter, "provider_info", None)
    if callable(info):
        resolved = info(provider)
        dumped = resolved if isinstance(resolved, dict) else resolved.model_dump(by_alias=True)
        if dumped.get("id") != provider or not dumped.get("name"):
            raise HarnessError(
                f'adapter metadata for provider "{provider}" must preserve its id and have a non-empty name',
                "INVALID_ADAPTER",
            )
        return LlmProviderInfo(id=provider, name=str(dumped["name"]))
    name = getattr(adapter, "name", None)
    return LlmProviderInfo(id=provider, name=name if isinstance(name, str) and name else provider)


def _coerce_chunk(chunk: StreamChunk | dict[str, Any]) -> StreamChunk:
    """Validate one adapter chunk.

    :param chunk: a chunk model or plain mapping.
    :returns: the validated chunk.
    """
    if isinstance(chunk, dict):
        return _STREAM_CHUNK.validate_python(chunk)
    return chunk
