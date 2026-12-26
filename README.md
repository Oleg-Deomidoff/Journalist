<p align="center">
    <img src="artwork/journalist-banner.svg" alt="Journalist: systemd logs, sorted by you and AI" width="100%">
</p>

> **Not vibe-coded**: designed and reviewed by its author, with AI as an assistant.

**You and your AI agent, working through the same logs.** Journalist opens your Linux machine's systemd journal to both of you:
a live page for you, plain Markdown and a small REST API for the agent. What one of you finds, the other sees.

![The agent makes a channel for a payment outage, asks with a raised hand, the owner approves, and the square turns green](artwork/journalist-demo.gif)

*Demo logs; the requests in the terminal are the ones Journalist got.*

## Why it exists

A busy Linux machine writes hundreds of thousands of log lines a day. No person reads them, so real problems sit there for months.
An agent can read them, but alone in a terminal it leaves you with a summary: you don't see the lines behind it, and the next session starts from zero.

Journalist gives you both one place to sort the logs, and it remembers:

1. **The agent reads** the journal as text and finds a problem worth fixing.
2. **It makes a channel** for that problem: a saved view that catches exactly those lines. The channel appears on your open page, no reload.
3. **It leaves notes** on the channel: the cause, the fix it proposes. You read them beside the lines themselves, and decide.
4. **The channel keeps watch.** It turns green when a line proves the fix worked, and amber or red if the problem comes back.

It works the other way too: make a channel yourself, and tell the agent its number.

## Channels: what you both look at

A channel is a set of rules with a priority. In the squares its chart is the history and its colour is the state now.
Tell a channel which line proves that things work, and it turns green when that line arrives, not merely when the errors stop.

![The channels as squares, sorted by priority: green works, amber needs a look](artwork/screen-channels.png)

![The same channels as a tree grid: new lines, lines a day, the last one, the status and the rules of each](artwork/screen-channels-tree.png)

## Pour your project's logs in

The journal takes lines from anything, not only from system services. Send it your builds, tests, scripts, containers and servers,
and Journalist becomes the nexus for your project's issues: one place where you and your agent see everything that breaks.

```sh
make test 2>&1 | systemd-cat -t myapp-tests                         # a command's output
tail -F /var/log/myapp.log | systemd-cat -t myapp                   # a log file
podman run --name myapp --log-driver=journald --log-opt tag=myapp … # a container; Docker takes the same options
```

The name after `-t` or `tag=` is the line's identifier: pick it under `F6`, or make a channel of it with `pick=ident:myapp`.
Other machines can send their journals here with systemd's own `systemd-journal-upload` and `systemd-journal-remote`; their lines are merged with yours by time, and `F10` narrows the view to this machine's last boot.

## The API: Markdown to read, REST to write

Every view of the page has a text twin: swap the page's address for `/view.md`, keep the parameters, and read the same lines.

| the agent wants to            | request                              |
|-------------------------------|--------------------------------------|
| learn the API                 | `GET /view.md?open=manual`           |
| see which channels there are  | `GET /view.md?open=channels`         |
| read lines                    | `GET /view.md?prio=err&q=refused`    |
| read a channel's lines        | `GET /view.md?channel=4`             |
| make a channel                | `POST /channel`                      |
| read and write its notes      | `GET /channel/4/notes`, `POST /channel/4/note` |

To start, give your agent one line:

> Read http://127.0.0.1:7084/view.md?open=manual, then go through today's errors and make a channel for each problem worth fixing.

It is plain HTTP, so `curl` and scripts work as well:

```sh
curl 'http://127.0.0.1:7084/view.md?prio=err&q=refused'
curl http://127.0.0.1:7084/channel -d title=Backups -d level=top-priority -d pick=ident:backup
```

## The page: the journal, the modern way

![The log view: kernel errors in red, desktop warnings in yellow, a histogram of the last 24 hours above them](artwork/screen-log.png)

- **Live and light.** The page lives on the server; the browser gets only what changed, as a small diff over a WebSocket. New lines arrive as they are written.
- **Search as you think.** Plain text or a regular expression, over every boot. Every match is highlighted.
- **Jump in time.** The histogram on top spans every boot, or the last one, errors in red; click it to go to that moment.
- **Filters on the keyboard.** `F1` view, `F2` channel (`F2` `F2` edits it, `F2` `F3` opens its notes), `F3` search, `F4` priority, `F5` time, `F6` source, `F10` boot.
- **Every view is a link.** Filters, search and position live in the URL: send it to a colleague or to your agent, and they see the same lines.

![A regular expression search, fail|error, in the desktop's own programs: every match highlighted, the histogram above](artwork/screen-search.png)

![The source list under F6, filtered by typing: systemd units with their number of lines](artwork/screen-source.png)

## Fast on a real journal

- **3.5 million log lines searched in about 1 second**, 20× faster than `journalctl --grep` (22 s) on the same journal.
- **Lines on screen in a third of a second** from a cold start; a jump to a moment a month back in 0.1 s.
- **The whole journal in 20 MiB of RAM**: 407 MiB of log text, compressed 21×, indexed in 10 s while you are already reading.

Measured on a laptop VM: 6 cores of an AMD Ryzen AI 9 HX 370, 30 GiB RAM, NVMe, a 2.3 GB journal of 3.5 million entries; free-threaded Python 3.15, as the service runs.
Run it on your own journal: `make bench`.

## Install

Two `sudo` lines first: the packages, and the right to read the system's logs. The rest runs as you.

Fedora:

```sh
sudo dnf install -y git make gcc python3.15-freethreading python3.15-freethreading-devel systemd-devel
sudo usermod -aG systemd-journal $USER

git clone https://github.com/Oleg-Deomidoff/Journalist
cd Journalist
make install
```

Ubuntu, Debian:

```sh
sudo apt-get update && sudo apt-get install -y git make gcc python3-venv pkg-config libsystemd-dev
sudo usermod -aG systemd-journal $USER

git clone https://github.com/Oleg-Deomidoff/Journalist
cd Journalist
make install
```

A new group counts from your next login. If `make install` says that you need journal read, log out and in,
then run `make install` again in `Journalist`.

### What the `sudo` lines are for

`sudo` runs a command as root, the machine's administrator; it asks for your password. You need it for these two lines, once:

1. **The packages.** Your system's own package manager installs them from its official repositories; the table says what each is for.
2. **The group.** `usermod` adds your user to `systemd-journal`, the group that may read the system's logs. Without it
   you see only your own programs. Members of `wheel` or `adm` can read them already, and for them the line changes nothing they notice.

Everything after them runs as you: `make install` never calls `sudo`, and when a package is missing it stops and prints the line to run.

| what you install                                   | what for                                                    |
|----------------------------------------------------|-------------------------------------------------------------|
| `git`, `make`                                      | download Journalist and Gannet, run the install             |
| `python3.15-freethreading` and its `-devel`        | the Python Journalist runs on (Fedora)                      |
| `python3-venv`                                     | a private Python folder for the install (Ubuntu, Debian)    |
| `gcc`                                              | compile two small C libraries, `systemd-python` and `psutil`: nobody publishes them ready-built for this Python |
| `systemd-devel` or `libsystemd-dev`, `pkg-config`  | what `systemd-python`, the reader of the journal, is compiled against |

### What `make install` does

1. **Downloads [Gannet](https://github.com/Oleg-Deomidoff/Gannet) 0.1**, the framework Journalist runs on, from GitHub into `Gannet/`,
   inside this directory: the newest `v0.1.N`, `GANNET_TAG` in `make.env`. The last number counts fixes that break nothing.
2. **Builds a free-threaded Python venv**, `Gannet/.venv-t`, and installs the Python packages into it from PyPI.
3. **Asks the address to listen on**, and keeps it in `.env`.
4. **Installs a systemd user socket**: the first request starts Journalist, 10 minutes idle stops it.

Run again, after a `git pull` or on its own, `make install` moves Gannet to its newest fix and then builds the venv anew.

### Do I need root?

- **To install**: once, for the two `sudo` lines. No rights on that machine? Ask its administrator to run them, with your name for `$USER`; the rest is yours.
- **To run**: no. Journalist is a service of your own user (`systemctl --user`), not of root, and there is no container to start.
- **To read the system's logs**: no. The group from the second line is enough.

### Where to run it: a trusted network

Journalist is an internal service, for a trusted network: your own machine, a LAN, a company intranet.
**It has no login, no encryption and no other protection.** Anyone who can reach its address can read the logs, and make channels and notes.

- **Bind it to a local address.** `make install` asks which one: `127.0.0.1` for this machine alone, or the machine's address on your LAN.
- **Do not expose it to the internet.** It is not made for that.
- **If you put it behind a reverse proxy on a public address**, its protection is your responsibility: add authentication and encryption (HTTPS) there, in the HTTP server.

### Why it uses uv on Ubuntu and Debian

On Ubuntu and Debian, `make install` will use [uv](https://docs.astral.sh/uv/) to install Python 3.15 freethreading.

- **Why freethreading**: an ordinary Python runs one thread at a time. The free-threaded build has no such
  lock, so Journalist reads and indexes the journal on several CPU cores at once.
- **Why uv**: Fedora packages this build; Ubuntu 26.04 and Debian 13 do not. uv downloads it ready-built,
  with nothing to compile.
- **Where uv comes from**: it is not preinstalled. `make install` downloads it from [PyPI](https://pypi.org/project/uv/) into `Gannet/.venv-uv`, without `sudo`.
- **What it touches**: Python goes to `~/.local/share/uv`, with a `python3.15t` link in `~/.local/bin`.
  The system's own Python is not changed, and uv does not run after the install.
- **Updates**: `apt upgrade` does not update this Python. `Gannet/.venv-uv/bin/uv python upgrade 3.15t` does.

| command          | what it does                                                     |
|------------------|------------------------------------------------------------------|
| `make install`   | install, or update after a `git pull`                           |
| `make uninstall` | remove the socket and service; this directory is kept            |
| `make start`     | start the socket: the next request starts Journalist             |
| `make stop`      | stop Journalist and its socket                                   |
| `make restart`   | stop Journalist: the next request runs the new code              |
| `make status`    | the socket and the service                                       |
| `make check`     | list what is missing from the setup; changes nothing             |

## License

[AGPL-3.0](LICENSE). The name in the logo is set in [Montserrat](https://github.com/JulietaUla/Montserrat).
