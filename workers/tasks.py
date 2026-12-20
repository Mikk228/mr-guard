import os
from contextlib import closing
from rq import Retry, get_current_job

from core.analyzer import check_project as analyze_project, gitlab_api_url
from core.gitlab import GitLabClient
from workers.queue import get_queue, job_timeout


def check_project(project_id: int, iid: int | None = None, sha: str | None = None, mode: str = "block") -> list[dict] | Retry:
    token = os.getenv("MR_GUARD_TOKEN") or os.getenv("GITLAB_TOKEN")
    if not token:
        raise ValueError()

    job = get_current_job()
    redis = job.connection if job else get_queue().connection
    timeout = (job.timeout if job else job_timeout) + 60
    lock = redis.lock(f"mr-guard:lock:{project_id}", timeout=timeout)

    if not lock.acquire(blocking=False):
        return Retry(max=timeout // 10 + 2, interval=10)

    try:
        client = GitLabClient(gitlab_api_url(), token)
        with closing(client.session):
            return analyze_project(client, project_id, iid=iid, sha=sha, mode=mode)
    finally:
        lock.release()
