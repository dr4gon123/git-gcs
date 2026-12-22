.PHONY: help sync test test-integration test-real-gcs test-all fake-gcs lint typecheck fmt clean build dist check-dist publish

# unset venv: prevent uv from complaining about already being in a virtual env
# (uv has its own .venv folder)
VIRTUAL_ENV:=

help: ## this help
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z0-9._-]+:.*?## / {printf "\033[1m\033[36m%-38s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

sync: ## sync project with uv
	uv sync

test: ## run tests, integration tests are skipped without a fake GCS server
	env -u STORAGE_EMULATOR_HOST -u GIT_GCS_TEST_BUCKET uv run pytest tests/

test-integration: ## run all tests against the fake GCS server started with `make fake-gcs`
	STORAGE_EMULATOR_HOST=http://localhost:4443 uv run pytest tests/

test-real-gcs: ## run all tests against the real GCS scratch bucket (needs ADC credentials, bucket `git-gcs-test-scratch`)
	GIT_GCS_TEST_BUCKET=git-gcs-test-scratch uv run pytest tests/

test-all: ## run unit, fake GCS (needs `make fake-gcs` running) and real GCS tests
	$(MAKE) test
	$(MAKE) test-integration
	$(MAKE) test-real-gcs

fake-gcs: ## start an in-memory fake GCS server on port 4443 (brew install fake-gcs-server)
	# TZ=UTC: fake-gcs-server uses the local offset in timestamps, google-cloud-storage only parses "Z"
	TZ=UTC fake-gcs-server -scheme http -port 4443 -backend memory -public-host localhost:4443

lint: ## lint and format-check the source code
	uv run ruff check src/ tests/
	uv run ruff format --check src/ tests/

typecheck: ## typecheck the source code with basedpyright
	uv run basedpyright src/ tests/

fmt: ## format the source code with ruff
	uv run ruff format src/ tests/
	uv run ruff check --fix src/ tests/

clean: ## delete all pycache, .pyc, .pyo and .egg-info files
	-rm -rf ./src/git_gcs.egg-info dist/ build/
	find . -path './.venv' -prune -o \( -type f -name '*.py[co]' -o -type d -name __pycache__ \) -exec rm -rf {} +

build: clean ## build sdist and wheel into dist/
	uv build

dist: lint typecheck test build check-dist ## build and check the distribution (check-dist, twine)
	uv run --group build twine check dist/*

check-dist: ## extra packaging checks (manifest, wheel contents, metadata)
	uv run --group build check-manifest
	uv run --group build check-wheel-contents dist/
	uv run --group build pyroma .

publish: dist ## publish the package to pypi
	uv run --group build twine upload dist/*
