"""Release switches the migrator shares with the app, which it does not import (it runs from its own image).

``ATTR_REV_WRITE`` is ``app.services.graph_db.attr_rev.ATTR_REV_WRITE``; a test in ``backend/python`` keeps the two equal. Every
migration transaction sets ``pipeshub.attr_rev_write`` from it (``env.py``), as every app unit does, so a data migration that
rewrites or deletes records bumps their attrRev and logs their deletes whenever the app would.
"""

ATTR_REV_WRITE = False


def attr_rev_write_setting() -> str:
    return "on" if ATTR_REV_WRITE else "off"
