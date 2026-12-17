# coredb

A relational database engine written from scratch in pure Python (no dependencies).

* **Paged file**: 4KB pages with a persistent page directory; pages are loaded on demand, never the whole file.
* **Buffer pool**: fixed-size hash table, pin counts, dirty tracking, write-on-evict, configurable frame count.
* **Replacement policies**: LRU, CLOCK (second chance), LRU-K and 2Q, selectable in `Config` or switchable at runtime.
* **Storage models**: NSM (slotted pages, record id = `(page, slot)`) and DSM (one page chain per column with a column header page).
* **Indexes**: persistent B+ Tree and LSM Tree indexes, composite typed keys, indexed-table maintenance, and workload-based selection.
* **Objects**: page-backed large-object storage with reference counting and optional encryption hooks.
* **Security hooks**: optional encryption for object contents; applications can supply a vetted authenticated cipher.


## Code documentation

Authoritative code reference for the public packages, modules, classes, attributes, methods, functions, parameters, and return types implemented under `src/coredb/`.

---

### Package `coredb`

Top-level package; re-exports the public API (`Database`, `Config`, `Column`, `Schema`, buffer/storage classes, index manager, object store and encryption hooks).

| Global variable | Type | Description |
|---|---|---|
| `__version__` | str | Package version, `"0.1.0"`. |
| `__all__` | List[str] | `Database`, `Config`, `auto_buffer_frames`, `Column`, `DataType`, `Schema`, `BufferPool`, `DiskManager`, `available_policies`, `BPlusTree`, `LSMTree`, `IndexedTable`, `IndexManager`, `IndexSelectionPolicy`, `WorkloadProfile`, `ObjectStore`, the encryption-hook classes and `__version__`. Every exception of `coredb.errors` is re-exported too. |

#### Module `coredb.config`

Settings for page size, buffer pool, replacement policy and storage model.

| Global variable | Type | Description |
|---|---|---|
| `PAGE_SIZE` | int | `4096`: maximum and default page size in bytes. |

| Function | Parameters | Returns | Description |
|---|---|---|---|
| `auto_buffer_frames` | `memory_fraction: float = 0.02`, `min_frames: int = 64`, `max_frames: int = 262144`, `page_size: int = PAGE_SIZE` | int | Frames that fit in `memory_fraction` of the device's RAM, clamped to `[min_frames, max_frames]`; `1024` if the RAM size is unknown. |

**Class `Config`** (dataclass): engine settings passed to `Database`.

| Attribute | Type | Default | Description |
|---|---|---|---|
| `page_size` | int | `4096` | Page and frame size in bytes; a power of two in `[256, 4096]`. |
| `buffer_frames` | int | `256` | Number of buffer-pool frames (at least 2). |
| `replacement_policy` | str | `"lru"` | `"lru"`, `"clock"`, `"lru-k"` or `"2q"`. |
| `policy_options` | Dict[str, Any] | `{}` | Extra constructor arguments of the policy, e.g. `{"k": 2}`. |
| `default_layout` | str | `"nsm"` | Layout used by `create_table` when none is given: `"nsm"` or `"dsm"`. |
| `fsync` | bool | `False` | Force data to stable storage on `sync`/`close`. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `validate` | none | Config | Checks the values and returns `self`; raises `ConfigError` if invalid. |

#### Module `coredb.errors`

Exception hierarchy; catch `DBError` for any engine error.

| Exception | Parent | Raised when |
|---|---|---|
| `DBError` | `Exception` | Base class of all engine errors. |
| `ConfigError` | `DBError` | A configuration value or policy name is invalid. |
| `StorageError` | `DBError` | Base class of low-level storage failures. |
| `CorruptDatabaseError` | `StorageError` | The file is not a valid coredb file or its metadata is inconsistent. |
| `PageNotFoundError` | `StorageError` | A page id is unallocated, freed or not in the buffer pool. |
| `RecordNotFoundError` | `StorageError` | A rid does not point to a live row. |
| `RecordTooLargeError` | `StorageError` | A record or value does not fit in one page. |
| `BufferPoolFullError` | `DBError` | Every frame is pinned, so nothing can be evicted. |
| `SchemaError` | `DBError` | A row or schema violates the table definition. |
| `CatalogError` | `DBError` | A table or layout name is unknown or duplicated. |
| `IndexOperationError` | `DBError` | An index operation or option is invalid. |
| `DuplicateKeyError` | `IndexOperationError` | A unique index already contains the key. |
| `KeyTooLargeError` | `IndexOperationError` | An encoded index key exceeds its size limit. |
| `MutationRecoveryError` | `DBError` | A table mutation and its index recovery both failed; `committed` indicates whether the row change is known to have committed, or is unknown. |
| `ObjectStoreError` | `DBError` | An object reference/store operation is invalid or the encrypted store is locked. |
| `ObjectNotFoundError` | `ObjectStoreError` | An object reference is missing or stale. |
| `ObjectCorruptError` | `ObjectStoreError` | An object page chain or stored contents are corrupt. |
| `SecurityError` | `DBError` | An encryption hook is used incorrectly. |
| `DecryptionError` | `SecurityError` | The key, context or stored object authentication is invalid. |

---

### Sub-package `coredb.api`

The public facade. Exports `Database`.

#### Module `coredb.api.database`

**Class `Database`**: one database file: its buffer pool, tables and statistics. Also a context manager (`with Database(...) as db`), which closes the file on exit.

`Database(path: str, config: Optional[Config] = None, encryption: Optional[EncryptionHook] = None, index_policy: Optional[IndexSelectionPolicy] = None)` opens the file (creating it if missing), validates the configuration and loads the table catalog. `encryption` protects object contents; `index_policy` supplies the thresholds used by `create_index(kind="auto")`. `Database.open(path, config=None, encryption=None, index_policy=None)` is an equivalent class-level constructor.

| Attribute | Type | Description |
|---|---|---|
| `config` | Config | The validated configuration. |
| `disk` | DiskManager | Page-level file access. |
| `pool` | BufferPool | The buffer pool all tables read and write through. |
| `indexes` | IndexManager | Registry and lifecycle manager for the database indexes. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `create_table` | `name: str`, `schema: Union[Schema, Sequence[Column]]`, `layout: Optional[str] = None`, `object_columns: Optional[Sequence[str]] = None` | StorageLayout | Creates a table; `object_columns` declares VARCHAR/TEXT columns that store object references. |
| `table` | `name: str` | StorageLayout | Opens an existing table. `CatalogError` if unknown. |
| `drop_table` | `name: str` | None | Frees all of the table's pages and removes it from the catalog. |
| `tables` | none | List[str] | Sorted table names. |
| `layout_of` | `name: str` | str | `"nsm"` or `"dsm"`. |
| `set_replacement_policy` | `name: str`, `**options` | None | Switches the policy at runtime; resident pages are kept. |
| `replacement_policies` | none (static) | List[str] | Available policy names. |
| `create_index` | `table: str`, `columns: Union[str, Sequence[str]]`, `name: Optional[str] = None`, `kind: str = "auto"`, `unique: bool = False`, `workload: Optional[WorkloadProfile] = None`, `**options` | str | Creates and populates a B+ Tree, LSM Tree or automatically selected index. Unique indexes use B+ Trees. |
| `drop_index` | `name: str` | None | Drops an index and its storage. |
| `index_info` | `table: Optional[str] = None` | `List[dict]` | Returns index definitions, selection decisions and statistics, optionally filtered to one table. |
| `objects` | property | ObjectStore | Lazily opens the database's object store. |
| `object_columns` | `table: str` | `List[str]` | Returns declared object-reference columns. |
| `recount_objects` | none | dict | Recomputes object reference counts from table contents and frees unreferenced objects. |
| `stats` | none | dict | Pool/disk counters, replacement policy, frames/pages, index statistics and object counters. |
| `reset_stats` | none | None | Zeroes the pool and disk counters. |
| `checkpoint` | none | None | Persists table metadata, writes every dirty page and syncs the file. |
| `close` | none | None | Checkpoints and closes the file; safe to call twice. |
| `__enter__` | none | Database | Returns the database for use in a `with` statement. |
| `__exit__` | `*exc` | None | Closes the database when leaving a `with` statement. |

---

#### Module `coredb.api.object_table`

Provides object-reference semantics for declared table columns. It wraps a `StorageLayout` (normally an `IndexedTable`) and delegates ordinary row storage while validating object references and maintaining object reference counts.

**Class `ObjectTable(StorageLayout)`**:

`ObjectTable(wrapped: StorageLayout, name: str, columns: Sequence[str], store: Callable[[], ObjectStore])`.

| Attribute | Type | Description |
|---|---|---|
| `wrapped` | StorageLayout | Underlying table adapter. |
| `name` | str | Table name. |
| `columns` | Sequence[str] | Columns declared to contain object references. |
| `store` | `Callable[[], ObjectStore]` | Lazy object-store provider. |
| `layout_name` | property, str | Layout name of the wrapped table. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `insert` | `row: Sequence` | Any | Validates references, increments their counts, then inserts the row. Rolls back acquired references if insertion fails. |
| `insert_many` | `rows` | `List[Any]` | Inserts multiple rows while maintaining object counts. |
| `update` | `rid: Any`, `row: Sequence` | Any | Acquires new references before updating and releases old references only after the row update is committed. |
| `update_column` | `rid: Any`, `column: str`, `value: Any` | None | Applies the same reference lifecycle to a single object-reference column. |
| `delete` | `rid: Any` | None | Deletes the row and releases its object references after successful/confirmed deletion. |
| `drop` | none | None | Drops the wrapped table and releases references held by its rows. |
| `references` | none | `List[str]` | Lists object references found in the declared columns. |
| `get` | `rid: Any` | Tuple | Reads a row. |
| `scan` | `columns: Optional[Sequence[str]] = None` | `Iterator[Tuple[Any, Tuple]]` | Scans rows, optionally projecting columns. |
| `count` | none | int | Live row count. |
| `page_count` | none | int | Underlying table page count. |
| `flush_meta` | none | None | Flushes underlying table metadata. |

`create` and `open` are inherited interface placeholders and are not entry points for this wrapper; create tables through `Database.create_table()`.

---

### Sub-package `coredb.storage`

Files, pages and table layouts. Exports `DiskManager`, `IOStats`, `INVALID_PAGE_ID`, `PageType`.

#### Module `coredb.storage.page`

| Global variable | Type | Description |
|---|---|---|
| `INVALID_PAGE_ID` | int | `0xFFFFFFFF`: the "no page" marker (page ids are unsigned 32-bit). |

**Class `PageType`** (`IntEnum`): page-kind codes `FREE=0`, `NSM_DATA=1`, `CATALOG=2`, `COLUMN_DATA_FIXED=3`, `COLUMN_DATA_VAR=4`, `BTREE_META=5`, `BTREE_INTERNAL=6`, `BTREE_LEAF=7`, `OBJECT_HEAD=8` and `OBJECT_DATA=9`.

#### Module `coredb.storage.disk_manager`

Page-granular file I/O. Internal constants: `_HEADER` (file-header struct).

| Global variable | Type | Description |
|---|---|---|
| `MAGIC` | bytes | `b"COREDB01"`: identifies a coredb file. |
| `FORMAT_VERSION` | int | `1`: file format version. |

**Class `IOStats`** (dataclass): I/O counters.

| Attribute | Type | Description |
|---|---|---|
| `reads`, `writes` | int | Data-page reads and writes. |
| `meta_reads`, `meta_writes` | int | File-header and directory-page reads and writes. |
| `allocations`, `frees` | int | Pages allocated and freed. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `reset` | none | None | Zeroes all counters. |
| `snapshot` | none | Dict[str, int] | Copy of the counters. |

**Class `DiskManager`**: maps logical page ids to file locations through its `PageDirectory`.

`DiskManager(path: str, page_size: int = 4096, fsync: bool = False)` opens or creates the file and validates its header (`CorruptDatabaseError` for a foreign file, `ConfigError` for a page-size mismatch).

| Attribute | Type | Description |
|---|---|---|
| `path` | str | Database file path. |
| `page_size` | int | Bytes per page. |
| `fsync` | bool | Whether `sync` calls `os.fsync`. |
| `stats` | IOStats | I/O counters. |
| `directory` | PageDirectory | Logical-id to location map. |
| `root_page_id` | int | Page the `Database` uses as catalog root; `INVALID_PAGE_ID` until set. |
| `num_phys` | int | Physical pages in the file (header, directory and data pages). |
| `first_dir_phys` | int | Physical page of the first directory page. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `set_root_page` | `page_id: int` | None | Stores the root page id in the file header. |
| `allocate_page` | none | int | New logical page id; freed ids are reused. |
| `free_page` | `page_id: int` | None | Releases the page. |
| `read_page` | `page_id: int`, `buf: bytearray` | None | Fills `buf` with the page (zeros if never written). `PageNotFoundError` if unallocated. |
| `write_page` | `page_id: int`, `data: bytes-like` | None | Writes one page of data. |
| `page_count` | property | int | Number of allocated pages. |
| `file_size` | none | int | File size in bytes. |
| `sync` | none | None | Flushes to the OS (and `os.fsync` if `fsync`). |
| `close` | none | None | Syncs and closes the file. |

Internal methods `_read_phys`, `_write_phys`, `_new_phys` and `_write_header` are called by `PageDirectory`.

#### Module `coredb.storage.page_directory`

Persistent map from logical page id to physical location; every change is written through. Internal constants: `_HDR`, `_ENTRY`, `_MAGIC = b"DIRP"` (directory-page layout).

| Global variable | Type | Description |
|---|---|---|
| `FLAG_UNUSED`, `FLAG_ALLOCATED`, `FLAG_FREE` | int | `0`, `1`, `2`: state of a directory entry. |

**Class `PageDirectory`**: `PageDirectory(dm: DiskManager)`. `len(directory)` is the number of ids ever created (allocated plus free).

| Attribute | Type | Description |
|---|---|---|
| `entries_per_page` | int | Entries per directory page (510 for 4KB pages). |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `load` | `first_dir_phys: int`, `expected_pages: int` | None | Reads the directory chain at startup; `CorruptDatabaseError` if inconsistent. |
| `locate` | `page_id: int` | int | Physical page number; `PageNotFoundError` if not allocated. |
| `is_allocated` | `page_id: int` | bool | Whether the id is in use. |
| `allocated_count` | none | int | Number of ids in use. |
| `allocated_ids` | none | List[int] | The ids in use. |
| `allocate` | none | int | Reuses a freed id, otherwise creates a new one (growing the directory if needed). |
| `free` | `page_id: int` | None | Marks the id reusable. |

#### Sub-package `coredb.storage.layouts`

Table storage models. Exports `StorageLayout`, `NSMTable`, `DSMTable`, `LAYOUTS`, `get_layout`.

| Global variable | Type | Description |
|---|---|---|
| `LAYOUTS` | Dict[str, Type[StorageLayout]] | `{"nsm": NSMTable, "dsm": DSMTable}`. |

| Function | Parameters | Returns | Description |
|---|---|---|---|
| `get_layout` | `name: str` | Type[StorageLayout] | Layout class by case-insensitive name; `CatalogError` if unknown. |

##### Module `coredb.storage.layouts.base`

**Class `StorageLayout`** (ABC): interface of every table. Rows are sequences in schema order with `None` for NULL; values are validated against the column types (`SchemaError`).

| Attribute | Type | Description |
|---|---|---|
| `layout_name` | str | `"nsm"` or `"dsm"`. |
| `schema` | Schema | The table's columns. |
| `header_page_id` | int | Page holding the table's metadata; stored in the catalog. |
| `pool` | BufferPool | Buffer pool used for page access (set by each implementation). |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `create` | `pool: BufferPool`, `schema: Schema` (classmethod) | StorageLayout | Creates an empty table. |
| `open` | `pool: BufferPool`, `schema: Schema`, `header_page_id: int` (classmethod) | StorageLayout | Reopens an existing table. |
| `insert` | `row: Sequence` | rid | Adds a row. |
| `insert_many` | `rows: Iterable[Sequence]` | List[rid] | Adds several rows. |
| `get` | `rid` | Tuple | Reads a row; `RecordNotFoundError` if absent. |
| `update` | `rid`, `row: Sequence` | rid | Replaces a row; returns its (possibly new) rid. |
| `delete` | `rid` | None | Removes a row. |
| `scan` | `columns: Optional[Sequence[str]] = None` | Iterator[Tuple[rid, Tuple]] | Yields `(rid, row)`; `columns` projects and reorders the output. |
| `count` | none | int | Live rows. |
| `page_count` | none | int | Pages used by the table. |
| `flush_meta` | none | None | Writes in-memory counters to the header page. |
| `drop` | none | None | Frees every page of the table. |

##### Module `coredb.storage.layouts.slotted_page`

| Global variable | Type | Description |
|---|---|---|
| `HEADER_SIZE` | int | `16`: page header bytes. |
| `SLOT_SIZE` | int | `4`: bytes per slot (offset, length). |

**Class `SlottedPage`**: a row page: header, slot array, free space, records growing from the end. A deleted slot stays reserved so other rids never change. `SlottedPage(data: bytearray)` wraps a page buffer.

| Attribute | Type | Description |
|---|---|---|
| `data` | bytearray | The page buffer. |
| `size` | int | Page size in bytes. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `init` | `data: bytearray` (classmethod) | SlottedPage | Formats an empty page. |
| `num_slots` | property | int | Slots in the slot array, including deleted ones. |
| `next_page` | property (get/set) | int | Next page of the heap chain, or `INVALID_PAGE_ID`. |
| `max_record_size` | none | int | Largest record a page can hold. |
| `free_space` | none | int | Bytes available for a new record, counting space reclaimable by compaction. |
| `insert` | `rec: bytes` | Optional[int] | Slot number, or `None` if there is no room; `RecordTooLargeError` if it can never fit. |
| `get` | `slot: int` | Optional[bytes] | Record bytes, `None` if deleted or out of range. |
| `delete` | `slot: int` | bool | `False` if the slot was already empty. |
| `update` | `slot: int`, `rec: bytes` | bool | In-page update; `False` if the new record does not fit. |
| `compact` | none | None | Removes dead bytes; slot numbers are preserved. |
| `records` | none | Iterator[Tuple[int, bytes]] | Live `(slot, record)` pairs. |

##### Module `coredb.storage.layouts.nsm`

Internal constants: `_HDR`, `_MAGIC = b"NSMH"` (table header page).

| Global variable | Type | Description |
|---|---|---|
| `RID` | type alias | `Tuple[int, int]`: `(page_id, slot)`. |

**Class `NSMTable(StorageLayout)`**: row-oriented heap file of `SlottedPage`s linked by `next_page`; create it with `create`/`open`. Implements the interface above, with these specifics:
* `update` keeps the rid when the new row fits in its page; otherwise the row moves and the new rid is returned.
* Space freed by `delete` is reused by later inserts through an in-memory free-space map.

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `rebuild_free_space_map` | none | None | Walks the heap once to find pages with free space; call after reopening to reuse space freed earlier. |

##### Module `coredb.storage.layouts.column_store`

Internal constants: `_CH`, `_OVF`, `_DH`, `_SLOT`, `_ENTRY` and magic bytes `b"CLH1"`, `b"CLD1"` (column header, directory overflow and data page layouts).

| Global variable | Type | Description |
|---|---|---|
| `KIND_FIXED`, `KIND_VAR` | int | `1`, `2`: data-page kind (fixed-width or variable-length values). |
| `SORT_NONE`, `SORT_ASC`, `SORT_DESC` | int | `0`, `1`, `2`: sort state recorded in the column header. |

**Class `ColumnStore`**: all values of one column in their own pages, addressed by row position. It works on storage values (the output of `Column.to_storage`). `ColumnStore(pool, column: Column, header_page_id: int)`.

| Attribute | Type | Description |
|---|---|---|
| `pool` | BufferPool | Buffer pool used for all page access. |
| `column` | Column | The column definition. |
| `ps` | int | Page size in bytes. |
| `header_page_id` | int | Column header page (counts, min/max, sort state, data-page directory). |
| `num_rows` | int | Values stored, including NULLs. |
| `null_count` | int | Number of NULLs. |
| `sort_state` | int | `SORT_NONE`, `SORT_ASC` or `SORT_DESC`. |
| `minmax_valid` | bool | Whether the header's min/max are current (fixed-width columns only; cleared by `set`). |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `create` | `pool: BufferPool`, `column: Column` (classmethod) | ColumnStore | Creates an empty column. |
| `open` | `pool: BufferPool`, `column: Column`, `header_page_id: int` (classmethod) | ColumnStore | Reopens a column. |
| `append` | `raw: Any` | int | Appends a value (`None` for NULL); returns its row index. |
| `append_many` | `raws: Sequence[Any]` | int | Appends several values; returns the first row index. |
| `get` | `row: int` | Any | Value at a row; `RecordNotFoundError` if out of range. |
| `set` | `row: int`, `raw: Any` | None | Overwrites a value; fixed-width values in place, longer variable-length values repack (and may split) the page. |
| `iter_values` | none | Iterator[Any] | All values in row order, one page at a time. |
| `read_all` | none | List[Any] | All values. |
| `replace_all` | `raws: Sequence[Any]` | None | Rebuilds the column from new values and frees the old pages. |
| `stats` | none | dict | `{"column", "rows", "nulls", "pages", "min", "max", "sorted"}`; `sorted` is `None`, `"asc"` or `"desc"`. |
| `flush_meta` | none | None | Writes the header page. |
| `page_count` | none | int | Pages used, including header and directory pages. |
| `drop` | none | None | Frees every page of the column. |

##### Module `coredb.storage.layouts.dsm`

Internal constants: `_HDR`, `_MAGIC = b"DSMH"`, `_IDS_OFF` (table header page) and `_DELETED`, the hidden `__deleted__` BOOLEAN column.

**Class `DSMTable(StorageLayout)`**: column-oriented table with one `ColumnStore` per attribute; tuples are split on write and recombined on read. Create it with `create`/`open`. Implements the interface above, with these specifics:
* The rid is a row position (`int`). Positions change after `sort_by`.
* `insert_many` appends column by column; `update` returns the same rid.
* `delete` is logical: the first delete creates the hidden `__deleted__` column; `sort_by` removes deleted rows for good.
* `scan(columns)` reads only the pages of the requested columns.

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `update_column` | `rid: int`, `column: str`, `value: Any` | None | Changes one attribute, touching only that column's pages. |
| `scan_column` | `column: str` | Iterator[Any] | Values of one column, skipping deleted rows. |
| `column_stats` | `column: str` | dict | The column's `ColumnStore.stats()`. |
| `sort_by` | `column: str`, `descending: bool = False` | None | Reorders every column by the same permutation so tuples stay intact; NULLs last. |

---

### Sub-package `coredb.buffer`

Page caching. Exports `BufferPool`, `Frame`, `PoolStats`, `ReplacementPolicy`, `available_policies`, `create_policy`, `register_policy`.

#### Module `coredb.buffer.hash_table`

**Class `FixedSizeHashTable`**: page id to frame id, with separate chaining. The bucket array (smallest prime at or above twice `capacity`) is allocated once and never resizes. `FixedSizeHashTable(capacity: int)`.

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `get` | `key: int`, `default=None` | int | Value for `key`, or `default`. |
| `pop` | `key: int`, `*default` | int | Removes and returns the value; `KeyError` if absent and no default. |
| `items` | none | Iterator[Tuple[int, int]] | `(key, value)` pairs. |
| `values` | none | Iterator[int] | Values. |
| `[]`, `in`, `del`, `len()`, `iter()` | standard | | Dict-like access, membership, deletion, size and iteration over keys. |

#### Module `coredb.buffer.buffer_pool`

**Class `Frame`**: one buffer-pool slot holding one page. `Frame(frame_id: int, size: int)`.

| Attribute | Type | Description |
|---|---|---|
| `frame_id` | int | Position in the pool. |
| `data` | bytearray | The page bytes. |
| `page_id` | int | Page held, `INVALID_PAGE_ID` when empty. |
| `pin_count` | int | Active users; a pinned frame is never evicted. |
| `dirty` | bool | Modified since it was read or last written. |

**Class `PoolStats`** (dataclass): buffer-pool counters.

| Attribute | Type | Description |
|---|---|---|
| `hits`, `misses` | int | Requests served from memory or from disk. |
| `evictions` | int | Pages evicted. |
| `dirty_evictions` | int | Evictions that wrote the page back. |
| `flush_writes` | int | Writes caused by `flush_page`/`flush_all`. |
| `new_pages` | int | Pages created with `new_page`. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `requests` | property | int | `hits + misses`. |
| `hit_ratio` | property | float | `hits / requests` (0.0 if none). |
| `reset` | none | None | Zeroes the counters. |
| `snapshot` | none | Dict[str, float] | Counters plus `requests` and `hit_ratio`. |

**Class `BufferPool`**: fixed number of frames, pin counting, dirty tracking, write-on-evict. `BufferPool(disk: DiskManager, num_frames: int, policy: str = "lru", **policy_options)`.

| Attribute | Type | Description |
|---|---|---|
| `disk` | DiskManager | Underlying file. |
| `page_size` | int | Bytes per frame. |
| `num_frames` | int | Number of frames. |
| `stats` | PoolStats | Counters. |
| `policy` | ReplacementPolicy | Active policy instance. |
| `policy_name` | str | Name it was created with. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `fetch_page` | `page_id: int` | Frame | Pins and returns the page's frame, reading it on a miss and evicting a victim if needed (written back if dirty). `PageNotFoundError`; `BufferPoolFullError` if every frame is pinned. |
| `new_page` | none | Frame | Allocates a zeroed page; returned pinned and dirty. |
| `unpin_page` | `page_id: int`, `is_dirty: bool = False` | None | Releases one pin; `is_dirty=True` marks the page modified. |
| `flush_page` | `page_id: int` | bool | Writes the page if dirty; `False` if not resident. |
| `flush_all` | none | None | Writes every dirty page. |
| `checkpoint` | none | None | `flush_all` plus a file sync. |
| `delete_page` | `page_id: int` | bool | Drops the page without write-back and frees it; `False` if pinned. |
| `close` | none | None | Same as `checkpoint` (does not close the file). |
| `set_policy` | `name: str`, `**options` | None | Swaps the policy at runtime; resident pages are re-registered. |
| `pin` | `page_id: int`, `write: bool = False` (context manager) | Frame | Fetches the page, unpins on exit (marked dirty if `write`). |
| `new` | none (context manager) | Frame | Creates a page, unpins it dirty on exit. |
| `is_resident` | `page_id: int` | bool | Whether the page is in memory. |
| `resident_pages` | none | List[int] | Ids of the pages in memory. |
| `pinned_count` | none | int | Frames currently pinned. |
| `pin_count` | `page_id: int` | int | Pins on one page (0 if not resident). |

#### Sub-package `coredb.buffer.policies`

Page replacement algorithms. Exports the interface, the four policies and the registry functions.

##### Module `coredb.buffer.policies.base`

**Class `ReplacementPolicy`** (ABC): `ReplacementPolicy(capacity: int)`. The pool tracks resident pages by id through these methods; `name: str` is the registry name and `capacity: int` the frame count.

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `record_access` | `page_id: int` | None | Called on every fetch. |
| `set_evictable` | `page_id: int`, `evictable: bool` | None | `False` while the page is pinned. |
| `evict` | none | Optional[int] | Chooses and forgets a victim among evictable pages; `None` if there is none. |
| `remove` | `page_id: int` | None | Forgets a deleted page. |
| `size` | none | int | Number of evictable pages. |

##### Modules `lru`, `clock`, `lru_k`, `two_q`

Each implements `ReplacementPolicy`; only the constructor and algorithm differ.

| Class (`name`) | Constructor parameters | Algorithm |
|---|---|---|
| `LRUPolicy` (`"lru"`) | `capacity: int` | Evicts the least recently used page; recency is refreshed on access and on unpin. |
| `ClockPolicy` (`"clock"`) | `capacity: int`, `initial_ref: bool = True` | Second chance: a hand sweeps a circle of slots, clearing reference bits; `initial_ref` sets the bit of newly loaded pages. |
| `LRUKPolicy` (`"lru-k"`) | `capacity: int`, `k: int = 2`, `history_limit: Optional[int] = None` | Evicts the page with the largest backward K-distance (fewer than `k` accesses counts as infinite). Keeps access history of up to `history_limit` evicted pages (default `2 * capacity`). Attributes: `k`, `history_limit`. |
| `TwoQPolicy` (`"2q"`) | `capacity: int`, `kin_ratio: float = 0.25`, `kout_ratio: float = 0.5` | A1in FIFO for first-time pages, A1out ghost list of recently evicted ids, Am LRU for re-referenced pages. Attributes: `kin`, `kout` (sizes of A1in and A1out). |

##### Module `coredb.buffer.policies.registry`

Internal: `_REGISTRY` maps names (and aliases `"lruk"`, `"lru_k"`, `"twoq"`) to policy classes.

| Function | Parameters | Returns | Description |
|---|---|---|---|
| `available_policies` | none | List[str] | `["lru", "clock", "lru-k", "2q"]`. |
| `register_policy` | `name: str`, `cls: Type[ReplacementPolicy]` | None | Adds a custom policy. |
| `create_policy` | `name: str`, `capacity: int`, `**options` | ReplacementPolicy | Builds a policy by name; `ConfigError` if unknown. |

---

### Sub-package `coredb.catalog`

Column types, schemas, row encoding and the persistent table catalog. Exports `Column`, `DataType`, `Schema`, `encode_row`, `decode_row`.

#### Module `coredb.catalog.types`

| Global variable | Type | Description |
|---|---|---|
| `TYPE_CODES` | Dict[DataType, int] | Numeric code (1 to 8) of each type, stored in column header pages. |

**Class `DataType`** (`str`, `Enum`): column types.

| Member | Python type | Storage |
|---|---|---|
| `INTEGER` | int | Signed 64-bit. |
| `FLOAT` | float | IEEE double. |
| `BOOLEAN` | bool | 1 byte. |
| `DECIMAL` | decimal.Decimal | Exact: scaled signed 64-bit integer; precision up to 18. |
| `TIMESTAMP` | datetime.datetime | UTC microseconds since the epoch (naive values are taken as UTC; an int is accepted as microseconds). |
| `VARCHAR`, `TEXT` | str | Variable-length UTF-8; `VARCHAR` is limited by `max_length`. |
| `BYTES` | bytes | Variable-length. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `parse` | `name: str or DataType` (classmethod) | DataType | Case-insensitive lookup; aliases `INT`, `BIGINT`, `BOOL`, `DOUBLE`, `REAL`, `NUMERIC`, `TIMESTAMPTZ`, `BLOB`, `STRING`. `SchemaError` if unknown. |

**Class `Column`** (frozen dataclass): `Column(name, type, nullable=True, max_length=None, precision=None, scale=None)`.

| Attribute | Type | Description |
|---|---|---|
| `name` | str | Column name. |
| `type` | DataType | Accepts a `DataType` or its name as a string. |
| `nullable` | bool | Whether NULL is allowed (default `True`). |
| `max_length` | Optional[int] | `VARCHAR` limit (default 255). |
| `precision`, `scale` | Optional[int] | `DECIMAL(p, s)` (defaults 18 and 2). |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `is_fixed` | property | bool | Whether the type has a fixed width. |
| `width` | property | int | Bytes per value (0 for variable-length types). |
| `identity` | property | bool | Whether the Python value equals the stored value (no conversion needed on read). |
| `to_storage` | `v: Any` | Any | Validates a Python value and converts it to storage form; `SchemaError` if invalid. |
| `from_storage` | `raw: Any` | Any | Converts a stored value back to its Python value. |
| `pack` | `raw: Any` | bytes | Packs a fixed-width value. |
| `pack_into` | `buf`, `off: int`, `raw: Any` | None | Packs a fixed-width value into a buffer. |
| `unpack_from` | `buf`, `off: int` | Any | Reads a fixed-width value. |
| `encode_var` | `raw: Any` | bytes | Bytes of a variable-length value. |
| `decode_var` | `b: bytes` | Any | Variable-length value from bytes. |
| `to_dict` | none | dict | Catalog form. |
| `from_dict` | `d: dict` (classmethod) | Column | Rebuilds from catalog form. |

#### Module `coredb.catalog.schema`

**Class `Schema`**: ordered columns of a table; raises `SchemaError` for no columns or duplicate names. `Schema(columns: Iterable[Column])`. Supports `len()`, iteration over columns, `==` and `repr`.

| Attribute | Type | Description |
|---|---|---|
| `columns` | Tuple[Column, ...] | The columns, in order. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `names` | property | List[str] | Column names. |
| `index` | `name: str` | int | Position of a column; `SchemaError` if unknown. |
| `column` | `name: str` | Column | Column by name. |
| `check_row` | `row: Sequence` | None | Checks the length and NOT NULL rules; `SchemaError` on violation. |
| `to_dict` | none | list | Catalog form. |
| `from_dict` | `items: list` (classmethod) | Schema | Rebuilds from catalog form. |

#### Module `coredb.catalog.codec`

Row encoding for NSM: a null bitmap, then each non-null value (fixed-width packed, variable-length with a 2-byte length).

| Function | Parameters | Returns | Description |
|---|---|---|---|
| `encode_row` | `schema: Schema`, `row: Sequence` | bytes | Encodes a row; `SchemaError` if it violates the schema. |
| `decode_row` | `schema: Schema`, `buf`, `off: int = 0` | Tuple | Decodes a row starting at `off`. |

#### Module `coredb.catalog.store`

Internal constants: `_HDR`, `_MAGIC = b"CATP"` (catalog page layout).

**Class `CatalogStore`**: the table catalog, kept as JSON in a chain of pages. `CatalogStore(pool: BufferPool, root_page_id: int)`.

| Attribute | Type | Description |
|---|---|---|
| `pool` | BufferPool | Buffer pool used for page access. |
| `root` | int | First page of the chain. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `init_root` | `pool: BufferPool` (classmethod) | int | Creates an empty catalog root page and returns its id. |
| `load` | none | dict | `{"tables": {name: {"layout": str, "header_page": int, "schema": list}}}`. |
| `save` | `obj: dict` | None | Rewrites the catalog, growing or shrinking the page chain as needed. |


---

### Sub-package `coredb.index`

Persistent secondary indexes and the table adapter that keeps them synchronized with table rows. The package exports `BPlusTree`, `LSMTree`, `IndexedTable`, `IndexManager`, `IndexSelectionPolicy` and `WorkloadProfile`.

#### Module `coredb.index.base`

Defines the common index contract and shared statistics.

| Global | Type | Description |
|---|---|---|
| `RID_BYTES` | int | `8`: encoded record identifiers are exactly eight bytes. |
| `MIN_RID` | bytes | Eight zero bytes; lower sentinel used for range bounds. |
| `MAX_RID` | bytes | Eight `0xFF` bytes; upper sentinel used for range bounds. |
| `Entry` | Type alias | `Tuple[bytes, bytes]`: `(encoded_key, encoded_rid)`. |

**Class `IndexStats`** (dataclass): operation and storage counters shared by index implementations.

| Attribute | Type | Default | Description |
|---|---|---:|---|
| `inserts`, `deletes`, `lookups`, `range_scans` | int | `0` | Number of corresponding operations. |
| `page_modifications` | int | `0` | B+ Tree node-page rewrites. |
| `splits`, `merges` | int | `0` | B+ Tree structural changes. |
| `flushes`, `compactions` | int | `0` | LSM MemTable flushes and compactions. |
| `bytes_written` | int | `0` | Bytes written by LSM WAL, SSTables and manifest. |
| `logical_bytes` | int | `0` | Encoded entry bytes submitted by callers. |
| `compaction_bytes_read` | int | `0` | SSTable bytes read during compaction. |

| Method / property | Parameters | Returns | Description |
|---|---|---|---|
| `write_amplification` | property | float | `bytes_written / logical_bytes`, or `0.0` when no logical bytes were written. |
| `reset` | none | None | Resets every counter to zero. |
| `snapshot` | none | `Dict[str, float]` | Counter copy including `write_amplification`. |

**Class `Index`** (ABC): interface implemented by every index. Keys and record ids are encoded byte strings; entries are unique `(key, rid)` pairs.

| Method / property | Signature | Returns | Description |
|---|---|---|---|
| `insert` | `insert(key: bytes, rid: bytes)` | bool | Adds an entry. Returns `False` if the exact pair already exists where supported; a unique index raises `DuplicateKeyError` if the key already exists. |
| `delete` | `delete(key: bytes, rid: bytes)` | bool | Removes the pair; `False` if it was absent. |
| `bulk_load` | `bulk_load(entries: Iterable[Entry])` | None | Loads entries into an empty index. Input should be sorted by `(key, rid)` for efficient implementation-specific loading. |
| `search` | `search(key: bytes)` | `List[bytes]` | Returns matching record ids in ascending encoded order. |
| `contains` | `contains(key: bytes)` | bool | Whether at least one record id exists for the key. |
| `range` | `range(low: Optional[bytes] = None, high: Optional[bytes] = None, include_low: bool = True, include_high: bool = True, reverse: bool = False)` | `Iterator[Entry]` | Iterates entries in key order within optional inclusive/exclusive bounds. The index must not be modified while the iterator is consumed. |
| `estimate_range` | `estimate_range(low: Optional[bytes] = None, high: Optional[bytes] = None, include_low: bool = True, include_high: bool = True)` | int | Estimates the number of entries in a range. |
| `entry_count` | property | int | Number of live entries. |
| `size_bytes` | `size_bytes()` | int | Storage occupied by the index. |
| `statistics` | `statistics()` | dict | Implementation-specific structural statistics. |
| `flush` | `flush()` | None | Makes index metadata or log data durable according to the implementation. |
| `close` | `close()` | None | Closes index resources. |
| `drop` | `drop()` | None | Removes all pages or files owned by the index. |

#### Module `coredb.index.keys`

Converts typed column values into lexicographically ordered byte keys. Component encodings preserve the ordering of the underlying values. Composite keys concatenate prefix-free component encodings. Rows containing `NULL` or `NaN` in any indexed column produce no key and therefore have no index entry.

| Global | Type | Description |
|---|---|---|
| `NO_ROWS` | str | Sentinel indicating that a predicate cannot match any row. |
| `ALL_ROWS` | str | Sentinel indicating that a predicate matches every non-NULL value. |

| Function | Parameters | Returns | Description |
|---|---|---|---|
| `max_key_bytes` | `page_size: int` | int | Largest encoded key accepted by the B+ Tree while preserving room for at least four entries per page. |
| `prefix_successor` | `prefix: bytes` | `Optional[bytes]` | Smallest byte string greater than every byte string beginning with `prefix`; returns `None` when no finite successor exists. |
| `normalize_bound` | `column: Column`, `op: str`, `value: Any` | `Union[Tuple[str, Any], str]` | Converts a Python comparison literal to an equivalent comparison against the column's storage value. Returns `(normalized_operator, storage_bound)`, `NO_ROWS` or `ALL_ROWS`. Supported operators: `=`, `<`, `<=`, `>` and `>=`. |
| `compare_storage` | `stored: Any`, `op: str`, `bound: Any` | bool | Evaluates a normalized comparison on storage values; NULL never matches. |

**Class `KeyCodec`**: encoder for one or more columns of a table.

`KeyCodec(schema: Schema, column_names: Sequence[str], page_size: int = 4096)` validates the selected columns and prepares their encoders. A key exceeding the page-dependent maximum raises `KeyTooLargeError`.

| Attribute | Type | Description |
|---|---|---|
| `column_names` | Tuple[str, ...] | Indexed columns in key order. |
| `positions` | Tuple[int, ...] | Column positions in the schema. |
| `columns` | Tuple[Column, ...] | Corresponding column definitions. |
| `max_bytes` | int | Maximum encoded key length. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `len(codec)` | none | int | Number of indexed columns. |
| `encode_component` | `i: int`, `storage_value: Any` | bytes | Encodes one already-converted storage value. |
| `encode_storage` | `values: Sequence[Any]` | `Optional[bytes]` | Encodes storage values; returns `None` if any component is NULL or NaN. |
| `key_for_row` | `row: Sequence[Any]` | `Optional[bytes]` | Builds a key from a row in Python-value form, converting each selected value through its `Column`. |

#### Module `coredb.index.btree`

| Global | Type | Description |
|---|---|---|
| `HDR_SIZE` | int | `16`: fixed B+ Tree node-header size in bytes. |
| `BULK_FILL` | float | `0.9`: target page occupancy used by bulk loading. |

Page-oriented B+ Tree. Nodes are stored in the database file through the shared `BufferPool`; leaves are linked for ordered scans. Supports unique keys, bulk loading, range estimates and structural verification.

**Class `BPlusTree(Index)`**: persistent B+ Tree implementation.

| Constructor / factory | Signature | Returns | Description |
|---|---|---|---|
| `__init__` | `BPlusTree(pool, meta_page_id: int, name: str = "")` | BPlusTree | Opens an existing tree from its metadata page. |
| `create` | `create(pool, unique: bool = False, name: str = "")` (classmethod) | BPlusTree | Allocates metadata and root pages for a new tree. |
| `open` | `open(pool, meta_page_id: int, name: str = "")` (classmethod) | BPlusTree | Opens an existing tree. |

| Attribute | Type | Description |
|---|---|---|
| `pool` | BufferPool | Shared page buffer pool. |
| `meta_page_id` | int | Metadata page id. |
| `name` | str | Index name. |
| `unique` | bool | Whether duplicate keys are prohibited. |
| `stats` | IndexStats | Operation counters. |
| `root` | int | Root node page id. |
| `height` | int | Number of levels in the tree. |
| `entry_count` | property, int | Number of entries. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `insert` | `key: bytes`, `rid: bytes` | bool | Inserts a key/record-id pair, splitting nodes when needed. |
| `delete` | `key: bytes`, `rid: bytes` | bool | Deletes a pair and rebalances underfull nodes. |
| `search` | `key: bytes` | `List[bytes]` | Returns all record ids for an exact key. |
| `contains` | `key: bytes` | bool | Tests whether the key exists. |
| `range` | `low=None`, `high=None`, `include_low=True`, `include_high=True`, `reverse=False` | `Iterator[Entry]` | Scans linked leaves in key order or reverse order. |
| `bulk_load` | `entries: Iterable[Entry]` | None | Builds a tree from sorted entries using `BULK_FILL`. |
| `estimate_range` | `low=None`, `high=None`, `include_low=True`, `include_high=True` | int | Estimates range cardinality using positions in the tree. |
| `analyze` | none | dict | Scans leaves to calculate and persist the number of distinct keys. |
| `statistics` | none | dict | Returns type, entries, distinct keys, height, pages and size in bytes. |
| `size_bytes` | none | int | Number of allocated tree pages multiplied by page size. |
| `flush` | none | None | Writes tree metadata. |
| `close` | none | None | Flushes metadata. |
| `drop` | none | None | Frees every node and metadata page owned by the tree. |
| `verify` | none | dict | Checks structural invariants; raises `IndexOperationError` on the first violation. |

#### Module `coredb.index.lsm`

Log-structured merge-tree index. Writes are appended to a write-ahead log and applied to an in-memory MemTable. MemTables are flushed into sorted-string-table (SSTable) files; size-tiered compaction merges runs and removes obsolete entries. Files are stored in the directory supplied to the constructor.

**Class `LSMTree(Index)`**:

`LSMTree(directory: str, *, memtable_bytes: int = 256 * 1024, compaction_threshold: int = 4, size_ratio: float = 4.0, auto_compact: bool = True, fsync: bool = False, sparse_interval: int = 32, name: str = "")` opens or creates the LSM directory and recovers the WAL. Invalid MemTable size, compaction threshold or sparse interval raises `IndexOperationError`.

| Attribute | Type | Description |
|---|---|---|
| `dir` | str | Directory containing the manifest, WAL and SSTables. |
| `name` | str | Index name. |
| `memtable_bytes` | int | MemTable flush threshold in bytes. |
| `compaction_threshold` | int | Number of similarly sized SSTables required for a compaction run. |
| `size_ratio` | float | Maximum largest-to-smallest SSTable size ratio within a candidate run. |
| `auto_compact` | bool | Whether a MemTable flush triggers compaction. |
| `fsync` | bool | Whether file writes are synchronized to stable storage. |
| `sparse_interval` | int | Number of entries between sparse SSTable index samples. |
| `stats` | IndexStats | Operation and write-amplification counters. |
| `entry_count` | property, int | Current live entry count. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `insert` | `key: bytes`, `rid: bytes` | bool | Appends a put operation to the WAL and MemTable. |
| `delete` | `key: bytes`, `rid: bytes` | bool | Appends a tombstone for the pair. |
| `search` | `key: bytes` | `List[bytes]` | Resolves the newest operation for each matching record id. |
| `range` | `low=None`, `high=None`, `include_low=True`, `include_high=True`, `reverse=False` | `Iterator[Entry]` | Merges the MemTable and SSTable streams; reverse scans materialize the selected range. |
| `estimate_range` | `low=None`, `high=None`, `include_low=True`, `include_high=True` | int | Estimates matching entries from the MemTable and SSTable sparse indexes. |
| `flush_memtable` | none | None | Writes the MemTable to an SSTable, publishes the manifest and resets the WAL. |
| `compact` | none | int | Runs every currently eligible size-tiered compaction and returns the number performed. |
| `compact_all` | none | None | Flushes pending writes and merges all SSTables into one, dropping obsolete tombstones. |
| `statistics` | none | dict | Returns type, entries, unknown distinct-key count, SSTable count, MemTable entries and size. |
| `size_bytes` | none | int | Total WAL, SSTable and manifest size. |
| `flush` | none | None | Synchronizes the WAL. |
| `close` | none | None | Flushes pending data, writes the manifest and closes the WAL/SSTables; safe to call more than once. |
| `drop` | none | None | Closes resources and removes the index directory. |

#### Module `coredb.index.manager`

Owns index definitions and live index instances, creates and opens index structures, rebuilds them from table contents, and chooses a structure when `kind="auto"` is requested.

| Global | Type | Description |
|---|---|---|
| `KINDS` | Tuple[str, ...] | Supported creation choices: `("btree", "lsm", "auto")`. |

**Class `RidCodec`**: converts layout-specific record ids to the fixed eight-byte representation used by index structures.

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `__init__` | `kind: str` | None | Selects `"tuple"` for NSM rids or `"int"` for DSM rids; other values raise `IndexOperationError`. |
| `kind_for_layout` | `layout_name: str` (staticmethod) | str | Returns `"tuple"` for `"nsm"`, otherwise `"int"`. |
| `to_bytes` | `rid: Any` | bytes | Encodes `(page_id, slot)` as two unsigned 32-bit integers or an integer rid as unsigned 64-bit. |
| `from_bytes` | `b: bytes` | Any | Decodes the corresponding representation. |

**Class `WorkloadProfile`** (dataclass): expected index workload.

| Attribute | Type | Default | Description |
|---|---|---:|---|
| `read_ratio` | float | `0.5` | Fraction of operations expected to be reads. |
| `range_ratio` | float | `0.2` | Fraction of reads expected to be range scans. |
| `expected_rows` | int | `100000` | Expected number of rows. |

| Method / property | Parameters | Returns | Description |
|---|---|---|---|
| `validate` | none | WorkloadProfile | Validates ratios and row count; returns `self`. |
| `write_ratio` | property | float | `1.0 - read_ratio`. |

**Class `SelectionDecision`** (dataclass): records the selected index type and explanation.

| Attribute | Type | Default | Description |
|---|---|---|---|
| `kind` | str | required | Selected `"btree"` or `"lsm"`. |
| `reason` | str | required | Human-readable explanation. |
| `inputs` | dict | `{}` | Profile and policy values used to decide. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `to_dict` | none | dict | Serializes the decision. |

**Class `IndexSelectionPolicy`** (dataclass): heuristic for selecting B+ Tree or LSM Tree.

| Attribute | Type | Default | Description |
|---|---|---:|---|
| `write_threshold` | float | `0.6` | Minimum write share for considering LSM. |
| `max_range_ratio` | float | `0.3` | Maximum range-scan share among reads for considering LSM. |
| `min_rows` | int | `1000` | Below this row count, choose B+ Tree. |
| `calibrated` | bool | `False` | Whether thresholds were loaded from calibration data. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `from_dict` | `d: dict` (classmethod) | IndexSelectionPolicy | Creates a policy from recognized dataclass fields. |
| `from_calibration_file` | `path: str` (classmethod) | IndexSelectionPolicy | Loads `calibration.policy` from a JSON calibration file; raises `IndexOperationError` if absent. |
| `choose` | `profile: WorkloadProfile`, `unique: bool` | SelectionDecision | Selects B+ Tree for unique/small/read-heavy/range-heavy workloads and LSM for sufficiently large write-heavy workloads with few range scans. |

**Class `IndexDef`** (dataclass): serializable catalog definition.

| Attribute | Type | Description |
|---|---|---|
| `name` | str | Index name. |
| `table` | str | Owning table name. |
| `columns` | List[str] | Indexed columns in key order. |
| `kind` | str | `"btree"` or `"lsm"`. |
| `unique` | bool | Whether keys must be unique. |
| `rid_kind` | str | `"tuple"` for NSM or `"int"` for DSM. |
| `meta_page` | Optional[int] | B+ Tree metadata page id; `None` for LSM. |
| `options` | dict | LSM constructor options. |
| `decision` | dict | Serialized selection decision. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `to_dict` | none | dict | Serializes the definition. |
| `from_dict` | `d: dict` (classmethod) | IndexDef | Reconstructs a definition. |

**Class `ManagedIndex`**: combines an `IndexDef`, index structure, `KeyCodec` and `RidCodec` for one table.

| Attribute / method | Signature | Returns | Description |
|---|---|---|---|
| `name`, `columns`, `kind`, `unique` | properties | str / List[str] / bool | Definition fields exposed directly. |
| `key_for_row` | `row: Sequence` | `Optional[bytes]` | Encodes the indexed columns of a row. |
| `rid_bytes` | `rid: Any` | bytes | Encodes a layout record id. |
| `bounds` | `equals: Sequence[Any] = ()`, `conditions: Sequence[Tuple[str, Any]] = ()` | `Optional[Tuple[Optional[bytes], Optional[bytes]]]` | Converts leading-column equality and range conditions into a half-open encoded key range; `None` means no row can match. |
| `rids_for` | `equals=()`, `conditions=()`, `reverse=False` | `List[Any]` | Executes the index range and decodes record ids. |
| `estimate` | `equals=()`, `conditions=()` | int | Estimates the number of matching entries. |
| `describe` | none | dict | Returns definition, selection decision, index statistics and counters. |

**Class `IndexManager`**: registry and lifecycle owner.

`IndexManager(pool: BufferPool, directory: str, fsync: bool = False, policy: Optional[IndexSelectionPolicy] = None)`.

| Attribute | Type | Description |
|---|---|---|
| `pool` | BufferPool | Shared page pool for B+ Trees. |
| `directory` | str | Parent directory for LSM index directories. |
| `fsync` | bool | LSM file synchronization setting. |
| `policy` | IndexSelectionPolicy | Active automatic-selection policy. |
| `on_change` | Optional[Callable[[str, str], None]] | Optional callback invoked with `("set", name)` or `("drop", name)` when a definition changes. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `get` | `name: str` | ManagedIndex | Looks up an index; `CatalogError` if unknown. |
| `for_table` | `table: str` | `List[ManagedIndex]` | Indexes belonging to a table. |
| `names` | none | `List[str]` | Sorted index names. |
| `definitions` | none | `Dict[str, dict]` | Serialized definitions keyed by index name. |
| `create` | `table_name: str`, `table`, `columns: Sequence[str]`, `name: Optional[str] = None`, `kind: str = "auto"`, `unique: bool = False`, `workload: Optional[WorkloadProfile] = None`, `**options` | ManagedIndex | Creates and populates an index. Unique LSM indexes are rejected. |
| `open` | `defn: IndexDef`, `table`, `rebuild: bool = False` | ManagedIndex | Attaches a persisted index, rebuilding when requested or when opening fails. |
| `rebuild` | `m: ManagedIndex`, `table` | ManagedIndex | Recreates an index from the table's current rows. |
| `drop` | `name: str` | None | Drops an index and unregisters it. |
| `drop_table` | `table: str` | `List[str]` | Drops every index belonging to a table and returns their names. |
| `flush_all` | none | None | Flushes all managed indexes. |
| `close_all` | none | None | Closes all managed indexes. |
| `stats` | none | dict | Per-index kind, size, entry count and counters. |

#### Module `coredb.index.indexed_table`

Wraps a `StorageLayout` and maintains its indexes across row mutations. `Database.table()` returns this adapter for indexed tables. It also forwards layout-specific methods to the wrapped layout.

**Class `IndexedTable(StorageLayout)`**: indexed table adapter.

`IndexedTable(inner: StorageLayout, name: str, manager: IndexManager)`.

| Attribute | Type | Description |
|---|---|---|
| `inner` | StorageLayout | Underlying NSM or DSM table. |
| `name` | str | Table name. |
| `manager` | IndexManager | Manager containing this table's indexes. |
| `schema` | Schema | Same schema as the wrapped table. |
| `header_page_id` | int | Same table header page id as the wrapped table. |
| `layout_name` | property, str | Layout name of the wrapped table. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `indexes` | none | `List[ManagedIndex]` | All indexes on this table. |
| `indexes_on` | `column: str` | `List[ManagedIndex]` | Indexes whose first key column is the specified column. |
| `index_scan` | `index_name: str`, `equals: Sequence[Any] = ()`, `conditions: Sequence[Tuple[str, Any]] = ()`, `reverse: bool = False` | `List[Any]` | Returns matching decoded record ids. |
| `index_estimate` | `index_name: str`, `equals: Sequence[Any] = ()`, `conditions: Sequence[Tuple[str, Any]] = ()` | int | Estimates matching entries. |
| `insert` | `row: Sequence` | Any | Inserts a row and all applicable index entries. Checks unique constraints before writing the row. |
| `insert_many` | `rows` | `List[Any]` | Inserts rows while maintaining indexes. Uses the underlying layout's bulk path when no indexes exist. |
| `update` | `rid: Any`, `row: Sequence` | Any | Updates a row and its index entries; returns the resulting rid, which may change for NSM. |
| `update_column` | `rid: Any`, `column: str`, `value: Any` | None | Forwards a column update and maintains indexes containing that column. Supported only by layouts that implement it. |
| `delete` | `rid: Any` | None | Removes index entries before deleting the row slot. |
| `sort_by` | `column: str`, `descending: bool = False` | None | Forwards the layout sort and rebuilds indexes because row positions may change. |
| `rebuild_indexes` | none | None | Rebuilds every index from the wrapped table's current contents. |
| `get` | `rid: Any` | Tuple | Reads a row. |
| `scan` | `columns: Optional[Sequence[str]] = None` | `Iterator[Tuple[Any, Tuple]]` | Scans rows, optionally projecting columns. |
| `count` | none | int | Live row count. |
| `page_count` | none | int | Pages used by the table. |
| `flush_meta` | none | None | Flushes underlying table metadata. |
| `drop` | none | None | Drops this table's indexes and then the underlying table. |

When an index update fails after the row has committed, the adapter rebuilds indexes from the actual table contents. `MutationRecoveryError.committed` communicates whether the row mutation is known to have committed (`True`), rolled back (`False`) or has an unknown outcome (`None`).

---

### Sub-package `coredb.objects`

Page-backed storage for large binary objects. Object data is stored in pages allocated through the database buffer pool. The package exports `ObjectStore`, `format_ref` and `parse_ref`.

#### Module `coredb.objects.store`

| Global | Type | Description |
|---|---|---|
| `HEAD_SIZE` | int | Size in bytes of an object-head page header. |
| `DATA_SIZE` | int | Size in bytes of an object-data page header. |
| `FLAG_ENCRYPTED` | int | Flag indicating that the object's stored payload is encrypted. |
| `REF_PREFIX` | str | `"obj://"`: prefix of an object reference. |

| Function | Parameters | Returns | Description |
|---|---|---|---|
| `format_ref` | `page_id: int`, `tag: int` | str | Formats a page id and generation tag as an object reference. |
| `parse_ref` | `ref: str` | `Tuple[int, int]` | Parses an object reference into its page id and tag. |

**Class `ObjectStore`**: allocates, reads, encrypts, reference-counts and frees objects.

`ObjectStore(pool, hook: Optional[EncryptionHook] = None, state: Optional[dict] = None)` uses the shared buffer pool. `state` is the dictionary previously returned by `state()`; pass it when reopening an existing object store. `NoEncryption` is treated as no encryption hook.

| Attribute | Type | Description |
|---|---|---|
| `pool` | BufferPool | Shared page pool. |
| `ps` | int | Page size. |
| `head_cap` | int | Payload capacity available in an object-head page. |
| `data_cap` | int | Payload capacity available in an object-data page. |
| `hook` | Optional[EncryptionHook] | Encryption implementation, if enabled. |
| `encrypted` | bool | Whether this store's object payloads are encrypted. |
| `locked` | bool | Whether encrypted contents cannot currently be decrypted because no hook was supplied. |
| `counters` | dict | `puts`, `gets`, `deletes`, `bytes_put` and `bytes_got` counters. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `state` | none | dict | Returns non-secret encryption metadata suitable for persistence in the catalog. |
| `put` | `data: bytes` | str | Stores bytes and returns a new `obj://` reference. |
| `get` | `ref: str` | bytes | Reads and decrypts an object; raises `ObjectNotFoundError` for a missing/stale reference and `DecryptionError` for invalid encrypted data or key. |
| `delete` | `ref: str` | None | Deletes an object and its pages. |
| `exists` | `ref: str` | bool | Checks whether the reference identifies a live object. |
| `check` | `ref: str` | None | Validates that the reference exists and is readable at the reference level. |
| `size` | `ref: str` | int | Stored plaintext size in bytes. |
| `refcount` | `ref: str` | int | Current reference count. |
| `add_reference` | `ref: str` | int | Increments and returns the reference count. |
| `release_reference` | `ref: str`, `free_when_unreferenced: bool = True` | int | Decrements and returns the count; frees the object when it reaches zero if requested. |
| `refs` | none | `List[str]` | Lists live object references. |
| `unreferenced` | none | `List[str]` | Lists objects with zero references. |
| `collect_unreferenced` | none | int | Frees all unreferenced objects and returns the number collected. |
| `recount` | `references: Mapping[str, int]` | `Dict[str, int]` | Replaces stored counts with counts computed from table rows and collects objects not referenced by those rows. |
| `usage` | none | dict | Returns object count, payload bytes, page usage and operation counters. |

---

### Sub-package `coredb.security`

Encryption interfaces and implementations for object payloads. These hooks do not encrypt table pages, index pages, object metadata or object sizes. The package exports `EncryptionHook`, `NoEncryption`, `CallbackEncryptionHook` and `AuthenticatedStreamHook`.

#### Module `coredb.security.hooks`

**Class `EncryptionHook`** (ABC): contract for an object-payload encryption implementation.

| Attribute | Type | Description |
|---|---|---|
| `name` | str | Implementation name. |
| `encrypting` | bool | Whether the hook actually encrypts data. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `encrypt` | `plaintext: bytes`, `context: bytes` | bytes | Produces the stored blob. `context` is associated data supplied by the object store. |
| `decrypt` | `blob: bytes`, `context: bytes` | bytes | Returns plaintext; invalid keys, context or modified data should raise `DecryptionError`. |
| `key_check` | none | `Optional[bytes]` | Returns a short non-secret verifier for checking whether the supplied key matches the store. |

**Class `NoEncryption(EncryptionHook)`**: pass-through implementation; `encrypting` is `False` and both operations return a bytes copy of their input.

**Class `CallbackEncryptionHook(EncryptionHook)`**: adapter for an application-supplied cipher.

`CallbackEncryptionHook(encrypt_fn: Callable[[bytes, bytes], bytes], decrypt_fn: Callable[[bytes, bytes], bytes], name: str = "callback", key_check: Optional[bytes] = None)`.

| Attribute | Type | Description |
|---|---|---|
| `name` | str | Adapter name. |
| `encrypting` | bool | `True`. |

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `encrypt` | `plaintext: bytes`, `context: bytes` | bytes | Calls `encrypt_fn(plaintext, context)` and converts the result to bytes. |
| `decrypt` | `blob: bytes`, `context: bytes` | bytes | Calls `decrypt_fn`; wraps other callback exceptions as `DecryptionError`. |
| `key_check` | none | `Optional[bytes]` | Returns the configured verifier. |

#### Module `coredb.security.stream`

**Global `MIN_KEY_BYTES`** (`int`): minimum accepted master-key length, `16` bytes.

**Class `AuthenticatedStreamHook(EncryptionHook)`**: standard-library reference implementation using HMAC-SHA256-derived encryption and authentication keys, a per-message nonce and encrypt-then-MAC. It is provided as a dependency-free reference implementation, not as a substitute for a vetted production AEAD cipher.

`AuthenticatedStreamHook(key: bytes, nonce_source: Callable[[int], bytes] = os.urandom)` requires a key of at least `MIN_KEY_BYTES` bytes. `nonce_source` must return the requested number of bytes.

| Method | Parameters | Returns | Description |
|---|---|---|---|
| `from_passphrase` | `passphrase: str`, `salt: bytes`, `iterations: int = 200000`, `**kw` (classmethod) | AuthenticatedStreamHook | Derives a 32-byte key with PBKDF2-HMAC-SHA256 and constructs the hook. Salt must be at least eight bytes; the application is responsible for retaining it. |
| `key_check` | none | bytes | Returns the 16-byte key verifier stored with object-store metadata. |
| `encrypt` | `plaintext: bytes`, `context: bytes` | bytes | Encrypts and authenticates the payload using a fresh nonce. |
| `decrypt` | `blob: bytes`, `context: bytes` | bytes | Verifies the authentication tag before returning plaintext; raises `DecryptionError` for malformed data, a wrong key/context or modified contents. |

---

## Public API quick reference

The top-level package re-exports the following names for application use:

```python
from coredb import (
    Database,
    Config,
    auto_buffer_frames,
    Column,
    DataType,
    Schema,
    BufferPool,
    DiskManager,
    available_policies,
    BPlusTree,
    LSMTree,
    IndexedTable,
    IndexManager,
    IndexSelectionPolicy,
    WorkloadProfile,
    ObjectStore,
    EncryptionHook,
    NoEncryption,
    CallbackEncryptionHook,
    AuthenticatedStreamHook,
)
```

Typical database usage:

```python
from coredb import Column, DataType, Database, Schema

schema = Schema([
    Column("id", DataType.INTEGER, nullable=False),
    Column("name", DataType.VARCHAR, max_length=120),
])

with Database("app.coredb") as db:
    db.create_table("users", schema)
    users = db.table("users")
    rid = users.insert((1, "Ada"))
    row = users.get(rid)
```

The reference above describes the symbols and signatures implemented under `engine/src/coredb/`. Private names beginning with `_` are implementation details and are intentionally not part of the public API reference.
