"""The registered address families and the family of each connector type.

A connector type with its own address shapes registers a scheme here, from a module
beside the connector. Every other connector type is listed in ``NO_ADDRESS_FAMILY``: its
records' addresses are read as generic addresses. A test keeps the two lists covering
every connector type, so a new connector is placed in one of them on purpose.
"""

from __future__ import annotations

from app.config.constants.arangodb import Connectors
from app.connectors.core.interfaces.connector.addresses import (
    AddressRegistry,
    AddressScheme,
)
from app.connectors.sources.atlassian.core.addresses import (
    CONFLUENCE_CONNECTOR_TYPES,
    JIRA_CONNECTOR_TYPES,
    ConfluenceScheme,
    JiraScheme,
)
from app.connectors.sources.github_teams.addresses import (
    GITHUB_CONNECTOR_TYPES,
    GitHubScheme,
)
from app.connectors.sources.slack.addresses import SLACK_CONNECTOR_TYPES, SlackScheme

REGISTRY = AddressRegistry()
for _scheme, _types in (
    (SlackScheme(), SLACK_CONNECTOR_TYPES),
    (JiraScheme(), JIRA_CONNECTOR_TYPES),
    (ConfluenceScheme(), CONFLUENCE_CONNECTOR_TYPES),
    (GitHubScheme(), GITHUB_CONNECTOR_TYPES),
):
    REGISTRY.register(_scheme, _types)

ADDRESS_FAMILIES: dict[str, AddressScheme] = REGISTRY.families
FAMILY_OF: dict[str, str] = REGISTRY.family_of

# Connector types whose addresses are read as generic addresses. The list only shrinks:
# a type leaves it when it registers a family above.
NO_ADDRESS_FAMILY: frozenset[str] = frozenset(c.value for c in (
    Connectors.GOOGLE_DRIVE,
    Connectors.GOOGLE_DRIVE_WORKSPACE,
    Connectors.GOOGLE_MAIL,
    Connectors.GOOGLE_MAIL_WORKSPACE,
    Connectors.GOOGLE_CALENDAR,
    Connectors.ONEDRIVE,
    Connectors.SHAREPOINT_ONLINE,
    Connectors.OUTLOOK,
    Connectors.OUTLOOK_INDIVIDUAL,
    Connectors.OUTLOOK_CALENDAR,
    Connectors.MICROSOFT_TEAMS,
    Connectors.NOTION,
    Connectors.NOTION_PERSONAL,
    Connectors.KNOWLEDGE_BASE,
    Connectors.CUSTOM_SOURCE,
    Connectors.BOX,
    Connectors.BOX_PERSONAL,
    Connectors.NEXTCLOUD,
    Connectors.DROPBOX,
    Connectors.DROPBOX_PERSONAL,
    Connectors.WEB,
    Connectors.BOOKSTACK,
    Connectors.DRUPAL_WIKI,
    Connectors.SERVICENOW,
    Connectors.SALESFORCE,
    Connectors.S3,
    Connectors.MINIO,
    Connectors.CLOUDFLARE_R2,
    Connectors.GCS,
    Connectors.AZURE_BLOB,
    Connectors.AZURE_FILES,
    Connectors.LINEAR,
    Connectors.ZAMMAD,
    Connectors.ZENDESK,
    Connectors.ZOOM,
    Connectors.GITLAB,
    Connectors.GITLAB_PERSONAL,
    Connectors.SNOWFLAKE,
    Connectors.POSTGRESQL,
    Connectors.MARIADB,
    Connectors.UNKNOWN,
    Connectors.RSS,
    Connectors.LOCAL_FS,
    Connectors.LOCAL_REPO,
    Connectors.DEMO,
    Connectors.SMB,
    Connectors.CIFS,
    Connectors.CODING_SANDBOX,
    Connectors.DATABASE_SANDBOX,
    Connectors.IMAGE_GENERATION,
    Connectors.ATTACHMENTS,
))
