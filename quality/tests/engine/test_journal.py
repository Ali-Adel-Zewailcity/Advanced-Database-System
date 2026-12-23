from types import SimpleNamespace
from pathlib import Path

import pytest

from coredb.transaction.recovery import Journal


@pytest.mark.parametrize("phase", ["after_wal", "before_commit", "after_commit"])
def test_interrupted_publish_and_undo(dbfile, phase):
    live, shadow = Path(dbfile), Path(dbfile + ".new")
    live.write_bytes(b"a" * 1024)
    shadow.write_bytes(b"b" * 700)
    journal = Journal(live)

    def crash(point):
        if point in (phase, "during_undo"):
            raise InterruptedError

    journal.failpoint = crash
    with pytest.raises(InterruptedError):
        journal.publish(SimpleNamespace(transaction_id=1), shadow, 256)
    if phase != "after_commit":
        with pytest.raises(InterruptedError):
            journal.recover()
    Journal(live).recover()
    assert live.read_bytes() == (
        shadow.read_bytes() if phase == "after_commit" else b"a" * 1024
    )
    with journal.log.open("ab") as f:
        f.write(b"xyz")
    assert Journal(live).recover()["records"] == 0


def test_checksum_error_does_not_discard_a_complete_frame(dbfile):
    from coredb.errors import CorruptDatabaseError

    journal = Journal(dbfile)
    journal.append("BEGIN", 1)
    raw = bytearray(journal.log.read_bytes())
    raw[-1] ^= 1
    journal.log.write_bytes(raw)
    with pytest.raises(CorruptDatabaseError, match="checksum"):
        journal.recover()
    assert journal.log.read_bytes() == raw and not journal.master.exists()
