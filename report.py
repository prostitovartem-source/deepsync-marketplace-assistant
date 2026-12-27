"""Сборка утренней сводки и ручной запуск."""

import argparse
from html import escape
import sys
from decimal import Decimal
from pathlib import Path

import analytics
import integrations

ROOT = Path(__file__).resolve().parent
PROMPT = ROOT / "prompts" / "report.md"

ACTIONS = {
    "out_of_stock": {
        "check_availability": "Проверить доступность товара и ближайшую поставку.",
    },
    "ad_without_revenue": {
        "check_spend": "Сверить расходы кампании и учёт выручки за день.",
        "review_ad_settings": "Проверить, для каких SKU и кампаний списалась реклама.",
    },
    "low_stock": {
        "check_inbound": "Сверить дату и объём ближайшей поставки.",
    },
    "sales_drop": {
        "check_listing": "Сверить наличие, цену и статус карточки.",
    },
    "high_ad_ratio": {
        "check_campaign": "Проверить расходы кампании и юнит-экономику SKU.",
        "check_attribution": "Проверить расходы кампании и атрибуцию продаж.",
    },
    "zero_stock_no_sales": {
        "check_assortment": "Сверить статус товара в ассортименте.",
    },
}


def action_options(card: analytics.Card) -> dict[str, str]:
    options = dict(ACTIONS[card.signals[0]])
    stock_risk = {"out_of_stock", "low_stock"}.intersection(card.signals)
    if stock_risk and "ad_without_revenue" in card.signals:
        options["check_inbound_and_spend"] = (
            "Сверить поставку и расходы кампании за день без выручки."
        )
    elif stock_risk and "high_ad_ratio" in card.signals:
        options["check_inbound_before_promotion"] = (
            "Проверить пополнение перед расширением продвижения."
        )
    elif "low_stock" in card.signals and "sales_drop" in card.signals:
        options["check_inbound_and_listing"] = (
            "Сверить поставку и доступность карточки за оба дня."
        )
    return options


def model_cards(cards: tuple[analytics.Card, ...]) -> list[dict]:
    def decimal_text(value: Decimal | None) -> str | None:
        return format(value, ".4f") if value is not None else None

    return [
        {
            "signal_id": card.id,
            "signals": list(card.signals),
            "metrics": {
                "units_today": card.units_sold,
                "units_yesterday": card.prior_units,
                "sales_change_pct": decimal_text(card.drop_pct),
                "revenue_rub": str(card.revenue),
                "ad_spend_rub": str(card.ad_spend),
                "ad_ratio_pct": decimal_text(card.ad_ratio_pct),
                "stock_units": card.stock_units,
                "coverage_days": decimal_text(card.coverage_days),
            },
            "allowed_actions": action_options(card),
        }
        for card in cards
    ]


def number(value: Decimal) -> str:
    return format(value, ",.2f").rstrip("0").rstrip(".").replace(",", " ").replace(".", ",")


def signal_fact(card: analytics.Card, signal: str) -> str:
    if signal == "out_of_stock":
        return "Товар закончился · остаток 0 шт."
    if signal == "ad_without_revenue":
        return f"Реклама {number(card.ad_spend)} ₽ при выручке 0 ₽"
    if signal == "low_stock":
        return f"Запаса хватит примерно на {number(card.coverage_days)} дн."
    if signal == "sales_drop":
        return (
            f"Продажи {card.prior_units} → {card.units_sold} шт. "
            f"(−{number(abs(card.drop_pct))}%)"
        )
    if signal == "high_ad_ratio":
        return (
            f"На рекламу ушло {number(card.ad_ratio_pct)}% выручки\n"
            f"{number(card.ad_spend)} ₽ из {number(card.revenue)} ₽"
        )
    return "Остаток 0 шт. За период продаж не было."


def render_report(data: analytics.ReportData, selected: dict[str, str], *, telegram=False) -> str:
    def text(value: str) -> str:
        return escape(value) if telegram else value

    def bold(value: str) -> str:
        return f"<b>{text(value)}</b>" if telegram else value

    ratio = data.ad_ratio_pct
    ratio_text = f"{number(ratio)}%" if ratio is not None else "нет выручки"
    lines = [
        bold(f"☀️ Итоги магазина за {data.date:%d.%m.%Y}"),
        "",
        bold(f"💰 Выручка за день — {number(data.revenue)} ₽"),
        text(f"Расходы на рекламу — {number(data.ad_spend)} ₽"),
        text(f"Доля рекламы в выручке — {ratio_text}"),
        text(f"Продано — {data.units_sold} шт."),
        "",
        "Чистая прибыль неизвестна. В выгрузке нет себестоимости, комиссий и логистики.",
    ]
    if not data.cards:
        return "\n".join([*lines, "", "По заданным правилам сигналов нет."])

    priority_count = max(3, sum(card.urgent for card in data.cards))
    lines.extend(["", bold("В ПЕРВУЮ ОЧЕРЕДЬ")])
    for index, card in enumerate(data.cards):
        if index == priority_count:
            lines.extend(["", bold("ТАКЖЕ ПРОВЕРИТЬ")])
        if card.urgent:
            marker = "🔴 Срочно ·"
        elif index < priority_count:
            marker = "🟠"
        else:
            marker = "🔹"
        lines.extend(["", bold(f"{marker} {card.sku}")])
        lines.extend(text(signal_fact(card, signal)) for signal in card.signals)
        action = action_options(card)[selected[card.id]]
        lines.append(text(f"→ {action}"))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Собрать утреннюю сводку из CSV.")
    parser.add_argument("--csv", type=Path, default=ROOT / "data" / "demo.csv")
    parser.add_argument("--config", type=Path, default=ROOT / "config.toml")
    parser.add_argument("--output", type=Path, help="Сохранить сводку в UTF-8 TXT.")
    parser.add_argument("--llm", action="store_true", help="Выбрать действия через AITunnel.")
    parser.add_argument("--send", action="store_true", help="Отправить сводку в Telegram.")
    args = parser.parse_args(argv)

    try:
        config = analytics.load_config(args.config)
        rows = analytics.load_csv(args.csv)
        data = analytics.analyze(rows, config)
        if args.output and args.output.resolve() in {
            args.csv.resolve(), args.config.resolve(), PROMPT.resolve()
        }:
            raise analytics.InputError("Путь вывода совпадает с входным файлом.")
    except analytics.InputError as error:
        print(f"Ошибка входных данных. {error}", file=sys.stderr)
        return 2
    except OSError:
        print("Не удалось прочитать входные файлы.", file=sys.stderr)
        return 2

    cards = model_cards(data.cards)
    selected = {
        card["signal_id"]: next(iter(card["allowed_actions"])) for card in cards
    }
    if args.llm and cards:
        try:
            prompt = PROMPT.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            print("Промпт недоступен. Использованы действия по умолчанию.", file=sys.stderr)
        else:
            selected, used_model = integrations.choose_actions(cards, selected, prompt)
            if not used_model:
                print("Ответ AITunnel недоступен. Использованы действия по умолчанию.", file=sys.stderr)

    message = render_report(data, selected)
    print(message, flush=True)
    if args.output:
        try:
            args.output.write_text(message + "\n", encoding="utf-8")
        except OSError:
            print("Не удалось сохранить сводку в файл.", file=sys.stderr)
            return 2

    if args.send:
        try:
            message_id = integrations.send_telegram(render_report(data, selected, telegram=True))
        except integrations.DeliveryError as error:
            print(error, file=sys.stderr)
            return 1
        print(f"Telegram подтвердил отправку. ID сообщения {message_id}.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
