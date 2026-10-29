"""RQ worker entry point: `python -m app.worker`.

Jobs arrive in Step 6 (WhatsApp processing). RQ forks a child per job, so it only runs on
Linux/macOS — fine here because the worker lives in a Linux container.
"""

import logging

from redis import Redis
from rq import Queue, Worker

from app.config import get_settings

QUEUE_NAMES = ["default"]


def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    conn = Redis.from_url(settings.redis_url)
    queues = [Queue(name, connection=conn) for name in QUEUE_NAMES]
    # with_scheduler: enables enqueue_in()/enqueue_at(), needed later for draft expiry.
    Worker(queues, connection=conn).work(with_scheduler=True)


if __name__ == "__main__":
    main()
