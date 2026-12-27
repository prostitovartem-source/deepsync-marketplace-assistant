"""Контракт CSV и детерминированные сигналы для утренней сводки."""

import csv
import re
import tomllib
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path


class InputError(ValueError):
    """Ошибка входных данных, которую можно показать пользователю."""


COLUMNS = (
    "date", "sku", "orders", "units_sold", "revenue_rub", "ad_spend_rub",
    "stock_units_eod",
)
SKU_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,24}")
COUNT_PATTERN = re.compile(r"[0-9]{1,7}")
MONEY_PATTERN = re.compile(r"[0-9]{1,9}(\.[0-9]{1,2})?")
SIGNAL_PRIORITY = (
    "out_of_stock", "ad_without_revenue", "low_stock", "sales_drop",
    "high_ad_ratio", "zero_stock_no_sales",
)


@dataclass(frozen=True)
class Config:
    sales_drop_pct: Decimal
    min_prior_units: int
    ad_ratio_pct: Decimal
    stock_days: Decimal


@dataclass(frozen=True)
class Row:
    date: date
    sku: str
    orders: int
    units_sold: int
    revenue: Decimal
    ad_spend: Decimal
    stock_units: int


@dataclass(frozen=True)
class Card:
    id: str
    sku: str
    urgent: bool
    signals: tuple[str, ...]
    units_sold: int
    prior_units: int
    drop_pct: Decimal | None
    ad_ratio_pct: Decimal | None
    revenue: Decimal
    ad_spend: Decimal
    stock_units: int
    coverage_days: Decimal | None


@dataclass(frozen=True)
class ReportData:
    date: date
    revenue: Decimal
    ad_spend: Decimal
    units_sold: int
    cards: tuple[Card, ...]

    @property
    def ad_ratio_pct(self) -> Decimal | None:
        return self.ad_spend * 100 / self.revenue if self.revenue else None


def _threshold(values: dict, key: str, minimum: str, maximum: str) -> Decimal:
    value = values[key]
    if type(value) not in (int, Decimal):
        raise InputError(f"В конфигурации {key} требуется число.")
    number = Decimal(value)
    if (
        not number.is_finite()
        or not Decimal(minimum) <= number <= Decimal(maximum)
        or number.as_tuple().exponent < -4
    ):
        raise InputError(
            f"В конфигурации {key} требуется число от {minimum} до {maximum} "
            "с точностью до четырёх знаков."
        )
    return number


def load_config(path: Path) -> Config:
    try:
        with path.open("rb") as source:
            values = tomllib.load(source, parse_float=Decimal)
    except (ValueError, ArithmeticError):
        raise InputError("Не удалось прочитать конфигурацию TOML.") from None

    if values.keys() != {"sales_drop_pct", "min_prior_units", "ad_ratio_pct", "stock_days"}:
        raise InputError("Набор параметров конфигурации отличается от config.toml.")
    minimum_units = values["min_prior_units"]
    if type(minimum_units) is not int or not 1 <= minimum_units <= 9_999_999:
        raise InputError("В конфигурации min_prior_units требуется целое число от 1 до 9999999.")
    return Config(
        sales_drop_pct=_threshold(values, "sales_drop_pct", "0.0001", "100"),
        min_prior_units=minimum_units,
        ad_ratio_pct=_threshold(values, "ad_ratio_pct", "0", "100000"),
        stock_days=_threshold(values, "stock_days", "0.0001", "365"),
    )


def _csv_row(raw: list[str], line: int) -> Row:
    if len(raw) != len(COLUMNS):
        raise InputError(f"CSV, строка {line}. Ожидается {len(COLUMNS)} полей.")

    raw_date, sku, orders, units, revenue, spend, stock = raw
    try:
        day = date.fromisoformat(raw_date)
    except ValueError:
        day = None
    if day is None or day.isoformat() != raw_date:
        raise InputError(f"CSV, строка {line}. Поле date требует дату в формате YYYY-MM-DD.")
    if not SKU_PATTERN.fullmatch(sku):
        raise InputError(f"CSV, строка {line}. Поле sku требует 1–24 знака A–Z, a–z, 0–9, _ или -.")

    for field, cell in (("orders", orders), ("units_sold", units), ("stock_units_eod", stock)):
        if not COUNT_PATTERN.fullmatch(cell):
            raise InputError(f"CSV, строка {line}. Поле {field} требует целое число от 0 до 9999999.")
    for field, cell in (("revenue_rub", revenue), ("ad_spend_rub", spend)):
        if not MONEY_PATTERN.fullmatch(cell):
            raise InputError(
                f"CSV, строка {line}. Поле {field} требует неотрицательную сумму "
                "с максимум девятью цифрами до точки и двумя после."
            )

    order_count = int(orders)
    unit_count = int(units)
    if order_count > unit_count or (order_count == 0 and unit_count > 0):
        raise InputError(
            f"CSV, строка {line}. Поля orders и units_sold противоречат друг другу."
        )
    return Row(day, sku, order_count, unit_count, Decimal(revenue), Decimal(spend), int(stock))


def load_csv(path: Path) -> list[Row]:
    rows = []
    seen = set()
    dates = set()
    skus = set()
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, strict=True)
        try:
            header = next(reader, None)
            if header is None or tuple(header) != COLUMNS:
                raise InputError("CSV, строка 1. Заголовок должен совпадать с data/demo.csv.")
            for raw in reader:
                row = _csv_row(raw, reader.line_num)
                key = (row.date, row.sku)
                if key in seen:
                    raise InputError(f"CSV, строка {reader.line_num}. Повтор пары date и sku.")
                rows.append(row)
                seen.add(key)
                dates.add(row.date)
                skus.add(row.sku)
                if len(dates) > 3 or len(skus) > 15:
                    raise InputError(f"CSV, строка {reader.line_num}. Допустимы 2–3 дня и 10–15 SKU.")
        except csv.Error:
            raise InputError(f"CSV, строка {reader.line_num}. Нарушен формат CSV.") from None
        except UnicodeDecodeError:
            raise InputError("CSV должен использовать кодировку UTF-8.") from None

    days = sorted(dates)
    if len(days) < 2 or any((b - a).days != 1 for a, b in zip(days, days[1:])):
        raise InputError("В CSV требуются 2–3 последовательных закрытых дня.")
    for day in days:
        for sku in sorted(skus):
            if (day, sku) not in seen:
                raise InputError(f"В CSV отсутствует строка за {day.isoformat()} для SKU {sku}.")
    if len(skus) < 10:
        raise InputError("В CSV требуется от 10 до 15 SKU.")
    return rows


def _signals(history: list[Row], config: Config) -> tuple[str, ...]:
    today, prior = history[-1], history[-2]
    units_in_window = sum(row.units_sold for row in history)
    signals = []
    if today.stock_units == 0 and units_in_window > 0:
        signals.append("out_of_stock")
    if today.revenue == 0 and today.ad_spend > 0:
        signals.append("ad_without_revenue")
    if 0 < today.stock_units and today.stock_units * len(history) < config.stock_days * units_in_window:
        signals.append("low_stock")
    if (
        prior.units_sold >= config.min_prior_units
        and (prior.units_sold - today.units_sold) * 100 >= config.sales_drop_pct * prior.units_sold
    ):
        signals.append("sales_drop")
    if today.revenue > 0 and today.ad_spend * 100 > config.ad_ratio_pct * today.revenue:
        signals.append("high_ad_ratio")
    if today.stock_units == 0 and units_in_window == 0:
        signals.append("zero_stock_no_sales")
    return tuple(signals)


def analyze(rows: list[Row], config: Config) -> ReportData:
    """Сводка по полной матрице после load_csv."""
    histories = defaultdict(list)
    for row in sorted(rows, key=lambda row: row.date):
        histories[row.sku].append(row)

    flagged = []
    for sku, history in histories.items():
        signals = _signals(history, config)
        if signals:
            flagged.append((SIGNAL_PRIORITY.index(signals[0]), sku, signals))

    cards = []
    for position, (_, sku, signals) in enumerate(sorted(flagged), start=1):
        history = histories[sku]
        today, prior = history[-1], history[-2]
        units_in_window = sum(row.units_sold for row in history)
        cards.append(Card(
            id=f"s{position}",
            sku=sku,
            urgent="out_of_stock" in signals,
            signals=signals,
            units_sold=today.units_sold,
            prior_units=prior.units_sold,
            drop_pct=(
                Decimal((today.units_sold - prior.units_sold) * 100) / prior.units_sold
                if prior.units_sold else None
            ),
            ad_ratio_pct=today.ad_spend * 100 / today.revenue if today.revenue else None,
            revenue=today.revenue,
            ad_spend=today.ad_spend,
            stock_units=today.stock_units,
            coverage_days=(
                Decimal(today.stock_units * len(history)) / units_in_window
                if units_in_window else None
            ),
        ))

    today_rows = [history[-1] for history in histories.values()]
    return ReportData(
        date=today_rows[0].date,
        revenue=sum((row.revenue for row in today_rows), Decimal(0)),
        ad_spend=sum((row.ad_spend for row in today_rows), Decimal(0)),
        units_sold=sum(row.units_sold for row in today_rows),
        cards=tuple(cards),
    )
