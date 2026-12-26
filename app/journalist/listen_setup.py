# SPDX-License-Identifier: AGPL-3.0-only
"""listen_setup.py — journalist's listening address, chosen once and kept in .env.

PROMPT only for what .env lacks: JOURNALIST_BIND, a numbered choice of this
       host's IPv4 addresses; JOURNALIST_PORT, 7084 as yes/no. Enter
       takes the default.
KEPT   appended to .env, which the Makefile includes: never prompted again. Edit or
       delete the line to change it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Callable

DEFAULT_PORT = 7084
_EVERY_INTERFACE = ("0.0.0.0", "every interface — anyone on the network reads this journal, and from the internet, if this machine has a public address")


def read_env(path: Path) -> dict[str, str]:
    lines = path.read_text().splitlines() if path.exists() else []
    return dict(line.split("=", 1) for line in lines if "=" in line and not line.lstrip().startswith("#"))


def list_host_addresses() -> list[tuple[str, str]]:
    """(address, interface) of every IPv4 address, loopback first."""
    out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, check=True).stdout
    addresses = [
        (fields[3].split("/")[0], fields[1])
        for fields in map(str.split, out.splitlines())
    ]
    return sorted(addresses, key=lambda address: address[0] != "127.0.0.1")


def choose_bind_address(addresses: list[tuple[str, str]], read_input: Callable[[str], str]) -> str:
    choices = [*addresses, _EVERY_INTERFACE]
    menu = "\n".join(f"  {n}) {address:<15} {where}" for n, (address, where) in enumerate(choices, 1))
    while True:
        typed = read_input(f"journalist listens on:\n{menu}\nchoice [1]: ").strip() or "1"
        if typed.isdigit() and 1 <= int(typed) <= len(choices):
            return choices[int(typed) - 1][0]
        print(f"  {typed!r}: a number 1-{len(choices)}")


def choose_port(read_input: Callable[[str], str]) -> int:
    if read_input(f"port {DEFAULT_PORT}? [Y/n]: ").strip().lower() in ("", "y", "yes"):
        return DEFAULT_PORT
    while True:
        typed = read_input("port: ").strip()
        if typed.isdigit() and 1 <= int(typed) <= 65535:
            return int(typed)
        print(f"  {typed!r}: a port 1-65535")


def main(env_path: Path, read_input: Callable[[str], str]) -> None:
    env = read_env(env_path)
    added = []
    if "JOURNALIST_BIND" not in env:
        added.append(f"JOURNALIST_BIND={choose_bind_address(list_host_addresses(), read_input)}")
    if "JOURNALIST_PORT" not in env:
        added.append(f"JOURNALIST_PORT={choose_port(read_input)}")
    if added:
        text = env_path.read_text() if env_path.exists() else ""
        env_path.write_text(text + ("" if text.endswith("\n") or not text else "\n") + "\n".join(added) + "\n")
        print(f"kept in {env_path}: {', '.join(added)}")


if __name__ == "__main__":
    assert len(sys.argv) == 2, "usage: listen_setup.py <.env path>"
    assert sys.stdin.isatty() or "JOURNALIST_BIND" in read_env(Path(sys.argv[1])), \
        "no terminal to prompt in: run make journalist.enable in one, or set JOURNALIST_BIND/JOURNALIST_PORT in .env"
    main(Path(sys.argv[1]), input)
