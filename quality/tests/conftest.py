import sys
import shutil
import tempfile
from pathlib import Path

import pytest

# run straight from the repository: no installation needed
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "engine" / "src"))

from coredb import Config, Database
from coredb.buffer import BufferPool
from coredb.storage import DiskManager


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if config.option.basetemp is None:
        root = Path(__file__).resolve().parents[1] / ".tmp"
        root.mkdir(exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix="pytest-", dir=root))
        config.option.basetemp = str(path)
        config._coredb_temp = path


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config):
    path = getattr(config, "_coredb_temp", None)
    if path is not None:
        root = Path(__file__).resolve().parents[1] / ".tmp"
        if path.resolve().parent == root.resolve() and path.name.startswith("pytest-"):
            shutil.rmtree(path, ignore_errors=True)
            try:
                root.rmdir()
            except OSError:
                pass


@pytest.fixture
def dbfile(tmp_path):
    return str(tmp_path / "test.db")


@pytest.fixture
def disk(dbfile):
    d = DiskManager(dbfile, 4096)
    yield d
    d.close()


def make_pool(disk, frames=4, policy="lru", **opts):
    return BufferPool(disk, frames, policy, **opts)


@pytest.fixture
def pool(disk):
    return make_pool(disk, 4)


@pytest.fixture(params=["lru", "clock", "lru-k", "2q"])
def policy_name(request):
    return request.param
