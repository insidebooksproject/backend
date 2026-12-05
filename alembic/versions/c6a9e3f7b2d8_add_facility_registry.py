"""Add the facilities table and shipments.facility_key

Revision ID: c6a9e3f7b2d8
Revises: f4c2a8e6b1d3
Create Date: 2026-12-04 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c6a9e3f7b2d8'
down_revision: Union[str, None] = 'f4c2a8e6b1d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# models.FACILITY_CATEGORIES as of this revision.
CATEGORIES = (
    'undecided',
    'tdcj',
    'federal',
    'county_jail',
    'ice',
    'state_prison',
    'other_institution',
    'private',
)
INDEX = 'ix_shipments_facility_key'


def category_type() -> sa.types.TypeEngine:
    """The category column type: VARCHAR(30), no CHECK (checked in code)."""
    return sa.Enum(
        *CATEGORIES, name='facility_category_enum', native_enum=False, length=30
    )


def facilities_columns() -> list[sa.Column]:
    """The columns of ``facilities`` as of this revision."""
    return [
        sa.Column('facility_key', sa.String(length=16), nullable=False),
        sa.Column(
            'category', category_type(), server_default='undecided', nullable=False
        ),
        sa.Column('suggested_category', category_type(), nullable=True),
        sa.Column('facility_name', sa.String(length=80), nullable=True),
        sa.Column('address_line', sa.String(length=100), nullable=True),
        sa.Column('city', sa.String(length=50), nullable=True),
        sa.Column('state', sa.String(length=2), nullable=True),
        sa.Column('zip5', sa.String(length=5), nullable=True),
        sa.Column('decided_by', sa.String(length=20), nullable=True),
        # TZDateTime is a TypeDecorator over DateTime(timezone=True)
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('note', sa.String(length=200), nullable=True),
        sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    ]


def existing_columns(table: str) -> dict[str, dict]:
    """The columns ``table`` has now (none known in offline mode, or if it
    doesn't exist)."""
    if context.is_offline_mode():
        return {}
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(table):
        return {}
    return {found['name']: found for found in inspector.get_columns(table)}


def has_table(table: str) -> bool:
    """Whether ``table`` exists (never known in offline mode)."""
    if context.is_offline_mode():
        return False
    return sa.inspect(op.get_bind()).has_table(table)


def has_index() -> bool:
    """Whether ``shipments`` has the facility key index (never known in
    offline mode)."""
    if context.is_offline_mode():
        return False
    return any(
        index['name'] == INDEX
        for index in sa.inspect(op.get_bind()).get_indexes('shipments')
    )


def upgrade() -> None:
    """Upgrade schema.

    Each step runs only if needed, as ``db_bootstrap`` replays revisions
    over schemas ``create_all`` already built: the ``facilities`` table (one
    already there must have every column of this revision), the nullable
    ``shipments.facility_key`` (one already there must be a nullable string)
    and its index. There is no data step: the migration has no addresses to
    key, so the keys are filled by the next ``ibp-shipment-sync --since``
    re-sync (``scripts/shipment-sync/README.md``). Adding a NULL column only
    changes metadata; the index reads every label once.
    """
    if not has_table('facilities'):
        op.create_table(
            'facilities',
            *facilities_columns(),
            sa.PrimaryKeyConstraint('facility_key', name=op.f('pk_facilities')),
            sa.CheckConstraint(
                "(category = 'undecided' AND decided_by IS NULL AND decided_at IS NULL)"
                " OR (category <> 'undecided' AND decided_by IS NOT NULL"
                " AND decided_at IS NOT NULL)",
                name=op.f('ck_facilities_decision_recorded'),
            ),
            sa.CheckConstraint(
                "category NOT IN ('undecided', 'private') OR (facility_name IS NULL"
                " AND address_line IS NULL AND city IS NULL AND state IS NULL"
                " AND zip5 IS NULL AND note IS NULL)",
                name=op.f('ck_facilities_address_only_for_institutions'),
            ),
            sa.CheckConstraint(
                "category IN ('undecided', 'private') OR "
                "(facility_name IS NOT NULL AND zip5 IS NOT NULL)",
                name=op.f('ck_facilities_institution_named'),
            ),
        )
    else:
        found = existing_columns('facilities')
        lacking = [c.name for c in facilities_columns() if c.name not in found]
        if lacking:
            raise RuntimeError(
                f"facilities exists but lacks columns: {', '.join(lacking)}"
            )

    found_key = existing_columns('shipments').get('facility_key')
    if found_key is None:
        op.add_column(
            'shipments',
            sa.Column('facility_key', sa.String(length=16), nullable=True),
        )
    elif not isinstance(found_key['type'], sa.String) or not found_key['nullable']:
        raise RuntimeError(
            f"shipments.facility_key exists but is not VARCHAR(16) NULL: found "
            f"{found_key['type']}{'' if found_key['nullable'] else ' NOT NULL'}"
        )
    if not has_index():
        op.create_index(op.f(INDEX), 'shipments', ['facility_key'])


def downgrade() -> None:
    """Downgrade schema.

    Loses every decision (the backup taken before the upgrade keeps them).
    The index goes first, since SQLite can't drop an indexed column; the
    column is dropped natively on SQLite (no batch rebuild of ``shipments``,
    whose cascade would empty ``tracking_events`` and ``package_shipments``
    with foreign keys on). Each step runs only if there is something to
    drop.
    """
    if context.is_offline_mode() or has_index():
        op.drop_index(op.f(INDEX), table_name='shipments')
    found = existing_columns('shipments')
    if not found or 'facility_key' in found:
        if op.get_context().dialect.name == 'sqlite':
            op.execute('ALTER TABLE shipments DROP COLUMN facility_key')
        else:
            op.drop_column('shipments', 'facility_key')
    if context.is_offline_mode() or has_table('facilities'):
        op.drop_table('facilities')
