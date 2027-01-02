"""The Box enterprise event types an incremental sync acts on: names Box documents, checked against what Box sends.

Box takes a misspelt type in the `event_type` filter of its enterprise stream without an error and then never sends
that type (seen on a live enterprise), so a typo in the list would silently drop one kind of change.
"""

from box_sdk_gen.managers.events import GetEventsEventType

from app.connectors.sources.box import connector as box

# The types a live Box enterprise sent while users, groups, collaborations, shared links and items were changed and
# files were downloaded (recorded 2026-11-27). The Box simulator's recorded fixtures list the same types.
RECORDED = frozenset({
    "CHANGE_FOLDER_PERMISSION", "COLLABORATION_ACCEPT", "COLLABORATION_INVITE", "COLLABORATION_REMOVE",
    "COLLABORATION_ROLE_CHANGE", "COPY", "DELETE", "DOWNLOAD", "EDIT", "EDIT_USER", "GROUP_ADD_USER", "GROUP_CREATION",
    "GROUP_DELETION", "GROUP_EDITED", "GROUP_REMOVE_ITEM", "GROUP_REMOVE_USER", "ITEM_SHARED_UPDATE", "MOVE", "RENAME",
    "SHARE", "UNDELETE", "UNSHARE", "UPLOAD",
})
# Recorded types the sync skips, with why.
SKIPPED = {
    "DOWNLOAD": "a read: PipesHub's own fetches for indexing are logged as one each",
    "CHANGE_FOLDER_PERMISSION": "names only a group; the COLLABORATION_ROLE_CHANGE logged with it names the item",
    "GROUP_REMOVE_ITEM": "names only a group; the COLLABORATION_REMOVE logged with it names the item",
}
# Documented types the sync acts on that the recording could not produce: that enterprise refused a collaboration
# expiry, no account was created or deleted, and its edits logged EDIT. Box's table of enterprise events (for
# `admin_logs` and `admin_logs_streaming`) has ITEM_MODIFY as "Item is modified" and FILE_VERSION_RESTORE as "A previous
# version of a file is restored"; it ties no type to one of the two:
# https://developer.box.com/guides/events/enterprise-events/for-enterprise/ (read 2026-11-29).
NOT_RECORDED = frozenset({
    "COLLABORATION_EXPIRATION", "UPDATE_COLLABORATION_EXPIRATION", "NEW_USER", "DELETE_USER", "ITEM_MODIFY",
    "FILE_VERSION_RESTORE",
    # The same table: "Creation of metadata instance", "Update of metadata instance", "Deletion of metadata instance"
    # (read 2027-01-02). The recording applied no metadata.
    "METADATA_INSTANCE_CREATE", "METADATA_INSTANCE_UPDATE", "METADATA_INSTANCE_DELETE",
})
# Reads and other activity that change nothing the sync keeps.
NEVER_ACTED_ON = frozenset({
    "DOWNLOAD", "PREVIEW", "ITEM_OPEN", "ITEM_SYNC", "ITEM_UNSYNC", "LOGIN", "FAILED_LOGIN", "ADMIN_LOGIN",
    "FAVORITE", "UNFAVORITE", "COMMENT_CREATE", "TASK_CREATE", "LOCK", "UNLOCK", "SHARED_LINK_SEND",
})


def test_every_type_acted_on_is_one_box_documents() -> None:
    documented = {event_type.value for event_type in GetEventsEventType}

    assert box.BOX_EVENTS_ACTED_ON - documented == set()


def test_every_recorded_type_is_acted_on_or_skipped_for_a_stated_reason() -> None:
    assert RECORDED - box.BOX_EVENTS_ACTED_ON == set(SKIPPED)


def test_the_types_acted_on_beyond_the_recording_are_exactly_the_unrecorded_ones() -> None:
    assert box.BOX_EVENTS_ACTED_ON - RECORDED == NOT_RECORDED


def test_no_read_is_acted_on() -> None:
    assert NEVER_ACTED_ON <= {event_type.value for event_type in GetEventsEventType}
    assert NEVER_ACTED_ON & box.BOX_EVENTS_ACTED_ON == set()


def test_each_type_acted_on_is_in_exactly_one_group() -> None:
    groups = (box._COLLABORATION_EVENTS, box._DIRECTORY_EVENTS, box._ITEM_EVENTS)

    assert sum(len(group) for group in groups) == len(box.BOX_EVENTS_ACTED_ON) == 29
    assert frozenset().union(*groups) == box.BOX_EVENTS_ACTED_ON
