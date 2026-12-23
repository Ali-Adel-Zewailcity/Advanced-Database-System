"""Command-line storefront for a persistent, local retail database."""

import argparse
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .embeddings import Encoder, sample


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=["coredb", "sqlite"], default="coredb")
    parser.add_argument("--database", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed")
    for method in ("lookup", "stock", "image"):
        sub = commands.add_parser(method)
        sub.add_argument("product", type=int)
        if method == "image":
            sub.add_argument("output", type=Path)
    sub = commands.add_parser("purchase")
    sub.add_argument("customer", type=int)
    sub.add_argument("items", nargs="+", metavar="PRODUCT:QUANTITY")
    for cmd, subject in (
        ("procure", "supplier"),
        ("receive", "purchase order"),
        ("return", "delivered sale"),
    ):
        sub = commands.add_parser(cmd)
        sub.add_argument("key", type=int, help=subject + " ID")
        sub.add_argument("items", nargs="+", metavar="PRODUCT:QUANTITY")
        if cmd == "return":
            sub.add_argument("--reason")
    for cmd in ("ship", "deliver", "cancel", "approve", "reject", "complete"):
        sub = commands.add_parser(cmd)
        sub.add_argument("key", type=int)
    sub = commands.add_parser("prices")
    sub.add_argument("low", type=Decimal)
    sub.add_argument("high", type=Decimal)
    sub = commands.add_parser("revenue")
    sub.add_argument("start", type=datetime.fromisoformat)
    sub.add_argument("end", type=datetime.fromisoformat)
    sub = commands.add_parser("search")
    sub.add_argument("text")
    sub.add_argument("--ceiling", type=Decimal, default=200)
    sub.add_argument("--probes", type=int)
    args = parser.parse_args()
    if args.backend == "coredb":
        from .retail_on_coredb import Retail
    else:
        from .retail_on_sqlalchemy import Retail
    path = args.database or Path(args.backend + ".db")
    if args.command != "seed" and not path.exists():
        parser.error("run seed first")
    with Retail(path) as shop:
        if args.command == "seed":
            if shop.run("SELECT id FROM customers LIMIT 1"):
                parser.error("already populated")
            shop.seed()
            print("Loaded 64 products and 16 customers")
        elif args.command == "purchase":
            lines = [tuple(map(int, item.split(":"))) for item in args.items]
            order, total = shop.place(args.customer, lines)
            print(f"Confirmed order {order} for {total:.2f}")
        elif args.command in ("procure", "receive", "return"):
            lines = [tuple(map(int, item.split(":"))) for item in args.items]
            if args.command == "return":
                print(shop.request_return(args.key, lines, args.reason))
            elif args.command == "procure":
                print(shop.procure(args.key, lines))
            else:
                print(shop.receive(args.key, lines))
        elif args.command in ("ship", "deliver", "cancel"):
            print(shop.fulfill(args.key, args.command))
        elif args.command in ("approve", "reject", "complete"):
            print(shop.resolve(args.key, args.command))
        elif args.command == "search":
            vector = sample()["queries"].get(args.text)
            if vector is None:
                vector = Encoder().encode([args.text])[0]
            extra = {"probes": args.probes} if args.backend == "coredb" else {}
            for key in shop.search(vector, ceiling=args.ceiling, **extra):
                print(*shop.lookup(key)[0])
        elif args.command == "revenue":

            def utc(value):
                return (
                    value.astimezone(timezone.utc)
                    if value.tzinfo
                    else value.replace(tzinfo=timezone.utc)
                )

            print(shop.revenue(utc(args.start), utc(args.end)))
        elif args.command == "prices":
            print(shop.prices(args.low, args.high))
        elif args.command == "image":
            data = shop.image(args.product)
            if data is None:
                parser.error("no image for this product")
            with args.output.open("xb") as f:
                f.write(data)
        elif args.command == "lookup":
            print(shop.lookup(args.product))
        else:
            print(shop.stock(args.product))


if __name__ == "__main__":
    main()
