import pytest

from parsers import Config

SENHA = "senha-ficticia"


@pytest.fixture
def cfg():
    return Config(
        "eu@exemplo.com",
        "x",
        SENHA,
        "TOKEN-FICTICIO",
        "willian",
        "mae",
        "chat-xml",
        frozenset({"eu@exemplo.com"}),
    )
