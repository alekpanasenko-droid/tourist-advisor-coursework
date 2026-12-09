import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .activities import MAX_ACTIVITIES, PHRASES_SCHEMA, recognize_activities
from .attractions import AttractionsAgent, wants_meal
from .itinerary import clock, day_window, outdoor_slots, schedule
from .mcp_client import call_tool
from .services import City, ServiceError, YandexGPT
from .trip_dates import date_range, trip_days
from .weather import FORECAST_URL, PRECIPITATION_HAZARDS, WeatherAgent


TEXT = {"type": "string"}
MAX_PLACES = 5
PRECIPITATION_DISTANCE_M = 3000


@dataclass(frozen=True)
class TripRequest:
    query: str
    date_expression: str
    interests: str
    outdoor_phrases: tuple[str, ...]
    limits: tuple[int, int]
    window: tuple[int, int]
    cities: tuple[City, ...]


def geocode_city(name):
    result = call_tool("tourist_advisor.weather_server", "geocode_city", name=name)
    try:
        return [City(**row) for row in result["cities"]]
    except (KeyError, TypeError) as exc:
        raise ServiceError("Некорректная выдача MCP-инструмента геокодирования") from exc


def create_advisor(*, settings=None):
    model = YandexGPT(settings=settings)
    return Orchestrator(model, AttractionsAgent(model, web_search=model.search_web), WeatherAgent())


class Orchestrator:
    def __init__(self, model, attractions, weather, geocode=geocode_city):
        self.model = model
        self.attractions = attractions
        self.weather = weather
        self.geocode = geocode

    def advise(self, query, choose_city):
        request = self.prepare_request(query)
        if isinstance(request, str):
            return request
        city = request.cities[0] if len(request.cities) == 1 else choose_city(list(request.cities))
        return self.complete_request(request, city)

    def prepare_request(self, query):
        try:
            span = date_range(query)
            window_query = query[:span.start()] + query[span.end():] if span else query
            limits = day_window(window_query, defaults=(0, 1440))
            window = day_window(window_query)
        except ValueError:
            return "Уточните время начала и окончания в пределах одного дня, например с 10:00 до 18:00."
        parsed = self.model.ask(
            "Извлеки параметры прогулки. city_mention — точная цитата города с указанным регионом, "
            "city — то же название в именительном падеже, сохрани регион через запятую. "
            "Не уточняй по своему усмотрению: Ростов оставь Ростовом. "
            "date_expression — точная цитата даты начала поездки (например, завтра или 15 мая). "
            "Для периода укажи начало. Если дата отсутствует, оставь date_expression пустым. "
            "interests — короткая цитата о занятии в помещении или общем интересе из текста. "
            "Прочти весь запрос. outdoor_phrases — точные цитаты всех явно запрошенных занятий на открытом воздухе, "
            "до трёх. Посещение музея не включай. Учитывай отрицания.",
            {"query": query},
            {**dict.fromkeys(("city_mention", "city", "date_expression"), TEXT),
             "interests": {"type": "string", "maxLength": 80},
             "outdoor_phrases": PHRASES_SCHEMA},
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
        if not span and (not expression or expression not in query.casefold()):
            return "Укажите начало поездки и её длительность или диапазон дат, например «с завтра на три дня» или «с 1 по 3 декабря»."
        try:
            cities = self.city_options(city_name)
        except ServiceError:
            return "Сервис геокодирования недоступен. Повторите запрос позже."
        if not cities:
            return "Город не найден. Уточните его название или регион."

        phrases = parsed.get("outdoor_phrases")
        if not isinstance(phrases, list):
            phrases = []
        return TripRequest(
            query=query,
            date_expression=expression,
            interests=parsed["interests"],
            outdoor_phrases=tuple(phrase for phrase in phrases[:MAX_ACTIVITIES] if isinstance(phrase, str)),
            limits=limits,
            window=window,
            cities=tuple(cities),
        )

    def complete_request(self, request, city):
        if city not in request.cities:
            return "Уточните город, чтобы подобрать места и получить прогноз."
        query, limits, window = request.query, request.limits, request.window
        try:
            days = trip_days(query, request.date_expression, datetime.now(ZoneInfo(city.timezone)).date())
        except (ValueError, ZoneInfoNotFoundError, OverflowError) as exc:
            if str(exc).startswith(("Количество дней", "Укажите период")):
                return str(exc)
            return "Уточните даты поездки, например с 1 по 3 декабря."

        interests = request.interests
        activities = recognize_activities(self.model, query, list(request.outdoor_phrases))
        meal = wants_meal(query) or wants_meal(interests)
        if meal and not wants_meal(interests):
            interests += " ресторан"
        places = self.attractions.find(city, interests, activities)
        forecasts = self.weather.forecasts(city, days)
        choices = [self.allowed_places(places, report, window, limits) for report in forecasts]
        if len(days) > 1:
            choices = self.distribute_places(places, choices, forecasts, window, limits)
        sections = []
        for number, (report, (allowed, restricted, radius)) in enumerate(zip(forecasts, choices), 1):
            visits = self.plan_visits(allowed, report, restricted, interests, places.activities, window)
            answer = self.format_answer(city, report, visits, restricted, places.partial,
                                        max_distance_m=radius, meal=meal, window=window, limits=limits,
                                        activities=activities, matches=places.activities)
            sections.append(f"День {number}. {answer}" if len(days) > 1 else answer)
        return "\n\n".join(sections)

    @staticmethod
    def distribute_places(places, choices, forecasts, window, limits):
        # Reserve venues with the fewest feasible dates first.
        eligible = {}
        for index, (allowed, _, radius) in enumerate(choices):
            for place in allowed:
                if (place.kind != "indoor" or schedule([(place, "")], forecasts[index], window, radius,
                                                       activities=places.activities, limits=limits)):
                    eligible.setdefault(place, []).append(index)
        pools = [[] for _ in choices]
        for place in sorted((p for p in places.places if p in eligible), key=lambda p: len(eligible[p])):
            def load(index):
                pool = pools[index]
                return sum(p.category == place.category for p in pool), len(pool), index
            target = min(eligible[place], key=load)
            pools[target].append(place)
        return [(pool, restricted, radius) for pool, (_, restricted, radius) in zip(pools, choices)]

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
    def allowed_places(places, weather, window, limits):
        hazards = weather.conditions(*window)
        max_distance_m = PRECIPITATION_DISTANCE_M if PRECIPITATION_HAZARDS.intersection(hazards) else None
        allowed = []
        for place in places.places:
            if place.kind == "indoor":
                if max_distance_m is None or place.distance_m <= max_distance_m:
                    allowed.append(place)
            elif schedule([(place, "")], weather, window, max_distance_m,
                          activities=places.activities, limits=limits):
                allowed.append(place)
        standard_slots, _ = outdoor_slots(weather, window, limits)
        restricted = bool(hazards) and not standard_slots and all(place.kind == "indoor" for place in allowed)
        return allowed, restricted, max_distance_m

    def plan_visits(self, allowed, weather, restricted, interests, matches, window):
        if not allowed:
            return []
        if wants_meal(interests):
            food = [p for p in allowed if p.category == "restaurant"]
            food.sort(key=lambda p: "предлагают" not in p.extract)
            sights = [p for p in allowed if p.category != "restaurant"]
            count = min(len(sights), MAX_PLACES - min(2, len(food)))
            allowed = sights[:count] + food[:MAX_PLACES - count]
        by_id = {place.id: place for place in allowed}
        step_properties = {"id": {"type": "integer", "enum": list(by_id)}}
        step_properties["description"] = TEXT
        instructions = (
            "Ты местный советчик. Подбери несколько разных вариантов для конкретного запроса. "
            "Если просят и впечатления, и ресторан, напиши абзац про КАЖДЫЙ переданный вариант. "
            "Для ресторана объясни выбор через указанную кухню. Конкретные блюда упоминай только если они "
            "названы в facts. Начинай с интересной детали, без приглашения и названия заведения. "
            "Для каждого ID напиши по-русски небольшой абзац из 2–4 предложений. Возьми из facts "
            "конкретную деталь и подскажи, чему уделить внимание именно этому путешественнику. Пиши так, как посоветовал бы знакомому. "
            "Обращайся на вы. Не повторяй название. Не выдумывай экспонаты, меню, цены, отзывы или расписание. "
            "Порядок и время визитов определит алгоритм. Не упоминай утро, вечер и предыдущие остановки. Первое предложение сразу о самом интересном внутри или на месте. Опускай приглашения «начните с посещения», «посетите», «не пропустите». Название и время будут над абзацем. Не описывай дорогу. Вместо общих похвал и фраз вроде «место понравится любителям истории» напиши, что именно здесь стоит посмотреть. "
            "Не добавляй рекомендации по погоде или занятиям вне списка activities этого места."
        )
        if restricted:
            instructions += " Только занятия внутри выбранного заведения. Не описывай перемещения или занятия на улице."
        visits = []
        try:
            result = self.model.ask(
                instructions,
                {"interests": interests, "weather": {"restricted": restricted,
                                                      "reason": weather.explain(weather.conditions(*window))},
                 "places": [{"id": p.id, "title": p.title, "kind": p.kind,
                             "facts": p.extract, "distance_m": p.distance_m,
                             "activities": [activity.phrase for activity in matches.get(p, ())]} for p in allowed]},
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
                    note = "" if restricted else checked_description(step.get("description", ""), place.extract)
                    visits.append((place, note))
                    seen.add(place_id)
                    if len(visits) == MAX_PLACES:
                        break
        except ServiceError:
            pass

        seen = {p.id for p, _ in visits}
        visits.extend((p, "") for p in allowed if p.id not in seen and
                      (p.kind != "unknown" or p.category == "restaurant" or p in matches))
        visits.sort(key=lambda item: item[0] not in matches)
        if wants_meal(interests):
            sights = [item for item in visits if item[0].category != "restaurant"]
            food = [item for item in visits if item[0].category == "restaurant"]
            count = min(len(sights), MAX_PLACES - min(2, len(food)))
            return sights[:count] + food[:MAX_PLACES - count]
        return visits[:MAX_PLACES]

    def format_answer(self, city, weather, visits, restricted, partial, *, max_distance_m, meal,
                      window, limits, activities, matches):
        paragraphs = [f"{city.name}, {weather.date:%d.%m.%Y}."]
        stops = schedule(visits, weather, window, max_distance_m, activities=matches, limits=limits)
        matched_activities = {activity for linked in matches.values() for activity in linked}
        for activity in activities:
            action = activity.action or f"включить в планы «{activity.phrase}»"
            stop = next((stop for stop in stops if activity in stop.activities), None)
            if stop:
                paragraphs.append(f"Можно {action} с {clock(stop.start)} до {clock(stop.end)}.")
                continue
            _, reason = outdoor_slots(weather, window, limits, activity)
            if reason:
                decision = (f"Я бы отложил идею {activity.action}" if activity.action
                            else f"План «{activity.phrase}» я бы отложил")
                explanation = reason[0].upper() + reason[1:]
                paragraphs.append(f"{decision}. {explanation}.")
            elif activity in matched_activities:
                paragraphs.append(f"По погоде можно {action}, но вписать это в маршрут на этот день не получилось.")
            else:
                paragraphs.append(f"По погоде можно {action}, но я не нашёл подходящего места.")

        if activities and not any(stop.activities for stop in stops):
            alternative = next((stop.place for stop in stops
                                if stop.place.kind == "indoor" and stop.place.category != "restaurant"), None)
            if alternative:
                paragraphs.append(f"Вместо этого можно посетить «{alternative.title}».")

        if weather.values:
            values = weather.values
            weather_text = (
                f"По прогнозу Open-Meteo будет от {values['temperature_2m_min']:g} до "
                f"{values['temperature_2m_max']:g} °C."
            )
            if values["precipitation_sum"] == 0 and not weather.conditions(*window).intersection(PRECIPITATION_HAZARDS):
                weather_text += " Осадков не ожидается."
            if activities:
                paragraphs.append(weather_text)
            else:
                paragraphs[0] += " " + weather_text
        if restricted and not activities:
            reason = weather.explain(weather.conditions(*window))
            if visits:
                choice = "места в помещении поблизости" if max_distance_m is not None else "места в помещении"
                paragraphs[0] += f" На эту дату я бы выбрал {choice} — {reason}."
            else:
                paragraphs[0] += f" С прогулкой на улице я бы пока повременил — {reason}."
        if partial:
            paragraphs.append("Часть результатов поиска мест недоступна.")

        outdoor = [s for s in stops if s.place.kind != "indoor"]
        if outdoor and weather.values:
            hours = {h for stop in outdoor for h in range(stop.start // 60, (stop.end - 1) // 60 + 1)}
            temperatures = [(weather.hourly or {}).get(h, {}).get("temperature") for h in hours]
            if all(t is not None for t in temperatures):
                cool, warm = min(temperatures), max(temperatures)
            else:
                cool, warm = weather.values["temperature_2m_min"], weather.values["temperature_2m_max"]
            if warm <= 0:
                paragraphs.append("Для прогулки оденьтесь потеплее. Пригодятся зимняя куртка, шапка и перчатки. "
                                  "Если начнёте мёрзнуть, сократите прогулку.")
            elif cool < 10:
                paragraphs.append("Для прогулки возьмите тёплую куртку. На улице может быть прохладно.")
            elif warm >= 28:
                paragraphs.append("Для прогулки возьмите воду и головной убор, а для отдыха выбирайте тень.")
        notes = dict(visits)
        museum_details = self.attractions.enrich_museums(city, [stop.place for stop in stops])
        if stops:
            start = min(window[0], stops[0].start)
            end = max(window[1], stops[-1].end)
            paragraphs.append(f"План на день с {clock(start)} до {clock(end)} по местному времени.")
        for stop in stops:
            place = stop.place
            label = place.title
            if place.category == "restaurant":
                meal_name = "Завтрак" if stop.start < 11 * 60 else "Ужин" if stop.start >= 17 * 60 else "Обед"
                label = f"{meal_name} в ресторане «{place.title}»"
            text = f"{clock(stop.start)} — {label}"
            description = remove_repeated_title(place.title, notes[place] or source_description(place.extract))
            if description:
                text += "\n" + description
            if place in museum_details:
                text += "\n" + remove_repeated_title(place.title, museum_details[place].description)
            paragraphs.append(text)
        if stops and stops[-1].end < window[1]:
            paragraphs.append(f"После {clock(stops[-1].end)} можно оставить время для себя.")
        unconfirmed = [f"«{s.place.title}»" for s in stops if not s.hours_known and s.place.kind != "outdoor"]
        if unconfirmed:
            paragraphs.append("Перед поездкой стоит уточнить часы работы: " + ", ".join(unconfirmed) + ".")
        if meal and not any(s.place.category == "restaurant" for s in stops):
            paragraphs.append("Вы просили включить ресторан. Подходящее заведение для этого маршрута и времени подтвердить не удалось.")
        if visits and not stops:
            paragraphs.append("В заданные часы не удалось разместить посещения с учётом расписаний и погоды.")
        elif not stops and restricted:
            if max_distance_m is None:
                paragraphs.append("Подтверждённых вариантов в помещении среди найденных объектов нет.")
            else:
                paragraphs.append(
                    f"Подтверждённых вариантов в помещении в радиусе {max_distance_m / 1000:g} км "
                    "от точки поиска не нашлось."
                )
        elif not stops:
            paragraphs.append("Подходящие достопримечательности в доступной выдаче не найдены.")

        sources = [f"прогноз Open-Meteo — {FORECAST_URL}"] if weather.values else []
        sources.extend(f"«{place.title}» — {place.url}" for place in (s.place for s in stops))
        sources.extend(f"Расписание «{s.place.title}» — {s.place.hours_url}" for s in stops if s.place.hours_url)
        sources.extend(f"Коллекция «{place.title}» ({urlsplit(url).hostname}) — {url}"
                       for place, details in museum_details.items() for url in details.sources)
        if sources:
            paragraphs.append("Источники\n" + "\n".join(sources))
        return "\n\n".join(paragraphs)


VIEW_WORDS = re.compile(r"\b(?:вид(?:а|ы|ом|ами)?|панорам\w*|смотров\w+)\b", re.I)


def checked_description(note, extract):
    if not extract or not isinstance(note, str):
        return ""
    note = " ".join(note.split())
    if re.search(r"\b(?:[А-ЯЁ]|им)\.$", note):
        return ""
    if len(note) > 750 or re.search(r"https?://|www\.", note, re.I):
        return ""
    if VIEW_WORDS.search(note) and not VIEW_WORDS.search(extract):
        return ""
    if not set(re.findall(r"\d+", note)).issubset(re.findall(r"\d+", extract)):
        return ""
    return note


def source_description(extract):
    text = " ".join(extract.split())
    # A Russian initial is part of a name, e.g. «И. С. Никитина».
    sentences = re.split(r"(?<!\b[А-ЯЁ]\.)(?<!\bим\.)(?<=[.!?])\s+(?=[А-ЯЁA-Z«(])", text)
    complete = [part for part in sentences if part.endswith((".", "!", "?"))]
    return " ".join(complete[:3])



def remove_repeated_title(title, description):
    invitation = r"^(?:Посетите|Загляните в|Выберите) [«\"]?" + re.escape(title) + r"[»\"]?\.\s+"
    description = re.sub(invitation, "", description, flags=re.I)
    name, separator, detail = description.partition(" — ")
    source_title = name.replace("\u0301", "")
    if separator and detail and source_title.casefold() == title.casefold():
        return f"Это {detail}"
    return description
