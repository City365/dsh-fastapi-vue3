"""Durable per-occurrence image omissions for normal and summary requests."""
from collections.abc import Sequence

from dsh.contracts import HarnessError


def offload_images(session, seqs: Sequence[int], count: int | None) -> bool:
    if type(count) is not int or count <= 0:
        return False
    targets = []
    for seq in seqs:
        event = session.event_at(seq)
        if not event or event.type not in ("user/message", "tool/result"):
            continue
        message = session.derive_event_message(event)
        if not message:
            continue
        images = (b for b in message.content if b.type == "image")
        indexes = [index for index, block in enumerate(images) if not block.offloaded][:count]
        if indexes:
            targets.append({"seq": seq, "imageIndexes": indexes})
            count -= len(indexes)
            if not count:
                break
    if not targets:
        return False
    session.append("image/offload", {"targets": targets})
    return True


def recover_summary_images(error, agent, seqs, signal) -> bool:
    if not isinstance(error, HarnessError) or error.code != "IMAGE_OFFLOAD_REQUIRED":
        return False
    if signal is not None and signal.is_set():
        return False
    return isinstance(error.details, dict) and offload_images(agent.session, seqs, error.details.get("offloadImages"))
