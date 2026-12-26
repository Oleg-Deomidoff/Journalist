SHELL := /bin/bash

dpl ?= make.env
include $(dpl)
-include make.local.env
export $(shell sed 's/=.*//' $(dpl))

.ONESHELL:
.PHONY: help venv test qc preload packages gannet install uninstall check start stop restart status bench release publish

help: ## This help.
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_.-]+:.*?## / {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

.DEFAULT_GOAL := help

venv: ## Link the shared Gannet .venv here (Gannet builds it)
	$(MAKE) --no-print-directory -C $(GANNET_DIR) venv
	ln -sfn $(GANNET_DIR)/.venv $(VENV_PATH)

test: ## Every journalist test, file by file
	for t in app/test_*.py app/journalist/test_*.py; do $(VENV_PATH)/bin/python3 -m pytest -q $$t || exit 1; done

bench: | app/log ## Journalist measured on this machine's journal: startup, RAM index, searches against a scan and journalctl --grep (minutes); RAM_ONLY=1 skips the scans
	$(GANNET_PYTHON) bench/bench.py $(if $(RAM_ONLY),--ram-only) --json bench/last.json

QC_FILTER = awk '/^File:/ { print; next } /quality control/ { qc=1; print; next } /comment balance/ { qc=0; next } qc'

qc: ## Comment-quality warnings for one file or directory — each one is a fix to make; re-run until clean. FILE=app/journalist/journalist.py
	@test -n "$(FILE)" || { echo "usage: make qc FILE=<path.py|dir/>"; exit 1; }
	@test -e "$(FILE)" || { echo "no such file or directory: $(FILE)"; exit 1; }
	@$(VENV_PATH)/bin/python3 -m gannet.tools.code_analyzer -qc $(FILE) 2>/dev/null | $(QC_FILTER)
	@echo "--- $$($(VENV_PATH)/bin/python3 -m gannet.tools.code_analyzer -qc $(FILE) 2>/dev/null \
		| $(QC_FILTER) | grep -c 'WARN:') warning(s)"

preload: ## The page's preload block written anew from its files — after a module, a stylesheet or a view rule is added or dropped
	$(VENV_PATH)/bin/python3 -m gannet.tools.page_preload http/static/journal.html --static $(GANNET_DIR)/gannet/js --static http/static

USER_UNITS ?= $(HOME)/.config/systemd/user

app/log:
	mkdir -p $@

GANNET_PYTHON = $(GANNET_DIR)/.venv-t/bin/python3

GITHUB = https://github.com/Oleg-Deomidoff

gannet: | packages ## Gannet from GitHub in GANNET_DIR, at the newest fix of GANNET_TAG (make.env: v0.1 is the last v0.1.N): cloned when missing, else moved there; a copy with another origin is left as it is
	@set -e
	test -e $(GANNET_DIR) || git clone -q --no-checkout $(GITHUB)/Gannet $(GANNET_DIR)
	origin=$$(git -C $(GANNET_DIR) config remote.origin.url || true)
	test "$$origin" = $(GITHUB)/Gannet || { echo "Gannet: $(GANNET_DIR) is not a clone of $(GITHUB)/Gannet, left as it is"; exit 0; }
	git -C $(GANNET_DIR) fetch -q --tags origin
	newest=$$(git -C $(GANNET_DIR) tag -l '$(GANNET_TAG).*' --sort=-v:refname | head -1)
	test -n "$$newest" || { echo "$(GITHUB)/Gannet has no tag $(GANNET_TAG).N"; exit 1; }
	tagged=$$(git -C $(GANNET_DIR) rev-parse --verify "refs/tags/$$newest^{commit}")
	test -e $(GANNET_DIR)/Makefile && test "$$(git -C $(GANNET_DIR) rev-parse HEAD)" = $$tagged && exit 0
	git -C $(GANNET_DIR) checkout -q --detach $$tagged
	echo "Gannet: $$newest from $(GITHUB)/Gannet"
	test ! -e $(GANNET_PYTHON) || $(MAKE) --no-print-directory -C $(GANNET_DIR) venv-t EXTRAS=tcp,vdom

$(GANNET_PYTHON): | gannet
	$(MAKE) --no-print-directory -C $(GANNET_DIR) venv-t EXTRAS=tcp,vdom

ifneq ($(wildcard /etc/debian_version),)
PACKAGES = git python3-venv gcc pkg-config libsystemd-dev
FIND_PACKAGES = dpkg -s
INSTALL_PACKAGES = sudo apt-get update && sudo apt-get install -y
else
PACKAGES = git python3.15-freethreading python3.15-freethreading-devel gcc systemd-devel
FIND_PACKAGES = rpm -q
INSTALL_PACKAGES = sudo dnf install -y
endif

packages: ## The system packages make install needs: silent when all are there, else the sudo line to run yourself
	@$(FIND_PACKAGES) $(PACKAGES) >/dev/null 2>&1 && exit
	echo "System packages are missing: git, Python, a C compiler, or systemd's headers."
	echo "Installing them needs root, and make install never uses it. Run this line yourself, once, then make install again:"
	echo
	echo "    $(INSTALL_PACKAGES) $(PACKAGES)"
	echo
	exit 1

install: packages gannet $(GANNET_PYTHON) | app/log ## Journalist on this machine, without sudo, fresh or after a pull: Gannet from GitHub (GANNET_DIR) and its free-threaded venv, the address (asked once, kept in .env), the socket from login — the first request starts journalist, 10 min idle stops it
	@set -e
	id -nG | tr ' ' '\n' | grep -qxE 'systemd-journal|wheel|adm' || { echo "$(USER) needs journal read: sudo usermod -aG systemd-journal $(USER), then log in again"; exit 1; }
	$(GANNET_PYTHON) -m pip install -q -r app/requirements.txt
	$(GANNET_PYTHON) app/journalist/listen_setup.py .env
	. ./.env
	mkdir -p $(USER_UNITS)
	sed -e "s|@BIND@|$$JOURNALIST_BIND|" -e "s|@PORT@|$$JOURNALIST_PORT|" app/journalist/journalist.socket > $(USER_UNITS)/journalist.socket
	sed -e 's|@APP@|$(CURDIR)/app|g' -e 's|@ROOT@|$(CURDIR)|g' -e 's|@GANNET@|$(abspath $(GANNET_DIR))|g' app/journalist/journalist.service > $(USER_UNITS)/journalist.service
	systemctl --user daemon-reload
	systemctl --user stop journalist.service
	(cd app && $(GANNET_PYTHON) -m journalist.channels)
	systemctl --user enable journalist.socket
	systemctl --user restart journalist.socket
	echo "journalist: http://$$JOURNALIST_BIND:$$JOURNALIST_PORT/"

uninstall: ## Undo make install: the socket and service gone; .env, app/log and Gannet ($(GANNET_DIR)) kept
	@set -e
	test -e $(USER_UNITS)/journalist.socket || { echo "journalist is not installed"; exit 0; }
	systemctl --user disable --now journalist.socket
	systemctl --user stop journalist.service
	rm -f $(USER_UNITS)/journalist.socket $(USER_UNITS)/journalist.service
	systemctl --user daemon-reload
	echo "uninstalled; kept: .env, app/log, $(GANNET_DIR)"

check: ## List setup issues: journal read, Gannet's venv, .env, the units. Read-only
	@id -nG | tr ' ' '\n' | grep -qxE 'systemd-journal|wheel|adm' || echo "$(USER) cannot read the journal: sudo usermod -aG systemd-journal $(USER)"
	@test -x $(GANNET_PYTHON) || echo "no $(GANNET_PYTHON): make install"
	@test -e .env || echo "no .env (the address): make install"
	@test -e $(USER_UNITS)/journalist.socket || echo "journalist.socket not installed: make install"
	@test -e $(USER_UNITS)/journalist.service || echo "journalist.service not installed: make install"

start: ## Start journalist's socket — the first request starts journalist
	systemctl --user start journalist.socket

stop: ## Stop journalist and its socket: nothing answers until make start
	systemctl --user stop journalist.socket journalist.service

restart: ## Stop the running journalist: the next request starts the new code
	systemctl --user stop journalist.service

status: ## The socket and the service
	-systemctl --user --no-pager status journalist.socket journalist.service

PUBLIC_DIR ?= $(abspath $(CURDIR)/../public)

$(PUBLIC_DIR)/%.git:
	git init -q --bare -b main $@
	git -C $@ remote add origin $(GITHUB)/$*

release: $(PUBLIC_DIR)/Gannet.git $(PUBLIC_DIR)/Journalist.git ## Gannet's and Journalist's HEAD, as git archive gives them, one commit each in $(PUBLIC_DIR): Gannet first; Journalist when that Gannet is the newest fix of GANNET_TAG, on GitHub, and release/cleanroom.sh passed with it. MSG="v0.1.0: what changed"
	@set -e
	test -n "$(MSG)" || { echo 'usage: make release MSG="v0.1.0: what changed"'; exit 2; }
	tree=$$(mktemp -d)
	trap 'rm -rf $$tree' EXIT
	git -C $(GANNET_DIR) archive --prefix=Gannet/ HEAD | tar -x -C $$tree
	git -C $(CURDIR) archive --prefix=Journalist/ HEAD | tar -x -C $$tree
	commit() {
		git="git --git-dir=$(PUBLIC_DIR)/$$1.git --work-tree=$$tree/$$1"
		$$git add -A
		$$git diff --cached --quiet && { echo "$$1: unchanged"; return; }
		$$git -c user.name="$$(git -C $$2 config user.name)" -c user.email="$$(git -C $$2 config user.email)" commit -q -m "$(MSG)"
		echo "$$1: $$($$git log -1 --format='%h %s')"
	}
	commit Gannet $(GANNET_DIR)
	head=$$(git -C $(PUBLIC_DIR)/Gannet.git rev-parse HEAD)
	newest=$$(git -C $(PUBLIC_DIR)/Gannet.git tag -l '$(GANNET_TAG).*' --sort=-v:refname | head -1)
	test $$head = "$$(git -C $(PUBLIC_DIR)/Gannet.git rev-parse --verify "refs/tags/$$newest^{commit}")" || { echo "Gannet's last export $$head is not $$newest, the newest fix of $(GANNET_TAG): tag it (git tag -a) and publish it, then make release again"; exit 1; }
	release/cleanroom.sh $$tree/Journalist
	commit Journalist $(CURDIR)

publish: ## Push the last release of Gannet and Journalist to GitHub
	git -C $(PUBLIC_DIR)/Gannet.git push --follow-tags origin main
	git -C $(PUBLIC_DIR)/Journalist.git push origin main
