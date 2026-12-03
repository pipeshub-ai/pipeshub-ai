from ..backend import NOOP

FULL_SYNC_DELETE_RUNS = NOOP
FULL_SYNC_DELETE_RECORDS = NOOP
PER_USER_DISCONNECT_DELETE = NOOP
DEINDEX_RECORDS = NOOP
VENDOR_REVOKE = NOOP


def record_full_sync_delete(connector_type: str, outcome: str, records: int) -> None:
    return None


def record_per_user_disconnect_delete(connector_type: str, outcome: str, records: int) -> None:
    return None


def record_deindex(outcome: str, records: int) -> None:
    return None


def record_vendor_revoke(provider: str, outcome: str) -> None:
    return None
