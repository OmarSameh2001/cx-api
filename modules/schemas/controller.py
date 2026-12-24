from . import service
from .dto import SchemaList


def list_schemas() -> SchemaList:
    return SchemaList(schemas=list(service.schemas()))
