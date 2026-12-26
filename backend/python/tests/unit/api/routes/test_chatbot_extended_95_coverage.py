"""Targeted coverage for app.api.routes.chatbot (attachments, web search stream, helpers)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors
from app.models.blocks import BlockType
from tests.support.record_access import InMemoryRecordAccess


# ---------------------------------------------------------------------------
# Helpers: collapse, MIME, attachment extension
# ---------------------------------------------------------------------------


class TestAttachmentMimeHelpers:
    def test_supported_mimes(self):
        from app.api.routes.chatbot import _is_supported_attachment_mime

        assert _is_supported_attachment_mime("application/pdf") is True
        assert _is_supported_attachment_mime("IMAGE/PNG") is True
        assert _is_supported_attachment_mime("text/plain") is True
        assert _is_supported_attachment_mime("text/markdown") is True
        assert _is_supported_attachment_mime("text/mdx") is True

    def test_text_attachment_detection(self):
        from app.api.routes.chatbot import _is_text_attachment

        assert _is_text_attachment("text/plain") is True
        assert _is_text_attachment("TEXT/MARKDOWN") is True
        assert _is_text_attachment("text/mdx") is True
        assert _is_text_attachment("application/pdf") is False

    def test_image_detection(self):
        from app.api.routes.chatbot import _is_image_attachment

        assert _is_image_attachment("image/webp") is True

    def test_extension_prefers_suffix(self):
        from app.api.routes.chatbot import _attachment_extension

        assert _attachment_extension("Report.PDF", "application/pdf") == "pdf"

    def test_extension_from_mime_fallbacks(self):
        from app.api.routes.chatbot import _attachment_extension

        assert _attachment_extension("no_suffix", "application/pdf") == "pdf"
        assert _attachment_extension("x", "image/jpeg") == "jpg"
        assert _attachment_extension("x", "image/png") == "png"
        assert _attachment_extension("x", "text/plain") == "txt"
        assert _attachment_extension("x", "text/markdown") == "md"
        assert _attachment_extension("x", "text/mdx") == "mdx"
        assert _attachment_extension("plain", "application/octet-stream") == "bin"


@pytest.mark.parametrize("mime,expected_subtype", [
    ("image/jpeg", "image/jpeg"),
    ("image/png", "image/png"),
])
def test_build_image_blocks_mime_paths(mime, expected_subtype):
    from app.api.routes.chatbot import _build_image_blocks

    raw = b"\x89PNG\r\n\x1a\n" if "png" in mime else b"\xff\xd8\xff\xd9"
    container = _build_image_blocks(raw, mime)
    assert container.blocks[0].data["uri"].startswith(f"data:{expected_subtype}")


@pytest.mark.asyncio
async def test_build_text_blocks_parses_markdown():
    from app.api.routes.chatbot import _build_text_blocks

    container = await _build_text_blocks(b"# Hello\n\nWorld")
    assert container.blocks
    assert any(
        getattr(b, "type", None) == "text" or (isinstance(b, dict) and b.get("type") == "text")
        for b in container.blocks
    )


def test_build_pdf_image_blocks_one_page():
    from app.api.routes.chatbot import _build_pdf_image_blocks

    bc = _build_pdf_image_blocks([b"\x89PNG"])
    assert len(bc.blocks) == 1
    assert bc.blocks[0].type == BlockType.IMAGE
    assert bc.blocks[0].data == {"uri": "data:image/png;base64,iVBORw=="}
    assert bc.blocks[0].citation_metadata.page_number == 1


@pytest.mark.asyncio
async def test_upload_chat_attachments_json_and_payload_errors():

    from app.api.routes.chatbot import upload_chat_attachments

    r1 = MagicMock()
    r1.json = AsyncMock(side_effect=ValueError("bad"))
    with pytest.raises(HTTPException) as exc:
        await upload_chat_attachments(r1, AsyncMock(), AsyncMock())
    assert exc.value.status_code == 400

    r2 = MagicMock()
    r2.json = AsyncMock(return_value={"conversationId": "c"})
    with pytest.raises(HTTPException) as exc:
        await upload_chat_attachments(r2, AsyncMock(), AsyncMock())
    assert "attachments" in str(exc.value.detail).lower()


@pytest.mark.asyncio
async def test_upload_chat_attachments_missing_org():
    import base64

    from app.api.routes.chatbot import upload_chat_attachments

    png_b64 = base64.b64encode(b"x" * 8).decode("ascii")
    body = MagicMock()
    body.json = AsyncMock(
        return_value={
            "attachments": [
                {
                    "fileName": "x.png",
                    "mimeType": "image/png",
                    "size": 50,
                    "contentBase64": png_b64,
                },
            ],
        },
    )
    body.state.user = {}
    with pytest.raises(HTTPException) as exc:
        await upload_chat_attachments(body, AsyncMock(), AsyncMock())
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_upload_chat_attachments_reads_the_uploader_in_the_request_org() -> None:
    """A person in two orgs has a user record in each; the attachment's owner edge starts at this org's one."""
    import base64

    from app.api.routes.chatbot import upload_chat_attachments

    body = MagicMock()
    body.json = AsyncMock(return_value={"attachments": [{
        "fileName": "x.png", "mimeType": "image/png", "size": 50,
        "contentBase64": base64.b64encode(b"x" * 8).decode("ascii"),
    }]})
    body.state.user = {"orgId": "org-here", "userId": "person"}
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value=None)
    with pytest.raises(HTTPException):
        await upload_chat_attachments(body, graph, AsyncMock())
    assert graph.get_user_by_user_id.await_args.kwargs.get("org_id") == "org-here"


@pytest.mark.asyncio
async def test_upload_chat_attachments_for_a_user_record_with_no_key_is_500_in_plain_words() -> None:
    import base64

    from app.api.routes.chatbot import upload_chat_attachments
    from app.utils.user_messages import action_failed

    body = MagicMock()
    body.json = AsyncMock(return_value={"attachments": [{
        "fileName": "x.png", "mimeType": "image/png", "size": 50,
        "contentBase64": base64.b64encode(b"x" * 8).decode("ascii"),
    }]})
    body.state.user = {"orgId": "org-here", "userId": "person"}
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"userId": "person", "orgId": "org-here"})
    with pytest.raises(HTTPException) as exc:
        await upload_chat_attachments(body, graph, AsyncMock())
    assert (exc.value.status_code, exc.value.detail) == (500, action_failed("upload these files"))


@pytest.mark.asyncio
async def test_upload_png_happy_mocked_sink():
    import base64

    from app.models.blocks import BlocksContainer

    from app.api.routes.chatbot import upload_chat_attachments

    png_b64 = base64.b64encode(b"z" * 32).decode("ascii")
    req = MagicMock()
    req.json = AsyncMock(
        return_value={
            "conversationId": "conv-z",
            "attachments": [
                {
                    "fileName": "f.png",
                    "mimeType": "image/png",
                    "size": 32,
                    "contentBase64": png_b64,
                },
            ],
        },
    )
    req.state.user = {"orgId": "org-x", "userId": "u-x", "isServiceAccount": False}

    gp = AsyncMock()

    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "gk"})

    gp.batch_upsert_nodes = AsyncMock()
    gp.batch_create_edges = AsyncMock()

    cont = MagicMock()
    req.app.container = cont
    cont.logger.return_value = MagicMock()

    with patch(
        "app.api.routes.chatbot.BlobStorage",
    ) as mock_bs_cls:

        bs_inst = AsyncMock()

        bs_inst.save_binary_to_storage = AsyncMock(return_value=("ext", None))

        mock_bs_cls.return_value = bs_inst

        with patch(
            "app.api.routes.chatbot.GraphDBTransformer",
            return_value=MagicMock(),
        ):
            orch = AsyncMock()

            orch.apply = AsyncMock()

            fake_rec = MagicMock()

            fake_rec.block_containers = BlocksContainer(blocks=[], block_groups=[])

            with patch(
                "app.api.routes.chatbot.SinkOrchestrator",
                return_value=orch,
            ):
                with patch(
                    "app.api.routes.chatbot.convert_record_dict_to_record",
                    return_value=fake_rec,
                ):
                    with patch(
                        "app.api.routes.chatbot.TransformContext",
                        MagicMock(side_effect=lambda **_: MagicMock()),
                    ):
                        out = await upload_chat_attachments(req, gp, AsyncMock())

    assert out["conversationId"] == "conv-z"
    assert len(out["attachments"]) == 1
    orch.index.assert_awaited()


_GRANTOR_CLAIMS = {"userId": "owner", "orgId": "org-1"}


def _permission_graph(edges=None):
    """Users resolve to `key-<userId>`; `edges` maps `(user_key, record_id)` to a role."""
    edges = dict(edges or {})

    def _get_edge(**kw):
        role = edges.get((kw["from_id"], kw["to_id"]))
        return {"role": role} if role else None

    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(
        side_effect=lambda user_id, **_: {"_key": f"key-{user_id}", "orgId": "org-1"}
    )
    gp.get_edge = AsyncMock(side_effect=_get_edge)
    # Every record here is a chat attachment of the grantor's org.
    gp.get_document = AsyncMock(side_effect=lambda record_id, _collection, **_: {
        "orgId": "org-1", "origin": "UPLOAD", "connectorId": "attachments_org-1",
    })
    gp.batch_create_edges = AsyncMock()
    gp.batch_delete_edges = AsyncMock()
    return gp


def _json_request(body):
    req = MagicMock()
    req.json = AsyncMock(return_value=body)
    return req


def _edge_pairs(mock_call):
    return [(e["from_id"], e["to_id"]) for e in mock_call.args[0]]


@pytest.mark.asyncio
async def test_grant_attachment_permissions_only_on_records_the_grantor_owns():
    from app.api.routes.chatbot import grant_attachment_permissions

    gp = _permission_graph({("key-owner", "rec-owned"): "OWNER"})
    req = _json_request({"userIds": ["viewer"], "recordIds": ["rec-owned", "rec-foreign"]})

    out = await grant_attachment_permissions(req, gp, _GRANTOR_CLAIMS)

    assert out["granted"] == 1
    created = gp.batch_create_edges.await_args
    assert _edge_pairs(created) == [("key-viewer", "rec-owned")]
    assert created.args[0][0]["role"] == "READER"


@pytest.mark.asyncio
async def test_grant_attachment_permissions_leaves_existing_edges_untouched():
    """Re-sharing, or sharing with the owner, must not rewrite or downgrade an edge."""
    from app.api.routes.chatbot import grant_attachment_permissions

    gp = _permission_graph({
        ("key-owner", "rec-1"): "OWNER",
        ("key-viewer", "rec-1"): "READER",
    })
    req = _json_request({"userIds": ["viewer", "owner"], "recordIds": ["rec-1"]})

    out = await grant_attachment_permissions(req, gp, _GRANTOR_CLAIMS)

    assert out["granted"] == 0
    gp.batch_create_edges.assert_not_awaited()


@pytest.mark.asyncio
async def test_grant_attachment_permissions_skips_unknown_users_and_empty_payloads():
    import app.api.routes.chatbot as cr
    from app.api.routes.chatbot import grant_attachment_permissions

    gp = _permission_graph({("key-owner", "rec-1"): "OWNER"})
    gp.get_user_by_user_id = AsyncMock(
        side_effect=lambda user_id, **_: None if user_id == "ghost" else {"_key": f"key-{user_id}", "orgId": "org-1"}
    )

    with patch.object(cr.logger, "warning", MagicMock()):
        out = await grant_attachment_permissions(
            _json_request({"userIds": ["ghost"], "recordIds": ["rec-1"]}), gp, _GRANTOR_CLAIMS
        )
    assert out["granted"] == 0

    out_empty = await grant_attachment_permissions(
        _json_request({"userIds": [], "recordIds": []}), gp, _GRANTOR_CLAIMS
    )
    assert out_empty["granted"] == 0
    gp.batch_create_edges.assert_not_awaited()


@pytest.mark.asyncio
async def test_grant_attachment_permissions_skips_users_of_another_org() -> None:
    import app.api.routes.chatbot as cr
    from app.api.routes.chatbot import grant_attachment_permissions

    gp = _permission_graph({("key-owner", "rec-1"): "OWNER"})
    gp.get_user_by_user_id = AsyncMock(
        side_effect=lambda user_id, **_: {"_key": f"key-{user_id}", "orgId": "org-2" if user_id == "outsider" else "org-1"}
    )

    with patch.object(cr.logger, "warning", MagicMock()):
        out = await grant_attachment_permissions(
            _json_request({"userIds": ["outsider", "viewer"], "recordIds": ["rec-1"]}), gp, _GRANTOR_CLAIMS
        )

    assert out["granted"] == 1
    assert _edge_pairs(gp.batch_create_edges.await_args) == [("key-viewer", "rec-1")]


@pytest.mark.asyncio
async def test_revoke_attachment_permissions_removes_only_reader_edges_on_owned_records():
    """Naming the owner in an unshare must not delete their OWNER edge, and a READER
    edge on a record the grantor doesn't own isn't theirs to revoke."""
    from app.api.routes.chatbot import revoke_attachment_permissions

    gp = _permission_graph({
        ("key-owner", "rec-1"): "OWNER",
        ("key-viewer", "rec-1"): "READER",
        ("key-viewer", "rec-foreign"): "READER",
    })
    req = _json_request({"userIds": ["viewer", "owner"], "recordIds": ["rec-1", "rec-foreign"]})

    out = await revoke_attachment_permissions(req, gp, _GRANTOR_CLAIMS)

    assert out["revoked"] == 1
    assert _edge_pairs(gp.batch_delete_edges.await_args) == [("key-viewer", "rec-1")]


@pytest.mark.asyncio
async def test_permission_endpoints_reject_bad_payloads_and_tokens_without_grantor():
    from app.api.routes.chatbot import grant_artifact_permissions, revoke_attachment_permissions

    gp = _permission_graph()

    req_bad_json = MagicMock()
    req_bad_json.json = AsyncMock(side_effect=RuntimeError("boom"))
    with pytest.raises(HTTPException) as exc:
        await grant_artifact_permissions(req_bad_json, gp, _GRANTOR_CLAIMS)
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        await grant_artifact_permissions(_json_request({}), gp, _GRANTOR_CLAIMS)
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        await revoke_attachment_permissions(
            _json_request({"userIds": ["viewer"], "recordIds": ["rec-1"]}), gp, {"orgId": "org-1"}
        )
    assert exc.value.status_code == 400
    gp.batch_delete_edges.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_artifact_record_ids_for_conversation_paginates_in_stable_order():
    from app.api.routes.chatbot import _get_artifact_record_ids_for_conversation

    page1 = [{"_key": f"a{i}"} for i in range(200)]
    page2 = [{"_key": "a200"}]
    gp = AsyncMock()
    gp.get_documents_paginated = AsyncMock(side_effect=[page1, page2])

    record_ids = await _get_artifact_record_ids_for_conversation(gp, "org-1", "conv-1")

    assert len(record_ids) == 201
    assert record_ids[-1] == "a200"
    first_kwargs, second_kwargs = (c.kwargs for c in gp.get_documents_paginated.await_args_list)
    assert first_kwargs["skip"] == 0
    assert second_kwargs["skip"] == 200
    assert first_kwargs["filters"] == {"orgId": "org-1", "conversationId": "conv-1"}
    assert first_kwargs["sort_field"] == "_key"
    assert first_kwargs["raise_on_error"] is True


def _artifact_graph(edges) -> AsyncMock:
    """`_permission_graph` whose records are the conversation's two artifacts and one KB file."""
    from types import SimpleNamespace

    from app.models.entities import RecordType

    gp = _permission_graph(edges)
    gp.get_documents_paginated = AsyncMock(
        return_value=[{"_key": "artifact-1"}, {"_key": "artifact-2"}]
    )
    records = {
        rid: SimpleNamespace(id=rid, org_id="org-1", record_type=RecordType.ARTIFACT)
        for rid in ("artifact-1", "artifact-2")
    }
    records["kb-1"] = SimpleNamespace(id="kb-1", org_id="org-1", record_type=RecordType.FILE)
    gp.get_typed_records_batch = AsyncMock(
        side_effect=lambda ids, **_: {rid: records[rid] for rid in ids if rid in records}
    )
    InMemoryRecordAccess().readable("viewer", "org-1", "kb-1").user("owner", "org-1").record(
        "kb-secret", "org-1"
    ).serve(gp)
    return gp


@pytest.mark.asyncio
async def test_grant_artifact_permissions_grants_nothing_without_provenance_and_revokes_old_grants() -> None:
    """AV-9: no artifact records its sources yet, so sharing grants no READER, and
    a READER granted before the check existed is removed; OWNER is untouched."""
    from app.api.routes.chatbot import grant_artifact_permissions

    gp = _artifact_graph({
        ("key-owner", "artifact-1"): "OWNER",
        ("key-owner", "artifact-2"): "OWNER",
        ("key-viewer", "artifact-1"): "READER",
    })
    body = {"conversationId": "conv-1", "userIds": ["viewer", "owner"]}

    out = await grant_artifact_permissions(_json_request(body), gp, _GRANTOR_CLAIMS)

    assert out == {"granted": 0, "revoked": 1}
    gp.batch_create_edges.assert_not_awaited()
    assert _edge_pairs(gp.batch_delete_edges.await_args) == [("key-viewer", "artifact-1")]


@pytest.mark.asyncio
async def test_grant_artifact_permissions_grants_what_provenance_allows_once() -> None:
    """AV-10: READER only on the artifact whose sources the viewer can read; a reopen writes nothing."""
    from app.api.routes import chatbot
    from app.services.artifact_registry.viewer_access import ArtifactViewerAccess

    class Provenance:
        async def sources_of(self, org_id, artifact_ids) -> dict[str, frozenset[str] | None]:
            known = {"artifact-1": frozenset({"kb-1"}), "artifact-2": frozenset({"kb-secret"})}
            return {aid: known.get(aid) for aid in artifact_ids}

    edges = {("key-owner", "artifact-1"): "OWNER", ("key-owner", "artifact-2"): "OWNER"}
    gp = _artifact_graph(edges)
    body = {"conversationId": "conv-1", "userIds": ["viewer"]}
    with patch.object(chatbot, "artifact_viewer_access", lambda graph: ArtifactViewerAccess(graph, Provenance())):
        out = await chatbot.grant_artifact_permissions(_json_request(body), gp, _GRANTOR_CLAIMS)

        assert out == {"granted": 1, "revoked": 0}
        assert _edge_pairs(gp.batch_create_edges.await_args) == [("key-viewer", "artifact-1")]
        assert gp.batch_create_edges.await_args.args[0][0]["role"] == "READER"

        caught_up = _artifact_graph({**edges, ("key-viewer", "artifact-1"): "READER"})
        again = await chatbot.grant_artifact_permissions(_json_request(body), caught_up, _GRANTOR_CLAIMS)

    assert again == {"granted": 0, "revoked": 0}
    caught_up.batch_create_edges.assert_not_awaited()
    caught_up.batch_delete_edges.assert_not_awaited()


@pytest.mark.asyncio
async def test_grant_artifact_permissions_short_circuits_without_users_or_artifacts():
    from app.api.routes.chatbot import grant_artifact_permissions

    gp = _permission_graph()
    gp.get_documents_paginated = AsyncMock(return_value=[])

    out = await grant_artifact_permissions(
        _json_request({"conversationId": "conv-1", "userIds": []}), gp, _GRANTOR_CLAIMS
    )
    assert out == {"granted": 0, "revoked": 0}
    gp.get_documents_paginated.assert_not_awaited()

    out_no_artifacts = await grant_artifact_permissions(
        _json_request({"conversationId": "conv-1", "userIds": ["viewer"]}), gp, _GRANTOR_CLAIMS
    )
    assert out_no_artifacts["granted"] == 0
    gp.get_edge.assert_not_awaited()
    gp.batch_create_edges.assert_not_awaited()


@pytest.mark.asyncio
async def test_grant_artifact_permissions_surfaces_graph_errors():
    """A failed artifact lookup must fail the call, not report `granted: 0`."""
    from app.api.routes.chatbot import grant_artifact_permissions

    gp = _permission_graph()
    gp.get_documents_paginated = AsyncMock(side_effect=RuntimeError("graph down"))

    with pytest.raises(HTTPException) as raised:
        await grant_artifact_permissions(
            _json_request({"conversationId": "conv-1", "userIds": ["viewer"]}), gp, _GRANTOR_CLAIMS
        )
    assert raised.value.status_code == 500 and isinstance(raised.value.__cause__, RuntimeError)


@pytest.mark.asyncio
async def test_revoke_artifact_permissions_removes_reader_edges():
    from app.api.routes.chatbot import revoke_artifact_permissions

    gp = _permission_graph({
        ("key-owner", "artifact-1"): "OWNER",
        ("key-viewer", "artifact-1"): "READER",
    })
    gp.get_documents_paginated = AsyncMock(return_value=[{"_key": "artifact-1"}])

    out = await revoke_artifact_permissions(
        _json_request({"conversationId": "conv-1", "userIds": ["viewer"]}), gp, _GRANTOR_CLAIMS
    )

    assert out["revoked"] == 1
    assert _edge_pairs(gp.batch_delete_edges.await_args) == [("key-viewer", "artifact-1")]


@pytest.mark.asyncio
async def test_unsharing_a_chat_keeps_an_artifact_shared_on_its_own() -> None:
    from app.api.routes.chatbot import revoke_artifact_permissions
    from app.services.artifact_registry.access import ARTIFACT_SHARE_GRANT

    edges = {
        ("key-owner", "artifact-1"): {"role": "OWNER"},
        ("key-owner", "artifact-2"): {"role": "OWNER"},
        ("key-viewer", "artifact-1"): {"role": "READER"},
        ("key-viewer", "artifact-2"): {"role": "READER", "grantedVia": ARTIFACT_SHARE_GRANT},
    }
    gp = _permission_graph()
    gp.get_edge = AsyncMock(side_effect=lambda **kw: edges.get((kw["from_id"], kw["to_id"])))
    gp.get_documents_paginated = AsyncMock(return_value=[{"_key": "artifact-1"}, {"_key": "artifact-2"}])

    out = await revoke_artifact_permissions(
        _json_request({"conversationId": "conv-1", "userIds": ["viewer"]}), gp, _GRANTOR_CLAIMS
    )

    assert out["revoked"] == 1
    assert _edge_pairs(gp.batch_delete_edges.await_args) == [("key-viewer", "artifact-1")]


@pytest.mark.asyncio
async def test_delete_chat_attachment_paths():
    from app.api.routes.chatbot import delete_chat_attachment

    r = MagicMock()
    r.state.user = {}
    with pytest.raises(HTTPException) as ex:
        await delete_chat_attachment("rid", r, AsyncMock())
    assert ex.value.status_code == 400

    gp = AsyncMock()

    gp.get_document = AsyncMock(return_value={"orgId": "other"})
    rr = MagicMock()
    rr.state.user = {"orgId": "mine"}
    with pytest.raises(HTTPException) as ex:

        await delete_chat_attachment("rid", rr, gp)

    assert ex.value.status_code == 404


@pytest.mark.asyncio


@pytest.mark.asyncio
async def test_upload_missing_user_context():
    import base64

    from app.api.routes.chatbot import upload_chat_attachments

    rr = MagicMock()
    rr.json = AsyncMock(
        return_value={
            "attachments": [
                {
                    "fileName": "a.png",
                    "mimeType": "image/png",
                    "size": 4,
                    "contentBase64": base64.b64encode(b"abcd").decode(),
                },
            ],
        },
    )
    rr.state.user = {"orgId": "org"}
    rr.app.container.logger.return_value = MagicMock()
    gp = AsyncMock()
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "k"})
    with pytest.raises(HTTPException) as ex:
        await upload_chat_attachments(rr, gp, AsyncMock())
    assert ex.value.status_code == 400


@pytest.mark.asyncio
async def test_upload_user_resolve_failures():
    import base64

    from app.api.routes.chatbot import upload_chat_attachments

    att = {
        "fileName": "a.png",
        "mimeType": "image/png",
        "size": 8,
        "contentBase64": base64.b64encode(b"12345678").decode(),
    }

    rr = MagicMock()

    rr.json = AsyncMock(return_value={"attachments": [att]})


    rr.state.user = {"orgId": "o", "userId": "u", "isServiceAccount": False}




    rr.app.container.logger.return_value = MagicMock()



    gp1 = AsyncMock()



    gp1.get_user_by_user_id = AsyncMock(return_value=None)



    with pytest.raises(HTTPException) as ex:


        await upload_chat_attachments(rr, gp1, AsyncMock())


    assert ex.value.status_code == 404



    gp2 = AsyncMock()


    gp2.get_user_by_user_id = AsyncMock(return_value={"noKeys": True})


    with pytest.raises(HTTPException) as ex:


        await upload_chat_attachments(rr, gp2, AsyncMock())


    assert ex.value.status_code == 500




@pytest.mark.asyncio
async def test_upload_validation_helpers():
    import base64



    from app.api.routes.chatbot import upload_chat_attachments




    user = {"orgId": "o", "userId": "u", "isServiceAccount": True}




    rr = MagicMock()


    rr.state.user = user


    rr.app.container.logger.return_value = MagicMock()



    rr.json = AsyncMock(

        return_value={

            "attachments": [{"fileName": "x.gif", "mimeType": "image/gif", "size": 8,

                             "contentBase64": base64.b64encode(b"zzzzzzzz").decode()}],

        },




    )


    gp = AsyncMock()


    with pytest.raises(HTTPException) as ex:


        await upload_chat_attachments(rr, gp, AsyncMock())


    assert ex.value.status_code == 400















    rr.json = AsyncMock(return_value={"attachments": [{"fileName": "n.png",




                                                      "mimeType": "image/png",

                                                      "size": 0,




                                                      "contentBase64": base64.b64encode(b"z").decode(),



                                                     }]},




                    )



    with pytest.raises(HTTPException) as ex:


        await upload_chat_attachments(rr, gp, AsyncMock())


    assert "is empty" in str(ex.value.detail)

















    rr.json = AsyncMock(return_value={"attachments": [{"fileName": "n.png",




                                                      "mimeType": "image/png",




                                                      "size": 2,




                                                      "contentBase64": "bad!!!",

                                                      }]},


                    )



    with pytest.raises(HTTPException) as ex:


        await upload_chat_attachments(rr, gp, AsyncMock())


    assert "Couldn't read n.png" in str(ex.value.detail)





@pytest.mark.asyncio

async def test_upload_image_block_failure():






    import base64


    from app.api.routes.chatbot import upload_chat_attachments








    rr = MagicMock()


    rr.state.user = {"orgId": "o", "userId": "u", "isServiceAccount": True}


    rr.app.container.logger.return_value = MagicMock()


    rr.json = AsyncMock(return_value={"attachments": [{"fileName": "i.png",




                                                      "mimeType": "image/png",

                                                      "size": 8,

                                                      "contentBase64":




                                                      base64.b64encode(b"hhhhhhhh").decode(),



                                                      }]},




                    )


    gp = AsyncMock()


    gp.batch_upsert_nodes = AsyncMock()


    gp.batch_create_edges = AsyncMock()






    orch = AsyncMock()


    orch.apply = AsyncMock()


    with patch("app.api.routes.chatbot.BlobStorage") as bscl:


        bs = AsyncMock()


        bs.save_binary_to_storage = AsyncMock(return_value=("x", None))


        bscl.return_value = bs


        with patch("app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()):


            with patch("app.api.routes.chatbot._build_image_blocks", side_effect=RuntimeError("x")):


                with pytest.raises(HTTPException) as ex:


                    await upload_chat_attachments(rr, gp, AsyncMock())


                assert ex.value.status_code == 400















@pytest.mark.asyncio


async def test_upload_pdf_regular_and_scan_cap():




    import base64




    from app.models.blocks import BlocksContainer




    from app.api.routes.chatbot import OCR_IMAGE_PAGE_CAP, upload_chat_attachments

















    pdf_b64 = base64.b64encode(b"%PDF-xx").decode()








    pym = MagicMock()


    pym.parse_document = AsyncMock(return_value={"chunks": True})


    pym.create_blocks = AsyncMock(return_value=BlocksContainer(blocks=[], block_groups=[]))





    orch_ok = AsyncMock()


    orch_ok.apply = AsyncMock()





    fakerec = MagicMock()


    fakerec.block_containers = BlocksContainer(blocks=[], block_groups=[])






    rr_ok = MagicMock()


    rr_ok.state.user = {"orgId": "o", "userId": "u", "isServiceAccount": True}


    rr_ok.app.container.logger.return_value = MagicMock()


    rr_ok.json = AsyncMock(return_value={"attachments": [{"fileName": "f.pdf",


                                                           "mimeType": "application/pdf",


                                                           "size": 8,




                                                           "contentBase64": pdf_b64,




                                                           }]},




                    )








    gp_ok = AsyncMock()


    gp_ok.batch_upsert_nodes = AsyncMock()


    gp_ok.batch_create_edges = AsyncMock()












    with patch("app.api.routes.chatbot.BlobStorage") as bscl:


        bins = AsyncMock()


        bins.save_binary_to_storage = AsyncMock(return_value=("id", None))


        bscl.return_value = bins




        with patch("app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()):


            with patch("app.api.routes.chatbot.PDFPlumberOpenCVProcessor", return_value=pym):


                with patch("app.api.routes.chatbot.needs_ocr_and_page_count", return_value=(False, 1)):


                    with patch(


                        "app.api.routes.chatbot.convert_record_dict_to_record",





                        return_value=fakerec,





                    ):


                        with patch(




                            "app.api.routes.chatbot.TransformContext",





                            MagicMock(side_effect=lambda **_: MagicMock()),





                        ):


                            with patch(




                                "app.api.routes.chatbot.SinkOrchestrator",





                                return_value=orch_ok,





                            ):


                                await upload_chat_attachments(rr_ok, gp_ok, AsyncMock())














    pym.parse_document.assert_awaited()


    orch_ok.index.assert_awaited()



















    orch2 = AsyncMock()



    orch2.apply = AsyncMock()



    rr_bad = MagicMock()



    rr_bad.state.user = {"orgId": "o", "userId": "u", "isServiceAccount": True}



    rr_bad.app.container.logger.return_value = rr_ok.app.container.logger.return_value



    rr_bad.json = rr_ok.json






    gp_bad = AsyncMock()





    gp_bad.batch_upsert_nodes = AsyncMock()





    gp_bad.batch_create_edges = AsyncMock()

















    with patch("app.api.routes.chatbot.BlobStorage") as bscl:








        bins = AsyncMock()


        bins.save_binary_to_storage = AsyncMock(return_value=("id", None))




        bscl.return_value = bins







        with patch("app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()):



            with patch("app.api.routes.chatbot.PDFPlumberOpenCVProcessor", return_value=pym):




                with patch(
                    "app.api.routes.chatbot.needs_ocr_and_page_count",
                    return_value=(True, OCR_IMAGE_PAGE_CAP + 1),
                ):






                    with pytest.raises(HTTPException) as exc:





                        await upload_chat_attachments(rr_bad, gp_bad, AsyncMock())





                    assert "too many scanned pages" in str(exc.value.detail)





@pytest.mark.asyncio


async def test_grant_and_revoke_permissions_json_noise():






    """1408-1466"""


    import app.api.routes.chatbot as cr




    from app.api.routes.chatbot import grant_attachment_permissions, revoke_attachment_permissions






    req_g_json = MagicMock()


    req_g_json.json = AsyncMock(side_effect=RuntimeError("boom"))






    with pytest.raises(HTTPException) as exc:


        await grant_attachment_permissions(req_g_json, AsyncMock(), _GRANTOR_CLAIMS)






    assert exc.value.status_code == 400

















    rk = MagicMock()


    rk.json = AsyncMock(return_value={})








    with pytest.raises(HTTPException) as exc:


        await grant_attachment_permissions(rk, AsyncMock(), _GRANTOR_CLAIMS)





    assert exc.value.status_code == 400








    gp_miss = AsyncMock()


    gp_miss.get_user_by_user_id = AsyncMock(return_value={"n": True})


    rk2 = MagicMock()


    rk2.json = AsyncMock(return_value={"userIds": ["u"], "recordIds": ["rid"]})








    with patch.object(cr.logger, "warning", MagicMock()):





        grant_out = await grant_attachment_permissions(rk2, gp_miss, _GRANTOR_CLAIMS)







    assert grant_out["granted"] == 0











    rq = MagicMock()




    rq.json = AsyncMock(side_effect=RuntimeError("boom"))















    with pytest.raises(HTTPException) as exc:


        await revoke_attachment_permissions(rq, AsyncMock(), _GRANTOR_CLAIMS)


    assert exc.value.status_code == 400












@pytest.mark.asyncio


async def test_delete_chat_attachment_early_and_full():





    """1534 and 1540-1545."""





    from app.api.routes.chatbot import delete_chat_attachment








    rr = MagicMock()




    rr.state.user = {"orgId": "o1"}




    gp = AsyncMock()




    gp.get_document = AsyncMock(return_value=None)




    with pytest.raises(HTTPException) as ex:
        await delete_chat_attachment("rid", rr, gp)
    assert ex.value.status_code == 404
















    rr.state.user = {"orgId": "o1", "userId": "u1"}
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "k1", "orgId": "o1"})
    gp.get_edge = AsyncMock(return_value={"role": "OWNER"})
    gp.get_document.return_value = {
        "orgId": "o1", "origin": "UPLOAD", "connectorId": "attachments_o1",
        "connectorName": Connectors.ATTACHMENTS.value,
    }




    gp.delete_nodes_and_edges = AsyncMock()













    with patch("app.api.routes.chatbot.NodeCarriedLookup", return_value=AsyncMock(return_value=set())):
        await delete_chat_attachment("rid", rr, gp, MagicMock())






    gp.delete_nodes_and_edges.assert_awaited()

    assert gp.delete_nodes_and_edges.await_count == 2



@pytest.mark.asyncio


async def test_upload_no_attachments_in_body():






    """1195."""








    import base64


    from app.api.routes.chatbot import upload_chat_attachments









    rr = MagicMock()


    rr.state.user = {"orgId": "o", "userId": "u", "isServiceAccount": True}




    rr.app.container.logger.return_value = MagicMock()




    rr.json = AsyncMock(return_value={"attachments": []})






    gp = AsyncMock()








    with pytest.raises(HTTPException) as ex:


        await upload_chat_attachments(rr, gp, AsyncMock())


    assert ex.value.status_code == 400











@pytest.mark.asyncio


async def test_upload_pdf_ocr_success_small_doc():






    """1297-1298."""








    import base64









    from app.models.blocks import BlocksContainer









    from app.api.routes.chatbot import upload_chat_attachments









    pym = MagicMock()


    orch = AsyncMock()


    orch.apply = AsyncMock()


    rr = MagicMock()


    rr.state.user = {"orgId": "o", "userId": "u", "isServiceAccount": True}


    rr.app.container.logger.return_value = MagicMock()


    pdf_raw = base64.b64encode(b"%PDF-xx").decode()


    rr.json = AsyncMock(return_value={"attachments": [{"fileName": "s.pdf",

                                                        "mimeType": "application/pdf",

                                                        "size": 16,

                                                        "contentBase64": pdf_raw}]})


    gp = AsyncMock()


    gp.batch_upsert_nodes = AsyncMock()


    gp.batch_create_edges = AsyncMock()


    fakerec = MagicMock()


    fakerec.block_containers = BlocksContainer(blocks=[], block_groups=[])






    with patch("app.api.routes.chatbot.BlobStorage") as bscl:


        bs = AsyncMock()


        bs.save_binary_to_storage = AsyncMock(return_value=("id", None))


        bscl.return_value = bs


        with patch("app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()):


            with patch("app.api.routes.chatbot.PDFPlumberOpenCVProcessor", return_value=pym):


                with patch("app.api.routes.chatbot.needs_ocr_and_page_count", return_value=(True, 5)):




                    with patch(


                        "app.api.routes.chatbot.render_all_pages_as_png",






                        return_value=[],





                    ):


                        with patch("app.api.routes.chatbot.convert_record_dict_to_record",

                                  return_value=fakerec):


                            with patch("app.api.routes.chatbot.TransformContext",


                                       MagicMock(side_effect=lambda **_: MagicMock())):


                                with patch("app.api.routes.chatbot.SinkOrchestrator",


                                           return_value=orch):


                                    await upload_chat_attachments(rr, gp, AsyncMock())


    orch.index.assert_awaited()





@pytest.mark.asyncio


async def test_upload_pdf_parse_generic_failure():






    """1305-1306."""








    import base64










    from app.api.routes.chatbot import upload_chat_attachments

















    pym = MagicMock()


    pym.parse_document = AsyncMock(side_effect=RuntimeError("parse"))




    rr = MagicMock()


    rr.state.user = {"orgId": "o", "userId": "u", "isServiceAccount": True}


    rr.app.container.logger.return_value = MagicMock()


    pdf_raw = base64.b64encode(b"x" * 8).decode()


    rr.json = AsyncMock(return_value={"attachments": [{"fileName": "p.pdf",

                                                        "mimeType": "application/pdf",

                                                        "size": 16,

                                                        "contentBase64": pdf_raw}]})


    gp = AsyncMock()


    gp.batch_upsert_nodes = AsyncMock()


    gp.batch_create_edges = AsyncMock()








    with patch("app.api.routes.chatbot.BlobStorage") as bscl:


        bs = AsyncMock()


        bs.save_binary_to_storage = AsyncMock(return_value=("id", None))


        bscl.return_value = bs


        with patch("app.api.routes.chatbot.GraphDBTransformer", return_value=MagicMock()):


            with patch("app.api.routes.chatbot.PDFPlumberOpenCVProcessor", return_value=pym):


                with patch("app.api.routes.chatbot.needs_ocr_and_page_count", return_value=(False, 1)):


                    with pytest.raises(HTTPException) as ex:


                        await upload_chat_attachments(rr, gp, AsyncMock())


                    assert ex.value.status_code == 400












@pytest.mark.asyncio


async def test_revoke_invalid_payload_and_bad_user():





    import app.api.routes.chatbot as cr


    from app.api.routes.chatbot import revoke_attachment_permissions









    rk = MagicMock()


    rk.json = AsyncMock(return_value={})








    with pytest.raises(HTTPException) as ex:


        await revoke_attachment_permissions(rk, AsyncMock(), _GRANTOR_CLAIMS)





    assert ex.value.status_code == 400











    rp = AsyncMock()




    rp.get_user_by_user_id = AsyncMock(return_value={"n": True})


    rk2 = MagicMock()


    rk2.json = AsyncMock(return_value={"userIds": ["u"], "recordIds": ["x"]})








    with patch.object(cr.logger, "warning", MagicMock()):


        out = await revoke_attachment_permissions(rk2, rp, _GRANTOR_CLAIMS)








    assert out["revoked"] == 0

