"""submissions know their organisation (E3.2, T3.2.3)

Revision ID: 7a8b9c0d1e2f
Revises: 6f7a8b9c0d1e
Create Date: 2026-12-23 12:00:00.000000

- submissions.organisation_id: whose form it answers, for the row-level
  security policy in the next migration. Existing rows are filled from their
  form.
- A trigger fills it from the form, whatever the insert says. So the app can't
  file a response under another organisation, and an API deployed before the
  column existed keeps working. It also runs when a response is moved to
  another form, which would otherwise leave it under the old organisation.

It is sent to the database in one go, and nobody can read or write submissions
until it commits, so it must stay short. If a table is busy for half a second
it gives up and changes nothing: run it again. (Half a second is less than
Postgres's deadlock_timeout, so this gives up before a live request would.)
If the connection drops before the commit, the database undoes it after five
seconds instead of keeping the table locked.
"""
from typing import Sequence, Union

from alembic import op

revision: str = '7a8b9c0d1e2f'
down_revision: Union[str, Sequence[str], None] = '6f7a8b9c0d1e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The function runs as whoever inserts. For cx_app another organisation's
    # form is hidden, so it is refused just like a form that doesn't exist.
    op.execute("""
SET LOCAL lock_timeout = '500ms';
SET LOCAL idle_in_transaction_session_timeout = '5s';

CREATE FUNCTION public.submissions_set_organisation() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
  SELECT f.organisation_id INTO NEW.organisation_id FROM public.forms f WHERE f.id = NEW.form_id;
  IF NEW.organisation_id IS NULL THEN
    RAISE EXCEPTION 'submission for a form that does not exist' USING ERRCODE = 'foreign_key_violation';
  END IF;
  RETURN NEW;
END $$;

ALTER TABLE public.submissions ADD COLUMN organisation_id integer;
UPDATE public.submissions s SET organisation_id = f.organisation_id FROM public.forms f WHERE f.id = s.form_id;
ALTER TABLE public.submissions
  ALTER COLUMN organisation_id SET NOT NULL,
  ADD CONSTRAINT submissions_organisation_id_fkey FOREIGN KEY (organisation_id) REFERENCES public.organisations (id);
CREATE INDEX ix_submissions_organisation_id ON public.submissions (organisation_id);

CREATE TRIGGER submissions_set_organisation
  BEFORE INSERT OR UPDATE OF form_id, organisation_id ON public.submissions
  FOR EACH ROW EXECUTE FUNCTION public.submissions_set_organisation()
""")


def downgrade() -> None:
    # the index and the foreign key go with the column
    op.execute("""
SET LOCAL lock_timeout = '500ms';
SET LOCAL idle_in_transaction_session_timeout = '5s';
DROP TRIGGER submissions_set_organisation ON public.submissions;
DROP FUNCTION public.submissions_set_organisation();
ALTER TABLE public.submissions DROP COLUMN organisation_id
""")
