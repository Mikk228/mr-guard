import logging
import os
import requests
from redis import Redis
from redis.exceptions import WatchError
from rq import Queue, Retry
from rq.job import JobStatus

from core.gitlab import GitLabError, RETRY_STATUSES

worker_log = logging.getLogger("rq.worker")

host = "redis://localhost:6379/0"
job_timeout = int(os.getenv("JOB_TIMEOUT", "600"))
result_ttl = int(os.getenv("RESULT_TTL", "86400"))
failure_ttl = int(os.getenv("FAILURE_TTL", "604800"))
if job_timeout <= 0:
    raise ValueError()
if result_ttl <= 0 or failure_ttl <= 0:
    raise ValueError("RESULT_TTL и FAILURE_TTL должны быть больше нуля")


def get_queue() -> Queue:
    url = os.getenv("REDIS_URL", host)
    redis = Redis.from_url(url)
    return Queue("mr-guard", connection=redis)


def expire_active_key(job, connection, ttl):
    key = job.meta.get("active_key")
    if not key:
        return

    with connection.pipeline() as pipe:
        try:
            pipe.watch(key)
            if pipe.get(key) == job.id.encode():
                pipe.multi()
                pipe.expire(key, ttl)
                pipe.execute()
        except WatchError:
            return


def check_success(job, connection, result):
    expire_active_key(job, connection, job.result_ttl)


def check_stopped(job, connection):
    expire_active_key(job, connection, job.failure_ttl)


def can_retry(error):
    if isinstance(error, GitLabError):
        if error.status in RETRY_STATUSES:
            return True
        if error.status == 0:
            error = error.__cause__

    if isinstance(error, requests.HTTPError) and error.response is not None:
        return error.response.status_code in RETRY_STATUSES

    if isinstance(error, (requests.Timeout, requests.ConnectionError)):
        return not isinstance(error, requests.exceptions.SSLError)
    return False


def check_retry(job, connection, exc_type, error, traceback):
    reason = type(error).__name__
    if isinstance(error, GitLabError):
        reason = f"GitLab API {error.status}"

    if not can_retry(error):
        job.retries_left = 0
    if job.should_retry:
        worker_log.warning(f"Задание {job.id}: {reason}, повтор через {job.get_retry_interval()} сек.")
    else:
        worker_log.error(f"Задание {job.id}: {reason}, повторов больше нет")
        expire_active_key(job, connection, job.failure_ttl)


def enqueue_check(project_id: int, iid: int | None = None, sha: str | None = None, mode: str = "block") -> str:
    queue = get_queue()
    key = f"{queue.name}:active:{project_id}:{iid}:{sha}:{mode}"
    finished = (JobStatus.FINISHED, JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED)

    with queue.connection.pipeline() as pipe:
        while True:
            try:
                pipe.watch(key)
                job_id = pipe.get(key)
                if job_id:
                    job = queue.fetch_job(job_id.decode())
                    if job and job.get_status(refresh=False) not in finished:
                        return job.id

                pipe.multi()
                job = queue.enqueue_call(
                    "workers.tasks.check_project",
                    args=(project_id, iid, sha, mode),
                    timeout=job_timeout,
                    result_ttl=result_ttl,
                    failure_ttl=failure_ttl,
                    meta={"active_key": key},
                    retry=Retry(max=3, interval=[30, 60, 120]),
                    on_success=check_success,
                    on_failure=check_retry,
                    on_stopped=check_stopped,
                    pipeline=pipe,
                )
                pipe.set(key, job.id)
                pipe.execute()
                return job.id
            except WatchError:
                continue
