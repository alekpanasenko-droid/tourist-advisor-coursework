import re
from datetime import date, datetime, timedelta


MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
RELATIVE_DAYS = {"сегодня": 0, "завтра": 1, "послезавтра": 2}


def resolve_day(expression, today):
    expression = expression.strip().casefold()
    if expression in RELATIVE_DAYS:
        return today + timedelta(days=RELATIVE_DAYS[expression])
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", expression):
        return date.fromisoformat(expression)
    if re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", expression):
        return datetime.strptime(expression, "%d.%m.%Y").date()
    match = re.fullmatch(r"(\d{1,2}) ([а-яё]+)(?: (\d{4})(?: года)?)?", expression)
    if match and match[2] in MONTHS:
        return date(int(match[3] or today.year), MONTHS.index(match[2]) + 1, int(match[1]))
    raise ValueError("Требуется одна календарная дата")


MONTH = "(?:" + "|".join(MONTHS) + ")"
DAY = (r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4}|"
       + rf"\d{{1,2}}\s+{MONTH}(?:\s+\d{{4}}(?: года)?)?|сегодня|завтра|послезавтра)")
RANGE = re.compile(rf"(?<![\w:.])(?:с\s+)?(?P<first>{DAY}|\d{{1,2}})\s*(?:по\s+|до\s+|[–—-]\s*)(?P<last>{DAY})\b", re.I)
COUNTS = {"один": 1, "два": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7}
DURATION = re.compile(r"\b(\d+|" + "|".join(COUNTS) + r")\s+(?:день|дня|дней|сутки|суток)\b", re.I)


def date_range(query):
    return RANGE.search(query.casefold())


def trip_days(query, expression, today):
    span = date_range(query)
    duration = DURATION.search(query.casefold())
    if span:
        first, last = span["first"], span["last"]
        end = resolve_day(last, today)
        if first.isdigit():
            start = end.replace(day=int(first))
        else:
            start = resolve_day(first, today)
            # An implicit year follows the explicit endpoint across New Year.
            if (re.fullmatch(rf"\d{{1,2}}\s+{MONTH}", first)
                    and re.search(r"\d{4}", last)):
                start = start.replace(year=end.year - (start.month > end.month))
            elif re.fullmatch(rf"\d{{1,2}}\s+{MONTH}", last):
                end = end.replace(year=start.year + (end.month < start.month))
        count = (end - start).days + 1
    else:
        match = re.search(rf"(?<!\w){DAY}(?!\w)", query.casefold())
        if duration and match:
            expression = match[0]
        start = resolve_day(expression, today)
        count = 1
    if duration:
        number = duration[1]
        requested = int(number) if number.isdecimal() else COUNTS[number]
        if span and count != requested:
            raise ValueError("Количество дней не совпадает с датами поездки.")
        count = requested
    if not 1 <= count <= 16:
        raise ValueError("Укажите период от 1 до 16 дней в порядке от первой даты к последней.")
    return [start + timedelta(days=i) for i in range(count)]
