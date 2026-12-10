"""A generator of Box enterprises as plain data, for the generated-world tests (``test_box_walk_generated_worlds``).

``company_world(seed)`` builds users u0.. (about 60 % of them PipesHub users), groups, a few top-level folders each with
a tree of depth up to 3, and collaborations of every role on folders and files, by user or group, some access-only.
In about half the worlds, up to three files get a direct share to a user who already reads the folder above them.
Nothing here imports the connector; the test loads a world into the fake Box API.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Optional

ROLES = ["viewer", "viewer", "editor", "previewer", "uploader", "co-owner"]
# A role that lets its holder upload only: it reads nothing.
NO_READ = {"uploader"}


@dataclass
class World:
    users: list[str] = field(default_factory=list)
    groups: dict[str, set[str]] = field(default_factory=dict)
    # id -> {type, parent (None at the top), owner}
    items: dict[str, dict] = field(default_factory=dict)
    # in creation order: {item, kind (user | group), ref, role, access_only, status}
    collabs: list[dict] = field(default_factory=list)
    pipeshub: set[str] = field(default_factory=set)

    def ancestors(self, item_id: str) -> list[str]:
        """Nearest first."""
        out, parent = [], self.items[item_id]["parent"]
        while parent is not None:
            out.append(parent)
            parent = self.items[parent]["parent"]
        return out

    def collabs_on(self, item_id: str) -> list[dict]:
        return [c for c in self.collabs if c["item"] == item_id]

    def reasons(self, item_id: str) -> dict[str, str]:
        """Who reaches the item and why (owner, read or uploader), every account active: collaborations from the top
        of its tree down, a reading one winning over an uploader's, and its owner last."""
        here: dict[str, str] = {}
        for node in [*reversed(self.ancestors(item_id)), item_id]:
            for c in self.collabs_on(node):
                if c["status"] != "accepted":
                    continue
                who = [c["ref"]] if c["kind"] == "user" else sorted(self.groups.get(c["ref"], set()))
                for user in who:
                    why = "uploader" if c["role"] in NO_READ else "read"
                    if here.get(user, "uploader") == "uploader":
                        here[user] = why
        here[self.items[item_id]["owner"]] = "owner"
        return here


def company_world(seed: int, n_users: int = 7, n_groups: int = 3, n_top: int = 5) -> World:
    rnd = random.Random(seed)
    world = World(users=[f"u{i}" for i in range(n_users)])
    for j in range(n_groups):
        world.groups[f"g{j}"] = {f"u{i}" for i in range(n_users) if rnd.random() < 0.35}
    next_id = [100]

    def new(kind: str, parent: Optional[str], owner: str) -> str:
        next_id[0] += 1
        item_id = f"i{next_id[0]}"
        # One draw per item, as for a shared link (none are made here).
        rnd.random()
        world.items[item_id] = {"type": kind, "parent": parent, "owner": owner}
        return item_id

    def grow(folder: str, owner: str, depth: int) -> None:
        for _ in range(rnd.randint(1, 3)):
            new("file", folder, owner)
        if depth < 3:
            for _ in range(rnd.randint(0, 2)):
                grow(new("folder", folder, owner), owner, depth + 1)

    for _ in range(n_top):
        owner = f"u{rnd.randrange(n_users)}"
        grow(new("folder", None, owner), owner, 1)
        if rnd.random() < 0.4:
            new("file", None, owner)
    for item_id in list(world.items):
        if rnd.random() < (0.22 if world.items[item_id]["type"] == "folder" else 0.12):
            owner = world.items[item_id]["owner"]
            if rnd.random() < 0.3 and world.groups:
                kind, ref = "group", rnd.choice(sorted(world.groups))
            else:
                kind, ref = "user", rnd.choice([u for u in world.users if u != owner])
            if any(c["kind"] == kind and c["ref"] == ref for c in world.collabs_on(item_id)):
                continue
            role = rnd.choice(ROLES)
            access_only = world.items[item_id]["type"] == "folder" and rnd.random() < 0.1
            world.collabs.append({"item": item_id, "kind": kind, "ref": ref, "role": role, "access_only": access_only,
                                  "status": "accepted"})
    if rnd.random() < 0.5:
        files = [i for i, it in world.items.items() if it["type"] == "file" and it["parent"] is not None]
        rnd.shuffle(files)
        for file_id in files[:3]:
            readers = [u for u, why in world.reasons(world.items[file_id]["parent"]).items() if why == "read"]
            if readers:
                user = rnd.choice(readers)
                if not any(c["kind"] == "user" and c["ref"] == user for c in world.collabs_on(file_id)):
                    world.collabs.append({"item": file_id, "kind": "user", "ref": user, "role": "editor",
                                          "access_only": False, "status": "accepted"})
    world.pipeshub = {u for u in world.users if rnd.random() < 0.6} or {"u0"}
    return world
