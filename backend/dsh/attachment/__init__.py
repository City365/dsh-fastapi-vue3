"""Local binary and image attachment storage."""

from .local_store import (
    DEFAULT_MAX_ATTACHMENT_BYTES,
    AttachmentRecord,
    AttachmentStore,
    detect_image_dimensions,
)

__all__ = [
    "AttachmentRecord",
    "AttachmentStore",
    "DEFAULT_MAX_ATTACHMENT_BYTES",
    "detect_image_dimensions",
]
