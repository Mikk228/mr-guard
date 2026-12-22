"""Объединение результатов исходных анализаторов для отчёта CI."""
from core.Analitic.explicit_dependencies import explicit_links
from core.Analitic.mr_blocking import dependency_reasons


def evaluate(mrs, index, mode="block"):
    """Принимает MR в порядке snapshot(), от старых к новым.

    Ссылки из описания проверяются по всему списку. Для зависимостей
    в коде учитываются только определения из уже обработанных MR.
    """
    if mode not in {"block", "warn", "off"}:
        raise ValueError(f"Неизвестный режим явных зависимостей — {mode}")
    results = []
    for iid, reasons in dependency_reasons((iid, index[iid]) for iid in mrs):
        mr = mrs[iid]
        warnings = []
        if mode != "off":
            for other in explicit_links(mr):
                if other != iid and other in mrs:
                    target = warnings if mode == "warn" else reasons
                    target.append(f"!{other} — ссылка в описании")

        try:
            author_email = mr["author"]["public_email"]
            if not isinstance(author_email, str) or not author_email.strip():
                author_email = None
            else:
                author_email = author_email.strip()
        except (KeyError, TypeError):
            author_email = None

        results.append(dict(
            iid=iid,
            id=mr["id"],
            sha=mr["sha"],
            created_at=mr.get("created_at"),
            author_email=author_email,
            web_url=mr.get("web_url"),
            blocked=bool(reasons),
            reasons=sorted(set(reasons)),
            warnings=warnings
        ))

    return results
