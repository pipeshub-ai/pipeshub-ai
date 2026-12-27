-- The deployment profile names the store that holds each kind of data (profile.stores, today only 'graph'), and the operator moves it
-- through two functions of this schema's vetted owner: declare (no epoch change) and switch (the epoch moves with it, so every Python
-- write unit of a process started before it is refused). The services read it through platform.profile_store and hold nothing on
-- the table, as before.
UPDATE kernel.rls_registry SET vetted_read = true, vetted_write = true WHERE rel = 'platform.deployment_profile'::regclass;
GRANT SELECT, UPDATE ON platform.deployment_profile TO pipeshub_vetted_platform;
