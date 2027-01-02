import os

from dotenv import load_dotenv

load_dotenv()

# How often the engine takes the steps that are due. As the relay, which
# starts the workflows: with JOBS_RUNNER=inline the cron tick is the floor.
WORKFLOWS_RUN_SECONDS = int(os.getenv("WORKFLOWS_RUN_SECONDS", "60"))
# workflows moved on per run, and a time budget so an inline tick always
# finishes; the rest wait for the next run
WORKFLOWS_RUN_BATCH_SIZE = int(os.getenv("WORKFLOWS_RUN_BATCH_SIZE", "100"))
WORKFLOWS_RUN_MAX_SECONDS = float(os.getenv("WORKFLOWS_RUN_MAX_SECONDS", "20"))
# steps one workflow takes before the others get their turn
WORKFLOWS_STEPS_PER_TURN = int(os.getenv("WORKFLOWS_STEPS_PER_TURN", "10"))
# a step that keeps failing is retried with backoff (1 min, 2, 4...) up to
# this many times, and then the workflow stops there as failed
WORKFLOWS_MAX_ATTEMPTS = int(os.getenv("WORKFLOWS_MAX_ATTEMPTS", "5"))
WORKFLOWS_RETRY_BACKOFF_MAX_SECONDS = int(os.getenv("WORKFLOWS_RETRY_BACKOFF_MAX_SECONDS", "3600"))
# a step whose worker stopped is taken up by another after this
WORKFLOWS_LEASE_SECONDS = int(os.getenv("WORKFLOWS_LEASE_SECONDS", "120"))

# How often reminders and deadlines are looked for (E3.6), how many workflows
# are taken per run, and for how long. One that fails is tried again after
# WORKFLOWS_DEADLINE_RETRY_SECONDS
WORKFLOWS_DEADLINE_SECONDS = int(os.getenv("WORKFLOWS_DEADLINE_SECONDS", "60"))
WORKFLOWS_DEADLINE_BATCH_SIZE = int(os.getenv("WORKFLOWS_DEADLINE_BATCH_SIZE", "100"))
WORKFLOWS_DEADLINE_MAX_SECONDS = float(os.getenv("WORKFLOWS_DEADLINE_MAX_SECONDS", "20"))
WORKFLOWS_DEADLINE_RETRY_SECONDS = int(os.getenv("WORKFLOWS_DEADLINE_RETRY_SECONDS", "300"))
# The platform admins are alerted when the deadline job hasn't finished for
# this long, or for three times WORKFLOWS_DEADLINE_SECONDS when that is longer
# (T3.7.6). With the job switched off (0 there) nobody is alerted
WORKFLOWS_DEADLINE_ALERT_SECONDS = int(os.getenv("WORKFLOWS_DEADLINE_ALERT_SECONDS", "300"))

# --- what one employee may ask for (each is work for the whole API) ---------------
WORKFLOW_SIMULATIONS_PER_MINUTE = int(os.getenv("WORKFLOW_SIMULATIONS_PER_MINUTE", "20"))
# also publishing, and what a form's new version breaks. The builder checks
# again after each save while its list is open
WORKFLOW_CHECKS_PER_MINUTE = int(os.getenv("WORKFLOW_CHECKS_PER_MINUTE", "60"))
# each new delegation sends emails, in the queue of the organisation's others
DELEGATIONS_PER_MINUTE = int(os.getenv("DELEGATIONS_PER_MINUTE", "10"))
DELEGATIONS_PER_HOUR = int(os.getenv("DELEGATIONS_PER_HOUR", "60"))
