# Orchard

The indexer reads the queue with `WORKERS` workers. Each worker holds one batch in memory and
needs 256Mi, so the memory limit is 256Mi times `WORKERS`.
