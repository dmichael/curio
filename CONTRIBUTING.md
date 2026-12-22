# Contributing

Issues and focused pull requests are welcome.

Before opening a pull request:

```bash
cd resolver
python -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
pytest
ruff check .
cd ..
./appliance/tests/test-appliance.sh
```

Also run `git diff --check`. Changes to the installer or Compose definition
should be exercised in a disposable Linux VM using
[`docs/appliance-testing.md`](docs/appliance-testing.md).

Please keep deployment-specific addresses, wallet lists, recovery manifests,
operator overrides, and captured media out of the repository. Use synthetic or
public fixtures in tests.

## Library migrations

Update the SQLAlchemy mappings in `resolver/src/resolver/models.py`. From
`resolver/` with the development environment active, use a disposable database:

```bash
export RESOLVER_STATIC_ROOT=$(mktemp -d)
alembic upgrade head
alembic revision --autogenerate -m 'describe the change'
alembic upgrade head
alembic check
```

Review generated operations before running the new revision. Never edit a
released revision. Keep upgrades transactional and test them against a populated
previous schema, including row preservation. SQLite batch rebuilds need extra
care with legacy unnamed constraints. Recovery uses backups, not downgrades.
The packaged resolver runs the same Alembic revisions before serving requests.

Security reports should follow [SECURITY.md](SECURITY.md), not the public issue
tracker.
