# SPDX-License-Identifier: AGPL-3.0-only
"""listen_setup: prompts only for what .env lacks, keeps the choices, leaves the rest as it was."""

from __future__ import annotations

from journalist import listen_setup
from journalist.listen_setup import choose_bind_address, choose_port, main, read_env

_ADDRESSES = [("127.0.0.1", "lo"), ("10.0.0.2", "eth1")]


def _typed(*inputs):
    inputs = list(inputs)
    return lambda _prompt: inputs.pop(0)


def test_enter_takes_loopback_and_7084(tmp_path, monkeypatch):
    monkeypatch.setattr(listen_setup, "list_host_addresses", lambda: _ADDRESSES)
    env = tmp_path / ".env"
    env.write_text("OTHER=kept")
    main(env, _typed("", ""))
    assert env.read_text() == "OTHER=kept\nJOURNALIST_BIND=127.0.0.1\nJOURNALIST_PORT=7084\n"


def test_env_values_are_not_prompted_again(tmp_path):
    env = tmp_path / ".env"
    env.write_text("JOURNALIST_BIND=10.0.0.2\nJOURNALIST_PORT=7084\n")
    main(env, _typed())  # any prompt would pop from an empty list
    assert read_env(env) == {"JOURNALIST_BIND": "10.0.0.2", "JOURNALIST_PORT": "7084"}


def test_a_choice_by_number_and_a_port_typed_after_no():
    assert choose_bind_address(_ADDRESSES, _typed("9", "2")) == "10.0.0.2"
    assert choose_bind_address(_ADDRESSES, _typed("3")) == "0.0.0.0"
    assert choose_port(_typed("n", "http", "8080")) == 8080
