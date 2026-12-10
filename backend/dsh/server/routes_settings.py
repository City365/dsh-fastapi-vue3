"""Runtime settings: read the effective knobs, apply a partial update.

Deviation: ``packages/api/settings-controller`` persists through the Host
settings service and streams change events. This port owns one
``<home>/settings.json`` file plus an in-memory :class:`dsh.server.state.Settings`
and pushes the mutable parts (working directory, credential) into the running
capabilities on update.

The credential is write-only over the wire: every read is masked, and echoing a
mask back is treated as "unchanged" so a round-tripped form cannot destroy the
stored key.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from dsh.contracts import HarnessError

from . import schemas
from .routes_sessions import state_of


router = APIRouter(prefix="/api", tags=["settings"])


@router.get("/settings", response_model=schemas.SettingsModel)
async def read_settings(request: Request) -> schemas.SettingsModel:
    """Read the effective settings with the credential masked.

    :param request: the current request.
    :returns: provider, model, masked apiKey, sampling knobs, and cwd.
    """
    return schemas.SettingsModel.model_validate(state_of(request).settings_view())


@router.put("/settings", response_model=schemas.SettingsModel)
async def update_settings(
    body: schemas.SettingsUpdateRequest, request: Request
) -> schemas.SettingsModel:
    """Apply an omitted-field-keeps-its-value settings update.

    :param body: the fields the client wants to change.
    :param request: the current request.
    :returns: the updated settings with the credential masked.
    """
    patch = body.model_dump(exclude_unset=True)
    return schemas.SettingsModel.model_validate(state_of(request).update_settings(patch))


@router.get("/providers/profiles")
async def list_provider_profiles(request: Request) -> dict[str, Any]:
    """List user-configured multi-provider profiles without exposing raw secrets."""
    state = state_of(request)
    return {"profiles": state.list_provider_profiles()}


@router.put("/providers/profiles")
async def update_provider_profiles(
    body: schemas.ProviderProfilesUpdateRequest, request: Request
) -> dict[str, Any]:
    """Replace and hot-reload user-configured multi-provider profiles."""
    state = state_of(request)
    return {"profiles": state.update_provider_profiles(body.profiles)}


@router.get("/credentials")
async def list_credentials(request: Request) -> dict[str, Any]:
    """List known credential references and their masked status."""
    state = state_of(request)
    return {"credentials": state.list_credentials()}


@router.put("/credentials/{ref}")
async def set_credential(
    ref: str, body: schemas.CredentialSetRequest, request: Request
) -> dict[str, Any]:
    """Persist one credential value into the managed credential store."""
    state = state_of(request)
    try:
        info = state.set_credential(ref, body.value)
    except ValueError as error:
        raise HarnessError(str(error), "INVALID_REQUEST") from error
    return {"credential": info}


@router.delete("/credentials/{ref}")
async def delete_credential(ref: str, request: Request) -> dict[str, Any]:
    """Remove one credential from the managed store."""
    state = state_of(request)
    try:
        removed = state.delete_credential(ref)
    except ValueError as error:
        raise HarnessError(str(error), "INVALID_REQUEST") from error
    return {"ok": True, "removed": removed}


__all__ = ["router"]
