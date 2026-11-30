"""What assignments want to know from other modules (registered on import)."""

from modules.notifications import service as notifications

from . import service

for _template in (service.INVITATION, service.INVITATION_DUE):
    notifications.on_result(_template, service.record_email_result)
