"""Data retention (T2.10.24) has no table of its own.

Its settings are columns of `Organisation` (retention_days, retention_action)
and the mark it leaves on a response is `Submission.anonymised_at`. What the
job did is recorded in the audit log, which retention never touches.
"""
