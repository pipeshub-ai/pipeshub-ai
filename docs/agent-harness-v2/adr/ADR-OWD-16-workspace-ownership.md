# ADR-OWD-16 — Workspace ownership and sharing

## Context

[OWD-16](../one-way-doors.md): can persistent workspaces be shared across principals, or are they strictly per principal? A shared workspace mixes data fetched under different ACLs. Once teams depend on it, reverting breaks them; allowing it carelessly is a data-leak class.

## Decision

Adopt OWD-16. In v1 a workspace belongs to one principal. A shared project workspace exists only under a project service-account principal whose ACL is the project's, and a user's data enters it only by explicit export. In a shared conversation, engine work is the owner's alone; "continue privately" forks into a new workspace and key.

## As built

Audited at `959c3bda72`. Decision rows: [ARCHITECTURE.md](../ARCHITECTURE.md) §4.9 ("v1: engine work in a shared session only by the owner"); the implementation plan D33 (`ws:{sessionId}` with a per-session key); SS0–SS3.

- Passing in the gate:
  - `backend/nodejs/apps/tests/modules/agent-harness/session-roles.test.ts` "EO-1: only the owner may start engine work; a viewer stays read-only"
  - `backend/nodejs/apps/tests/modules/agent-harness/collaborator-turns.test.ts` "collaborator, engine, true → SHARED_SESSION_ENGINE"
  - `backend/nodejs/apps/tests/modules/agent-harness/workspace-sealing.test.ts` (SS3 WS-1, a fork gets its own workspace key)

## Deviations

Likely contradiction, with no recorded decision: with `ENABLE_COLLABORATOR_TURNS` on, a collaborator's **loop** run gets `run_code`'s session workspace, `ws:{sessionId}`, which is the owner's (`backend/python/app/harness/assembly/assembler.py`, no actor check). Data fetched under two principals' ACLs could then mix in one workspace. **The code changes** in WP-07 PRINCIPALS + SHARED-WS (Wave 2): first a test that a collaborator's run cannot reach another principal's workspace, then the fix (no session workspace for collaborator runs, or a per-actor fork). Project service-account workspaces are not built and are not needed until a project principal exists.

## Owner amendments

None. Collaborator turns come with the Labs flag "Agent harness" (`ENABLE_AGENT_HARNESS`, default off; [FLAGS.md](../FLAGS.md) CTL-5); their own flag, `ENABLE_COLLABORATOR_TURNS`, is retired.

## Status

**Accepted** (2026-10-26). Built for v1 in WP-07: a collaborator's run, and its children, work in the collaborator's own workspace (`ws:{sessionId}:p:{actorId}`); Node's workspace routes refuse a run any other principal's workspace.

A workspace never follows a change of the conversation's owner. When a deleted person's shared conversation moves to
an admin, the handover's transaction retires the session's workspace (`WorkspaceRepository.retireRoots`) for the
conversations that transaction moved, each retirement with an id of its own: from then on no run and no person
reaches it or its forks, whoever asks; the new owner is told the workspace is being set up and the previous owner's
files will not be in it (`WORKSPACE_OWNER_CHANGING`, retryable), anyone else that they belong to another person. The
user erasure job's `owner_workspaces` step then deletes the root tree's records: every manifest of the session's
workspace, and the heads, manifests and write leases of its forks and skill bundles, every participant's own
workspace kept. It reopens the workspace empty to the admin (`WorkspaceService.reopenRetired`) at a new revision, so
a write to the root's head that read it before the handover never lands, and only for the retirement its erase
deleted, so a later change of owner is never reopened unerased. A fork has no head to fence until it is created, so
a fork in the root tree records the root's ownership its run's access check read (the root's latest retirement id,
which stays once the root is reopened); one whose ownership is not the root's current one was made from what an
earlier owner could read after the erase ran, and nobody reaches it. The access check passes a fork that does not
exist yet, so every read of a root-tree fork's manifest checks the fork's ownership again once it holds the manifest
(`WorkspaceService.view`): a fork landing between the check and the read is refused there too. A root whose owner
changed before roots were retired (no principal on its head) is retired by that step first, to the conversation's
owner as the job reads it then (not the job's own recipient, which a later move may have replaced), and only while
its head still names no principal, so a later change of owner that named its own is never overwritten. A failure is
retried and, until then, the files stay out of reach. Only the new owner passes the access check on the root tree
afterwards: a previous owner's run still at work is refused at its next check there, and keeps only a participant's
own workspace. A read that passed its check before the retirement is not withdrawn and may still return what the
manifests held until the step deletes them. A deletion asked again (the person restored, then deleted) re-arms the
job from its first step, or creates it again once it was removed, each time with a new `incarnation`. That fences
the job's own record: a pass that read it before neither writes its progress nor removes it. It does not fence the
workspace work such a pass already started; that work is bound to the retirement its erase deleted, as above.

This is not a complete erasure. The sealed file objects stay in the blob store, and the session's data key stays,
because the key is one per session and the participants' own workspaces still use it. No manifest names those objects
after the step, so no product path reaches them, but an operator holding the blob store and the key could still read
them. They become unreadable only once each principal tree (the root with its forks and skill bundles, and each
`ws:{s}:p:{actor}`) has a key of its own and an owner change shreds the root tree's; that is a planned follow-up, and
until it ships nothing may describe an owner change as erasing the previous owner's files. Tested in
`backend/nodejs/apps/tests/modules/agent-harness/owner-change-workspace.test.ts` and the workspace stores contract
(`support/workspace-repository-contract.ts`, in memory, MongoDB and PostgreSQL).
