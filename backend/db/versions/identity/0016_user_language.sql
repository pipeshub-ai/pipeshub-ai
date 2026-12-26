-- language is the screen language a person chose for their account (one of the app's language codes); NULL leaves the app on the
-- language their browser keeps.
ALTER TABLE identity.users ADD COLUMN IF NOT EXISTS language text;
