# Zoom connector against the Zoom simulator: integration tests

The `zoom_sim` suite (`zoom_sim_*_test.py`, marker `zoom_sim`) runs the real PipesHub stack against the
connectors-simulator's Zoom simulator (`connsim serve zoom`), so it can create the cases a shared Zoom account cannot:
deactivated and invited users, alternative hosts and invitees of recurring series, webinars, a series deleted after
it was held, recordings in the trash, transcripts in every state, UUIDs that need double encoding, pages of one
record, Zoom's per-second rate limits, faults on single endpoints, and revoked tokens.

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes. Then:

```bash
cd deployment/docker-compose
integration/zoom-sim/make-certs.sh "$PWD/../../.zoom-sim-tls" && export ZOOM_SIM_TLS_DIR="$PWD/../../.zoom-sim-tls"
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.zoom-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/zoom_sim.env; set +a
pytest -m zoom_sim -v
```

The `zoom-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at the commit `CONNSIM_ZOOM_REF` names in `.github/workflows/integration-tests.yml`). The connector calls
Zoom's fixed hosts (`api.zoom.us`, `zoom.us`) over HTTPS, so the override puts a TLS front under those names and
the PipesHub container trusts the run's CA through `SSL_CERT_FILE`, as the SharePoint override does: the CAs are merged
when several fronts share a stack, and in CI the suite runs on shard `connectors-1`. The tests drive the simulator's control API and its OAuth
consent page on `127.0.0.1:8132`, and sign each connector in through PipesHub's own authorize URL and callback.

## How a test decides

`sim_world.py`: each test loads an account (`sim_instances.py`), creates a connector signed in to it, syncs, changes
the account, syncs again, and then every probed person (a PipesHub account with a Zoom user's email, and the admin,
who is linked to the account the connector signs in as) opens every record of the connector. That must match the
simulator's oracle (`/_sim/zoom/expected`): a meeting is in scope when Zoom's report lists it (two or more unique
participants), its host is active and it is no older than the connector's 180 days; its host owns it and its
alternative hosts, participants with an address and invitees read it. PipesHub opens a team connector's records only
to people linked to it (the connector's active Zoom users), so deactivated, invited and external people read nothing
though meetings name them. LEAK, DENIED, MISSING, STALE, ORPHAN, DUPLICATE, UNSETTLED and any request the simulator
does not model fail a test.

## Cases

| ID | Test | Guards |
| --- | --- | --- |
| ZM-A1 | `zoom_sim_access_test::test_first_sync_matches_zoom_for_every_person` | 16 people open exactly what Zoom names them on: the admin (as the sync account), a Zoom admin, hosts, alternative hosts, invitees, participants, a webinar's attendees, people with nothing |
| ZM-A2 | same | out of scope: a meeting the host was alone in, an inactive host's, one 200 days old, a deleted series' alternative host and invitee |
| ZM-A3 | same | deactivated, pending and external people open nothing (no link to the connector) |
| ZM-S1 | `zoom_sim_sync_test::test_incremental_sync_adds_new_meetings_and_a_reactivated_host` | incremental: a meeting ended today, a new user's meeting, a host made active again |
| ZM-S2 | `zoom_sim_sync_test::test_incremental_sync_follows_changed_series_settings` | strict xfail: series settings changed after a sync do not reach meetings already synced until a full sync |
| ZM-S3 | `zoom_sim_sync_test::test_incremental_sync_keeps_a_deactivated_hosts_meetings_and_ignores_roles` | a deactivated host's meetings stay until a full sync; role changes change nothing |
| ZM-F1 | `zoom_sim_sync_test::test_full_sync_follows_changed_and_deleted_series` | full sync: grants follow changed and deleted series, record ids stay |
| ZM-F2 | `zoom_sim_sync_test::test_full_sync_picks_up_an_unseen_meeting_and_drops_a_deactivated_hosts` | full sync: a meeting the incremental range missed is picked up; a deactivated host's meetings lose every grant (kept, opened by nobody) |
| ZM-C1, C2 | `zoom_sim_content_test::test_records_stream_their_transcript_and_participants` | streamed transcript and participants; double-encoded UUID; deleted transcript; a transcript ready after the sync |
| ZM-C3 | `zoom_sim_content_test::test_each_record_links_its_own_recording` | strict xfail: a recurring series' meetings link the latest meeting's recording |
| ZM-C4 | `zoom_sim_content_test::test_a_trashed_recording_loses_its_link_at_the_next_full_sync` | trash and recover a recording |
| ZM-I1 | `zoom_sim_indexing_test::test_manual_indexing_leaves_meetings_unindexed_until_asked` | manual indexing, then indexing on demand |
| ZM-I2 | `zoom_sim_indexing_test::test_meetings_filter_off_syncs_without_indexing` | "Index Meeting Transcripts" off |
| ZM-I3 | `zoom_sim_indexing_test::test_meetings_filter_on_indexes` | "Index Meeting Transcripts" on |
| ZM-E1 | `zoom_sim_edge_test::test_pages_of_one_record` | `next_page_token` paging of users, reports and participants |
| ZM-E2 | `zoom_sim_edge_test::test_last_page_without_a_token` | a last page without the token key |
| ZM-E3 | `zoom_sim_edge_test::test_per_second_rate_limit` | Zoom's per-second limits (429, Retry-After) |
| ZM-E4 | `zoom_sim_edge_test::test_a_429_on_a_report_and_a_500_on_the_user_list` | the sync after a 429 and a 500 reads everything |
| ZM-E5 | `zoom_sim_edge_test::test_a_failed_participants_report_is_read_again` | strict xfail: a failed participants report is not read again before a full sync |
| ZM-E6 | `zoom_sim_edge_test::test_failed_meeting_details_are_read_again` | strict xfail: failed meeting details are not read again before a full sync |
| ZM-E7 | `zoom_sim_edge_test::test_alternative_hosts_listed_by_id` | strict xfail: alternative hosts listed by id get no access |
| ZM-E8 | `zoom_sim_edge_test::test_a_revoked_access_token_is_renewed` | a revoked access token is renewed with the refresh token |

## Not covered here

- Sync filters, date filters among them: the connector offers none. It reads a fixed window, the last 180 days
  (ZM-A2 checks its edge).
- Chat files and recording files as records: the connector makes one record per meeting and keeps only the
  recording's share link (ZM-C3, ZM-C4); it does not read chat files.
- Renamed meetings and moved items: a held meeting's topic and host do not change in Zoom's report.
- Notifications and the connection test: the simulator harness (`harness/zoom/`) covers them.
