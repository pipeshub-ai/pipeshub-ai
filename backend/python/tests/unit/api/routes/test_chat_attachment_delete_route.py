"""Removing a chat attachment answers 204 with no body, and the API description says so."""

from fastapi import FastAPI

from app.api.routes.chatbot import router


def test_the_delete_route_documents_no_response_body() -> None:
    app = FastAPI()
    app.include_router(router)
    operation = app.openapi()["paths"]["/chat/attachments/{record_id}"]["delete"]
    assert "204" in operation["responses"]
    assert "content" not in operation["responses"]["204"]
