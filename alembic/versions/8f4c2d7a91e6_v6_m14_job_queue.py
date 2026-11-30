"""v6 m14 job queue and digest recipients

V6-20's durable delivery record (Recorded decision D9, C): one row per job on
`job_queue`, claimed with a lease instead of the destructive `BRPOP`, and one row
per digest recipient on `digest_recipients`. The partial unique index over the
live states is D9's producer-suppression rule — a producer's insert conflicts
with a `queued`, `processing` or `dead` row for the same key and writes nothing —
while settled rows accumulate until the 30-day purge.

Both tables are inert at this revision: no producer, consumer or route reads or
writes them, and the `queue:jobs` behaviour is unchanged until the mechanism is
switched on.

Revision ID: 8f4c2d7a91e6
Revises: c1f4a7d29b30
Create Date: 2026-11-30 10:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "8f4c2d7a91e6"
down_revision: Union[str, Sequence[str], None] = "c1f4a7d29b30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: The states a row can be in while it still owns its key (D9 §8.4).
LIVE_STATES = "state IN ('queued', 'processing', 'dead')"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "job_queue",
        sa.Column("type", sa.String(length=32), nullable=False),
        sa.Column("natural_key", sa.String(length=255), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("not_before", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_owner", sa.String(length=255), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "state IN ('queued', 'processing', 'done', 'dead')",
            name="ck_job_queue_state",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    # One live row per (type, natural key): the producer's insert conflicts
    # instead of adding a second run, and a settled row stops owning the key.
    op.create_index(
        "uq_job_queue_type_natural_key_live",
        "job_queue",
        ["type", "natural_key"],
        unique=True,
        postgresql_where=sa.text(LIVE_STATES),
        sqlite_where=sa.text(LIVE_STATES),
    )
    # The claim query orders due rows by `not_before`; the purge reads settled
    # rows by `finished_at`.
    op.create_index(
        "idx_job_queue_due", "job_queue", ["state", "not_before"], unique=False
    )
    op.create_index(
        "idx_job_queue_settled", "job_queue", ["state", "finished_at"], unique=False
    )

    op.create_table(
        "digest_recipients",
        sa.Column("company_id", sa.Uuid(), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recipient", sa.String(length=320), nullable=True),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'sending', 'sent', 'dead')",
            name="ck_digest_recipients_state",
        ),
        sa.ForeignKeyConstraint(
            ["company_id"], ["companies.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        # The address is nullable because it is cleared once the row is `sent`;
        # while it is pending or sending, this is what stops two rows for the
        # same recipient in one period.
        sa.UniqueConstraint(
            "company_id",
            "period_start",
            "recipient",
            name="uq_digest_recipients_period_recipient",
        ),
    )
    op.create_index(
        "idx_digest_recipients_period",
        "digest_recipients",
        ["company_id", "period_start"],
        unique=False,
    )
    op.create_index(
        "idx_digest_recipients_created_at",
        "digest_recipients",
        ["created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "idx_digest_recipients_created_at", table_name="digest_recipients"
    )
    op.drop_index("idx_digest_recipients_period", table_name="digest_recipients")
    op.drop_table("digest_recipients")
    op.drop_index("idx_job_queue_settled", table_name="job_queue")
    op.drop_index("idx_job_queue_due", table_name="job_queue")
    op.drop_index("uq_job_queue_type_natural_key_live", table_name="job_queue")
    op.drop_table("job_queue")
