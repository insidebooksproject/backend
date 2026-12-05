"""The facility registry migration, its db_bootstrap tiers and the table's
checks."""

from pathlib import Path

import pytest
import sqlalchemy
from alembic import command

import ibp.models
from ibp import db_bootstrap

from .conftest import DROP_FACILITY_REGISTRY, TOPLEVEL
from .test_ever_scanned_migration import EVENTS, bootstrap, columns, insert_labels
from .test_package_items_migration import head_revision, insert_request, scalar

MIGRATION = TOPLEVEL / "alembic" / "versions" / "c6a9e3f7b2d8_add_facility_registry.py"
COLUMN = "shipments.facility_key"
INDEX = "ix_shipments_facility_key"
KEY = "0123456789abcdef"


def indexes(url: str) -> set[str]:
    """The names of ``shipments``' indexes."""
    engine = sqlalchemy.create_engine(url)
    try:
        with engine.connect() as connection:
            return {
                index["name"]
                for index in sqlalchemy.inspect(connection).get_indexes("shipments")
            }
    finally:
        engine.dispose()


def count(engine: sqlalchemy.Engine, table: str) -> int:
    """Rows in ``table``."""
    return scalar(engine, f"SELECT COUNT(*) FROM {table}")  # nosec


def insert_link(engine: sqlalchemy.Engine) -> None:
    """Link the request ``insert_request`` adds to label 1."""
    with engine.begin() as connection:
        connection.execute(
            sqlalchemy.text(
                "INSERT INTO package_shipments (inmate_jurisdiction, inmate_id, "
                "request_index, shipment_id, basis) "
                "VALUES ('Texas', 1, 0, 1, 'unit_session')"
            )
        )


def insert_facility(engine: sqlalchemy.Engine, **values) -> None:
    """Insert a facilities row (undecided by default) with plain SQL."""
    row = {"facility_key": KEY, "first_seen_at": "2026-12-01 12:00:00", **values}
    names = ", ".join(row)
    params = ", ".join(f":{name}" for name in row)
    with engine.begin() as connection:
        connection.execute(
            sqlalchemy.text(f"INSERT INTO facilities ({names}) VALUES ({params})"),
            row,
        )


def test_migration_is_the_only_head_after_ever_scanned():
    """The revision is the single head, right after the ever_scanned one."""
    assert head_revision() == "c6a9e3f7b2d8"
    source = MIGRATION.read_text(encoding="utf-8")
    assert "down_revision: Union[str, None] = 'f4c2a8e6b1d3'" in source
    assert db_bootstrap.PRE_FACILITY_REVISION == "f4c2a8e6b1d3"


def test_migration_categories_match_the_models():
    """The migration's frozen category list is the models' (today)."""
    source = MIGRATION.read_text(encoding="utf-8")
    for category in ibp.models.FACILITY_CATEGORIES:
        assert f"'{category}'," in source


def test_upgrade_adds_column_table_and_index_and_keeps_rows(tmp_path: Path):
    """Upgrading with labels, events and links stored adds an empty column,
    an empty table and the index, and keeps every row."""
    url = f"sqlite:///{tmp_path / 'upgrade.db'}"
    config = db_bootstrap.build_alembic_config(url)
    command.upgrade(config, db_bootstrap.PRE_FACILITY_REVISION)
    engine = sqlalchemy.create_engine(url)
    try:
        insert_request(engine)
        insert_labels(engine)
        insert_link(engine)
        command.upgrade(config, "head")
        assert COLUMN in columns(url)
        assert INDEX in indexes(url)
        assert count(engine, "facilities") == 0
        assert count(engine, "shipments") == 6
        assert scalar(engine, "SELECT COUNT(facility_key) FROM shipments") == 0
        assert count(engine, "tracking_events") == EVENTS
        assert count(engine, "package_shipments") == 1
    finally:
        engine.dispose()


def test_downgrade_with_foreign_keys_on_keeps_events_and_links(tmp_path: Path):
    """The native drop doesn't rebuild shipments, so with foreign keys on
    its events and links survive; a second downgrade is a no-op."""
    url = f"sqlite:///{tmp_path / 'fk.db'}"
    config = db_bootstrap.build_alembic_config(url)
    command.upgrade(config, "head")
    engine = sqlalchemy.create_engine(url)

    def foreign_keys_on(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    sqlalchemy.event.listen(sqlalchemy.engine.Engine, "connect", foreign_keys_on)
    try:
        insert_request(engine)
        insert_labels(engine)
        insert_link(engine)
        insert_facility(engine)
        with engine.begin() as connection:
            connection.execute(
                sqlalchemy.text("UPDATE shipments SET facility_key = :key"),
                {"key": KEY},
            )
        command.downgrade(config, db_bootstrap.PRE_FACILITY_REVISION)
        assert COLUMN not in columns(url)
        assert "facilities.facility_key" not in columns(url)
        assert INDEX not in indexes(url)
        assert count(engine, "tracking_events") == EVENTS
        assert count(engine, "package_shipments") == 1
        command.downgrade(config, db_bootstrap.PRE_FACILITY_REVISION)  # no-op
    finally:
        sqlalchemy.event.remove(sqlalchemy.engine.Engine, "connect", foreign_keys_on)
        engine.dispose()


def test_upgrade_is_idempotent_and_keeps_decisions(tmp_path: Path):
    """Replayed over the table, column and index, the upgrade keeps them
    and every facilities row."""
    url = f"sqlite:///{tmp_path / 'again.db'}"
    config = db_bootstrap.build_alembic_config(url)
    command.upgrade(config, "head")
    engine = sqlalchemy.create_engine(url)
    try:
        insert_labels(engine)
        insert_facility(engine)
        with engine.begin() as connection:
            connection.execute(
                sqlalchemy.text(
                    "UPDATE shipments SET facility_key = :key WHERE id = 2"
                ),
                {"key": KEY},
            )
        command.stamp(config, db_bootstrap.PRE_FACILITY_REVISION)
        command.upgrade(config, "head")
        assert count(engine, "facilities") == 1
        assert scalar(engine, "SELECT facility_key FROM shipments WHERE id = 2") == KEY
        assert INDEX in indexes(url)
    finally:
        engine.dispose()


def test_upgrade_refuses_a_different_existing_column(tmp_path: Path):
    """A facility_key of another type fails the upgrade."""
    url = f"sqlite:///{tmp_path / 'other.db'}"
    config = db_bootstrap.build_alembic_config(url)
    command.upgrade(config, db_bootstrap.PRE_FACILITY_REVISION)
    engine = sqlalchemy.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sqlalchemy.text("ALTER TABLE shipments ADD COLUMN facility_key INTEGER")
            )
    finally:
        engine.dispose()
    with pytest.raises(RuntimeError, match="shipments.facility_key exists"):
        command.upgrade(config, "head")


def test_upgrade_refuses_a_facilities_table_lacking_a_column(tmp_path: Path):
    """A facilities table of another shape fails the upgrade."""
    url = f"sqlite:///{tmp_path / 'lacking.db'}"
    config = db_bootstrap.build_alembic_config(url)
    command.upgrade(config, db_bootstrap.PRE_FACILITY_REVISION)
    engine = sqlalchemy.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sqlalchemy.text(
                    "CREATE TABLE facilities (facility_key VARCHAR(16) PRIMARY KEY, "
                    "category VARCHAR(30))"
                )
            )
    finally:
        engine.dispose()
    with pytest.raises(RuntimeError, match="facilities exists but lacks columns"):
        command.upgrade(config, "head")


def test_bootstrap_stamps_a_current_create_all_schema_head(tmp_path: Path, monkeypatch):
    """A create_all schema from the current models ends at head."""
    url = f"sqlite:///{tmp_path / 'current.db'}"
    engine = sqlalchemy.create_engine(url)
    try:
        ibp.models.Base.metadata.create_all(engine)
        bootstrap(monkeypatch, url)
        assert scalar(engine, "SELECT version_num FROM alembic_version") == (
            head_revision()
        )
        assert COLUMN in columns(url)
    finally:
        engine.dispose()


def test_bootstrap_adopts_pre_facility_create_all_schema(tmp_path: Path, monkeypatch):
    """A create_all schema without the registry is adopted at the revision
    before it, upgraded to head, and keeps its labels."""
    url = f"sqlite:///{tmp_path / 'pre.db'}"
    engine = sqlalchemy.create_engine(url)
    try:
        ibp.models.Base.metadata.create_all(engine)
        with engine.begin() as connection:
            for statement in DROP_FACILITY_REGISTRY:
                connection.execute(sqlalchemy.text(statement))
        assert db_bootstrap.built_revision(columns(url)) == (
            db_bootstrap.PRE_FACILITY_REVISION
        )
        insert_labels(engine)
        bootstrap(monkeypatch, url)
        assert scalar(engine, "SELECT version_num FROM alembic_version") == (
            head_revision()
        )
        assert COLUMN in columns(url) and INDEX in indexes(url)
        assert count(engine, "facilities") == 0
        assert count(engine, "shipments") == 6
    finally:
        engine.dispose()


def test_bootstrap_restores_a_lost_facility_key_with_a_warning(
    tmp_path: Path, monkeypatch
):
    """At head with shipments.facility_key gone, the column is restored
    (empty: a --since re-sync refills it) and the decisions are kept."""
    url = f"sqlite:///{tmp_path / 'lost.db'}"
    command.upgrade(db_bootstrap.build_alembic_config(url), "head")
    engine = sqlalchemy.create_engine(url)
    try:
        insert_labels(engine)
        insert_facility(engine)
        with engine.begin() as connection:
            for statement in DROP_FACILITY_REGISTRY[:2]:
                connection.execute(sqlalchemy.text(statement))
        # alembic's fileConfig takes the log handlers away: record directly.
        warnings: list[str] = []
        monkeypatch.setattr(
            db_bootstrap.logger,
            "warning",
            lambda text, *args: warnings.append(text % args),
        )
        bootstrap(monkeypatch, url)
        assert COLUMN in columns(url) and INDEX in indexes(url)
        assert count(engine, "facilities") == 1
        assert len(warnings) == 1
        assert "lacks shipments.facility_key" in warnings[0]
        assert "re-run the shipment sync with --since" in warnings[0]
    finally:
        engine.dispose()


def test_bootstrap_refuses_a_lost_facilities_table(tmp_path: Path, monkeypatch):
    """Decisions can't be rebuilt: a missing facilities table at head fails
    the bootstrap."""
    url = f"sqlite:///{tmp_path / 'nofacilities.db'}"
    command.upgrade(db_bootstrap.build_alembic_config(url), "head")
    engine = sqlalchemy.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(sqlalchemy.text("DROP TABLE facilities"))
    finally:
        engine.dispose()
    with pytest.raises(RuntimeError, match="lacks columns: facilities"):
        bootstrap(monkeypatch, url)


def migrated(tmp_path: Path) -> sqlalchemy.Engine:
    """An engine on a database built by the migrations."""
    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    command.upgrade(db_bootstrap.build_alembic_config(url), "head")
    return sqlalchemy.create_engine(url)


def created(tmp_path: Path) -> sqlalchemy.Engine:
    """An engine on a database built by create_all."""
    engine = sqlalchemy.create_engine(f"sqlite:///{tmp_path / 'created.db'}")
    ibp.models.Base.metadata.create_all(engine)
    return engine


DECIDED = {"decided_by": "claude", "decided_at": "2026-12-02 12:00:00"}


@pytest.mark.parametrize("build", [migrated, created])
@pytest.mark.parametrize(
    "values, allowed",
    [
        ({}, True),
        ({"suggested_category": "ice"}, True),
        ({"category": "private", **DECIDED}, True),
        (
            {
                "category": "county_jail",
                "facility_name": "Example County Jail",
                "zip5": "77000",
                **DECIDED,
            },
            True,
        ),
        ({"category": "private", "facility_name": "Someone", **DECIDED}, False),
        ({"category": "private", "city": "EXAMPLETON", **DECIDED}, False),
        ({"category": "private", "note": "100 Example Rd", **DECIDED}, False),
        ({"category": "undecided", "note": "x"}, False),
        (
            {
                "category": "county_jail",
                "facility_name": "Example County Jail",
                "zip5": "77000",
                "note": "mail to the jail",
                **DECIDED,
            },
            True,
        ),
        ({"category": "undecided", "decided_at": "2026-12-02 12:00:00"}, False),
        ({"category": "undecided", "decided_by": "claude"}, False),
        ({"category": "undecided", "zip5": "77000"}, False),
        ({"category": "private"}, False),
        ({"category": "ice", **DECIDED}, False),
        ({"category": "ice", "facility_name": "Example Center", **DECIDED}, False),
    ],
)
def test_checks_hold(tmp_path: Path, build, values, allowed):
    """A decision is recorded with who and when; only an institution has a
    name, address or note, and it must have its name and ZIP."""
    engine = build(tmp_path)
    try:
        if allowed:
            insert_facility(engine, **values)
            assert count(engine, "facilities") == 1
        else:
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                insert_facility(engine, **values)
    finally:
        engine.dispose()


@pytest.mark.parametrize("build", [migrated, created])
def test_new_row_defaults_to_undecided(tmp_path: Path, build):
    """The server default category is undecided."""
    engine = build(tmp_path)
    try:
        insert_facility(engine)
        assert scalar(engine, "SELECT category FROM facilities") == "undecided"
    finally:
        engine.dispose()
