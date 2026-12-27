"""Fixtures the download tests of this folder share with the messaging tests: a local HTTP server (``serve``) and a record spool (``spool``).

They live here, not imported into each test module: a test that names a fixture as a parameter while the module imports the same name is a
redefinition (F811) and shadows it."""

from tests.unit.services.messaging.spool_support import serve, spool

__all__ = ["serve", "spool"]
