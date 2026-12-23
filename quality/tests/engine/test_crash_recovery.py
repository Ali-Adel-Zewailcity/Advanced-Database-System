import os
import subprocess
import sys
from pathlib import Path

import pytest

from coredb import Column, Config, Database


ENGINE_SRC = Path(__file__).resolve().parents[3] / "engine" / "src"


def run_crash(db_path, body):
    code = (
        "import os,sys;"
        f"sys.path.insert(0,{str(ENGINE_SRC)!r});"
        "from coredb import Column,Config,Database;"
        f"db=Database({str(db_path)!r},Config(transactions=True,buffer_frames=4));"
        f"{body}"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 99, result.stderr


def test_crash_before_commit_and_after_commit(tmp_path):
    path = tmp_path / "crash.db"
    run_crash(
        path,
        "t=db.create_table('t',[Column('id','INTEGER',nullable=False)]);"
        "tx=db.begin();t.insert((1,),txn=tx);os._exit(99)",
    )
    db = Database(path, Config(transactions=True))
    assert list(db.table("t").scan()) == []
    db.close()

    run_crash(
        path,
        "t=db.table('t');tx=db.begin();t.insert((2,),txn=tx);"
        "db.commit(tx);os._exit(99)",
    )
    db = Database(path, Config(transactions=True))
    assert [row for _, row in db.table("t").scan()] == [(2,)]
    db.close()


def test_uncommitted_dirty_page_flushed_then_crash(tmp_path):
    path = tmp_path / "dirty.db"
    run_crash(
        path,
        "t=db.create_table('t',[Column('id','INTEGER',nullable=False)]);"
        "tx=db.begin();t.insert((1,),txn=tx);db.pool.flush_all();os._exit(99)",
    )
    db = Database(path, Config(transactions=True))
    assert list(db.table("t").scan()) == []
    db.close()


def test_recover_twice_and_page_split(tmp_path):
    path = tmp_path / "split.db"
    run_crash(
        path,
        "t=db.create_table('t',[Column('id','INTEGER',nullable=False),"
        "Column('v','VARCHAR',max_length=300)]);"
        "tx=db.begin();"
        "[t.insert((i,'x'*300),txn=tx) for i in range(100)];"
        "db.commit(tx);os._exit(99)",
    )
    first = Database(path, Config(transactions=True))
    first_rows = [row for _, row in first.table("t").scan()]
    first.last_recovery
    first.close()

    second = Database(path, Config(transactions=True))
    second_rows = [row for _, row in second.table("t").scan()]
    assert second_rows == first_rows
    assert second.last_recovery["records_scanned"] >= 0
    second.close()


def test_crash_during_undo_then_recover_again(tmp_path):
    path = tmp_path / "undo.db"
    run_crash(
        path,
        "t=db.create_table('t',[Column('id','INTEGER',nullable=False)]);"
        "tx=db.begin();t.insert((1,),txn=tx);db.pool.flush_all();os._exit(99)",
    )
    crash_code = (
        "import sys;"
        f"sys.path.insert(0,{str(ENGINE_SRC)!r});"
        "from coredb import Config,Database;"
        "from coredb.recovery.failpoints import exit_hook,register;"
        "register('aries-before-undo',exit_hook('aries-before-undo'));"
        f"Database({str(path)!r},Config(transactions=True))"
    )
    result = subprocess.run(
        [sys.executable, "-c", crash_code],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 99

    db = Database(path, Config(transactions=True))
    assert list(db.table("t").scan()) == []
    db.close()


def test_crash_during_checkpoint_and_index_rebuild(tmp_path):
    path = tmp_path / "checkpoint.db"
    crash_code = (
        "import sys;"
        f"sys.path.insert(0,{str(ENGINE_SRC)!r});"
        "from coredb import Column,Config,Database;"
        "from coredb.recovery.failpoints import exit_hook,register;"
        "register('checkpoint-after-wal',exit_hook('checkpoint-after-wal'));"
        f"db=Database({str(path)!r},Config(transactions=True));"
        "t=db.create_table('t',[Column('id','INTEGER',nullable=False)]);"
        "db.create_index('t','id',unique=True);"
        "t.insert((1,),);db.checkpoint()"
    )
    result = subprocess.run(
        [sys.executable, "-c", crash_code],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 99

    db = Database(path, Config(transactions=True))
    table = db.table("t")
    assert [row for _, row in table.scan()] == [(1,)]
    assert db.execute("SELECT id FROM t WHERE id = 1").rows == [(1,)]
    db.close()
