import argparse
import csv
import json
import math
import os
import re
import sys
from datetime import date
from html import escape
from http.client import HTTPException
from pathlib import Path
from typing import NamedTuple
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
MODEL = "deepseek/deepseek-v4.1-flash-1214"
PROMPT = """Ты помогаешь менеджеру маркетплейса выбрать первую проверку на утро.
Каждый номер - один товар. Учитывай все его сигналы. Цифры в сводке уже есть.
Напиши одну короткую проверку на товар, до 85 символов, без чисел и разметки.
Начни с глагола "Проверьте", "Сравните", "Сверьте" или "Уточните".
Укажи, что именно смотреть, а не пересказывай проблему. Не утверждай причину.
При нехватке до поставки проверь возможность ускорить отгрузку.
Для отсутствующего товара с расходами проверь, активны ли ещё объявления.
Если падает конверсия при том же трафике, проверь цену в корзине или срок доставки.
Если нет выручки при расходах, проверь задержку учёта заказов с рекламы.
Если выросли расходы без роста выручки, сравни стоимость заказа по кампаниям.
Если реклама съедает маржу, предложи сравнить расходы на заказ с маржой на единицу.
Не советуй менять цены, ставки или бюджет, отключать рекламу или закупать товар.
Не делай выводов о марже без данных о затратах.
Верни только JSON вида {"1":"...", "2":"..."} с теми же ключами, что во входе."""


class Sale(NamedTuple):
    orders: int
    revenue: int
    ads: int
    costs: int | None
    stock: int
    eta: int = 0
    incoming: int = 0
    impressions: int | None = None
    visits: int = 0
    name: str = ""

    @property
    def margin(self):
        if self.costs is None:
            return None
        return self.revenue - self.costs - self.ads


class Alert(NamedTuple):
    priority: int
    sku: str
    facts: str
    action: str


def load(path):
    days = {}
    with open(path, encoding="utf-8-sig", newline="") as file:
        header = file.readline()
        file.seek(0)
        reader = csv.DictReader(file, delimiter=";" if ";" in header else ",", strict=True)
        fields = reader.fieldnames or []
        required = {"date", "sku", "orders", "revenue", "ad_cost", "stock"}
        if missing := required.difference(fields):
            raise ValueError("Не хватает колонок " + ", ".join(sorted(missing)))
        if len(set(fields)) != len(fields):
            raise ValueError("В заголовке повторяются названия колонок")
        for n, row in enumerate(reader, 2):
            try:
                if None in row or None in row.values():
                    raise ValueError
                day = date.fromisoformat(row["date"])
                sku = row["sku"].strip()
                name = row.get("name", "").strip()
                if not re.fullmatch(r"[\w ./-]{1,40}", sku) or len(name) > 50 or not name.isprintable():
                    raise ValueError
                qty, revenue, ads, stock = (int(row[k]) for k in ("orders", "revenue", "ad_cost", "stock"))
                costs = int(row["costs"]) if "costs" in row else None
                if min(qty, revenue, ads, stock, costs or 0) < 0:
                    raise ValueError
                eta, incoming = int(row.get("eta_days") or 0), int(row.get("incoming") or 0)
                if (eta or incoming) and min(eta, incoming) < 1:
                    raise ValueError
                impressions, visits = None, 0
                if row.get("impressions") or row.get("visits"):
                    impressions, visits = int(row["impressions"]), int(row["visits"])
                    if not qty <= visits <= impressions:
                        raise ValueError
            except (KeyError, ValueError, TypeError):
                raise ValueError(f"Проверьте поля и значения в строке {n}") from None
            if sku in days.setdefault(day, {}):
                raise ValueError(f"Повтор даты и SKU в строке {n}")
            days[day][sku] = Sale(qty, revenue, ads, costs, stock, eta, incoming, impressions, visits, name)

    dates = sorted(days)
    if len(dates) < 2 or (dates[-1] - dates[0]).days != len(dates) - 1:
        raise ValueError("Нужны данные минимум за два дня подряд без пропусков")
    if any(rows.keys() != days[dates[0]].keys() for rows in days.values()):
        raise ValueError("Набор SKU должен совпадать во все дни")
    return [days[d] for d in dates], dates[-1]


def rub(n, signed=False):
    sign = "+" if signed and n > 0 else ""
    return sign + f"{n:,}".replace(",", " ") + " ₽"


def funnel(row, history):
    """Проверяем этапы только при падении заказов с ненулевой базы."""
    if row.impressions is None or any(r.impressions is None for r in history):
        return []
    impressions = sum(r.impressions for r in history)
    visits = sum(r.visits for r in history)
    orders = sum(r.orders for r in history)
    if not impressions or not visits or not orders:
        return []
    if not row.impressions:
        return ["показы упали до нуля"]
    changes = []
    if row.impressions * len(history) * 5 <= impressions * 4:
        changes.append(f"показы {row.impressions * len(history) / impressions - 1:.0%}")
    if row.visits * impressions * 5 <= visits * row.impressions * 4:
        changes.append(f"CTR с {visits / impressions:.1%} до {row.visits / row.impressions:.1%}")
    if row.visits and row.orders * visits * 5 <= orders * row.visits * 4:
        traffic = f" при тех же {row.visits} посещениях" if row.visits * len(history) == visits else ""
        changes.append(f"конверсия в заказ с {orders / visits:.1%} до {row.orders / row.visits:.1%}{traffic}")
    return changes


def stock_risk(row, units, days):
    # Поставка приходит через eta полных дней продаж. Сравниваем без округления.
    facts = [] if row.stock else ["нет в наличии"]
    if not units:
        return facts, not row.stock
    cover = row.stock * days / units
    if row.incoming and cover >= row.eta:
        cover = (row.stock + row.incoming) * days / units
    if cover >= 7:
        return facts, not row.stock
    late = cover < row.eta
    if late:
        shortage = math.ceil((row.eta * units - row.stock * days) / days)
        facts.append(f"до поставки ({row.eta} дн.) может не хватить около {shortage} шт.")
    if row.stock:
        duration = "менее суток" if cover < 1 else f"{round(cover, 1):g} дн."
        label = "с поставкой " if row.incoming and not late else ""
        facts.insert(0, f"осталось {row.stock} шт. ({label}{duration})")
    return facts, late or cover < 2


def analyze(days):
    alerts = []
    n = len(days) - 1
    for sku, row in days[-1].items():
        history = [day[sku] for day in days[:-1]]
        orders = sum(r.orders for r in history)
        sales = sum(r.revenue for r in history)
        spend = sum(r.ads for r in history)
        qty, revenue, ads = row.orders, row.revenue, row.ads
        margin = row.margin
        facts, urgent_stock = stock_risk(row, orders + qty, len(days))
        low_stock = bool(facts)

        loss = margin is not None and margin < 0
        ongoing_loss = loss and all(r.margin < 0 for r in history)
        ad_loss = margin is not None and margin <= 0 and revenue > row.costs
        ad_spike = spend > 0 and ads * n * 2 >= 3 * spend and 0 < revenue * n <= sales
        if ads and not revenue:
            facts.append(f"реклама {rub(ads)} без выручки")
        elif ad_loss:
            facts.append(f"реклама {rub(ads)} ({ads / revenue:.1%}) при марже до рекламы {rub(revenue - row.costs)}")
        elif revenue and ads * 100 > revenue * 15:
            facts.append(f"реклама {ads / revenue:.1%} выручки")
        elif ads and not row.stock:
            facts.append(f"расходы на рекламу {rub(ads)}")
        if ad_spike:
            facts.append(f"реклама с {rub(round(spend / n))} до {rub(ads)} (+{ads * n / spend - 1:.0%}) без роста выручки")
        if loss or ad_loss:
            if ongoing_loss:
                total = margin + sum(r.margin for r in history)
                facts.append(f"сегодня {rub(margin)}, за {len(days)} дн. {rub(total)}")
            elif revenue or not ads or row.costs:
                facts.append(f"итог за день {rub(margin)}")

        price_drop = orders >= 5 * n and qty >= 5 and sales > 0 and revenue * orders * 5 <= sales * qty * 4
        if price_drop:
            facts.append(f"средний чек {rub(round(revenue / qty))} вместо {rub(round(sales / orders))}")
        stages = []
        orders_drop = orders >= 5 * n and qty * n * 10 <= orders * 7
        if orders_drop:
            facts.append(f"заказы {qty} против {orders / n:g} в день (-{1 - qty * n / orders:.0%})")
            stages = funnel(row, history)
            facts.extend(stages)
        if not facts:
            continue

        if urgent_stock or ongoing_loss:
            priority = 0
        elif low_stock or loss or ad_loss or orders_drop or price_drop or (ads and not revenue):
            priority = 1
        else:
            priority = 2

        if not row.stock and ads:
            action = "Проверьте, остались ли активные объявления на этот товар."
        elif urgent_stock and row.incoming:
            action = "Уточните, можно ли ускорить отгрузку или перебросить запас."
        elif urgent_stock:
            action = "Проверьте ближайшую поставку и запас на других складах."
        elif ads and not revenue:
            action = "Проверьте, все ли заказы с рекламы уже попали в отчёт."
        elif ad_loss:
            action = "Сравните затраты на заказ по кампаниям с маржой на единицу."
        elif loss:
            action = "Сверьте себестоимость, комиссии и скидки."
        elif low_stock:
            action = "Сверьте срок пополнения с текущим темпом продаж."
        elif stages and stages[0].startswith("показы"):
            action = "Сравните позиции в поиске и охват рекламных кампаний."
        elif stages and stages[0].startswith("CTR"):
            action = "Сверьте главное фото и цену в выдаче с конкурентами."
        elif stages:
            action = "Проверьте цену в корзине и срок доставки."
        elif price_drop:
            action = "Проверьте цену в карточке и наложение скидок."
        elif orders_drop:
            action = "Сравните показы и конверсию карточки с предыдущими днями."
        else:
            action = "Сравните стоимость заказа по кампаниям."
        alerts.append(Alert(priority, sku, ", ".join(facts), action))
    # При равной срочности сначала показываем, где сильнее просела выручка.
    return sorted(alerts, key=lambda a: (a.priority, days[-1][a.sku].revenue - days[-2][a.sku].revenue, a.sku))


def post(url, payload, headers=None):
    request = Request(url, json.dumps(payload).encode(),
                      {"Content-Type": "application/json", **(headers or {})})
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def recommendations(rows, key):
    signals = {str(i): item.facts for i, item in enumerate(rows, 1)}
    response = post("https://openrouter.ai/api/v1/chat/completions", {
        "model": MODEL, "max_tokens": max(900, 100 * len(rows)), "response_format": {"type": "json_object"},
        "reasoning": {"enabled": False},
        "messages": [{"role": "system", "content": PROMPT},
                     {"role": "user", "content": json.dumps(signals, ensure_ascii=False)}]
    }, {"Authorization": f"Bearer {key}"})
    advice = json.loads(response["choices"][0]["message"]["content"])
    if not isinstance(advice, dict):
        raise ValueError
    result = []
    for i, row in enumerate(rows, 1):
        line = advice.get(str(i))
        if (not isinstance(line, str) or len(line) > 85
                or not re.fullmatch(r"(Проверьте|Сверьте|Уточните|Сравните) [А-ЯЁа-яё ,.!?-]{5,}", line)
                or re.search(r"отключ|приостанов|закупи|закажите|измените|снизьте|увеличьте|выключ|остановите", line, re.I)):
            line = row.action
        result.append(line.rstrip(". ") + ".")
    return result


def overview(days, day):
    today, yesterday = days[-1], days[-2]
    qty = sum(r.orders for r in today.values())
    revenue = sum(r.revenue for r in today.values())
    ads = sum(r.ads for r in today.values())
    changes = {sku: row.revenue - yesterday[sku].revenue for sku, row in today.items()}
    delta = sum(changes.values())
    lines = [
        f"Магазин · {day:%d.%m.%Y}",
        f"Заказы {qty} · Реклама {rub(ads)}",
        f"Выручка {rub(revenue)} ({rub(delta, True)} к предыдущему дню)",
    ]
    if all(r.costs is not None for r in today.values()):
        profit = sum(r.margin for r in today.values())
        diff = profit - sum(r.margin for r in yesterday.values())
        lines.append(f"Маржа {rub(profit)} ({rub(diff, True)})")
    else:
        lines.append("Маржа неизвестна без данных о затратах.")
    if delta and len(today) > 1:
        sku = (max if delta > 0 else min)(changes, key=changes.get)
        lines.append(f"Изменение выручки · {sku} {rub(changes[sku], True)}, остальные {rub(delta - changes[sku], True)}")
    return lines


LABELS = ("🔴 Срочно", "🟡 Проверить сегодня", "🔵 Наблюдать")


def report(days, day, key):
    lines = overview(days, day)
    alerts = analyze(days)
    if not alerts:
        return "\n".join(lines + ["По заданным правилам отклонений нет."])
    advice = [item.action for item in alerts]
    if key:
        try:
            advice = recommendations(alerts, key)
            print("Получен ответ OpenRouter", file=sys.stderr)
        except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError):
            print("Ответ OpenRouter недоступен. Использованы правила.", file=sys.stderr)
    lines.append(f"Проверить · {len(alerts)} из {len(days[-1])} товаров")
    previous = None
    for alert, action in zip(alerts, advice):
        if alert.priority != previous:
            lines.append("\n" + LABELS[alert.priority])
            previous = alert.priority
        else:
            lines.append("")
        name = days[-1][alert.sku].name
        title = f"{name} ({alert.sku})" if name else alert.sku
        lines.append(f"{title} · {alert.facts}\n→ {action}")
    return "\n".join(lines)


def send_telegram(text, token, chat):
    # При переносе в следующее сообщение сохраняем товар и совет вместе.
    blocks = text.split("\n\n")
    parts = [""]
    for block in blocks:
        while len(block) > 4000:
            end = block.rfind("\n", 0, 4000)
            end = end if end > 0 else 4000
            if parts[-1]:
                parts.append("")
            parts[-1] = block[:end]
            parts.append("")
            block = block[end:].lstrip("\n")
        if len(parts[-1]) + len(block) + 2 > 4000:
            parts.append("")
        parts[-1] += ("\n\n" if parts[-1] else "") + block
    for part in parts:
        lines = []
        for line in part.splitlines():
            if line in LABELS or line.startswith("Магазин ·"):
                lines.append(f"<b>{escape(line)}</b>")
            elif " · " in line and not line.startswith(("Заказы ", "Проверить ", "Изменение выручки ")):
                title, facts = line.split(" · ", 1)
                lines.append(f"<b>{escape(title)}</b> · {escape(facts)}")
            else:
                lines.append(escape(line))
        result = post(f"https://api.telegram.org/bot{token}/sendMessage",
                      {"chat_id": chat, "text": "\n".join(lines), "parse_mode": "HTML"})
        if result["ok"] is not True:
            raise ValueError


def main():
    parser = argparse.ArgumentParser(description="Сводка за последний день CSV")
    parser.add_argument("--csv", type=Path, default=ROOT / "sales.csv")
    parser.add_argument("--offline", action="store_true", help="Не обращаться к OpenRouter")
    parser.add_argument("--telegram", action="store_true", help="Отправить сводку в Telegram")
    args = parser.parse_args()
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() in {"OPENROUTER_API_KEY_TEST_TASK", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"}:
                os.environ.setdefault(name.strip(), value.strip())
    key = None if args.offline else os.getenv("OPENROUTER_API_KEY_TEST_TASK")
    try:
        text = report(*load(args.csv), key)
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    print(text)
    if args.telegram:
        token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
        if not token or not chat:
            parser.error("Задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID")
        try:
            send_telegram(text, token, chat)
        except (OSError, HTTPException, ValueError, KeyError, TypeError):
            parser.error("Telegram не подтвердил отправку. Проверьте сеть, токен и доступ к чату.")
        print("Telegram подтвердил отправку", file=sys.stderr)


if __name__ == "__main__":
    main()
