# app/infrastructure/sources/xlsx_categories.py
"""Контекст исходных категорий в строках и колонках листа."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from app.application.source_ports import SourceFormatError
from app.domain.xlsx_profile import CAT_COLUMNS
from app.infrastructure.sources.xlsx_structure import ColumnMerges, Header, SheetStructure


@dataclass(frozen=True, slots=True)
class Category:
    name: str
    code: str | None
    level: int


class Categories:
    def __init__(self, config: dict, header: Header, shape: SheetStructure) -> None:
        self.config = config.get("categories") or {}
        self.fields = header.fields
        self.outlines = shape.outlines
        self.levels = self.config.get("columns") or [
            name for name in CAT_COLUMNS if name in self.fields
        ]
        self.mode = self.config.get("mode") or ("columns" if self.levels else "none")
        self.stack: list[Category] = []
        self.groups: list[dict] = []
        self.seen: set[tuple] = set()
        self.merges = None
        if self.mode == "columns":
            if not self.levels or set(self.levels) - self.fields.keys():
                raise SourceFormatError("Настроенные колонки категорий не найдены")
            self.merges = ColumnMerges(
                shape.merges, [self.fields[f] for f in self.levels], header.last
            )
        if self.mode == "hierarchical_rows":
            rule = self.config["group_row_rule"]
            needed = set(rule["required_fields"]) | set(rule["empty_fields"])
            needed.add(self.config.get("name_field", "name"))
            if code_field := self.config.get("code_field"):
                needed.add(code_field)
            if self.config.get("level_method") == "column":
                needed.add(self.config.get("level_field", "category_level"))
            if needed - self.fields.keys():
                raise SourceFormatError("Колонки правила категорий не найдены")

    def is_group(self, raw: dict[str, str | None]) -> bool:
        if self.mode != "hierarchical_rows":
            return False
        rule = self.config["group_row_rule"]
        return all(raw.get(field) for field in rule["required_fields"]) and not any(
            raw.get(field) for field in rule["empty_fields"]
        )

    def push(self, raw: dict[str, str | None], cells: tuple, sheet: str, row: int) -> None:
        name_field = self.config.get("name_field", "name")
        name = raw.get(name_field)
        code = raw.get(self.config.get("code_field"))
        try:
            if self.config.get("level_method", "indent") == "indent":
                cell = cells[self.fields[name_field]]
                depth = Decimal(str(cell.alignment.indent)) / self.config.get("indent_step", 1) + 1
            elif self.config.get("level_method") == "outline":
                depth = Decimal(self.outlines.get(row, 0) + 1)
            else:
                depth = Decimal(raw.get(self.config.get("level_field", "category_level")) or "")
            if not depth.is_finite() or depth != int(depth) or not 1 <= depth <= 32:
                raise InvalidOperation
            level = int(depth)
        except (AttributeError, InvalidOperation) as error:
            raise SourceFormatError(f"{sheet}:{row}: некорректный уровень категории") from error
        if not name or level > len(self.stack) + 1:
            raise SourceFormatError(f"{sheet}:{row}: у категории отсутствует родительский уровень")
        self.stack[level - 1 :] = [Category(name, code, level)]
        self.remember(self.stack, sheet, row, unique=False)

    def for_product(self, raw: dict[str, str | None], sheet: str, row: int) -> list[Category]:
        if self.mode == "sections":
            return self.stack.copy()
        if self.mode == "hierarchical_rows":
            if not self.stack:
                raise SourceFormatError(f"{sheet}:{row}: товар до первой категории")
            return self.stack.copy()
        if self.merges is None:
            return []
        result = []
        for field in self.levels:
            value = self.merges.value(self.fields[field], row, raw.get(field))
            if not value:
                continue
            result.append(Category(value, None, len(result) + 1))
        for n in range(1, len(result) + 1):
            self.remember(result[:n], sheet, row, unique=True)
        return result

    def section(self, name: str, sheet: str, row: int) -> None:
        self.mode = "sections"
        level = 2 if self.stack else 1
        self.stack[level - 1 :] = [Category(name.strip(), None, level)]
        self.remember(self.stack, sheet, row, unique=True)

    def remember(self, path: list[Category], sheet: str, row: int, *, unique: bool) -> None:
        names = [node.name for node in path]
        codes = [node.code for node in path]
        key = (tuple(names), tuple(codes))
        if unique and key in self.seen:
            return
        self.seen.add(key)
        self.groups.append(
            {
                "kind": "category",
                "path": names,
                "codes": codes,
                "sheet": sheet,
                "row": row,
                "level": path[-1].level,
            }
        )
