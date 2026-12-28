-- Whether a record's redaction finished, and at which version of it (`finishRedaction`): a request (`redactRecordText`) clears
-- both, and the caller sets them once every step of the record delete ran. The deleted-record sweep redacts again a record
-- whose version is absent or older than the release's (`listUnfinishedRedactions`), so a record redacted by an older release
-- or by a run that failed part way is finished by the current one; a run admitted while a redaction is unfinished checks
-- its history (`redactionsSince`).
-- `request` is the request that reached a record last: only its caller marks it finished, so a later request a failed caller
-- left keeps the record unfinished.
ALTER TABLE conversation.redacted_records ADD COLUMN version integer, ADD COLUMN done_at timestamptz, ADD COLUMN request text;
