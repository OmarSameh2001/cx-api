from . import service
from .dto import SystemHealthRead


def health() -> SystemHealthRead:
    return service.read()
