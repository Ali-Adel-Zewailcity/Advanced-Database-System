"""Undo of one logged change, shared by run-time abort and crash recovery."""
from __future__ import annotations

from ..errors import CorruptDatabaseError
from ..storage.layouts.slotted_page import LoggedSlottedPage


def compensation(record) -> bytes:
    """The image a CLR leaves behind.

    An inserted version is ended by its own creator, so nobody can ever see it, even after a restart
    has forgotten that the creator aborted.  An end marker is undone by restoring the before image.
    """
    if record.type == "INSERT":
        return record.after[:8] + record.txn_id.to_bytes(8, "little") + record.after[16:]
    return record.before


def apply_image(pool, page_id: int, slot: int, image: bytes, lsn: int) -> None:
    with pool.pin(page_id, write=True, lsn=lsn) as frame:
        page = LoggedSlottedPage(frame.data)
        if not page.update(slot, image):
            raise CorruptDatabaseError(f"cannot undo the change at {(page_id, slot)}")
        page.page_lsn = lsn
