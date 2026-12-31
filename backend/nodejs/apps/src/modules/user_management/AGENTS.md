# User management — agent guide

This module owns users, groups, teams, service accounts and the org's own settings in the Node API (`/api/v1/users`, `/api/v1/userGroups`, `/api/v1/teams`, `/api/v1/org`, `/api/v1/service-accounts`). Read this before you change how a user is created, invited, restored, promoted, demoted, deleted or edited, or before you add an audit line here.

Rules shared by every Node module are in [../AGENTS.md](../AGENTS.md); repo-wide rules are in the root [AGENTS.md](../../../../../../AGENTS.md). The audit events and their reasons are in [docs/logging.md](../../../../../../docs/logging.md) "User and group audit events (Node)" and "Org settings, team and service-account audit events (Node)". The user store itself is `libs/repositories/user/` ([README](../../libs/repositories/user/README.md)).

## How it fits

```mermaid
flowchart LR
  Routes["routes/*.routes.ts<br/>userAdminCheck, userAdminOrSelfCheck"] --> Ctl["controller/users.controller.ts"]
  Ctl --> Admin["services/user-admin.service.ts<br/>admin floor and cap"]
  Admin --> Repo[("getUserRepository()<br/>mongo.ts / pg.ts")]
  Ctl --> Repo
  Ctl --> Audit["utils/user-audit.ts<br/>audit logger"]
  Teams["controller/teams.controller.ts"] -->|AIServiceCommand| Py["Team service (Python)<br/>/api/v1/entity/team"]
  Teams --> Audit
```

- **Users and groups** live in the document store, through the repositories. Who may call a route is decided by `userAdminCheck` and `userAdminOrSelfCheck`, which read the role through `isUserOrgAdmin`.
- **Teams** live in the graph and are written by the team service (Python). Node checks the request, forwards it, and writes the audit lines from the service's answer.

## Files

| File | What it does |
| --- | --- |
| `services/user-admin.service.ts` | `MAX_ORG_ADMINS`, `isUserOrgAdmin`, `assertCanDemoteAdmin`, `assertCanPromoteAdmin`, and the guarded writes `saveUserEnsuringOrgRetainsAdmin`, `saveUserEnsuringAdminCap`, `createUserEnsuringAdminCap`, `writeEnsuringAdminCap` |
| `controller/users.controller.ts` | Create, update, delete, invite (`processInvites`), resend, profile fields |
| `controller/userGroups.controller.ts` | Groups and group membership |
| `controller/teams.controller.ts` | Team proxy; `TEAM_REFUSALS` maps the team service's status to an audit reason |
| `controller/org.controller.ts` | Org create, update, delete, logo, onboarding |
| `services/service-accounts.service.ts` | Service accounts and their keys |
| `utils/user-audit.ts` | `USER_AUDIT_REASONS`, `userRefusal`, `auditUserRefusal`, `auditUserChange`, `auditMemberships`, `auditTeamMembers` |
| `middlewares/userAdminCheck.ts`, `userAdminOrSelfCheck.ts` | Route guards on the caller's role |
| `middlewares/smtpConfigCheck.ts` | Refuses an invitation while email is not set up or is turned off |

## Rules

**An org always keeps an admin and has at most `MAX_ORG_ADMINS` (5).**
Any write that can make or unmake an admin goes through `user-admin.service.ts`: a demotion through `saveUserEnsuringOrgRetainsAdmin`, a promotion through `saveUserEnsuringAdminCap`, a create as admin through `createUserEnsuringAdminCap`, an admin invite through `writeEnsuringAdminCap`. Never set `role` with a plain `updateProfile` or `setRole` outside them. The `assertCan*` checks alone are only a fast refusal; the count that holds is the one the guarded write makes. Pinned by `tests/modules/user_management/services/user-admin.service.test.ts` and the real-store races in `tests/stores/mongo-transactions.itest.ts` and `tests/stores/pg-identity-checks.itest.ts`.

**The guarded writes have two paths, and both must stay.**
`unitsAreAtomic(rsAvailable)` (`libs/repositories/doc-store.ts`) is true on PostgreSQL and on a MongoDB replica set: the helper locks the org's admin changes (`lockOrgAdminChanges`), writes and counts in one transaction. On a standalone MongoDB it runs under the org's admin-role lease (`withAdminLease`), confirms the lease with `lease.confirm()` before a demotion is saved or a grant is undone, re-counts, and undoes the write when the org went over the cap or lost its last admin. If the lease was lost before an over-cap grant is undone, the grant stays (a warning is logged), so the org can end up over the cap. A change that touches one path is tested on both.

**Restore and invite bring an account back as a member, never as an admin.**
`restoreByEmails` sets `role: 'member'` in both stores; an admin invite then promotes, inside `writeEnsuringAdminCap`. The restore is recorded (`ACCOUNT_RESTORED` activity) before any account comes back, and nothing is restored when that record fails. Pinned by the identity contract test "restoreByEmails brings a removed admin back as a member" (`tests/stores/contract/identity.contract.ts`).

**A restore is open until everything went back.**
`restoreByEmails` keeps `purge` (the heir, the ids of the projects they took over, the roles they had there) and adds `restoredAt`; `finishRestore` in `users.controller.ts` gives the projects back, and then sends `userAdded` and clears it with `setOpenRestore` in one unit of work. Both hold the open restore (`holdOpenRestore`), so a run that comes late, after another finished it and the person was removed again, moves and announces nothing. Each role the heir had before leaves the list (`takeHeirProjectRole`) in the unit of work that adds the member, so a member the owner removes since is not put back. When a step fails, the next invite, resent invite or removal of the person runs it again, so every step must be safe to repeat. The dashboards come back in a step of their own (`giveBackDashboards`), also when no project does. Of a live account only `getForEdit`, `getAny`, `listByEmails` and `restoreByEmails` return `purge`: never answer it to a client. Pinned by "a give-back of projects that stopped half-way" (`user-lifecycle.service.test.ts`) and "a restore an earlier request could not finish" (`users.controller.test.ts`).

**The dashboards of a removed person go to the heir at once, and come back by the list each dashboard keeps.**
`handOverDashboards` moves them, so many at a time, each step under the locks of the projects' hand-over (`moveDashboards`: a step that fails leaves what moved, and the next run takes the rest): all of them, or with `deleteData` only those that somebody who is still there reads (`readByTheLiving`: a reader who has left keeps none alive), and the rest wait for the purge. Nothing about them is stored in `purge`: a dashboard remembers who had it, so `giveBackDashboards` finds it with whoever has it by then, not only with the stored heir. The purge hands what is left to somebody who is an admin at that moment (`pickHeir`; with none it stops and is tried again), step by step until none is left, takes the person out of every dashboard (`forgetPerson`) and looks again until a look finds nothing: a restore of an earlier removal that comes late, on a MongoDB without transactions, finds dashboards only by the person's entry in them, so after that none can come back. Then comes `erasePerson`, which deletes the rest and takes the person's id out of the dashboards of others too. A build with its own way of removing or restoring a person makes the same calls (`deactivateUser` hands over by itself). Pinned by `tests/stores/contract/dashboard-leaving.contract.ts` on both stores.

**An account comes back only after the permission graph is closed for it.**
Removing or deactivating an account puts it on hold and gives it a new life (`pushHold`, `pushLife`) in the same write. Every way back (invite, reactivate) calls `closeBeforeReturn` (`services/account-return.service.ts`) before it records anything; if the connectors service does not confirm, the answer is 503 and the account stays off. The stores refuse a return whose life was not closed. A new way to write a user must be added to `tests/libs/repositories/user/user-writers.test.ts`, which fails on one it does not know.

**Only a member is deleted, judged at the moment of the write.**
`deleteUser` refuses a non-member (`not_member`) and then calls `markDeleted(..., { onlyMember: true })`, so a user promoted after the check is not removed. The `ACCOUNT_DELETED` activity is recorded in the transaction of the removal, so a removed account always has it; without transactions (a standalone MongoDB) it is recorded first, and when it cannot be written the delete answers `503` and removes nobody. A removal that fails there after the entry has ended the person's sessions and voided an open invite or password link: sign in again, or send the link again. An invite that restores a removed account first takes it out of its groups, revokes its access and clears its password again (`endEarlierAccess`), for a delete that stopped before those steps. When that fails for one person, only they stay removed: the others come back as usual. `notRestored` names those who did not. All of this comes after `mayRestore`: a member's invite leaves removed people out before anything of theirs ends. A password saved while an invite or a delete runs, after another invite restored the person, stays: `clearPassword` takes the hash that was read before and clears no other. People removed before `deletedAt` was kept have none: `holdRemoved` and `setPurgeState` take null for them. The project memberships such a delete left stay on purpose: each is on the project's own list, where its owner sees it, and the access to its files follows that list. A failed create takes its account back the same way, and keeps it (an audit `partial`, reason `kept_after_failure`) when removing it could leave the org without an admin.

**The chats go with the account, in one transaction.**
Where a delete erases for the org, `deleteUser` and the service accounts' `remove` first check that somebody can take the shared chats (`assertHandOverPossible`, writing nothing), and then remove the account through `handOverUser`: it calls `markDeleted` with its transaction, then erases the private chats and hands over the shared ones to an admin it holds until the commit. A delete that stops before that commit, or finds the person made an admin meanwhile, leaves the account and every chat as they were and can be repeated. After it the account stays removed: each clean-up step (`runRemovalSteps`) can run again, and when one failed the `503` asks for another delete, which runs them all. Pinned by the "a removed account's chats" cases of `tests/modules/agent-harness/support/org-deletion-data-contract.ts` and by `users.controller.test.ts`.

**A new account never becomes a removed one.**
A removed account keeps its address, so an invite restores that same account; `checkInviteStatus` reports it to an administrator as `removed`, or `erasing` once its erasure started, and answers a member as for a new address. A sample account created again at a removed one's address is a new person: `releaseRemovedSampleAddress` (`services/demo-accounts.service.ts`) moves the removed row to an address that receives no mail and tells the graph, and the row stays for its purge. Do not delete the row: the purge finds the person's data through it. Pinned by the `releaseRemovedAddress` case of `tests/stores/contract/identity.contract.ts` and `demo-accounts.service.test.ts`.

**An invitation asks for email, then for an embedding model, before anything is created or sent.**
`POST /bulk/invite`, `POST /bulk/invite/upload` and `POST /:id/resend-invite` run `smtpConfigCheck` and then `embeddingGate` (`requireEmbeddingModel`), ahead of the account check and the invite-mail limit. The first two run them ahead of the validation; resend checks the id's shape first. `POST /` creates an account directly and takes neither check. A member cannot set an embedding model up, so a member invited without one meets a card they cannot act on. The Users page asks `GET /invite-readiness` when Invite is pressed and before a bulk resend, so the setup card opens before the panel does; a link straight to `?panel=invite` skips that question, so the routes are what enforce it. The gate looks its store up when a request arrives, so a router can be built without one, and a setting that cannot be read lets the request go on. A route that sends an invitation takes both checks.

**A removed person's personal access tokens stop working but stay in the administrator's list.**
`revokeUserAccess` stores `OWNER_REMOVED` as the reason, and `listAccessForClientPage` returns those tokens as revoked until they expire, an administrator revokes them or the purge erases the person. Tokens a deactivation revoked (`OWNER_DEACTIVATED`) are relabelled at the removal; one revoked before it for any other reason, or with none recorded, keeps that and stays unlisted. The token list of an OAuth app shows live tokens only. Pinned by `tests/stores/contract/oauth-token.contract.ts`.

**A profile write never lands on a removed account.**
`updateProfile` in the user repository matches only a live account at the write, and returns `null` when it was removed after the read. Callers treat `null` as "User not found". Pinned by the identity contract test "updateProfile writes fields; null for a removed or other-organisation account".

**One audit line per change, written right after the write, with ids only.**
Use the helpers in `utils/user-audit.ts`. A success is `auditUserChange(event, userId, reason?)`; group and team membership lines are `auditMemberships` and `auditTeamMembers`, one per user and group or team. A refusal is tagged where it is thrown with `userRefusal(error, reason)`, and the handler that ends the request calls `auditUserRefusal(event, error, ...)` once; it writes a line only when the reason is in that event's `USER_AUDIT_REASONS` list. The tag is never in the answer. `audit()` (`libs/services/audit.ts`) prints a target that is not an id as `reason=invalid_id`, so never pass an email or a name. Pinned by `tests/modules/user_management/user-audit.http.test.ts`, `org-team-sa-audit.http.test.ts` and `utils/user-audit.test.ts`.

**A starting password on `POST /users` is judged, hashed and stored in one place.**
`prepareStartingPassword` (`services/starting-password.service.ts`) applies the demo-address rule and the complexity check and hashes the password; the create then saves the account, then `saveStartingCredential` stores the credential, and the account is taken back if that fails. `createWithPassword` answers `'created'` or `'existing'`: a password the account already has is never replaced, a credential row with no password (a sign-in code anyone can request for the address, possibly between the save and this write) takes the starting password rather than failing the create, and a rollback discards only a credential this request wrote, after the account itself is gone. A create route that spreads `req.body` into `users.create` without them answers 201 for an account that cannot sign in. The route's schema must list `password` and `role`: validation replaces the body with the parsed one. Org sign-up, invites, JIT provisioning and service accounts keep their own credential paths (an org admin's password is not a demo starting password). Pinned by `tests/modules/user_management/services/starting-password.service.test.ts` and `tests/modules/user_management/routes/users.create-starting-password.http.test.ts`.

**Messages to the client never name the email.**
Refusals say "A user with this email already exists", not the address. A 4xx message reaches the reader as written, so the same goes for any new one.

**Team changes are audited from the team service's answer only.**
`teams.controller.ts` writes `team.*` success lines after the service answered 200, and `teamRefusal` tags a 403, 404 or 409 as `not_owner`, `not_found` or `name_taken` (`protected_team` for deleting the All team). Node saves nothing about a team itself. Pinned by the "teams" block of `org-team-sa-audit.http.test.ts`.

## Decisions

- **The admin cap is enforced in the write, not before it** (#6251, #6269). A check-then-write let two creates or two bulk invites pass the limit together. Rejected: a pre-check alone.
- **Standalone MongoDB uses a per-org lease instead of a transaction** (#6284). There are no multi-document transactions without a replica set, so admin-role changes take turns. Rejected: compensating writes without a lease, which could leave an org with no admin.
- **Delete removes only a live member, in the write** (#6297); **a failed create takes back its account only when the org keeps an admin** (#6355). A promotion that raced the delete or the create's undo could otherwise remove the admin another change counted on.
- **A profile write is conditional on the account being live** (#6354), so an edit read before a delete does not bring fields back onto it.
- **A restore grants nothing** (#6364). An invite used to bring a removed admin back as an admin without passing the cap.
- **A team edit the team service refuses or fails changes nothing** (#6207, in the Python team service). That is what lets Node audit only what the service accepted.

## Changing this code

### Adding a write that changes a role
- Route it through the matching helper in `services/user-admin.service.ts`, passing `this.config.rsAvailable === 'true'`.
- If no helper fits, add one there with both paths (transaction and lease), not in the controller.
- Write `user.role.change` with `promote`, `demote` or `new_admin` after the write.
- End the user's sessions as `updateUser` does: record `ROLE_CHANGED` for the account whose role changed, then `emitForceLogout(id, 'role_changed')`. Not for the person's accounts in other organizations: a session carries the role of its own organization, and an admin of one must not sign people out of another. Without it, issued tokens keep the old role. It is best effort: `updateUser` logs a failed `recordMany` and sends no `force_logout`, and `activityEndsSession` spares a token issued up to a second before the activity (`SESSION_INVALIDATE_TOKEN_DELAY_MS`).
- Add a race to `tests/stores/mongo-transactions.itest.ts` and `pg-identity-checks.itest.ts`.

### Adding an audit event or reason
- Add the reason to `UserAuditReason` and to the event's list in `USER_AUDIT_REASONS`.
- Add the row to the table in docs/logging.md, in the same PR.
- Add an HTTP test in `user-audit.http.test.ts` or `org-team-sa-audit.http.test.ts`.

### Adding a user store method
- Implement it in `libs/repositories/user/mongo.ts` and `pg.ts` and cover it in `tests/stores/contract/identity.contract.ts` (root AGENTS.md, "A document change covers both document stores").

### Removing a route
- Remove its audit rows from docs/logging.md and its OpenAPI entry.

## Tests

From `backend/nodejs/apps`:

```bash
npm test
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'user-admin.service'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'user and group audit lines'
npx cross-env TS_NODE_PROJECT=tsconfig.test.json mocha --grep 'org, team and service-account audit lines'
```

- `tests/libs/repositories/user/mongo-admin-lease.test.ts`: the lease itself.
- Real stores (need running databases; CI runs them in `.github/workflows/storage-backends.yml` and `pg-stores.yml`): `tests/stores/mongo-transactions.itest.ts` runs once with `MONGO_IT_URI` pointing at a replica set and `REPLICA_SET_AVAILABLE=true`, and once at a standalone MongoDB with `REPLICA_SET_AVAILABLE=false`; `npm run test:pg-stores` covers PostgreSQL.

## Keeping this file true

When a rule, decision, helper, file or checklist here changes, update this file in the same PR. Cite files and symbols, not line numbers.
