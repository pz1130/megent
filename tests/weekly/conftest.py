import pytest

from megent.memory.asklist import AskList


@pytest.fixture
def asklist(conn):
    return AskList(conn)
