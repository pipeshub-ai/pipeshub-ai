# SMB on the simulator (`smb_sim`)

The SMB connector against the connectors-simulator's `smb` source: a generated Windows-style file server (shares,
NTFS and share ACLs, nested groups, deny entries, disabled and guest accounts) served by a real Samba. The
simulator's oracle names the records a complete sync must hold.

The connector is app-level: it does not read ACLs. A team connector's records are open to everyone in the
organisation; a personal connector's to its creator. The access cases assert exactly that.

## Running

```
docker compose -f docker-compose.integration.neo4j.yml -f docker-compose.integration.smb-sim.yml up -d
pytest -m smb_sim          # settings: connectors/smb_sim.env
```

The two images are built from a connectors-simulator checkout: the repository root (`SMB_SIM_IMAGE`) and
`src/connsim/sources/smb/samba` (`SMB_SAMBA_IMAGE`). No secrets and no dataset.

## Cases

| Test | Guards |
| --- | --- |
| `sync_001_first_sync_matches_oracle` | One record per item the account sees, with the right kind and parent; system files, hidden-system files, Office lock files and folders the account cannot list stay out; unicode and long names, a 120-file folder, a deep chain, hard and symbolic links, a link loop |
| `sync_002_other_share_kinds` | Home folders, a case-sensitive share with access-based enumeration, a `$` share, a DFS root |
| `sync_003_download_returns_the_files_bytes` | Content by symlink, hard link, a 2 MB file and awkward names |
| `inc_001_one_sync_applies_every_kind_of_change` | Create, edit, rename, move, delete, folder create and delete, ACL changes, hidden-system: one sync; renamed and moved items keep their records; deleted ones stop opening |
| `inc_002_restore_brings_items_back` | The share returns to its earlier state: deleted items return, nothing else is recreated |
| `full_001_full_sync_keeps_ids_and_catches_up` | Full sync keeps record ids, picks up changes no sync saw, drops deleted items |
| `acc_001_team_records_open_to_the_whole_org` | 15 simulator people (0 to 300+ items readable on the server) and the admin open every record |
| `acc_002_source_acl_changes_change_nobody` | Grants, revokes and broken inheritance change no one's access; items the account loses close |
| `acc_003_a_user_added_after_the_sync_opens_everything` | A later joiner needs no resync |
| `acc_004_personal_connector_cannot_reach_a_private_server` | A personal connector refuses a private address |
| `fail_001_an_account_turned_away_removes_nothing` | Disabled, locked, expired and must-change-password accounts: not a success, nothing removed |
| `fail_002_share_acl_that_keeps_the_account_out` | A share ACL that refuses the account: not a success, no records |
| `flt_001_folder_filter` | Include, widen, narrow, exclude with a backslash, wildcard, cleared |
| `flt_002_extension_filter` | In and Not in, changed step by step |
| `flt_003_date_filters` | Modified after, before, between; created after |
| `idx_001_manual_indexing_then_on_demand` | Nothing is indexed until asked, then only that file |
| `idx_002_files_on_slower_storage_are_not_read_unasked` | Offline files stay unindexed with automatic indexing |
| `idx_003_manual_indexing_switched_on_later` | Items that arrive after the switch are not indexed |

## Not here

- Search and vectors after changes: `smb_scenario_matrix_test.py` (`smb`).
- A server that stops, a missing share, a wrong password: `smb_failures_test.py` (`smb`).
- 429s, 5xx and token expiry: SMB has none, and the simulator injects no faults into Samba.
- Renamed users and duplicate e-mails: the connector reads no source users.
- A personal connector's creator-only access: it needs a server on a public address.
