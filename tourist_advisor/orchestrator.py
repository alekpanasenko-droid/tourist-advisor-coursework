import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .mcp_client import call_tool
from .services import City, ServiceError
from .weather import FORECAST_URL, WeatherAgent


MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
RELATIVE_DAYS = {"сегодня": 0, "завтра": 1, "послезавтра": 2}
TEXT = {"type": "string"}
MAX_PLACES = 3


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


def geocode_city(name):
    result = call_tool("tourist_advisor.weather_server", "geocode_city", name=name)
    try:
        return [City(**row) for row in result["cities"]]
    except (KeyError, TypeError) as exc:
        raise ServiceError("Некорректная выдача MCP-инструмента геокодирования") from exc


class Orchestrator:
    def __init__(self, model, attractions, weather, geocode=geocode_city):
        self.model = model
        self.attractions = attractions
        self.weather = weather
        self.geocode = geocode

    def advise(self, query, choose_city):
        parsed = self.model.ask(
            "Извлеки параметры прогулки. city_mention — точная цитата города с указанным регионом, "
            "city — то же название в именительном падеже, сохрани регион через запятую. "
            "Не уточняй по своему усмотрению: Ростов оставь Ростовом. "
            "date_expression — точная цитата одной даты (например, завтра или 15 мая). "
            "Если указано несколько дат либо дата отсутствует, оставь date_expression пустым. "
            "interests — указанные пользователем интересы. Отсутствующие сведения обозначь пустой строкой.",
            {"query": query},
            {key: TEXT for key in ("city_mention", "city", "date_expression", "interests")},
        )
        if any(not isinstance(parsed.get(key), str) for key in ("city_mention", "city", "date_expression", "interests")):
            return "Укажите город и дату прогулки."
        mention = parsed["city_mention"].strip().casefold()
        city_name = parsed["city"].strip()
        if not mention or mention not in query.casefold() or not city_name:
            return "Укажите город прогулки. Для одноимённых городов укажите регион."
        if re.fullmatch(r"ростов(?:е|а|у|ом)?", mention):
            city_name = "Ростов"
        elif len(re.findall(r"\w+", city_name)) > len(re.findall(r"\w+", mention)):
            return "Уточните полное название города и регион."
        expression = parsed["date_expression"].strip().casefold()
        if not expression or expression not in query.casefold():
            return "Укажите одну дату прогулки, например завтра или 2026-12-01."
        try:
            cities = self.city_options(city_name)
        except ServiceError:
            return "Сервис геокодирования недоступен. Повторите запрос позже."
        if not cities:
            return "Город не найден. Уточните его название или регион."
        city = cities[0] if len(cities) == 1 else choose_city(cities)
        if city not in cities:
            return "Уточните город, чтобы подобрать места и получить прогноз."
        try:
            day = resolve_day(expression, datetime.now(ZoneInfo(city.timezone)).date())
        except (ValueError, ZoneInfoNotFoundError):
            return "Не удалось определить дату прогулки. Укажите её в формате ГГГГ-ММ-ДД."

        weather = self.weather.forecast(city, day)
        places = self.attractions.find(city, parsed["interests"])
        allowed, restricted = self.allowed_places(places.places, weather)
        selected = self.select_places(allowed, weather, parsed["interests"])
        return self.format_answer(city, weather, selected, restricted, places.partial)

    def city_options(self, name):
        candidates = self.geocode(name)
        if name.casefold() == "ростов":
            other = self.geocode("Ростов Великий")
            candidates = other + [city for city in candidates if city.name.casefold() in {"ростов", "ростов-на-дону"}]
        else:
            base = name.partition(",")[0].strip().casefold()
            exact = [city for city in candidates if city.name.casefold() == base]
            if exact:
                candidates = exact
        return list({city.id: city for city in candidates}.values())[:8]

    @staticmethod
    def allowed_places(places, weather):
        restricted = weather.status != "clear" or not weather.values or bool(WeatherAgent.hazards(weather.values))
        allowed = [place for place in places if not restricted or place.kind == "indoor"]
        return allowed, restricted

    def select_places(self, allowed, weather, interests):
        if not allowed:
            return []
        by_id = {place.id: place for place in allowed}
        try:
            result = self.model.ask(
                "Оцени варианты с учётом погоды и интересов. Выбери до трёх подходящих мест. "
                "Верни только ID из списка доступных вариантов.",
                {"interests": interests, "weather": {"status": weather.status, "reason": weather.reason},
                 "places": [{"id": p.id, "title": p.title, "kind": p.kind,
                             "distance_m": p.distance_m} for p in allowed]},
                {"ids": {"type": "array", "maxItems": MAX_PLACES,
                         "items": {"type": "integer", "enum": list(by_id)}}},
            )
            proposed = result.get("ids")
            if isinstance(proposed, list):
                checked = list(dict.fromkeys(i for i in proposed if type(i) is int and i in by_id))
                if checked:
                    return [by_id[i] for i in checked[:MAX_PLACES]]
        except ServiceError:
            pass
        return allowed[:MAX_PLACES]

    @staticmethod
    def format_answer(city, weather, selected, restricted, partial):
        lines = [f"{city.label} · {weather.date:%d.%m.%Y} ({city.timezone})"]
        if weather.values:
            values = weather.values
            lines.append(
                f"Прогноз Open-Meteo — от {values['temperature_2m_min']:g} до {values['temperature_2m_max']:g} °C, "
                f"осадки {values['precipitation_sum']:g} мм, вероятность до {values['precipitation_probability_max']:g} %, "
                f"порывы ветра до {values['wind_gusts_10m_max']:g} км/ч."
            )
            lines.append(f"Источник прогноза: {FORECAST_URL}")
        if restricted:
            if weather.reason:
                lines.append(f"Подходят варианты в помещении — {weather.reason}.")
            else:
                lines.append("Подходят варианты в помещении из-за погодных условий.")

        if partial:
            lines.append("Часть результатов поиска мест недоступна.")
        for place in selected:
            kind = {"indoor": "в помещении", "outdoor": "на открытом воздухе", "unknown": "формат посещения не подтверждён"}[place.kind]
            lines.append(f"• {place.title} — {kind}, {place.distance_m / 1000:.1f} км по прямой от точки поиска. {place.url}")
        if selected:
            lines.append("Перед посещением уточните режим работы и условия входа у площадки.")
        elif restricted:
            lines.append("Подтверждённых вариантов в помещении среди найденных объектов нет.")
        else:
            lines.append("Подходящие достопримечательности в доступной выдаче не найдены.")
        return "\n".join(lines)
