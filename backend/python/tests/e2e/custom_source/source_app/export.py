"""Turns the CRM's things into pushes: the small program a company writes to connect its own system."""

from __future__ import annotations

import hashlib
from typing import Any

from client import PushClient, no_content

from source_app.crm import Crm, Entry, Folder, Thing
from source_app.docx import one_page as docx_page
from source_app.pdf import one_page

WEB = "https://crm.example.com"


class NotSaved(AssertionError):
    """An entry came back with an error the caller did not expect."""

    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        super().__init__(str(result))


def url(thing: Thing) -> str:
    return f"{WEB}/{'folders' if isinstance(thing, Folder) else 'entries'}/{thing.id}"


def file_of(entry: Entry) -> bytes:
    return (docx_page if entry.file_type == "docx" else one_page)(entry.title, entry.text)


class Exporter:
    def __init__(self, crm: Crm, client: PushClient) -> None:
        self.crm, self.client = crm, client
        self.schema_version: int | None = None
        self.records: dict[str, str] = {}  # PipesHub's own id of each item, as the push answers it

    # What is sent

    def access(self, thing: Thing) -> dict[str, Any]:
        listed = sorted(self.crm.accounts[n].email for n in thing.sharing.open_to if self.crm.accounts[n].active)
        above = "none"
        if thing.sharing.follows and self.crm.place(thing):
            above = "parent" if isinstance(thing, Folder) or thing.under else "container"
        access: dict[str, Any] = {"version": thing.shared, "inheritFrom": above,
                                  "grants": [{"type": "user", "email": email} for email in listed]}
        if above != "none":
            access["combine"] = "all" if thing.sharing.both else "any"
        return access

    def container(self, folder: Folder) -> dict[str, Any]:
        return {"id": folder.id, "kind": "folder", "version": folder.changed, "name": folder.title, "parent": folder.inside,
                "url": url(folder), "access": self.access(folder)}

    def item(self, entry: Entry, content: dict[str, Any]) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": entry.id, "kind": entry.kind, "version": entry.changed, "title": entry.title, "container": entry.folder,
            "parent": entry.under, "url": url(entry), "access": self.access(entry), "content": content,
            "people": [{"role": role, "email": self.crm.accounts[name].email, "name": name} for role, name in entry.people]}
        if entry.kind == "ticket":
            item["type"] = "ticket"
            item["fields"] = {k: v for k, v in {"status": entry.status, "dueAt": entry.due}.items() if v}
            if entry.about:
                item["links"] = [{"type": "related", "id": entry.about}]
        if entry.type:
            item["type"] = entry.type
        if entry.region:
            item["attributes"] = {"schemaVersion": self._schema(), "values": {"region": entry.region}}
        return item

    def content(self, entry: Entry) -> dict[str, Any]:
        if entry.kind == "company":
            return no_content("no_text")
        if entry.kind != "file":
            return {"mimeType": "text/plain", "text": entry.text}
        data = file_of(entry)
        up = self.client.upload(entry.id, f"{entry.word}.{entry.file_type}", data, sha256=hashlib.sha256(data).hexdigest())
        if "error" in up:
            raise NotSaved(up)
        return {"contentRef": up["contentRef"]}  # also when PipesHub had the file already

    def _schema(self) -> int:
        if self.schema_version is None:
            answer = self.client.call("PUT", "/schema", {"properties": [
                {"name": "region", "type": "STRING", "displayLabel": "Region", "filterable": True}]})
            self.schema_version = answer["schemaVersion"]
        return self.schema_version

    # Sending it

    def folders(self, *folders: Folder) -> list[dict[str, Any]]:
        """A folder is known only after its parent, so the upper ones go first."""
        ordered = sorted(folders, key=lambda f: self.crm.level(f.id))
        return saved(self.client.push("/containers", "containers", [self.container(f) for f in ordered]))

    def entries(self, *entries: Entry) -> list[dict[str, Any]]:
        return self._kept(self.client.push("/items", "items", [self.item(e, self.content(e)) for e in entries]))

    def shared_with(self, entry: Entry, grants: list[dict[str, str]]) -> list[dict[str, Any]]:
        """The entry, with these grants in place of its people. Who that lets read is written in the CRM by the caller."""
        item = self.item(entry, self.content(entry))
        item["access"]["grants"] = grants
        return self._kept(self.client.push("/items", "items", [item]))

    def sharing(self, *things: Thing) -> list[dict[str, Any]]:
        """Permissions alone. A folder has no such call of its own: it is sent again whole."""
        results = []
        if folders := [t for t in things if isinstance(t, Folder)]:
            results += self.folders(*folders)
        if entries := [t for t in things if isinstance(t, Entry)]:
            results += saved(self.client.push("/items/access", "items", [{"id": e.id, "access": self.access(e)} for e in entries]))
        return results

    def deleted(self, *things: Thing) -> list[dict[str, Any]]:
        """A folder goes with everything in it."""
        return saved(self.client.delete(
            [{"entity": "container", "id": t.id, "version": t.deleted, "cascade": True} if isinstance(t, Folder)
             else {"entity": "item", "id": t.id, "version": t.deleted} for t in things],
            lambda sent: self.crm.thing(sent["id"]).gone))

    def restored(self, entry: Thing) -> list[dict[str, Any]]:
        """Its content goes again too, since a restore must be complete."""
        if isinstance(entry, Folder):
            return saved(self.client.push("/containers", "containers", [{**self.container(entry), "restoreOf": entry.deleted}]))
        item = {**self.item(entry, self.content(entry)), "restoreOf": entry.deleted}
        return self._kept(self.client.push("/items", "items", [item]))

    def _kept(self, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for result in saved(results):
            self.records[result["id"]] = result["recordId"]
        return results

    def everything(self) -> None:
        self.folders(*[f for f in self.crm.folders.values() if not f.gone])
        live = self.crm.live()
        self.entries(*[e for e in live if not e.under])
        self.entries(*[e for e in live if e.under])


def saved(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for result in results:
        if "error" in result:
            raise NotSaved(result)
    return results
