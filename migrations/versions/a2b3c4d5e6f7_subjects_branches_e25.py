"""customers, branches and subjects (E2.5)

Revision ID: a2b3c4d5e6f7
Revises: f4a5b6c7d8e9
Create Date: 2026-11-29 00:00:00.000000

- submissions.subject_employee_id and subject_unit_id: the employee and the
  branch (unit) a response is about (T2.5.1). Set from a signed prefilled
  link or picked by a signed-in respondent. The employee is cleared if the
  employee is deleted; a unit that responses are about can't be deleted
  (deactivate it instead), so a branch's history is never lost.
  subject_source says where they came from: "link" (fixed) or "picked" (the
  respondent may change it while the response is a draft).
- units.head_employee_id: the unit's optional head (T2.5.2), cleared if that
  employee is deleted.
- employees.manager_id is cleared when the manager is deleted, instead of
  blocking the delete (T2.5.3).
- units.external_id and employees.external_id are unique per organisation
  instead of across the platform: a platform-wide check told one
  organisation which ids another one uses. Every existing value is null.
- form_customer_assignments: a form assigned to a customer, who answers it
  through a personal link (T2.5.7). It records the response once answered.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'a2b3c4d5e6f7'
down_revision: Union[str, Sequence[str], None] = 'f4a5b6c7d8e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('submissions', sa.Column('subject_employee_id', sa.Integer(), nullable=True))
    op.add_column('submissions', sa.Column('subject_unit_id', sa.Integer(), nullable=True))
    op.add_column('submissions', sa.Column('subject_source', sa.String(length=8), nullable=True))
    op.create_foreign_key(
        'submissions_subject_employee_id_fkey', 'submissions', 'employees',
        ['subject_employee_id'], ['id'], ondelete='SET NULL',
    )
    op.create_foreign_key(
        'submissions_subject_unit_id_fkey', 'submissions', 'units', ['subject_unit_id'], ['id'],
    )
    op.create_index('ix_submissions_subject_employee_id', 'submissions', ['subject_employee_id'])
    op.create_index('ix_submissions_subject_unit_id', 'submissions', ['subject_unit_id'])

    op.add_column('units', sa.Column('head_employee_id', sa.Integer(), nullable=True))
    op.create_foreign_key(
        'units_head_employee_id_fkey', 'units', 'employees',
        ['head_employee_id'], ['id'], ondelete='SET NULL',
    )
    op.create_index('ix_units_head_employee_id', 'units', ['head_employee_id'])

    op.drop_constraint('employees_manager_id_fkey', 'employees', type_='foreignkey')
    op.create_foreign_key(
        'employees_manager_id_fkey', 'employees', 'employees',
        ['manager_id'], ['id'], ondelete='SET NULL',
    )

    op.drop_index('ix_units_external_id', table_name='units')
    op.create_unique_constraint(
        'uq_units_organisation_id_external_id', 'units', ['organisation_id', 'external_id'],
    )
    op.drop_index('ix_employees_external_id', table_name='employees')
    op.create_unique_constraint(
        'uq_employees_organisation_id_external_id', 'employees', ['organisation_id', 'external_id'],
    )

    op.create_table(
        'form_customer_assignments',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(),
                  sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('form_id', sa.Integer(), sa.ForeignKey('forms.id', ondelete='CASCADE'), nullable=False),
        sa.Column('customer_id', sa.Integer(),
                  sa.ForeignKey('customers.id', ondelete='CASCADE'), nullable=False),
        sa.Column('assigned_by', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL')),
        sa.Column('assigned_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('due_at', sa.DateTime(timezone=True)),
        sa.Column('submission_id', sa.Integer(), sa.ForeignKey('submissions.id', ondelete='SET NULL')),
        sa.Column('answered_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('form_id', 'customer_id', name='uq_form_customer_assignments_form_customer'),
    )
    op.create_index('ix_form_customer_assignments_customer_id', 'form_customer_assignments', ['customer_id'])
    op.create_index(
        'ix_form_customer_assignments_org_form', 'form_customer_assignments', ['organisation_id', 'form_id'],
    )


def downgrade() -> None:
    op.drop_index('ix_form_customer_assignments_org_form', table_name='form_customer_assignments')
    op.drop_index('ix_form_customer_assignments_customer_id', table_name='form_customer_assignments')
    op.drop_table('form_customer_assignments')

    op.drop_constraint('uq_employees_organisation_id_external_id', 'employees', type_='unique')
    op.create_index('ix_employees_external_id', 'employees', ['external_id'], unique=True)
    op.drop_constraint('uq_units_organisation_id_external_id', 'units', type_='unique')
    op.create_index('ix_units_external_id', 'units', ['external_id'], unique=True)

    op.drop_constraint('employees_manager_id_fkey', 'employees', type_='foreignkey')
    op.create_foreign_key('employees_manager_id_fkey', 'employees', 'employees', ['manager_id'], ['id'])

    op.drop_index('ix_units_head_employee_id', table_name='units')
    op.drop_constraint('units_head_employee_id_fkey', 'units', type_='foreignkey')
    op.drop_column('units', 'head_employee_id')

    op.drop_index('ix_submissions_subject_unit_id', table_name='submissions')
    op.drop_index('ix_submissions_subject_employee_id', table_name='submissions')
    op.drop_constraint('submissions_subject_unit_id_fkey', 'submissions', type_='foreignkey')
    op.drop_constraint('submissions_subject_employee_id_fkey', 'submissions', type_='foreignkey')
    op.drop_column('submissions', 'subject_source')
    op.drop_column('submissions', 'subject_unit_id')
    op.drop_column('submissions', 'subject_employee_id')
