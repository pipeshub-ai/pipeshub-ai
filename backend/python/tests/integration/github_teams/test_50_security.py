"""Token handling, SSRF through URLs in content, unbounded downloads, headers, logs.

Every test runs on Neo4j and ArangoDB (NEO4J_IT_URI / ARANGO_IT_URL) against the simulated
GitHub in ``sim/``; see README.md.
"""

import logging

import pytest
from fastapi import HTTPException

from tests.integration.github_teams.sim.model import (
    STORAGE_HOSTS,
    Review,
    ReviewComment,
    next_id,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def test_images_and_attachments_are_fetched_and_the_token_stays_on_the_api(world, org) -> None:
    """github.com/user-attachments refuses API tokens (404, live-verified) and redirects
    an anonymous request to signed storage. The token must not be sent to either host,
    and the content must arrive."""
    gh, repo = world.gh, org["repo"]
    repo.visibility = "public"
    image = gh.upload(repo, "shot.png", b"\x89PNG\r\n\x1a\n" + b"0" * 100, image=True)
    doc = gh.upload(repo, "notes.txt", b"meeting notes")
    gh.add_issue(repo, "Screenshot", body=f"Look: ![shot]({image}) and [notes.txt]({doc})")
    await world.sync()
    text = await world.stream_text(f"{repo.id}/issues/1")
    assert "data:image/png;base64" in text
    key = next(k for k in (await world.by_type("FILE")) if k.startswith("https://"))
    assert await world.stream(key) == b"meeting notes"
    assert not [c for c in gh.calls if c.host != "api.github.com" and c.authorization]
    assert not world.index_failures, world.index_failures



@pytest.mark.behaviour(attachment_token_accepted=True)
async def test_a_private_repository_s_files_are_fetched_with_the_token(world, org) -> None:
    """github.com/user-attachments answers an anonymous request for a private repository with 404. Only then is the
    token sent, to github.com and nowhere else, and only for a file: GitHub never says which repository an image
    belongs to, so an image keeps its alt text alone."""
    gh, repo = world.gh, org["repo"]
    image = gh.upload(repo, "shot.png", PNG, image=True)
    doc = gh.upload(repo, "notes.txt", b"meeting notes")
    gh.add_issue(repo, "Screenshot", body=f"Look: ![the login page]({image}) and [notes.txt]({doc})")
    await world.sync()
    text = await world.stream_text(f"{repo.id}/issues/1")
    assert "the login page" in text and "base64" not in text
    key = next(k for k in (await world.by_type("FILE")) if k.startswith("https://"))
    assert await world.stream(key) == b"meeting notes"
    asked = {part: [c.authorization for c in gh.calls if c.host == "github.com" and part in c.path] for part in ("/files/", "/assets/")}
    assert asked["/files/"] == [False, True] * (len(asked["/files/"]) // 2)
    assert asked["/assets/"] and not any(asked["/assets/"])
    assert not [c for c in gh.calls if c.host not in ("api.github.com", "github.com") and c.authorization]
    assert not world.index_failures, world.index_failures


@pytest.mark.behaviour(attachment_token_accepted=True)
async def test_an_upload_of_another_private_repository_is_not_read_for_this_one(world, org) -> None:
    """The connected account reads both repositories. Whoever links the other one's uploads here gives this
    repository's readers a link GitHub answers with 404 for them; PipesHub must not give them the content, wherever
    the link stands: an issue, a comment, a pull request, a review or a comment on a changed line."""
    gh, repo = world.gh, org["repo"]
    papers = gh.add_repo(org["org"], "board-papers")  # private, no collaborators: only the organization's owner reads it
    assert gh.can_read(org["alice"], repo) and not gh.can_read(org["alice"], papers)
    salaries = gh.upload(papers, "salaries.pdf", b"%PDF top secret")
    chart = gh.upload(papers, "chart.png", PNG, image=True)
    clip = gh.upload(papers, "clip.mp4", b"secret film", image=True)  # a video has an image's address
    minutes = gh.upload(papers, "minutes.txt", b"secret minutes")
    own = gh.upload(repo, "own.txt", b"our notes")
    issue = gh.add_issue(repo, "Links", body=f"![pay by team]({chart}) [salaries.pdf]({salaries}) [clip.mp4]({clip}) [own.txt]({own})")
    gh.comment(issue, f"and [minutes.txt]({minutes})")
    pr = gh.add_pull(repo, "Change", body=f"for [salaries.pdf]({salaries})")
    terms, now = gh.upload(papers, "terms.txt", b"secret terms"), gh.clock.now()
    pr.reviews.append(Review(next_id(), f"see [terms.txt]({terms})", org["alice"], "COMMENTED", now))
    pr.review_comments.append(ReviewComment(
        next_id(), f"![the deal]({chart}) and [minutes.txt]({minutes})", org["alice"], "pr.txt", 1, None, now, now))
    await world.sync()

    here, there = f"{repo.id}/issues/{issue.number}", f"{repo.id}/pull/{pr.number}"
    for key in (f"{salaries}#{here}", f"{clip}#{here}", f"{minutes}#{here}", f"{salaries}#{there}", f"{terms}#{there}", f"{minutes}#{there}"):
        assert (await world.live_docs())[key].get("indexingStatus") != "COMPLETED", key
        with pytest.raises(HTTPException) as refused:
            await world.stream(key)
        assert refused.value.status_code == 404 and "uploaded in this repository" in refused.value.detail
    for page, alt in ((here, "pay by team"), (there, "the deal")):
        text = await world.stream_text(page)
        assert alt in text and "base64" not in text
    assert (await world.live_docs())[f"{own}#{here}"]["indexingStatus"] == "COMPLETED"
    assert gh.stored_bytes_read() == len(b"our notes"), "bytes of another repository's upload left GitHub"


@pytest.mark.behaviour(attachment_token_accepted=True, file_address_names_repository=False)
async def test_a_file_whose_repository_github_does_not_name_stays_closed(world, org) -> None:
    """The storage address is not documented. If its shape changes, files go missing; none is shown on a guess."""
    gh, repo = world.gh, org["repo"]
    doc = gh.upload(repo, "notes.txt", b"meeting notes")
    issue = gh.add_issue(repo, "Notes", body=f"[notes.txt]({doc})")
    await world.sync()
    with pytest.raises(HTTPException) as refused:
        await world.stream(f"{doc}#{repo.id}/issues/{issue.number}")
    assert refused.value.status_code == 404
    assert gh.stored_bytes_read() == 0


async def test_links_to_other_hosts_are_never_fetched(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    body = ("![a](https://evil.example/user-attachments/assets/x) "
            "![b](https://github.com.evil.example/user-attachments/assets/x) "
            "[c](http://169.254.169.254/latest/meta-data) "
            "![d](http://github.com/user-attachments/assets/plain-http)")
    gh.add_issue(repo, "Links", body=body)
    await world.sync()
    await world.stream(f"{repo.id}/issues/1")
    assert not [c for c in gh.calls if c.host not in ("api.github.com", "github.com")]
    assert not [c for c in gh.calls if c.host == "github.com" and "plain-http" in c.path]


async def test_huge_embedded_image_is_not_downloaded_whole(world, org) -> None:
    """An issue may embed any upload with image syntax, including a 100 MB video. The
    5 MB image limit must stop the download, not be checked after it."""
    gh, repo = world.gh, org["repo"]
    repo.visibility = "public"
    big = gh.upload(repo, "video.mp4", b"\x00" * (40 * 1024 * 1024), image=True)
    gh.add_issue(repo, "Repro video", body=f"![video]({big})")
    await world.sync()
    await world.stream(f"{repo.id}/issues/1")
    assert any(c.host in STORAGE_HOSTS for c in gh.calls), "the image was never asked for"
    assert gh.stored_bytes_read() <= 6 * 1024 * 1024


async def test_attachment_over_the_limit_is_refused_without_reading_it_all(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    repo.visibility = "public"
    big = gh.upload(repo, "huge.zip", b"\x00" * (30 * 1024 * 1024))
    gh.add_issue(repo, "Dump", body=f"[huge.zip]({big})")
    await world.sync()
    key = next(k for k, d in (await world.by_type("FILE")).items() if d.get("recordName") == "huge.zip")
    record = await world.typed(key)
    with pytest.raises(Exception, match="413|limit"):
        response = await world.connector.stream_record(record)
        async for _ in response.body_iterator:
            pass
    assert gh.stored_bytes_read() <= 26 * 1024 * 1024


async def test_unsafe_title_and_filename_in_headers(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    url = gh.upload(repo, "a.txt", b"hello")
    gh.add_issue(repo, 'Quote " and \r\nX-Injected: 1 ünïcødé', body=f'[evil"\r\nX-Bad: 1.txt]({url})')
    await world.sync()
    record = await world.typed(f"{repo.id}/issues/1")
    response = await world.connector.stream_record(record)
    disposition = response.headers["content-disposition"]
    assert "\r" not in disposition and "\n" not in disposition
    for key in (await world.by_type("FILE")):
        if key.startswith("https://"):
            file_record = await world.typed(key)
            response = await world.connector.stream_record(file_record)
            assert "\n" not in response.headers.get("content-disposition", "")


async def test_token_never_appears_in_logs(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    gh.add_issue(repo, "Issue", body=f"![x]({gh.upload(repo, 'x.png', b'png', image=True)})")
    await world.sync()
    gh.sync_token.revoked = True
    await world.sync(expect_error=True)
    await world.restart()
    assert gh.sync_token.value not in world.logs.text()
    assert all(gh.sync_token.value not in r.getMessage() for r in world.logs.records if r.levelno >= logging.DEBUG)
