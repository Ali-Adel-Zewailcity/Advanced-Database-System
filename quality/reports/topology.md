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
