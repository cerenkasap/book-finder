"""The notification service: takes "notify" jobs from the queue and pings your phone.

    python -m bookfinder.notifier_service

It knows nothing about books or Claude. A notification is a title and a message that some
other service put in the queue.
"""

from __future__ import annotations

from bookfinder import tracing
from bookfinder.config import settings
from bookfinder.integrations.notify import log_undelivered, send_push
from bookfinder.storage.job_queue import NOTIFY, PostgresJobQueue
from bookfinder.worker import stop_on_sigterm, work_forever


def main() -> None:
    stop = stop_on_sigterm()
    tracing.setup("notifier")
    if not settings.database_url:
        raise SystemExit("Set BOOKFINDER_DATABASE_URL")
    work_forever(PostgresJobQueue(settings.database_url), NOTIFY, send_push, log_undelivered, stop)


if __name__ == "__main__":
    main()
