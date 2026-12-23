# Distributed design

The default experiment uses three local worker processes, one static Raft
group and two logical shards. A customer key is a nonnegative integer.
Customer ID modulo the shard count selects a separate CoreDB table. Every
node stores every shard. The group leader owns writes and majority-confirmed
reads. The other two nodes replicate the log synchronously to a majority.
A single committed log entry contains all mutations across the affected
shards, including an operation ID for retries. Each replica applies the batch
and its progress marker in one local transaction. This is consensus-based
commit with one decision for all shards. It trades independent shard scaling
for a single ordering and failure domain.

A trusted local coordinator drives logical time and transports messages over
dedicated multiprocessing pipes. Workers have stable numeric IDs and separate
directories. The failure model is fail-stop with persistent disks, no Byzantine
peers, no dynamic membership, no online rebalancing and one coordinator.
Unavailable majority means no successful reads or writes. Timeouts leave the
outcome uncertain. Reuse the operation ID when checking or retrying a write.

## TCP and automatic elections

Use the main guard in the [startup example](../../README.md#transactions-and-deployment)
with `Cluster("retail-nodes", transport="tcp", interval=0.02)`. Each worker
receives one connected TCP socket. The parent binds the listener to
127.0.0.1 with a system-selected port and closes the listener after connecting.
`cluster.addresses` maps stable IDs to the current endpoints. Frames contain
a four-byte network-order length and UTF-8 JSON. A single coordinator orders
clients and background traffic. The nodes themselves persist votes, decide
whether to accept entries and apply their local transactions.

With a positive interval in seconds the monitor exchanges heartbeats even
while the application is idle. If a process exits or cannot respond within
the timeout, the coordinator drops that connection. A surviving voting
majority can elect a replacement without a client request. The candidate
deadline is 3 + node ID missed ticks. Each election commits a current-term
no-op before serving client reads. Client calls can advance ticks immediately.

`isolate(node)` blocks both directions of the coordinator route while leaving
the process alive. `heal(node)` resumes replication and repairs its prefix.
These controls simulate a route partition on the local host. They do not
measure a real WAN or coordinator failover. The communication model still
assumes a trusted coordinator and static membership. Use a context manager
to stop the monitor, close sockets and join workers before restarting.
