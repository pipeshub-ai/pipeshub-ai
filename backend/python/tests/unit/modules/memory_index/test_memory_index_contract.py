"""The memory index scenarios (T-5, T-5b) on the in-memory vector store; the real stores run the same class."""
from __future__ import annotations

import pytest

from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.memory_index_contract import MemoryIndexContract


class TestInMemory(MemoryIndexContract):
    @pytest.fixture
    def vector_service(self) -> InMemoryVectorDBService:
        return InMemoryVectorDBService()
