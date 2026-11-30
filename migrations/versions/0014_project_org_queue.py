"""Store durable registration jobs for newly created projects."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_project_org_queue"
down_revision: str | None = "0013_optional_case_count"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Revision 0001 bootstraps fresh databases from current SQLAlchemy metadata.
    op.create_table(
        "project_organization_registrations",
        sa.Column("project_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("organization_ref", sa.String(64), nullable=True, unique=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("blocked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "next_attempt_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_project_org_registration_due",
        "project_organization_registrations",
        ["next_attempt_at", "project_id"],
        postgresql_where=sa.text("organization_ref IS NULL AND NOT blocked"),
        if_not_exists=True,
    )


def downgrade() -> None:
    rows = op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM project_organization_registrations)"
    )).scalar_one()
    if rows:
        raise RuntimeError("Retain registration jobs and confirmed organization links.")
    op.drop_table("project_organization_registrations")
