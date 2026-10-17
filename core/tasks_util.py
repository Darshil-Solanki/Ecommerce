import logging

logger = logging.getLogger(__name__)


def enqueue(task, *args) -> None:
    """Queue a background job. The caller's work is already committed, so a broker outage must
    not fail the request (and make Stripe retry the webhook); it is logged for follow-up."""
    try:
        task.delay(*args)
    except Exception:
        logger.exception("Could not queue %s%s", task.name, args)
