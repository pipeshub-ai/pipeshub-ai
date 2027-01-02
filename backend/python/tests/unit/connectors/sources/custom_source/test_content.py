from __future__ import annotations

import asyncio
import hashlib
import json

import pytest
from pydantic import ValidationError

from app.config.file_types import Route, by_extension, labels_route
from app.connectors.sources.custom_source import contract
from app.connectors.sources.custom_source.content import (
    Aborted,
    Ready,
    Unchanged,
    Waiting,
)
from app.connectors.sources.custom_source.contract import (
    FILE_TYPES,
    LIMITS,
    UploadEntry,
)
from app.connectors.sources.custom_source.model import Body
from app.connectors.sources.custom_source.upload_storage import (
    CANNOT_STORE,
    StorageBusy,
)
from app.connectors.sources.custom_source.writer import RequestRefused
from app.modules.parsers.email.msg_parser import MAIL_TO_HTML
from tests.support.new_type_samples import make_eml
from tests.unit.connectors.sources.custom_source.upload_fakes import (
    DAY,
    LEASE,
    NOW,
    Storage,
    World,
    context,
    entry,
    owner,
)


async def uploaded(world: World, data: bytes = b"hello", external_id: str = "a", ctx=None) -> Waiting:
    [waiting] = await world.content.start(ctx or context(), [entry(external_id, data)])
    world.storage.sent[waiting.url] = data
    return waiting


async def checked(world: World, data: bytes = b"hello", external_id: str = "a") -> Ready:
    waiting = await uploaded(world, data, external_id)
    [ready] = await world.content.finish(context(), [waiting.upload_id])
    return ready


async def keep(world: World, upload_id: str) -> None:
    async with world.graph.transaction() as tx:
        row = world.rows.uploads["o1", upload_id]
        await world.content.keep(tx, "o1", "s1", upload_id, row.document_id)


async def refused(call) -> str:
    with pytest.raises(RequestRefused) as error:
        await call
    return error.value.code


async def test_the_stand_in_leaves_a_lease_to_the_attempt_that_holds_it() -> None:
    """As the storage service: the attempt that took over keeps the copy when the one it took over from ends."""
    now, data = [NOW], b"hello"
    storage = Storage(lambda: now[0])
    storage.sent["o1", "s1", "u"] = data
    taken, go_on, takers = asyncio.Event(), asyncio.Event(), []

    def ask():  # noqa: ANN202
        return storage.finish(
            "o1", timeout=1, connectorId="s1", uploadId="u", copyId="c", size=len(data), sha256=hashlib.sha256(data).hexdigest())

    async def hold() -> None:
        taken.set()
        await go_on.wait()

    async def be_taken_over() -> None:
        now[0] += LEASE + 1
        storage.during_copy = hold
        takers.append(asyncio.create_task(ask()))
        await taken.wait()

    storage.during_copy = be_taken_over
    with pytest.raises(StorageBusy):
        await ask()
    with pytest.raises(StorageBusy):
        await ask()
    go_on.set()
    assert (await takers[0])["status"] == "ready"


async def test_a_file_is_started_sent_and_checked() -> None:
    world = World()
    waiting = await uploaded(world)
    assert world.states() == ["waiting"]
    assert waiting.method == "PUT" and waiting.expires_in_seconds == LIMITS["uploadLinkSeconds"]

    [ready] = await world.content.finish(context(), [waiting.upload_id])

    assert isinstance(ready, Ready) and ready.content_ref.startswith("cref_")
    assert world.states() == ["ready"]
    stored = await world.content.read_ref(context(), owner("a"), ready.content_ref)
    assert (stored.upload_id, stored.size) == (waiting.upload_id, 5)
    # calling twice answers the same, without asking storage again
    calls = len(world.storage.calls)
    assert await world.content.finish(context(), [waiting.upload_id]) == [ready]
    assert await world.content.start(context(), [entry()]) == [ready]
    assert len(world.storage.calls) == calls


async def test_the_same_file_asked_again_has_the_same_id_and_a_new_link() -> None:
    world = World()
    first = await uploaded(world)
    world.now += DAY - 1
    second = await uploaded(world)

    assert first.upload_id == second.upload_id
    assert len(world.rows.uploads) == 1
    [row] = world.rows.uploads.values()
    assert row.updated_at == world.now and row.link_until == world.now + 900_000
    [other] = await world.content.start(context(), [entry(name="b.txt")])
    assert other.upload_id != first.upload_id


async def test_another_day_is_given_for_three_days_and_no_longer() -> None:
    world = World()
    first = await uploaded(world)
    created = world.now
    for _ in range(3):
        world.now += DAY - 1
        await uploaded(world)
    [row] = world.rows.uploads.values()
    assert row.updated_at == created + 2 * DAY
    world.now = created + 3 * DAY
    assert (await uploaded(world)).upload_id != first.upload_id


async def test_an_empty_file_is_accepted() -> None:
    world = World()
    assert isinstance(await checked(world, b""), Ready)


async def test_a_file_an_item_holds_is_unchanged() -> None:
    world = World()
    ready = await checked(world)
    await keep(world, ready.upload_id)
    calls = len(world.storage.calls)

    assert await world.content.start(context(), [entry()]) == [Unchanged(ready.upload_id)]
    assert len(world.storage.calls) == calls
    # and complete still answers for it
    [again] = await world.content.finish(context(), [ready.upload_id])
    assert isinstance(again, Ready)


async def test_the_type_and_the_size_are_checked_before_anything_is_written() -> None:
    world = World()
    world.storage.limit = 4
    results = await world.content.start(context(), [entry("a", name="a.exe"), entry("b"), entry("c", b"ok")])
    assert [getattr(r, "code", None) for r in results] == ["type_not_allowed", "file_too_large", None]
    assert len(world.rows.uploads) == 1


@pytest.mark.parametrize(("answer_for", "code"), [
    (None, "not_uploaded"), (b"hell", "size_mismatch"), (b"HELLO", "not_uploaded"),
])
async def test_what_was_not_declared_is_refused(answer_for, code) -> None:
    world = World()
    [waiting] = await world.content.start(context(), [entry()])
    if answer_for is not None:
        world.storage.sent[waiting.url] = answer_for
    [result] = await world.content.finish(context(), [waiting.upload_id])
    assert (result.code, result.retryable) == (code, False)
    assert world.states() == ["waiting"]


@pytest.mark.parametrize("other", [
    {"org": "o2", "source": "s9"}, {"source": "s2"},
])
async def test_another_source_or_org_can_neither_check_nor_remove_an_upload(other) -> None:
    world = World()
    waiting = await uploaded(world)
    calls = len(world.storage.calls)

    for call in (world.content.finish, world.content.abort):
        [result] = await call(context(**other), [waiting.upload_id])
        assert result.code == "upload_not_found"
    [guessed] = await world.content.finish(context(), ["up_" + "0" * 40 + "-0"])
    assert guessed.code == "upload_not_found"
    assert len(world.storage.calls) == calls and world.states() == ["waiting"]


async def test_nothing_is_done_for_a_source_that_is_not_the_callers() -> None:
    world = World()
    waiting = await uploaded(world)
    calls = len(world.storage.calls)
    for ctx, code in (
        (context(org="o2"), "not_found"), (context(source="nope"), "not_found"),
        (context(client="other"), "not_authenticated"),
    ):
        assert await refused(world.content.start(ctx, [entry("z")])) == code
        assert await refused(world.content.finish(ctx, [waiting.upload_id])) == code
        assert await refused(world.content.abort(ctx, [waiting.upload_id])) == code
    world.rows.status = "DELETING"
    assert await refused(world.content.finish(context(), [waiting.upload_id])) == "source_deleting"
    assert len(world.storage.calls) == calls and len(world.rows.uploads) == 1


async def test_a_ref_that_is_not_this_items_gives_one_refusal() -> None:
    world = World()
    ready = await checked(world)
    ref = ready.content_ref
    body, mac = ref.split(".")
    for ctx, item, given in (
        (context(), owner("sibling"), ref),
        (context(source="s2"), owner("a", source="s2"), ref),
        (context(org="o2", source="s9"), owner("a", "o2", "s9"), ref),
        (context(), owner("a"), body + "." + mac[:-2] + "AA"),
        (context(), owner("a"), "cref_guess.guess"),
        (context(), owner("a"), "guess"),
        (context(), owner("a"), ref.removeprefix("cref_")),
    ):
        assert await refused(world.content.read_ref(ctx, item, given)) == "content_ref_invalid", given
    world.now += DAY
    assert await refused(world.content.read_ref(context(), owner("a"), ref)) == "content_ref_invalid"


async def test_a_busy_storage_is_the_clients_retry() -> None:
    world = World()
    first = await uploaded(world, external_id="a")
    second = await uploaded(world, external_id="b")
    ids = [first.upload_id, second.upload_id]

    for status, code in ((429, "too_many_requests"), (503, "server_busy"), (None, "server_busy")):
        world.storage.busy = [status, status]
        assert await refused(world.content.finish(context(), ids)) == code
    world.storage.busy = [429]
    results = await world.content.finish(context(), ids)
    assert [type(r).__name__ for r in results] == ["Problem", "Ready"]
    assert (results[0].code, results[0].retryable) == ("not_processed", True)
    assert [type(r).__name__ for r in await world.content.finish(context(), ids)] == ["Ready", "Ready"]

    world.storage.busy = [503]
    assert await refused(world.content.start(context(), [entry("c")])) == "server_busy"


async def test_a_slow_storage_answers_not_processed_in_time() -> None:
    world = World()
    waiting = await uploaded(world)
    world.content._budget = 0.05
    world.storage.before_claim = lambda: asyncio.sleep(10)

    [result] = await world.content.finish(context(), [waiting.upload_id])

    assert (result.code, result.retryable) == ("not_processed", True)


async def test_an_abort_removes_the_files_now_and_the_row_after_its_link() -> None:
    world = World()
    ready = await checked(world)

    assert await world.content.abort(context(), [ready.upload_id]) == [Aborted(ready.upload_id)]

    assert world.storage.files() == 0 and world.states() == ["removing"]
    assert await world.content.abort(context(), [ready.upload_id]) == [Aborted(ready.upload_id)]
    [gone] = await world.content.finish(context(), [ready.upload_id])
    assert gone.code == "upload_not_found"
    # asked again meanwhile, the same file starts over under another id
    assert (await uploaded(world)).upload_id != ready.upload_id


async def test_an_abort_does_not_take_a_file_from_an_item() -> None:
    world = World()
    ready = await checked(world)
    await keep(world, ready.upload_id)
    [result] = await world.content.abort(context(), [ready.upload_id])
    assert result.code == "upload_not_found" and world.storage.files() == 1


async def test_an_upload_removed_while_storage_copies_it_leaves_no_copy() -> None:
    world = World()
    waiting = await uploaded(world)
    world.storage.before_claim = lambda: world.content.abort(context(), [waiting.upload_id])

    [result] = await world.content.finish(context(), [waiting.upload_id])

    assert result.code == "upload_not_found"
    assert world.storage.copies == {}


async def test_the_limits_count_what_is_unfinished(monkeypatch) -> None:
    world = World()
    monkeypatch.setitem(LIMITS, "unfinishedUploads", 2)
    results = await world.content.start(context(), [entry("a"), entry("b"), entry("c")])
    assert [getattr(r, "code", None) for r in results] == [None, None, "too_many_uploads"]
    # one already there is not counted twice, and another source has its own count
    assert isinstance((await world.content.start(context(), [entry("a")]))[0], Waiting)
    assert isinstance((await world.content.start(context(source="s2"), [entry("a")]))[0], Waiting)

    monkeypatch.setitem(LIMITS, "unfinishedUploads", 10_000)
    monkeypatch.setitem(LIMITS, "unfinishedUploadBytesPerOrg", 17)
    [over] = await world.content.start(context(), [entry("d")])
    assert (over.code, over.retryable) == ("too_many_uploads", True)
    assert isinstance((await world.content.start(context("o2", "s9"), [entry("d")]))[0], Waiting)


@pytest.mark.parametrize(("body", "data"), [
    (Body("text", "text/markdown", "# héllo"), "# héllo".encode()),
    (Body("blocks", data={"b": 1, "a": "é"}), '{"a":"é","b":1}'.encode()),
])
async def test_inline_content_is_stored_ready(body, data) -> None:
    world = World()
    stored = await world.content.store_inline(context(), owner("a"), body)
    assert (stored.size, stored.sha256) == (len(data), hashlib.sha256(data).hexdigest()) and world.storage.sent == {}
    assert world.states() == ["ready"] and stored.document_id in world.storage.copies.values()
    assert await world.content.store_inline(context(), owner("a"), body) == stored


async def test_only_what_this_service_sends_itself_is_signed_for_its_own_use() -> None:
    world = World()
    await uploaded(world)
    assert "forServer" not in world.storage.signed[-1]

    await world.content.store_inline(context(), owner("b"), Body("text", "text/plain", "inline"))
    assert world.storage.signed[-1]["forServer"] is True

    # no client's request can name it
    with pytest.raises(ValidationError):
        UploadEntry.model_validate({**entry().model_dump(), "forServer": True})


async def test_keeping_and_releasing_follow_the_document() -> None:
    world = World()
    body = Body("text", "text/plain", "one")
    old = await world.content.store_inline(context(), owner("a"), body)
    await keep(world, old.upload_id)
    # the same bytes written again are a document of their own, since the old one is about to be released
    new = await world.content.store_inline(context(), owner("a"), body)
    assert new.document_id != old.document_id

    async with world.graph.transaction() as tx:
        await world.content.keep(tx, "o1", "s1", new.upload_id, new.document_id)
        await world.content.release(tx, "o1", "s1", old.document_id)
    states = {r.upload_id: r.state for r in world.rows.uploads.values() if not r.upload_id.startswith("tmp_")}
    assert states == {old.upload_id: "removing", new.upload_id: "kept", f"doc_{new.document_id}": "kept"}


async def test_keep_and_release_reach_only_their_own_sources_rows() -> None:
    world = World()
    ready = await checked(world)
    for org, source in (("o2", "s9"), ("o1", "s2")):
        async with world.graph.transaction() as tx:
            with pytest.raises(RuntimeError, match="not ready"):
                await world.content.keep(tx, org, source, ready.upload_id, "doc1")
    await keep(world, ready.upload_id)
    [row] = [r for r in world.rows.uploads.values() if r.upload_id.startswith("up_")]
    for org, source in (("o2", "s9"), ("o1", "s2"), ("o2", "s1")):
        async with world.graph.transaction() as tx:
            await world.content.release(tx, org, source, row.document_id)
    assert world.states() == ["kept", "kept", "removing"]


async def test_a_rolled_back_keep_keeps_nothing() -> None:
    world = World()
    ready = await checked(world)
    with pytest.raises(LookupError):
        async with world.graph.transaction() as tx:
            await world.content.keep(tx, "o1", "s1", ready.upload_id, "doc1")
            raise LookupError
    assert world.states() == ["ready"]


def test_the_content_ref_says_nothing_secret() -> None:
    async def run() -> None:
        import base64

        world = World()
        ref = (await checked(world)).content_ref
        body = ref.removeprefix("cref_").split(".")[0]
        claims = json.loads(base64.urlsafe_b64decode(body + "=="))
        assert "secret" not in json.dumps(claims)

    asyncio.run(run())


#: What each accepted ending is stored as, written out: indexing, preview and download all go by it.
_STORED_AS = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    "docm": "application/vnd.ms-word.document.macroEnabled.12",
    "dotx": "application/vnd.openxmlformats-officedocument.wordprocessingml.template",
    "potx": "application/vnd.openxmlformats-officedocument.presentationml.template",
    "pptm": "application/vnd.ms-powerpoint.presentation.macroEnabled.12",
    "msg": "application/vnd.ms-outlook", "eml": "message/rfc822", "epub": "application/epub+zip",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "svg": "image/svg+xml",
    "gif": "image/gif", "bmp": "image/bmp", "tiff": "image/tiff", "tif": "image/tiff",
    "csv": "text/csv", "tsv": "text/tab-separated-values", "txt": "text/plain", "md": "text/markdown",
    "markdown": "text/markdown", "mdx": "text/mdx", "html": "text/html", "htm": "text/html",
    "json": "application/json", "yaml": "application/yaml", "yml": "application/yaml",
    "log": "text/x-log", "cfg": "text/x-cfg", "py": "text/x-python", "js": "application/javascript",
    "jsx": "application/javascript", "mjs": "application/javascript", "cjs": "application/javascript",
    "ts": "application/typescript", "tsx": "application/typescript", "java": "text/x-java-source",
    "c": "text/x-c", "h": "text/x-c", "cpp": "text/x-c++", "cc": "text/x-c++", "cxx": "text/x-c++",
    "hpp": "text/x-c++", "hxx": "text/x-c++", "cs": "text/x-csharp", "go": "text/x-go", "rs": "text/x-rust",
    "rb": "text/x-ruby", "php": "text/x-php", "swift": "text/x-swift", "kt": "text/x-kotlin",
    "kts": "text/x-kotlin", "dart": "application/dart", "scala": "text/x-scala", "groovy": "text/x-groovy",
    "lua": "text/x-lua", "sh": "application/x-sh", "bash": "application/x-sh", "zsh": "application/x-sh",
    "sql": "text/plain",  # as the connectors store it; read as code by its ending
}


def test_every_accepted_ending_has_its_type_written_here() -> None:
    assert set(_STORED_AS) == set(FILE_TYPES)


@pytest.mark.parametrize(("ending", "mime_type"), sorted(_STORED_AS.items()))
async def test_a_file_is_stored_as_its_own_type(ending: str, mime_type: str) -> None:
    world = World()
    [waiting] = await world.content.start(context(), [entry(name=f"Report.{ending.upper()}")])
    world.storage.sent[waiting.url] = b"hello"
    [ready] = await world.content.finish(context(), [waiting.upload_id])

    stored = await world.content.read_ref(context(), owner("a"), ready.content_ref)

    assert stored.mime_type == mime_type


@pytest.mark.parametrize(
    "ending", ["doc", "ppt", "pptx", "xls", "rtf", "odt", "pyi", "pyx", "pxd", "mts", "cts", "gradle", "heic", "heif"],
)
async def test_a_type_that_is_converted_not_indexed_or_has_no_type_of_its_own_is_not_accepted(ending: str) -> None:
    world = World()

    [answer] = await world.content.start(context(), [entry(name=f"a.{ending}")])

    assert answer.code == "type_not_allowed" and not world.storage.calls
    assert not world.states()


async def test_a_pushed_mail_is_read_as_a_mail_and_its_attachment_only_listed() -> None:
    world = World()
    mail = make_eml("the body of the mail")
    [waiting] = await world.content.start(context(), [entry("a", mail, "Offer.eml")])
    world.storage.sent[waiting.url] = mail
    [ready] = await world.content.finish(context(), [waiting.upload_id])
    stored = await world.content.read_ref(context(), owner("a"), ready.content_ref)

    reader = labels_route("eml", stored.mime_type)
    assert reader is not None and reader.route is Route.EML
    assert stored.sha256 == hashlib.sha256(mail).hexdigest()
    page = MAIL_TO_HTML[reader.route.value](mail)

    assert "<p>the body of the mail</p>" in page and "Jörg" in page
    assert "Résumé&lt;1&gt;.pdf (application/pdf, 10 bytes)" in page
    assert "ATTACHED-C" not in page  # what the attachment holds


def test_nothing_accepted_goes_through_the_converter_to_be_indexed() -> None:
    assert [e for e in FILE_TYPES if by_extension(e).libreoffice_from] == []


async def test_a_reference_to_a_type_no_longer_accepted_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    ready = await checked(world)
    monkeypatch.setattr(contract, "FILE_TYPES", ("pdf",))

    assert await refused(world.content.read_ref(context(), owner("a"), ready.content_ref)) == "content_ref_invalid"


@pytest.mark.parametrize(
    ("body", "mime_type"),
    [
        (Body("text", "text/plain", "one"), "text/plain"),
        (Body("text", "text/markdown", "# one"), "text/markdown"),
        (Body("text", "text/html", "<p>one</p>"), "text/html"),
        (Body("blocks", data={"b": 1}), "application/blocks"),
    ],
)
async def test_inline_content_is_stored_as_its_own_type(body: Body, mime_type: str) -> None:
    stored = await World().content.store_inline(context(), owner("a"), body)

    assert stored.mime_type == mime_type


async def test_nothing_is_begun_where_storage_cannot_keep_it() -> None:
    world = World()
    world.storage.stores = False

    for work in (
        world.content.start(context(), [entry()]),
        world.content.store_inline(context(), owner("a"), Body("text", "text/plain", "inline")),
    ):
        with pytest.raises(RequestRefused) as refused:
            await work
        assert refused.value.code == "not_supported_yet" and "S3" in refused.value.message

    assert world.rows.uploads == {} and world.storage.calls == []


async def test_a_file_sent_before_the_storage_was_changed_is_not_waited_for() -> None:
    world = World()
    waiting = await uploaded(world)
    world.storage.refuse[waiting.upload_id] = CANNOT_STORE

    [result] = await world.content.finish(context(), [waiting.upload_id])

    assert (result.code, result.retryable) == ("not_supported_yet", False) and "S3" in result.details["message"]
