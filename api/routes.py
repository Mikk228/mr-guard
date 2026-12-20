from fastapi import APIRouter, Depends, HTTPException, Request, Response
from redis.exceptions import RedisError

from api.auth import check_project_access, check_token
from api.schemas import CheckRequest
from workers.queue import enqueue_check, get_queue


router = APIRouter(prefix="/api/v1")

@router.get("/projects/{project_id}/ready", dependencies=[Depends(check_project_access)])
def project_ready(project_id: int):
    try:
        get_queue().connection.ping()
    except RedisError:
        raise HTTPException(status_code=503)
    return {"ready": True}


@router.post("/projects/{project_id}/check", status_code=202, dependencies=[Depends(check_project_access)])
def check_project(project_id: int, data: CheckRequest):
    try:
        job_id = enqueue_check(project_id, data.iid, data.sha, data.mode)
    except RedisError:
        raise HTTPException(status_code=503)

    return {"job_id": job_id}


def get_job(request: Request, job_id: str):
    check_token(request)
    letters_and_digits = job_id.replace("-", "").replace("_", "")
    if not letters_and_digits.isascii() or not letters_and_digits.isalnum():
        raise HTTPException(status_code=422, detail="Неверный ID задания")

    try:
        job = get_queue().fetch_job(job_id)
    except RedisError:
        raise HTTPException(status_code=503)

    if job is None:
        raise HTTPException(status_code=404)

    # В enqueue_check первым аргументом передаём ID проекта (иначе может быть такое что мы выдадим комуто чужой проект)
    project_id = job.args[0]
    check_project_access(request, project_id)
    return job


@router.get("/jobs/{job_id}")
def job_status(request: Request, job_id: str):
    job = get_job(request, job_id)
    return {"job_id": job.id, "status": job.get_status(refresh=False)}


@router.get("/jobs/{job_id}/result")
def job_result(request: Request, job_id: str, response: Response):
    job = get_job(request, job_id)
    status = job.get_status(refresh=False)

    if status in ("failed", "stopped", "canceled"):
        response.status_code = 409
        return {"job_id": job.id, "status": status}

    if status != "finished":
        response.status_code = 202
        return {"job_id": job.id, "status": status}

    try:
        results = job.return_value()
    except RedisError:
        raise HTTPException(status_code=503)

    if results is None:
        raise HTTPException(status_code=410)

    return {"job_id": job.id, "status": status, "results": results}
