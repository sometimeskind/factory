# #9371 meadow: move the importer to the new queue

## Current understanding

The new queue runs. The importer still reads the old one.

## Next

### feat/9371-importer

1. Point `kubernetes/meadow/importer-config.yaml` at the new queue.
2. Delete the old queue's config once the importer has read the new one for a day.

## Log

- Compared the two queues' settings; they agree.
