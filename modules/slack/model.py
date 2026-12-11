"""The per-organisation Slack webhook (T2.10 step 9) has no table of its own.

It is two columns of `Organisation`: slack_webhook_encrypted (the URL,
encrypted and sealed to the organisation, see common.services.secrets) and
slack_webhook_hint (its last four characters, for showing it masked).
"""
