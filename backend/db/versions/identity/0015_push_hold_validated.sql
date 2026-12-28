-- identity_0014 added this check NOT VALID, so that its exclusive lock on the accounts spans no scan. The scan is here, in a
-- transaction of its own, under a lock that lets reads and writes through. Every row passes: the two columns it compares were
-- new, and the trigger beside it keeps them. The move from MongoDB to PostgreSQL refuses a schema that holds a check nobody
-- validated.
ALTER TABLE identity.users VALIDATE CONSTRAINT users_return_needs_closing;
