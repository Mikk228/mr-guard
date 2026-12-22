"""Проверка зависимостей GitLab MR. Коды выхода 0 — успех, 1 — блокировка, 2 — ошибка."""
import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path

from core.analyzer import EXIT_BLOCKED, EXIT_ERROR, EXIT_OK, check_project, env_int, gitlab_api_url
from core.gitlab import GitLabClient
from core.notifications import notify_old_blockers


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
    token_name = "MR_GUARD_RETRY_TOKEN" if retry else "MR_GUARD_TOKEN"
    token = os.getenv(token_name)
    if not retry and not token:
        token = os.getenv("GITLAB_TOKEN")
    if not retry:
        try:
            args.output.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"Не удалось создать каталог отчётов — {exc}", file=sys.stderr)
            return EXIT_ERROR

    error, results = None, []
    try:
        if not token:
            raise ValueError(f"Укажите {token_name}")
        if not args.project or not args.project.isdecimal() or int(args.project) <= 0:
            raise ValueError("Нужен числовой ID проекта, передайте --project или CI_PROJECT_ID")
        project = int(args.project)
        iid = args.iid
        if args.command == "check":
            if iid is None:
                iid = env_int("CI_MERGE_REQUEST_IID", 0)
            if iid <= 0:
                raise ValueError("Нужен CI_MERGE_REQUEST_IID или --iid")

        client = GitLabClient(gitlab_api_url(), token)
        with closing(client.session):
            if retry:
                client.retry_failed_checks(project)
                return EXIT_OK
            results = check_project(
                client, project, args.output / "analysis.sqlite3", iid=iid,
                sha=os.getenv("CI_MERGE_REQUEST_SOURCE_BRANCH_SHA") or os.getenv("CI_COMMIT_SHA"),
                mode=os.getenv("MR_GUARD_EXPLICIT", "block"),
            )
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
        print(f"Не удалось сохранить отчёт — {exc}", file=sys.stderr)
        return EXIT_ERROR
    if error:
        return EXIT_ERROR

    if args.command == "audit":
        notify_old_blockers(results)

    return EXIT_BLOCKED if any(r["blocked"] for r in results) else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
