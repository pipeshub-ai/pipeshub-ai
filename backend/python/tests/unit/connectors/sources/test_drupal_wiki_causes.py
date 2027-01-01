"""What the log of a Drupal Wiki sync says to do about each problem (``drupal_wiki.causes``)."""

from types import SimpleNamespace

import pytest

from app.connectors.sources.drupal_wiki import causes
from app.connectors.sources.drupal_wiki.causes import Problems, explained, whole_reason
from app.sources.client.drupal_wiki.drupal_wiki import check_wiki_address
from app.utils.url_fetcher import HostCheckError


# The texts are the connector's own, as a running instance wrote them.
@pytest.mark.parametrize(("cause", "advice"), [
    # Ours
    ("could not read page 12 in space 3: KeyError: 'neo4j'", "Send this log to PipesHub"),
    ("could not sync spaces: MemoryError", "more memory"),
    ("could not sync the pages of the space 3: ClientError: {message: No space left on device}", "Make room on the disk"),
    ("Could not read the list of people from Drupal Wiki. Group membership was left as it is, so nobody loses access, but "
     "changes in the wiki do not arrive either.", "See the problem named before this one"),
    ("Drupal Wiki has not given one list of attachments for 15 min, so this sync reads the other pages without asking "
     "for theirs. The next sync asks for them again", "See the problems with the attachments of single pages"),
    # Before a sync: the settings, the address, the token
    ("ValueError: Failed to get Drupal Wiki connector configuration for instance c-1; caused by SecretUnavailable: 503: {'code': "
     "'CONFIG_UNREADABLE'}", "Put the old SECRET_KEY back"),
    ("ValueError: Failed to get Drupal Wiki connector configuration for instance c-1", "save the wiki's address and token"),
    ("ValueError: Personal access token is required for Drupal Wiki API_TOKEN auth", "save the wiki's address and token"),
    ("Could not reach Drupal Wiki: AddressNotAllowedError: The address 127.0.0.1 isn't allowed: it must not point to this server "
     "(loopback), a link-local or a cloud metadata address.", "Enter the wiki's real address"),
    ("Could not reach Drupal Wiki: AddressNotAllowedError: The address wiki isn't allowed: it must be a public address this server "
     "can reach (PIPESHUB_BLOCK_PRIVATE_ADDRESSES is on).", "Set PIPESHUB_BLOCK_PRIVATE_ADDRESSES to false"),
    ("Could not reach Drupal Wiki: AddressNotAllowedError: The address localhost isn't allowed: it must be a public address this "
     "server can reach (PIPESHUB_BLOCK_PRIVATE_ADDRESSES is on).", "Enter the wiki's real address"),
    ("Drupal Wiki rejected the personal access token and answered 400 The plain HTTP request was sent to HTTPS port (HTTP 400). "
     "It may have been revoked or its user blocked", "Write https://"),
    ("Drupal Wiki failed the connection test: Not Found (HTTP 404)", "Use the address of the wiki's start page"),
    ("Drupal Wiki does not let this token read the list of people: Forbidden (HTTP 403)", "Check that the whole token is in"),
    ("Drupal Wiki rejected the personal access token and answered HTTP Status 400 (HTTP 400)", "Create a new token"),
    ("DrupalWikiAuthError: Drupal Wiki rejected the personal access token while reading the attachments of page 5804: Access "
     "denied (HTTP 403), and it cannot list spaces either", "Create a new token"),
    # PipesHub's own stores
    ("could not sync the pages of the space 3: ClientError: {neo4j_code: Neo.ClientError.Transaction."
     "TransactionTimedOutClientConfiguration} {message: The transaction has been terminated", "PipesHub's own database"),
    ("could not read page 423 in space 2: ConnectionAcquisitionTimeoutError: failed to obtain a connection from the pool "
     "within 30.0s (timeout)", "PipesHub's own database"),
    ("could not read page 6138 in space 35: ServiceUnavailable: Couldn't connect to 127.0.0.1:19787", "PipesHub's own database"),
    ("could not sync the pages of the space 3: ConnectionError: Error 111 connecting to redis-1:6379", "PipesHub's Redis"),
    ("could not sync the pages of the space 3: TimeoutError: Timeout reading from 127.0.0.1:18479", "PipesHub's Redis"),
    ("could not sync the pages of the space 3: OutOfMemoryError: OOM command not allowed when used memory > 'maxmemory'.",
     "PipesHub's Redis"),
    ("Could not remove from PipesHub the Drupal Wiki space 7, which the wiki no longer lists", "the next sync tries again"),
    # What this wiki does, or its user may see
    ("Kept the stored access of the shared Drupal Wiki page 7: an open space it may be shared into could not be listed", "Nothing."),
    ("Drupal Wiki refused to list the members of the protected spaces 'HR', 'Sales', so their pages are synced but nobody can see "
     "them in PipesHub until it lists them.", "allow the GraphQL query RoleMemberManagerData"),
    ("Could not read the page structure of 'HR', so their pages keep the structure they already have and new "
     "pages are placed at the top of their space.", "no page is missing because of it"),
    ("Drupal Wiki does not list 1 space(s) of the Spaces filter to this token, so they are not synced: 99", "Make the token's user"),
    ("Drupal Wiki counts 40 page(s) in the space 30 'X' but lists only 12, so up to 28 may be missing in PipesHub",
     "Let the token's user read the others too"),
    ("Drupal Wiki answered the pages of space 28 with the same rows again instead of the next ones", "sends the same part again"),
    ("Drupal Wiki lists the same 2000 attachments of page 5820 again and again, so the rest of them could not be read",
     "sends the same part again"),
    ("Drupal Wiki answered page 5 without its home space", "not what their API describes"),
    ("could not read page 5820 in space 30: TimeoutError: not done after 900 s", "Look at this page in the wiki"),
    # What the wiki answers. Its own words are no exception of ours.
    ("Drupal Wiki failed at reading the pages of space 30: TypeError: x is null (HTTP 500)", "the wiki's own log"),
    ("Drupal Wiki failed at reading the pages of space 30: Service Unavailable (HTTP 503)", "was not available"),
    ("Drupal Wiki refused reading the attachments of page 5818: Forbidden (HTTP 403). The token still reads the wiki, so only "
     "this was skipped", "Let the token's user read this"),
    ("Drupal Wiki failed at reading the attachments of page 5819: Not Found (HTTP 404)", "unless it should be there"),
    ("Drupal Wiki failed at reading the attachments of page 5822: Too Many Requests (HTTP 429)", "higher limit"),
    ("Drupal Wiki failed at reading the pages of space 30: Page size must not be greater than 50 (HTTP 400)",
     "Send this log to PipesHub"),
    ("ProxyError: 407 Proxy Authentication Required", "HTTP_PROXY"),
    # A failure, not a refusal: it says why itself.
    ("Could not read the page structure of the Drupal Wiki space 'HR', so its pages keep the structure they already have: "
     "SpaceContentStructure failed: Bad Gateway (HTTP 502)", "was not available"),
    ("could not sync spaces: TooManyRedirects: Exceeded maximum allowed redirects.", "Something else answers there"),
    # No answer
    ("ConnectError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate", "SSL_CERT_FILE"),
    ("ConnectError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate has expired (_ssl.c:1011)", "Renew"),
    ("ConnectError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate is not yet valid (_ssl.c:1011)", "clock"),
    ("ConnectError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: Hostname mismatch, certificate is not valid for "
     "'wiki'. (_ssl.c:1011)", "for another name"),
    ("ConnectError: [SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:1011)", "Nothing speaks https there"),
    ("ConnectError: [SSL: TLSV1_ALERT_PROTOCOL_VERSION] tlsv1 alert protocol version (_ssl.c:1011)", "TLS versions"),
    ("ConnectError: [Errno -2] Name or service not known", "DNS"),
    ("ConnectError: Could not resolve hostname 'wiki.example.com': [Errno -3] Try again", "DNS"),
    ('HostCheckError: Could not find a server named "wiki.example.com". Check the host name.', "DNS"),
    ('HostCheckError: Looking up "wiki.example.com" timed out. Check the host name.', "DNS"),
    ("Drupal Wiki took 20 s for each answer on average, so this sync took long", "Check the load of the wiki"),
    ("could not sync spaces: ConnectTimeout", "Check that the wiki runs"),
    ("could not sync the pages of the space 21: RemoteProtocolError: Server disconnected without sending a response.",
     "Check that the wiki runs"),
    ("Drupal Wiki did not answer reading the attachments of page 5820: ReadTimeout", "If only this one request hangs"),
    ("could not sync the pages of the space 28: ReadTimeout: no complete answer within 600 s", "If only this one request hangs"),
])
def test_each_problem_comes_with_what_to_do(cause: str, advice: str) -> None:
    said, _, todo = explained(cause).partition(". What to do: ")
    assert cause.startswith(said) and advice in todo


@pytest.mark.asyncio
@pytest.mark.parametrize(("address", "advice"), [
    # Refused with the switch off too
    ("http://localhost", "Enter the wiki's real address"),
    ("http://LOCALHOST.:8080", "Enter the wiki's real address"),
    ("http://wiki.localhost", "Enter the wiki's real address"),
    ("http://127.0.0.1:8080", "Enter the wiki's real address"),
    ("http://127.1", "Enter the wiki's real address"),
    ("http://[::1]:8080", "Enter the wiki's real address"),
    # Allowed with the switch off
    ("http://10.0.0.5", "Set PIPESHUB_BLOCK_PRIVATE_ADDRESSES to false"),
    ("http://10.127.0.1", "Set PIPESHUB_BLOCK_PRIVATE_ADDRESSES to false"),
    ("http://wiki.local", "Set PIPESHUB_BLOCK_PRIVATE_ADDRESSES to false"),
])
async def test_the_switch_is_only_advised_where_it_helps(monkeypatch: pytest.MonkeyPatch, address: str, advice: str) -> None:
    monkeypatch.setenv("PIPESHUB_BLOCK_PRIVATE_ADDRESSES", "true")
    with pytest.raises(HostCheckError) as refused:
        await check_wiki_address(address)
    assert advice in explained(whole_reason(refused.value)).partition(". What to do: ")[2]


@pytest.mark.parametrize(("answer", "advice"), [
    ("broken JSON, 4096 characters (HTTP 200)", "Check the size and time limits of the proxy"),
    ("Sign in (HTTP 200)", "Something else answers there"),
])
def test_the_advice_replaces_the_one_a_text_brings_along(answer: str, advice: str) -> None:
    said = f"Drupal Wiki sent something other than data while reading the pages of space 20 ({answer})"
    text = f"{said}. Check that the wiki address points at the wiki itself and not at a login or proxy page."
    before, _, todo = explained(text).partition(". What to do: ")
    assert before == said and advice in todo


def test_a_reason_holds_everything_that_caused_it() -> None:
    error, first = ValueError("no settings"), ConnectionError("Error 111")
    error.__cause__ = first
    assert whole_reason(error) == "ValueError: no settings; caused by ConnectionError: Error 111"
    first.__cause__ = error  # a ring ends too
    assert whole_reason(error).count("caused by") == 4


def test_a_reason_says_the_same_only_once() -> None:
    error, same, silent = RuntimeError("Could not find it"), ValueError("Could not find it"), TimeoutError()
    error.__cause__, same.__cause__ = same, silent
    assert whole_reason(error) == "RuntimeError: Could not find it; caused by TimeoutError"


def test_nothing_is_advised_where_nothing_is_known() -> None:
    assert explained("ValueError: 'x'.") == "ValueError: 'x'"


def test_a_problem_that_hits_many_pages_is_one_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    times = iter(f"18:{minute // 60:02}:{minute % 60:02}" for minute in range(300))
    monkeypatch.setattr(causes, "time", SimpleNamespace(strftime=lambda _: next(times)))
    problems = Problems()

    assert problems.add("Drupal Wiki failed at reading the attachments of page 7: Fault (HTTP 503)")
    assert problems.add("Could not read who has access to the Drupal Wiki space 'HR': gone")
    assert not problems.add("Could not read who has access to the Drupal Wiki space 'Sales': gone")
    first, *others = [problems.add(f"Drupal Wiki failed at reading the attachments of page {page}: Fault (HTTP 500)") for page in range(230)]
    assert first and not any(others)

    most, two, one = problems.lines()
    assert most.startswith("that came 230 times from 18:00:03 to 18:03:52, the first was: Drupal Wiki failed at reading the "
                           "attachments of page 0: Fault")
    assert two == ("that came 2 times from 18:00:01 to 18:00:02, the first was: Could not read who has access to the Drupal Wiki "
                   "space 'HR': gone")
    assert one.startswith("at 18:00:00: Drupal Wiki failed at reading the attachments of page 7: Fault (HTTP 503). What to do: ")
