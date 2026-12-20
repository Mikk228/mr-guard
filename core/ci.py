"""Проверка зависимостей GitLab MR. Коды выхода 0 — успех, 1 — блокировка, 2 — ошибка."""
import argparse
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path
import requests

from core.analyzer import EXIT_BLOCKED, EXIT_ERROR, EXIT_OK, check_project, env_int, gitlab_api_url
from core.gitlab import GitLabClient


def report(directory, results, error=None):
    suite = ET.Element("testsuite", name="MR Guard", tests=str(len(results) or 1),
                       failures=str(sum(r["blocked"] for r in results)), errors=str(int(bool(error))))
    lines = ["# MR Guard"]
    if error or not results:
        case = ET.SubElement(suite, "testcase", name="GitLab sync", classname="MR Guard")
        if error:
            ET.SubElement(case, "error", message=error).text = error
        lines.append(error or "Нет открытых MR")
    for result in results:
        name = f"!{result['iid']}"
        case = ET.SubElement(suite, "testcase", name=name, classname="MR Guard")
        lines.append(f"## {name} — {'BLOCKED' if result['blocked'] else 'OK'}")
        if result["blocked"]:
            ET.SubElement(case, "failure", message=result["reasons"][0]).text = "\n".join(result["reasons"])
        lines.extend(f"- {reason}" for reason in result["reasons"])
        lines.extend(f"- WARN {warning}" for warning in result["warnings"])
    message = "\n".join(lines) + "\n"
    print(message, end="")
    (directory / "report.md").write_text(message, encoding="utf-8")
    (directory / "report.json").write_text(json.dumps(
        dict(results=results, error=error), ensure_ascii=False, indent=2), encoding="utf-8")
    ET.ElementTree(suite).write(directory / "junit.xml", encoding="utf-8", xml_declaration=True)


def api_request(session, method, url, deadline, data=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Истекло время ожидания MR Guard")

    response = session.request(method, url, json=data, timeout=min(30, remaining), allow_redirects=False)
    if response.status_code not in (200, 202):
        raise RuntimeError(f"MR Guard вернул HTTP {response.status_code}")
    return response.json()


def server_available(url, token, project):
    try:
        response = requests.get(f"{url}/projects/{project}/ready", headers={"X-API-Key": token},
                                timeout=5, allow_redirects=False)
    except requests.exceptions.SSLError:
        raise
    except (requests.ConnectionError, requests.Timeout):
        return False

    if response.status_code in (502, 503, 504):
        return False
    if response.status_code != 200 or response.json().get("ready") is not True:
        raise RuntimeError(f"Ошибка: {response.status_code}")
    return True


def api_url():
    url = os.getenv("MR_GUARD_API_URL", "").strip()
    if not url:
        return ""
    url = url.rstrip("/")
    if not url.endswith("/api/v1"):
        url += "/api/v1"
    return url


def remote_check(url, token, project, iid, sha, mode):
    deadline = time.monotonic() + 3600

    with requests.Session() as session:
        session.headers["X-API-Key"] = token
        data = {"iid": iid, "sha": sha if iid else None, "mode": mode}
        job = api_request(session, "POST", f"{url}/projects/{project}/check", deadline, data)
        job_id = job["job_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", job_id):
            raise ValueError("Неверный ID задания MR Guard")

        job_url = f"{url}/jobs/{job_id}"
        waiting = ("created", "queued", "started", "deferred", "scheduled", "rate_limited", "ready_to_enqueue")
        while True:
            job = api_request(session, "GET", job_url, deadline)
            if job["job_id"] != job_id:
                raise ValueError("ID задания MR Guard не совпадает")
            status = job["status"]
            if status == "finished":
                break
            if status not in waiting:
                raise RuntimeError(f"Статус задания {job_id}: {status}")
            time.sleep(3)

        job = api_request(session, "GET", job_url + "/result", deadline)

    results = job["results"]
    if job["job_id"] != job_id or job["status"] != "finished" or not isinstance(results, list):
        raise ValueError("Некорректный результат MR Guard")

    if iid:
        if len(results) != 1 or results[0]["iid"] != iid:
            raise ValueError("Неверный MR")
        if sha and results[0]["sha"] != sha:
            raise ValueError("Неверный SHA")

    for result in results:
        if type(result["iid"]) is not int or type(result["blocked"]) is not bool:
            raise ValueError("Неверные данные MR")
        if result["blocked"] and not result["reasons"]:
            raise ValueError("Нет причины блокировки")
        for messages in (result["reasons"], result["warnings"]):
            if not isinstance(messages, list) or not all(isinstance(s, str) for s in messages):
                raise ValueError("Неверный формат сообщений")
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "audit", "retrigger"],
                        help="проверить один MR, проверить все или повторить упавшие проверки")
    parser.add_argument("--iid", type=int, help="номер MR в проекте для check")
    parser.add_argument("--project", default=os.getenv("CI_MERGE_REQUEST_PROJECT_ID") or
                        os.getenv("CI_PROJECT_ID") or os.getenv("GITLAB_PROJECT_ID"), help="ID проекта")
    parser.add_argument("--output", type=Path, default=Path(".mr-guard"), help="каталог отчётов и кеша")
    args = parser.parse_args(argv)
    if args.command != "check" and args.iid is not None:
        parser.error("--iid применяется только с check")

    retry = args.command == "retrigger"
    url = api_url()
    if retry:
        url = ""
        token_name = "MR_GUARD_RETRY_TOKEN"
    elif url:
        token_name = "MR_GUARD_API_TOKEN"
    else:
        token_name = "MR_GUARD_TOKEN"
    token = os.getenv(token_name)
    if token_name == "MR_GUARD_TOKEN" and not token:
        token = os.getenv("GITLAB_TOKEN")
    if not retry:
        try:
            args.output.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return EXIT_ERROR

    error, results = None, []
    try:
        if not token:
            raise ValueError(f"Укажи {token_name}")
        if not args.project or not args.project.isdecimal() or int(args.project) <= 0:
            raise ValueError()
        project = int(args.project)
        iid = args.iid
        if args.command == "check":
            if iid is None:
                iid = env_int("CI_MERGE_REQUEST_IID", 0)
            if iid <= 0:
                raise ValueError()

        sha = os.getenv("CI_MERGE_REQUEST_SOURCE_BRANCH_SHA") or os.getenv("CI_COMMIT_SHA")
        mode = os.getenv("MR_GUARD_EXPLICIT", "block")
        auto_switch = os.getenv("MR_GUARD_AUTO_SWITCH", "false").strip().lower() == "true"
        if url and auto_switch and not server_available(url, token, project):
            token = os.getenv("MR_GUARD_TOKEN") or os.getenv("GITLAB_TOKEN")
            if not token:
                raise ValueError("Для локальной проверки нужен MR_GUARD_TOKEN или GITLAB_TOKEN")
            print("Запускаем проверку локально...", file=sys.stderr)
            url = ""

        if url:
            results = remote_check(url, token, project, iid, sha, mode)
        else:
            client = GitLabClient(gitlab_api_url(), token)
            with closing(client.session):
                if retry:
                    client.retry_failed_checks(project)
                    return EXIT_OK
                results = check_project(client, project, args.output / "analysis.sqlite3",
                                        iid=iid, sha=sha, mode=mode)
    except Exception as exc:
        error = re.sub(r"[\x00-\x1f]", " ", f"{type(exc).__name__} — {exc}")
        if token:
            error = error.replace(token, "[MASKED]")
        if retry:
            print(error, file=sys.stderr)
            return EXIT_ERROR

    try:
        report(args.output, results, error)
    except OSError as exc:
        return EXIT_ERROR
    if error:
        return EXIT_ERROR
    return EXIT_BLOCKED if any(r["blocked"] for r in results) else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
