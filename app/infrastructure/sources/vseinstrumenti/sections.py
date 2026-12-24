# app/infrastructure/sources/vseinstrumenti/sections.py
"""Восстановление дерева из шапки принятого архива, включая пустые узлы."""

from pathlib import Path

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.vseinstrumenti.catalog_parser import clear_element, events


def section_rows(nodes):
    paths = {}
    for key in nodes:
        path = []
        seen = set()
        current = key
        while current:
            if current in seen or current not in nodes or len(seen) >= 100:
                raise SourceFormatError("Цикл или отсутствующий родитель рубрики ВИ")
            seen.add(current)
            parent, name = nodes[current]
            if not name or len(name) > 240:
                raise SourceFormatError("Не распознано название рубрики ВИ")
            path.append(name)
            current = parent
        paths[key] = dict(node=key, parent=nodes[key][0], path=list(reversed(path)))
    return list(paths.values())


def read_sections(path: Path) -> list[dict]:
    nodes = {}
    with events(path) as stream:
        for _, elem in stream:
            if elem.tag == "offer":
                break
            if elem.tag == "category":
                key = elem.get("id")
                if not key or key in nodes:
                    raise SourceFormatError("Неуникальный ID рубрики ВИ")
                nodes[key] = (elem.get("parentId") or None, (elem.text or "").strip())
                clear_element(elem)
    return section_rows(nodes)
