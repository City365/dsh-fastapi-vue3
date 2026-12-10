"""File-backed credential resolution and secret masking.

1:1 port of ``packages/credentials/credentials-local`` and the credential
reference vocabulary of ``packages/credentials/credentials``.
"""

from __future__ import annotations

from .store import (
    CREDENTIALS_JSON_FILENAME,
    CREDENTIALS_YAML_FILENAME,
    DOCUMENT_VERSION,
    CredentialInfo,
    CredentialKeyInfo,
    CredentialStore,
    LocalCredentialStore,
    ResolvedCredential,
    mask_credential,
    parse_dotenv,
    validate_credential_ref,
)

__all__ = [
    "CREDENTIALS_JSON_FILENAME",
    "CREDENTIALS_YAML_FILENAME",
    "DOCUMENT_VERSION",
    "CredentialInfo",
    "CredentialKeyInfo",
    "CredentialStore",
    "LocalCredentialStore",
    "ResolvedCredential",
    "mask_credential",
    "parse_dotenv",
    "validate_credential_ref",
]
