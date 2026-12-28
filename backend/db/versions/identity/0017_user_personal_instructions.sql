-- personal_instructions is free text a person writes about how they want the assistant to answer them (at most 1,000
-- characters, checked by the Node route); NULL: none.
ALTER TABLE identity.users ADD COLUMN IF NOT EXISTS personal_instructions text;
