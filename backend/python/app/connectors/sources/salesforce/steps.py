"""The record steps of a Salesforce sync, and which steps each one's records hang under.

A step whose records point at another step's records (a contact at its account, a task at
the deal or case it is on, a file at the record it is attached to) can only be written right
once those parents are stored. So when a step fails, every step that hangs under it is not
run at all in that sync: its checkpoint stays put and nothing of it is written under a parent
the sync could not read. The next sync reads it again.

A parent the connected account may not read at all is another matter: the next sync cannot read it either. Then the
steps under it wait for that right, but for those that file a record by the parent as it is stored
(``FILED_BY_STORED_PARENT``).

The parents are not listed by hand. They are read from the lookups each step's query selects
(``parents_of``), so a query that starts reading a new lookup either names a known parent or
fails the step-graph test until the lookup is classified here.
"""

from __future__ import annotations

from app.connectors.sources.salesforce.soql_fields import selected_fields

# The objects a task's What, and a file's LinkedEntity, can point at that the sync stores.
TASK_PARENTS: tuple[str, ...] = ("Account", "Opportunity", "Case", "Product2")
FILE_PARENTS: tuple[str, ...] = ("Account", "Opportunity", "Case", "Task")

USER_SOQL = (
    "SELECT Id, FirstName, LastName, Email, Title, IsActive, UserType, CreatedDate, LastModifiedDate FROM User"
)
ACCOUNT_SOQL = (
    "SELECT Name, Website, Industry, Ownership, Phone, DunsNumber, Owner.Name, Type, Rating, "
    "Id, CreatedDate, LastModifiedDate, SystemModstamp, "
    "(SELECT Id, CloseDate, IsWon, IsClosed FROM Opportunities ORDER BY CloseDate ASC) "
    "FROM Account"
)
CONTACT_SOQL = (
    "SELECT Id, FirstName, LastName, Email, Phone, AccountId, Title, Department, "
    "Description, LeadSource, CreatedDate, LastModifiedDate, SystemModstamp, IsDeleted FROM Contact"
)
LEAD_SOQL = (
    "SELECT Id, FirstName, LastName, Email, Phone, Company, Title, Status, "
    "Rating, Industry, LeadSource, AnnualRevenue, CreatedDate, LastModifiedDate, ConvertedDate, "
    "ConvertedContactId, IsDeleted FROM Lead"
)
PRODUCT_SOQL = (
    "SELECT Id, Name, ProductCode, Family, IsActive, "
    "StockKeepingUnit, CreatedDate, LastModifiedDate, SystemModstamp FROM Product2"
)
OPPORTUNITY_SOQL = (
    "SELECT Id, Name, AccountId, Account.Name, StageName, Amount, ExpectedRevenue, CloseDate, "
    "Probability, Type, Description, OwnerId, Owner.Name, IsWon, IsClosed, CreatedById, LastModifiedById, "
    "CreatedDate, LastModifiedDate, SystemModstamp FROM Opportunity"
)
LINE_ITEM_SOQL = (
    "SELECT Id, OpportunityId, Product2.Id, Product2.Name, UnitPrice, Quantity, "
    "CreatedDate, LastModifiedDate, IsDeleted FROM OpportunityLineItem"
)
CASE_SOQL = (
    "SELECT Id, CaseNumber, Subject, Status, Priority, Type, OwnerId, Owner.Email, "
    "Owner.Name, AccountId, Contact.Email, Contact.Name, CreatedBy.Email, "
    "CreatedBy.Name, CreatedDate, LastModifiedDate, SystemModstamp, IsClosed, ClosedDate, LastModifiedById FROM Case"
)
TASK_SOQL = (
    "SELECT Id, Subject, Status, Priority, ActivityDate, Description, WhoId, WhatId, What.Name, "
    "What.Type, OwnerId, TaskSubtype, Owner.Name, Owner.Email, CreatedBy.Name, CreatedBy.Email, "
    "LastModifiedById, CreatedDate, LastModifiedDate, SystemModstamp FROM Task"
)
FILE_SOQL = (
    "SELECT Id, ContentDocumentId, Title, PathOnClient, ContentSize, "
    "FileExtension, FileType, LastModifiedDate, CreatedDate, Checksum "
    "FROM ContentVersion WHERE IsLatest = true"
)
# The file step reads each file's links with this select and a WHERE of its own: the records it is on, the people it was
# shared with, its owner, whether it is private on those records or for internal users only, and what it is now (its name,
# its kind and its latest version).
FILE_LINKS_SELECT = (
    "SELECT ContentDocumentId, LinkedEntityId, LinkedEntity.Type, Visibility, ContentDocument.SharingPrivacy, "
    "ContentDocument.OwnerId, ContentDocument.Title, ContentDocument.FileExtension, ContentDocument.FileType, "
    "ContentDocument.LatestPublishedVersionId FROM ContentDocumentLink"
)

# Every record step, in the order a sync runs them, with the query its parents are read from.
STEPS: tuple[tuple[str, str], ...] = (
    ("Account", ACCOUNT_SOQL),
    ("Contact", CONTACT_SOQL),
    ("Lead", LEAD_SOQL),
    ("Product2", PRODUCT_SOQL),
    ("Opportunity", OPPORTUNITY_SOQL),
    ("OpportunityLineItem", LINE_ITEM_SOQL),
    ("Case", CASE_SOQL),
    ("Task", TASK_SOQL),
    ("ContentVersion", FILE_LINKS_SELECT),
)

# A task or a file whose parent the connected account does not see goes where that parent is stored.
FILED_BY_STORED_PARENT = frozenset({"Task", "ContentVersion"})


def accounts_without_deals(soql: str) -> str:
    """The account query for a connected user who may not read deals: with the subquery Salesforce refuses all of it."""
    deals = next((item for item in selected_fields(soql) if " FROM OPPORTUNITIES" in item.upper()), None)
    return soql.replace(f", {deals}", "") if deals else soql


# A lookup (an id field, or a path through a relationship) whose record the sync stores, by
# the step that stores it. Keys are lower case: the field, or the relationship before the dot.
_PARENT_LOOKUPS: dict[str, tuple[str, ...]] = {
    "accountid": ("Account",),
    "account": ("Account",),
    "opportunityid": ("Opportunity",),
    "product2id": ("Product2",),
    "product2": ("Product2",),
    "whatid": TASK_PARENTS,
    "what": TASK_PARENTS,
    "linkedentityid": FILE_PARENTS,
    "linkedentity": FILE_PARENTS,
}
# Lookups read for a value only (a person's name or email, a flag), never as a stored parent.
_VALUE_LOOKUPS = frozenset({
    "id", "ownerid", "owner", "createdbyid", "createdby", "lastmodifiedbyid", "whoid", "contact",
    "convertedcontactid", "contentdocumentid", "contentdocument",
})


class UnknownLookupError(ValueError):
    """A step's query selects a lookup this module does not classify."""


def parents_of(soql: str) -> frozenset[str]:
    """The steps whose records the rows of ``soql`` hang under, read from the lookups it selects.
    A subquery reads Salesforce directly, not stored records, so it adds none."""
    parents: set[str] = set()
    for item in selected_fields(soql):
        if item.startswith("("):
            continue
        head, dot, _ = item.partition(".")
        key = head.lower()
        if key in _PARENT_LOOKUPS:
            parents.update(_PARENT_LOOKUPS[key])
        elif (dot or (key.endswith("id") and key != "id")) and key not in _VALUE_LOOKUPS:
            raise UnknownLookupError(f"{item} is not a known Salesforce lookup")
    return frozenset(parents)
