"""What each connector's revision token (`externalRevisionId`) says about its records' content (design 3.14).

- `content`: changes when, and only when, the indexed content changes (an ETag, a content hash, a per-edit version);
- `superset`: changes whenever the indexed content changes, and sometimes when it does not (a modified time);
- `none`: absent, a placeholder, or able to stay the same while the indexed content changes.

The citation verifier may stop at an equal token only for the first two. A connector is `none` until its token is
shown to be one of them: a wrong `content` would read changed text as verified, a wrong `none` only costs a read.
Block ids derived from content (`reconciliation/block_identity.py`) make a resolving block mean an unchanged block,
which limits the harm of a wrong claim; a declaration must still hold without that, for records with older ids.
"""

from __future__ import annotations

from enum import Enum

from app.config.constants.arangodb import Connectors


class Revision(str, Enum):
    CONTENT = "content"
    SUPERSET = "superset"
    NONE = "none"


_C, _S = Revision.CONTENT, Revision.SUPERSET

# Read from what each connector writes as `external_revision_id`, for every record type it writes: one type whose token
# can stand still while its indexed text changes (comments indexed into a page under the page's version, a constant
# fallback, a parent's token) makes the whole connector `none`.
_DECLARED: dict[Connectors, Revision] = {
    # headRevisionId per content revision; native Docs fall back to `version`, which also moves on metadata.
    Connectors.GOOGLE_DRIVE: _S,
    Connectors.GOOGLE_DRIVE_WORKSPACE: _S,
    # driveItem eTag: moves on content and on renames.
    Connectors.ONEDRIVE: _S,
    # Hash of each message's text, edit time, replies and reactions; an edit event writes the clock.
    Connectors.SLACK_WORKSPACE: _S,
    # An upload has none; a replace writes the clock; a push writes the request and content digests.
    Connectors.KNOWLEDGE_BASE: _S,
    # sha1, else the file version id, else the etag (`box.connector.content_revision`, which Box Personal writes too).
    Connectors.BOX: _S,
    Connectors.BOX_PERSONAL: _S,
    # WebDAV etag: moves on content and on moves.
    Connectors.NEXTCLOUD: _S,
    # `rev` per content revision.
    Connectors.DROPBOX: _C,
    Connectors.DROPBOX_PERSONAL: _C,
    # md5 of the item's text.
    Connectors.RSS: _C,
    # lastModified.
    Connectors.DRUPAL_WIKI: _S,
    # md5Hash, else generation:metageneration (blank, read as no token, for neither).
    Connectors.GCS: _S,
    # content_md5, else the etag.
    Connectors.AZURE_BLOB: _S,
    # id, size and last write time, else md5, else etag.
    Connectors.AZURE_FILES: _S,
    # A ticket's comment digest (else updated_at), an article's body hash; attachments cannot be edited.
    Connectors.ZENDESK: _S,
    # Structure and table write counters, else the clock.
    Connectors.POSTGRESQL: _S,
    # The desktop's sha256 of the file.
    Connectors.LOCAL_FS: _C,
    # The file's sha; a forced resend appends the clock.
    Connectors.LOCAL_REPO: _S,
    # Size and last write time.
    Connectors.SMB: _S,
    Connectors.CIFS: _S,
    # sha256 of the fixture body.
    Connectors.DEMO: _C,
}

# A token that can stand still while the indexed text changes, or that is absent, a constant or unknown.
_NONE = frozenset({
    Connectors.GOOGLE_MAIL, Connectors.GOOGLE_MAIL_WORKSPACE,  # no revision written
    Connectors.GOOGLE_CALENDAR, Connectors.OUTLOOK_CALENDAR, Connectors.MICROSOFT_TEAMS,  # no connector
    Connectors.SHAREPOINT_ONLINE,  # a list's eTag is not known to cover its items
    Connectors.OUTLOOK, Connectors.OUTLOOK_INDIVIDUAL,  # a mail's hash covers only the first 255 characters of its body
    Connectors.NOTION, Connectors.NOTION_PERSONAL,  # stub records carry the constants "minimal" and "temporary"
    Connectors.SLACK,  # a hash of the messages' timestamps: an edit keeps them
    Connectors.CONFLUENCE,  # comments are indexed into the page; a new comment does not move its version
    # The page indexes its rendered export view: an included page, an excerpt or a Jira macro changes it, not its version.
    Connectors.CONFLUENCE_DATA_CENTER,
    Connectors.CONFLUENCE_DATA_CENTER_PERSONAL,  # its records carry CONFLUENCE DATA CENTER; none names this one
    Connectors.SERVICENOW,  # the indexed article starts with its title, which the token leaves out
    Connectors.JIRA, Connectors.JIRA_PERSONAL, Connectors.JIRA_CLOUD_PERSONAL,  # comments indexed into the issue,
    Connectors.JIRA_DATA_CENTER, Connectors.JIRA_DATA_CENTER_PERSONAL,  # `updated` not shown to move on a comment edit
    Connectors.GITHUB, Connectors.GITHUB_TEAMS, Connectors.GITLAB, Connectors.GITLAB_PERSONAL,  # the same for issues
    Connectors.WEB,  # placeholder and ancestor records
    Connectors.BOOKSTACK,  # a missing revision count is written as the string "None"
    Connectors.SALESFORCE,  # a deal's text names its tasks and its account's cases, which change without it
    Connectors.S3, Connectors.MINIO, Connectors.CLOUDFLARE_R2,  # an object without an ETag gets "<bucket>/<key>|"
    Connectors.LINEAR,  # comments are indexed but do not move `updatedAt`
    Connectors.ZAMMAD,  # an attachment carries its ticket's token
    Connectors.ZOOM,  # start, end and topic: a transcript arrives without moving it
    Connectors.MARIADB,  # the fallback can be the same after a restart
    # A view's token is its own LAST_ALTERED, but its indexed text holds its source tables' DDL, which can change alone.
    Connectors.SNOWFLAKE,
    Connectors.UNKNOWN, Connectors.CODING_SANDBOX, Connectors.DATABASE_SANDBOX, Connectors.IMAGE_GENERATION,
    Connectors.ATTACHMENTS,  # chat uploads carry no revision
    Connectors.CUSTOM_SOURCE,  # nothing writes a token yet
})

# Every connector is declared on purpose: `test_every_connector_declares_its_revision` fails on one in neither table.
REVISION: dict[Connectors, Revision] = {**dict.fromkeys(_NONE, Revision.NONE), **_DECLARED}

def revision_of(connector_name: str | None) -> Revision:
    """The declaration for a record's `connectorName`; `none` for a name no connector has."""
    try:
        return REVISION[Connectors(connector_name)]
    except ValueError:
        return Revision.NONE
