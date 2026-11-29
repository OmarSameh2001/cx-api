"""scoring (E2.4): scoring config on forms and questions, and grading by hand

Revision ID: f4a5b6c7d8e9
Revises: e3f4a5b6c7d8
Create Date: 2026-11-27 00:00:00.000000

forms.scoring is the draft's form-wide scoring config (the "scored" switch,
grade bands, pass marks, rules for unanswered, hidden and N/A answers,
rounding); form_fields.scoring is a question's points (custom points per
answer, reverse scoring). Both are validated by modules/forms/dto.py and
copied into each version's snapshot on publish, so a submission is always
graded by the config of the version it answered.

submissions.grading holds what a grader entered by hand: points and a comment
per question, and an override of the total with its reason. It is input, not
a result: regrading keeps it. Every column is nullable and nothing is
rewritten: rows without a config read the defaults.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'f4a5b6c7d8e9'
down_revision: Union[str, Sequence[str], None] = 'e3f4a5b6c7d8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('forms', sa.Column('scoring', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column('form_fields', sa.Column('scoring', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column('submissions', sa.Column('grading', postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.drop_column('submissions', 'grading')
    op.drop_column('form_fields', 'scoring')
    op.drop_column('forms', 'scoring')
