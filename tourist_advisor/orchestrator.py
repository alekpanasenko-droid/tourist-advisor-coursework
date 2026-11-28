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
PRECIPITATION_DISTANCE_M = 3000
PRECIPITATION_HAZARDS = {"rain", "snow", "storm", "precipitation", "probability"}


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
        allowed, restricted, max_distance_m = self.allowed_places(places.places, weather)
        visits = self.plan_visits(allowed, weather, restricted, parsed["interests"])
        return self.format_answer(city, weather, visits, restricted, places.partial, max_distance_m=max_distance_m)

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
        hazards = WeatherAgent.hazards(weather.values) if weather.values else []
        restricted = weather.status != "clear" or not weather.values or bool(hazards)
        max_distance_m = PRECIPITATION_DISTANCE_M if PRECIPITATION_HAZARDS.intersection(hazards) else None
        allowed = [
            place for place in places
            if (not restricted or place.kind == "indoor")
            and (max_distance_m is None or place.distance_m <= max_distance_m)
        ]
        return allowed, restricted, max_distance_m

    def plan_visits(self, allowed, weather, restricted, interests):
        if not allowed:
            return []
        by_id = {place.id: place for place in allowed}
        step_properties = {"id": {"type": "integer", "enum": list(by_id)}}
        instructions = (
            "Составь логичный порядок посещения из одного, двух или трёх мест. "
            "Приоритизируй интерес пользователя. Для любителя гор выбирай возвышенности, "
            "смотровые точки и природные парки. Если после подходящих мест остались только "
            "случайные варианты, не добавляй их для количества. Используй только переданные ID."
        )
        if restricted:
            instructions += " Погода ограничивает выдачу, поэтому расположи предложенные помещения как альтернативы прогулке."
        else:
            step_properties["description"] = TEXT
            instructions += (
                " В description напиши одно-два живых и конкретных предложения о каждом месте, "
                "объясни, чем оно интересно с учётом запроса. До 220 символов на место. "
                "Используй только факты из поля facts; без вступлений, ссылок, часов работы, "
                "других мест и повторения названия. Если источник говорит только о высоте и районе, "
                "не добавляй виды, особенности подъёма или маршруты. При отсутствии фактов верни пустую строку."
            )

        try:
            result = self.model.ask(
                instructions,
                {"interests": interests, "weather": {"restricted": restricted, "reason": weather.reason},
                 "places": [{"id": p.id, "title": p.title, "kind": p.kind,
                             "facts": p.extract, "distance_m": p.distance_m} for p in allowed]},
                {"steps": {"type": "array", "maxItems": MAX_PLACES, "items": {
                    "type": "object", "properties": step_properties,
                    "required": list(step_properties), "additionalProperties": False,
                }}},
            )
            steps = result.get("steps")
            if isinstance(steps, list):
                visits = []
                seen = set()
                for step in steps:
                    if not isinstance(step, dict):
                        continue
                    place_id = step.get("id")
                    if type(place_id) is not int or place_id not in by_id or place_id in seen:
                        continue
                    place = by_id[place_id]
                    note = step.get("description", "")
                    visits.append((place, "" if restricted else checked_description(note, place.extract)))
                    seen.add(place_id)
                    if len(visits) == MAX_PLACES:
                        break
                if visits:
                    return visits
        except ServiceError:
            pass
        return [(place, "") for place in allowed[:MAX_PLACES]]

    @staticmethod
    def format_answer(city, weather, visits, restricted, partial, *, max_distance_m=None):
        paragraphs = [f"{city.name}, {weather.date:%d.%m.%Y}."]
        if weather.values:
            values = weather.values
            weather_text = (
                f"По прогнозу Open-Meteo будет от {values['temperature_2m_min']:g} до "
                f"{values['temperature_2m_max']:g} °C."
            )
            if not restricted and values["precipitation_sum"] == 0:
                weather_text += " Осадков не ожидается."
            paragraphs[0] += " " + weather_text
        if restricted:
            reason = weather.reason or "действуют погодные ограничения"
            if visits:
                choice = "одно место в помещении поблизости" if max_distance_m is not None else "места в помещении"
                paragraphs[0] += f" На эту дату я бы выбрал {choice} — {reason}."
            else:
                paragraphs[0] += f" С прогулкой на улице я бы пока повременил — {reason}."
        if partial:
            paragraphs.append("Часть результатов поиска мест недоступна.")

        leads = ("Для начала я бы выбрал", "Затем можно добавить", "В завершение —")
        if max_distance_m is not None:
            leads = ("Я бы рассмотрел", "Другой вариант —", "Ещё один вариант —")
        for lead, (place, note) in zip(leads, visits):
            description = remove_repeated_title(place.title, note or source_description(place.extract))
            paragraph = f"{lead} «{place.title}»."
            if description:
                paragraph += f" {description}"
            paragraphs.append(paragraph)

        if visits:
            paragraphs.append("Перед выходом стоит уточнить часы работы и условия посещения.")
        elif restricted:
            if max_distance_m is None:
                paragraphs.append("Подтверждённых вариантов в помещении среди найденных объектов нет.")
            else:
                paragraphs.append(
                    f"Подтверждённых вариантов в помещении в радиусе {max_distance_m / 1000:g} км "
                    "от точки поиска не нашлось."
                )
        else:
            paragraphs.append("Подходящие достопримечательности в доступной выдаче не найдены.")

        sources = [f"прогноз Open-Meteo — {FORECAST_URL}"] if weather.values else []
        sources.extend(f"«{place.title}» — {place.url}" for place, _ in visits)
        if sources:
            paragraphs.append("Источники\n" + "\n".join(sources))
        return "\n\n".join(paragraphs)


VIEW_WORDS = re.compile(r"\b(?:вид(?:а|ы|ом|ами)?|панорам\w*|смотров\w+)\b", re.I)


def checked_description(note, extract):
    if not extract or not isinstance(note, str):
        return ""
    note = " ".join(note.split())
    if len(note) > 260 or re.search(r"https?://|www\.", note, re.I):
        return ""
    if VIEW_WORDS.search(note) and not VIEW_WORDS.search(extract):
        return ""
    if not set(re.findall(r"\d+", note)).issubset(re.findall(r"\d+", extract)):
        return ""
    return note


def source_description(extract):
    text = " ".join(extract.split())
    sentences = re.findall(r".+?[.!?](?=\s+(?:[А-ЯЁA-Z«(])|$)", text)
    description = " ".join(sentences[:2])
    if len(description) > 400 and sentences and len(sentences[0]) <= 400:
        return sentences[0]
    return description if len(description) <= 400 else ""


def remove_repeated_title(title, description):
    name, separator, detail = description.partition(" — ")
    source_title = name.replace("\u0301", "")
    if separator and detail and source_title.casefold() == title.casefold():
        return f"Это {detail}"
    return description
