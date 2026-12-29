-- identity_0014 added this check NOT VALID; this reads the accounts once and validates it. An upgrade runs all its revisions in one
-- transaction (db/env.py), so the scan still falls under the exclusive lock identity_0014 took. Every row passes: the two columns
-- it compares were new, and the trigger beside it keeps them. The move from MongoDB to PostgreSQL refuses a schema that holds a
-- check nobody validated.
ALTER TABLE identity.users VALIDATE CONSTRAINT users_return_needs_closing;
