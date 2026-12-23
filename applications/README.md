# Retail Orders and Product Search

Run from the repository root with `PYTHONPATH=engine/src` set. The native
store defaults to coredb.db. Select SQLite by inserting `--backend sqlite`
before the command. It uses sqlite.db. Choose a different file with
`--database PATH`. Give each backend its own file.

```bash
python -m applications.shop seed
python -m applications.shop lookup 1
python -m applications.shop prices 5 9
python -m applications.shop image 1 backpack.svg
python -m applications.shop purchase 1 1:2 2:1
python -m applications.shop stock 1
python -m applications.shop revenue 2025-01-01 2100-01-01
python -m applications.shop search "a bag for a mountain hike" --ceiling 60 --probes 4
python -m applications.shop --backend sqlite seed
python -m applications.shop --backend sqlite purchase 1 1:2 2:1
```

The seed is deterministic. It loads 16 customers, 64 products, four categories,
stock of 100 per item, an SVG backpack for item 1, a supplier, vendor listings
and one received purchase order. Checkout validates availability and positive
quantities, reserves inventory and records historical prices. The example
confirms 20.48 and leaves 98 available and 2 reserved for item 1. Revenue
uses a half-open UTC interval and excludes draft and cancelled orders.
Product search combines a bound price ceiling and active flag with cosine
ranking. Omit probes for exact search. SQLite uses exhaustive ranking.

The [catalog](retail_common/schema.json) records the 12 business tables,
field types, nullability, key definitions, defaults and delete rules.
The application supplies timestamps, generated IDs, status and numerical
validation, cascading deletes and nullification. IDs use MAX plus one under
the transaction lock and may be reused after deletion. CoreDB enforces keys
and RESTRICT. Use the service for business rules. Raw SQL can bypass
application validation. The CLI also handles fulfillment, returns and supplier receipts.

## Fulfill a sale, issue a return and receive goods

Run this sequence after the first purchase example on a fresh database.
Sales IDs, return IDs and purchase order IDs are separate sequences. Supplier
order 1 already exists in the seed.

```bash
python -m applications.shop ship 1
python -m applications.shop deliver 1
python -m applications.shop return 1 1:1 --reason "Wrong color"
python -m applications.shop approve 1
python -m applications.shop complete 1
python -m applications.shop procure 1 1:5 2:2
python -m applications.shop receive 2 1:2
python -m applications.shop receive 2 1:3 2:2
python -m applications.shop stock 1
```

Shipping consumes reservations. Use `cancel ORDER` before shipment to release
stock. Only delivered goods may be returned. Pending requests hold the
returnable quantity until `reject RETURN` or approval. Completion restocks the
items once. Refund amounts use the historical sale price and record money due.
There is no payment gateway. Revenue reports are gross sales before refunds.

Procurement validates the supplier listing, uses its quoted price when present
and otherwise uses the catalog cost. A single overdelivery cancels the whole
receipt. The example finishes with 104 available and zero reserved for product 1.

Use Python's `Retail.describe(id, text, vector)` to change the description
and embedding together. `remove("products", id)` removes both or rolls back.
CoreDB stores the object reference in image_url. SQLite uses a BLOB table.
SQLite amount calculations use numeric affinity and are compared at cents.

## Rebuild the embeddings

The offline [sample](sample_embeddings.json) records source IDs, text, six
queries and 384-dimensional MiniLM vectors. To reproduce it after installing
the requirements, run `python -m applications.embeddings`. New free-text
queries also start the encoder. The first such run downloads the tokenizer
and quantized CPU ONNX weights for
[all-MiniLM-L6-v2](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2)
to .models. The loader checks SHA-256 against the values in embeddings.py.
It limits inputs to 256 tokens, masks padding, sums token outputs and L2
normalizes each vector. Dividing by the number of tokens before normalization
would give the same direction. Use an AVX2-capable x86 CPU for the selected
model artifact. Offline sample queries require no inference libraries.
