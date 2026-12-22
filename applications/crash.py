"""Subprocess-only crash injection on an explicitly supplied test store."""

import argparse
import os

from .retail_on_coredb import Retail
from .retail_common.shop import EPOCH


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database")
    parser.add_argument("phase", choices=["after_wal", "before_commit", "after_commit"])
    args = parser.parse_args()
    with Retail(args.database) as shop:

        def interrupt(phase):
            if phase == args.phase:
                os._exit(72)

        shop.db.transaction_manager.journal.failpoint = interrupt
        shop.place(1, [(1, 2)], EPOCH)
