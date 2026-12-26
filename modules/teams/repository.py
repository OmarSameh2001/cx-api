from typing import Optional

from sqlalchemy.orm import Session

from modules.organisations.model import Organisation


def get_organisation(db: Session, organisation_id: int) -> Optional[Organisation]:
    return db.get(Organisation, organisation_id)
