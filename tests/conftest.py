import socket

import pytest

LOCAL = {"127.0.0.1", "::1", "localhost", None}


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    reached: list[str] = []
    look_up = socket.getaddrinfo

    def local_only(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in LOCAL:
            reached.append(name)
            raise socket.gaierror(f"tests have no network: {name}")
        return look_up(host, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", local_only)
    yield
    assert not reached, f"this test tried to reach {sorted(set(reached))}"
