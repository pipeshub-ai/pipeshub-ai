-- The lane of a delivery: '<org>/<connector>' of the message (the ids its payload carries). The claim takes the oldest
-- deliveries of every lane in turn, org by org and then connector by connector, so one connector's backlog no longer holds
-- back everyone queued behind it. NULL: a message published without one (an older producer, or a message with no org),
-- claimed as one lane of its own.
ALTER TABLE platform.queue_deliveries ADD COLUMN IF NOT EXISTS lane_key text;
