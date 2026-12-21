# tests/test_fiztech_gauges.py
"""Контроль геометрии, разворота цен и условий в прайсе приборов давления."""

from types import SimpleNamespace

import pytest

from app.infrastructure.sources.fiztech.gauges import parse

PRICE = "цена без НДС, руб."
RANGE = "пределы измеряемого давления"
DIAMETER = "номинальный диаметр корпуса"
RELAY = [
    "модель",
    "присоединение",
    "диапазон задаваемой уставки давления, бар",
    "диапазон задания дифдренциала, бар",
    "значение диффе- ренциала правого канала, бар",
    "максимальное рабочее давление, бар",
    "номинальное давление PN, бар",
    PRICE,
    "ваша цена",
]
HOSE = [
    "модель",
    "материал",
    "резьбовое присоединение к процессу - к оборудованию",
    "мнтажная длина, м",
    "максимальное давление, МПа",
    PRICE,
    "ваша цена",
]
VALVE = ["модель", "исполнение", "присоединение к процессу", PRICE, "ваша цена"]


def _table(grid: list, top: int = 100) -> SimpleNamespace:
    """Модель сетки pdfplumber. None означает объединение, пустая строка — пропуск."""
    bounds = [20 * i for i in range(len(grid[0]) + 1)]
    levels = [top + 10 * i for i in range(len(grid) + 1)]
    rows = []
    for i, row in enumerate(grid):
        boxes = []
        for j, value in enumerate(row):
            if value is None:
                boxes.append(None)
                continue
            width = 2 if value == PRICE and row[j + 1] is None else 1
            end = i + 1
            while end < len(grid) and grid[end][j] is None:
                end += 1
            boxes.append((bounds[j], levels[i], bounds[j + width], levels[end]))
        bbox = (0, levels[i], bounds[-1], max(b[3] for b in boxes if b))
        rows.append(SimpleNamespace(cells=boxes, bbox=bbox))
    return SimpleNamespace(
        extract=lambda: grid,
        rows=rows,
        columns=[SimpleNamespace(bbox=(x,)) for x in bounds[:-1]],
        bbox=(0, top, bounds[-1], levels[-1]),
    )


def _page(*tables, title="МАНОМЕТРЫ", number=1, note="* - прибор под заказ"):
    def line(text, size, top):
        return dict(text=text, top=top, chars=[dict(size=size, text=text)])

    lines = [
        line(title, 14, 5),
        line("Степень IP: IP40 | IP42*", 8, 24),
        line("Класс точности: 1,5/1,0* - d. 100, 160 | 2,5 - d. 40, 50, 63", 8, 36),
        line("Стекло: органическое - d. 40, 50, 63 | техническое - d. 100, 160", 8, 48),
        line(note, 8, 750),
    ]
    return SimpleNamespace(
        bbox=(0, 0, 560, 800),
        page_number=number,
        extract_text=lambda: title + " " + PRICE,
        extract_text_lines=lambda **kwargs: lines,
        find_tables=lambda: tables,
    )


def _head(first="РШ", second="ОШ"):
    return [
        [DIAMETER, "модель", RANGE, PRICE, None, "резьба", "ваша цена"],
        [None, None, None, first, second, None, None],
    ]


def test_vertical_price_and_blank_cannot_leak_to_next_row():
    rows = [
        ["100", "ВП3-Уф", "-100 — 0 кПа", "875", "1420", "М20х1,5 G1/2", "999"],
        [None, "МВП3-Уф", "-100 — 60…500 кПа; -0,1 — 0,9...2,4 МПа", None, None, None, ""],
        [None, "МП3-Уф", "0 — 60 кПа", "1060", "1700", None, ""],
        [None, None, "0 — 16…60 МПа", "890", "1450", None, ""],
        [None, None, "0 — 100…160 МПа", "2400", "-", None, "3000"],
        [None, None, "0 — 200 МПа", "", "по запросу", None, "123"],
    ]
    page = _page(_table(_head()), _table(rows, 127))
    offers = parse(page)
    assert [r["price"] for r in offers] == [
        "875",
        "1420",
        "875",
        "1420",
        "1060",
        "1700",
        "890",
        "1450",
        "2400",
        None,
    ]
    assert offers[0]["bbox"] == offers[2]["bbox"]
    assert offers[0]["model"] == "ВП3-Уф"
    assert offers[2]["model"] == "МВП3-Уф"
    assert offers[2]["features"]["Пределы измеряемого давления"].startswith("-100")
    assert offers[2]["features"]["Вид давления"] == "вакуумметрическое и избыточное"
    assert offers[4]["features"]["Стекло"] == "техническое"
    assert offers[4]["features"]["Класс точности"] == "1,5"
    assert offers[8]["features"]["Расположение штуцера"] == "РШ"
    assert offers[8]["features"]["Задание пределов"] == "ряд верхних пределов"
    assert offers[9]["status"] == "request"
    [block] = page.fiztech_audit["blocks"]
    assert block["numeric"] == 7 and block["missing"] == 1
    assert {k: v for k, v in page.fiztech_audit.items() if k != "blocks"} == dict(
        tables=1, numeric=7, missing=1, dashes=1, requests=1, unparsed=0
    )


def test_equal_amount_separate_outlets_and_reordered_columns():
    row = ["40", "МП2-Уф исп 1", "0 — 16…40 МПа", "340", "340", "М10х1 G1/8*", ""]
    original = parse(_page(_table([*_head(), row])))
    assert original[0]["identity"] != original[1]["identity"]
    assert original[0]["features"]["Класс точности"] == "2,5"
    assert original[0]["features"]["Резьба под заказ"] == "G1/8"
    row[3] = "390"
    changed = parse(
        _page(_table([*_head("ОШ", "РШ"), row], top=190), number=55, note="* - прочее условие")
    )
    assert [o["identity"] for o in changed] == [o["identity"] for o in reversed(original)]
    assert changed[0]["price"] == "390"
    assert changed[0]["features"]["Расположение штуцера"] == "ОШ"
    assert changed[0]["notes"] != original[0]["notes"]


def test_welding_gases_and_limits_are_kept_together():
    offers = parse(
        _page(
            _table(
                [
                    *_head(),
                    [
                        "50",
                        "МП2-Уф (сварочные)",
                        "Кислород (синий корпус): 0 - 1; 2,5 МПа",
                        "305",
                        "-",
                        "М12х1,5",
                        "",
                    ],
                    [None, None, "Ацетилен (белый корпус): 0 - 0,4; 4 МПа", None, None, None, ""],
                ]
            )
        )
    )
    assert len(offers) == 2
    assert offers[0]["features"]["Цвет корпуса"] == "синий"
    assert offers[1]["features"]["Измеряемая среда"] == "Ацетилен"
    assert offers[1]["features"]["Пределы измеряемого давления"] == "0 - 0,4; 4 МПа"


def test_accuracy_and_model_pairs_with_same_cell():
    grid = _head()
    grid[0].insert(2, "класс точности")
    grid[1].insert(2, None)
    grid.extend(
        [
            ["160", "ВТИф БН, ВТИ-ВУф", "1,0", "-100 - 0 кПа", "7800", "-", "М20х1,5", ""],
            [None, None, "0,6", "-100 - 0 кПа", "8040", "-", None, ""],
        ]
    )
    offers = parse(_page(_table(grid), title="МАНОМЕТРЫ ТОЧНОГО ИЗМЕРЕНИЯ БЕЗ КОРРЕКТОРА"))
    assert [o["model"] for o in offers] == ["ВТИф БН", "ВТИ-ВУф"] * 2
    assert [o["features"]["Класс точности"] for o in offers] == ["1,0"] * 2 + ["0,6"] * 2
    assert all(o["features"]["Корректор нуля"] == "без корректора" for o in offers)


def test_double_relay_right_channel_thread_pairing():
    grid = [
        RELAY,
        [
            "РДф-2",
            "G1/4\nG1/2",
            "от -0,7 до 6 / от 8 до 30",
            "от 0,6 до 4",
            "5",
            "6 / 30",
            "17/ 33",
            "2050",
            "",
        ],
        [None, None, None, None, "4", None, None, None, ""],
    ]
    page = _page(_table(grid), title="РЕЛЕ ДВОЙНОЕ")
    offers = parse(page)
    assert page.fiztech_audit["numeric"] == 1
    assert [r["price"] for r in offers] == ["2050", "2050"]
    assert [
        (r["features"]["Присоединение"], r["features"]["Значение дифференциала правого канала"])
        for r in offers
    ] == [("G1/4", "5 бар"), ("G1/2", "4 бар")]
    assert all("Расположение штуцера" not in o["features"] for o in offers)
    grid[1][1] = "G1/2"
    with pytest.raises(ValueError, match="правым каналом"):
        parse(page)


@pytest.mark.parametrize(
    ("header", "row", "feature", "value"),
    [
        (
            HOSE,
            ["СР-РД", "МС", "внеш.G1/4 - внутр.G1/4", "1,5", "3,5", "650", ""],
            "Монтажная длина",
            "1,5 м",
        ),
        (
            VALVE,
            ["БКН1", "одновентельный", "резьбовое: М20*1,5", "3875", ""],
            "Присоединение к процессу",
            "резьбовое: М20*1,5",
        ),
        (
            [k for k in RELAY if "правого" not in k],
            ["РДф", "G1/4", "от 1 до 10", "от 1 до 3", "10", "17", "1500", ""],
            "Максимальное рабочее давление",
            "10 бар",
        ),
    ],
)
def test_accessories_require_nonempty_technical_fields(header, row, feature, value):
    grid = [header, row]
    (offer,) = parse(_page(_table(grid)))
    assert offer["features"][feature] == value
    row[2] = ""
    with pytest.raises(ValueError, match="пустой признак"):
        parse(_page(_table(grid)))


@pytest.mark.parametrize("change", ["unknown", "direction", "column", "gap", "merge"])
def test_reject_incomplete_or_disconnected_matrix(change):
    head = _head()
    rows = [["100", "МП3-Уф", "0 — 60 кПа", "1060", "1700", "G1/2", ""]]
    if change == "unknown":
        head[0][3] = "иная величина"
    elif change == "direction":
        head[1][4] = "УШ"
    elif change == "column":
        rows[0].pop(4)
    elif change == "merge":
        rows[0][1] = None
    with pytest.raises(ValueError, match="ФИЗТЕХ"):
        parse(_page(_table(head), _table(rows, 400 if change == "gap" else 127)))
