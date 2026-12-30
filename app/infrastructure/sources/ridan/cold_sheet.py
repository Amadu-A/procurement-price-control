# app/infrastructure/sources/ridan/cold_sheet.py
"""Совместное чтение формул, форматов, результатов и областей действия заголовков XLSX."""

from dataclasses import dataclass, field

from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .cold_base import Record, clean, money


@dataclass
class Sheet:
    values: Worksheet
    formulas: Worksheet
    origins: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for span in self.values.merged_cells.ranges:
            # Остальные столбцы некоторых книг содержат форматирование до XFD.
            if span.min_col > 32 or span.min_row > 50_000:
                continue
            for row in range(span.min_row, min(span.max_row, 50_000) + 1):
                for col in range(span.min_col, min(span.max_col, 32) + 1):
                    self.origins[f"{get_column_letter(col)}{row}"] = span.start_cell.coordinate

    @property
    def title(self) -> str:
        return self.values.title

    def rows(self) -> range:
        if self.values.max_row > 50_000:
            raise ValueError(f"{self.title}: превышен размер листа")
        return range(1, self.values.max_row + 1)

    def coordinate(self, col: str, n: int, merged: bool = False) -> str:
        pos = f"{col}{n}"
        return self.origins.get(pos, pos) if merged else pos

    def at(self, col: str, n: int, merged: bool = False) -> str:
        return clean(self.values[self.coordinate(col, n, merged)].value)

    def source(self, col: str, n: int, merged: bool = False) -> str:
        return f"{self.title}!{self.coordinate(col, n, merged)}"

    def evidence(self, col: str, n: int) -> Record:
        pos = self.coordinate(col, n)
        c = self.formulas[pos]
        v = self.values[pos].value
        return dict(
            cell=pos,
            value=str(v) if v is not None else None,
            formula=clean(c.value) if c.data_type == "f" else None,
            format=c.number_format,
        )

    def header(self, col: str, n: int, label: str) -> None:
        if label.casefold() not in self.at(col, n, True).casefold():
            raise ValueError(f"Изменилась шапка {self.source(col, n)}: ожидалось «{label}»")

    def record(self, n: int, column: str, prices: str, **fields) -> Record:
        cells = [self.evidence(col, n) for col in prices]
        net, gross = (money(self.values[c["cell"]].value) for c in cells)
        hidden_row = bool(self.values.row_dimensions[n].hidden)
        hidden_sheet = self.values.sheet_state != "visible"
        hidden = hidden_row or hidden_sheet
        raw = fields.pop("raw", {})
        raw.update(
            code_column=column,
            cols=prices,
            prices=cells,
            hidden_row=hidden_row,
            hidden_sheet=hidden_sheet,
            filter=self.values.auto_filter.ref,
        )
        if hidden:
            raw["warning"] = "Скрытый лист" if hidden_sheet else "Скрытая строка"
        return dict(
            code=self.at(column, n),
            net=net,
            gross=gross,
            sheet=self.title,
            row=n,
            cell=self.coordinate(column, n),
            raw=raw,
            hidden=hidden,
            status="blocked" if hidden else ("numeric" if net and gross else "missing"),
            **fields,
        )
