import os
from dotenv import load_dotenv
from rq import SimpleWorker, Worker
from rq.worker_pool import WorkerPool

from workers.queue import get_queue
from config.settings import PROJECT_ROOT, worker_count


def main():
    load_dotenv(PROJECT_ROOT / ".env")

    queue = get_queue()
    pool = WorkerPool(
        [queue],
        connection=queue.connection,
        num_workers=worker_count(),
        worker_class=SimpleWorker if os.name == "nt" else Worker,
    )
    pool.start()


if __name__ == "__main__":
    main()
