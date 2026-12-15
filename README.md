# Swedeb API

Swedeb API is the FastAPI backend for the [Swedeb frontend](https://github.com/humlab-swedeb/swedeb_frontend). It serves Swedish parliamentary debates from the [SWERIK project](https://github.com/swerik-project), whose records date back to 1867. The years available through the API depend on the configured corpus release.

## Features

- Search for terms in context (KWIC) and filter matches by year, speaker, or party.
- Count n-grams and track word frequencies over time or by group.
- Find speeches and look up speaker, party, chamber, and office metadata.
- Download speech text and export KWIC and n-gram results.

## Documentation

- [Development](docs/DEVELOPMENT.md): local configuration, development commands, and contribution workflow.
- [Design](docs/DESIGN.md): how the API reads corpus data, runs queries, and stores results.
- [Operations](docs/OPERATIONS.md): builds, deployments, runtime configuration, and rollback.
- [Testing](docs/TESTING.md): test commands, data fixtures, and smoke checks.

## Getting started

Install Python 3.13 or later, `uv`, and [Corpus Workbench (CWB)](https://cwb.sourceforge.io/) with `cqp` on `PATH`. You also need a CWB corpus and registry, a document-term matrix, a Feather speech corpus, and a SQLite metadata database. See [Swedeb Sample Data](https://github.com/humlab-swedeb/sample-data) for how those assets are built.

1. Clone the repository and install the development dependencies:

   ```bash
   git clone https://github.com/humlab-swedeb/swedeb-api.git
   cd swedeb-api
   uv sync --extra dev
   ```

2. Copy the debug config:

   ```bash
   mkdir -p tmp
   cp config/debug.config.yml tmp/local.config.yml
   ```

   Set the data paths and a writable `cache.root_dir` as described in [Local configuration](docs/DEVELOPMENT.md#local-configuration). The debug config disables Celery but still points to Redis for ticket state. To run a single API process without Redis, set `cache.ticket_state_backend_url` to `""` in your copy.

3. Start the server from the repository root:

   ```bash
   SWEDEB_CONFIG_PATH=tmp/local.config.yml uv run uvicorn main:app --reload
   ```

4. Open [Swagger UI](http://127.0.0.1:8000/docs) or [ReDoc](http://127.0.0.1:8000/redoc) for endpoint parameters and response schemas. Run a corpus query to check that the API can read your data.

## Deployment

GitHub Actions publishes images to GitHub Container Registry. The checked-in Podman Quadlets use a locally built image. Follow the [deployment procedure](docs/OPERATIONS.md#deployment-flow) that matches the units installed on the host.

## License

[MIT License](LICENSE). Copyright (c) 2026 Humlab, Umeå University.
