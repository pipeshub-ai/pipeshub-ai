-- content_0006 widened this check NOT VALID, so that its short exclusive lock spans no scan. The scan is here, in a transaction
-- of its own, under a lock that lets reads and writes through. Every row passes: the check it replaced was narrower. The move
-- from MongoDB to PostgreSQL refuses a schema that holds a check nobody validated.
ALTER TABLE content.documents VALIDATE CONSTRAINT documents_storage_vendor_check;
