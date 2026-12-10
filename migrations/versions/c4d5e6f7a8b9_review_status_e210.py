"""review status on submissions (E2.10, T2.10.13)

Revision ID: c4d5e6f7a8b9
Revises: b3c4d5e6f7a8
Create Date: 2026-12-09 00:00:00.000000

A finished response can be reviewed: in review, approved or rejected, with
the person reviewing it and a due date. `status` (in progress, submitted,
late, expired) is left as it is: attempts, deadlines and expiry depend on it.

- submissions.review_status: null (not reviewed), in_review, approved or
  rejected.
- review_assignee_id: who reviews it (employees, null when they're deleted).
- review_due_at: when the review is due; overdue is worked out, not stored.
- reviewed_at, reviewed_by: the last decision and who made it.
- review_reason: why it was rejected (or reopened).
- an index on (form_id, review_status) for the submissions list's filter.

Every column is nullable, so nothing existing changes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c4d5e6f7a8b9'
down_revision: Union[str, Sequence[str], None] = 'b3c4d5e6f7a8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

T = 'submissions'


def upgrade() -> None:
    op.add_column(T, sa.Column('review_status', sa.String(length=16), nullable=True))
    op.add_column(T, sa.Column('review_assignee_id', sa.Integer(), nullable=True))
    op.add_column(T, sa.Column('review_due_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column('reviewed_by', sa.Integer(), nullable=True))
    op.add_column(T, sa.Column('review_reason', sa.Text(), nullable=True))
    op.create_foreign_key(
        'fk_submissions_review_assignee', T, 'employees', ['review_assignee_id'], ['id'], ondelete='SET NULL',
    )
    op.create_foreign_key(
        'fk_submissions_reviewed_by', T, 'employees', ['reviewed_by'], ['id'], ondelete='SET NULL',
    )
    op.create_index('ix_submissions_review_assignee_id', T, ['review_assignee_id'])
    op.create_index('ix_submissions_form_review_status', T, ['form_id', 'review_status'])
    op.create_check_constraint(
        'ck_submissions_review_status', T,
        "review_status IS NULL OR review_status IN ('in_review', 'approved', 'rejected')",
    )


def downgrade() -> None:
    op.drop_constraint('ck_submissions_review_status', T, type_='check')
    op.drop_index('ix_submissions_form_review_status', table_name=T)
    op.drop_index('ix_submissions_review_assignee_id', table_name=T)
    op.drop_constraint('fk_submissions_reviewed_by', T, type_='foreignkey')
    op.drop_constraint('fk_submissions_review_assignee', T, type_='foreignkey')
    for column in ('review_reason', 'reviewed_by', 'reviewed_at', 'review_due_at', 'review_assignee_id', 'review_status'):
        op.drop_column(T, column)
