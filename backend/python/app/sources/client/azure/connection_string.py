import base64
from urllib.parse import urlsplit

from app.sources.client.http.address_guard import url_save_problem

INVALID_ACCOUNT_KEY = (
    "The AccountKey in the connection string is not a valid storage account key. Copy the connection "
    "string again from the storage account's Access keys page in the Azure portal."
)

# A key or SAS that is well formed but that Azure does not accept, told apart from one that is malformed.
CREDENTIALS_REFUSED = (
    "Azure refused the credentials: they are wrong, have expired or were revoked. For a connection "
    "string, copy it again from the storage account's Access keys (or Shared access signature) page "
    "in the Azure portal; for Entra ID, check the app registration's tenant, client ID and secret."
)

# Covers both sign-in methods: a connection string names the host through AccountName and
# EndpointSuffix, Entra ID through the Blob Endpoint URL.
ACCOUNT_NOT_FOUND = (
    "The storage account's host name does not exist. Check the AccountName and EndpointSuffix "
    "in the connection string, or the Blob Endpoint for Entra ID."
)


def account_key_problem(connection_string: str, client_cls: type) -> str | None:
    """INVALID_ACCOUNT_KEY when the SDK would sign requests with a key it cannot decode, else None.

    The SDK accepts any AccountKey and only fails on the first request, with base64's
    "Incorrect padding". Parsing with ``client_cls`` keeps its rules: keys are case-insensitive,
    and an AccountKey without an AccountName is not used (a SAS beside it is used instead).
    """
    try:
        credential = client_cls.from_connection_string(connection_string).credential
    except ValueError:
        # A malformed connection string fails where the client is built, with the SDK's own message.
        return None
    key = getattr(credential, "account_key", None)
    if key is None:
        return None
    try:
        # Not validate=True: the SDK decodes leniently, so a key it can sign with must pass here.
        return None if base64.b64decode(key) else INVALID_ACCOUNT_KEY
    except ValueError:
        # binascii.Error for bad base64, a plain ValueError for a non-ASCII key.
        return INVALID_ACCOUNT_KEY


def endpoint_problem(connection_string: str, client_cls: type, *, public_only: bool) -> str | None:
    """Why an endpoint the SDK would call (``client_cls``'s parse of the connection string) may
    not be saved for this scope, else None. See ``url_save_problem``. The secondary endpoint
    (``BlobSecondaryEndpoint``, RA-GRS reads) is held to the same rule as the primary."""
    try:
        client = client_cls.from_connection_string(connection_string)
    except ValueError:
        return None  # malformed: the client build reports it
    # The SDK keeps a secondary given in the string as a whole URL, a derived one as a host name.
    secondary = client.secondary_hostname or ""
    if secondary and "://" not in secondary:
        secondary = f"{urlsplit(client.url).scheme}://{secondary}"
    return url_save_problem(client.url, public_only=public_only) or (
        url_save_problem(secondary, public_only=public_only) if secondary else None
    )
