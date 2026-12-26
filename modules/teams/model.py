"""The per-organisation Teams webhook (T3.6.7) has no table of its own.

It is two columns of `Organisation`: teams_webhook_encrypted (the URL,
encrypted and sealed to the organisation, see common.services.secrets) and
teams_webhook_hint (its last four characters, for showing it masked).
"""
