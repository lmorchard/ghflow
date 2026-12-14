# Diff against the empty tree so whitespace checks cover all tracked files.
EMPTY_TREE := $(shell git hash-object -t tree /dev/null)

.PHONY: check test install hooks run-scenario scenario-index run-queue queue test-runner-integration

# Agent names and installer options: make install AGENTS=codex ARGS="--project PATH"
AGENTS ?= claude codex

install:
	python3 tools/install_skill.py $(AGENTS) $(ARGS)

# Refuse direct commits to the shared branch: work goes on a branch with a PR.
hooks:
	git config core.hooksPath .githooks
	chmod +x .githooks/*

check: test
	python3 tools/check.py
	python3 tools/scenario_index.py --check
	git -c core.whitespace=blank-at-eol,blank-at-eof,space-before-tab diff --check $(EMPTY_TREE)

test:
	python3 -m unittest discover -s tests -t .

run-scenario:
	python3 tools/run_scenario.py $(ARGS)

scenario-index:
	python3 tools/scenario_index.py

run-queue:
	bin/ghflow-runner $(ARGS)

test-runner-integration:
	python3 tests/integration/runner_integration.py -v

queue: run-queue
