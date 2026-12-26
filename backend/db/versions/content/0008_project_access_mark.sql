-- Whether a project's file collection may give more access than the project does. NULL: never checked, as for every project
-- there was before; '' : checked, and no grant since; otherwise when access was last given (or a check that is running).
-- The Node project files task finds the first and the last through projects_access_mark.
ALTER TABLE content.projects ADD COLUMN IF NOT EXISTS access_mark text;
