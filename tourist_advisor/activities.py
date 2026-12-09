import re
from dataclasses import dataclass

from .services import ServiceError


MAX_ACTIVITIES = 3
PHRASES_SCHEMA = {"type": "array", "maxItems": MAX_ACTIVITIES,
                  "items": {"type": "string", "maxLength": 150}}
SENSITIVITIES = ("wind", "visibility", "slippery", "effort", "site")
ACTIVITY_TIMES = ("any", "sunrise", "sunset")
WATERFRONT_WALK = re.compile(
    r"\b(?:погулять|гулять|прогуляться|пройтись|прогулк\w*)\s+(?:по|на|вдоль)\s+набережн\w*",
    re.I,
)
ACTIVITY_PROPERTIES = {
    "action": {"type": "string", "maxLength": 120},
    "search": {"type": "string", "maxLength": 80},
    "environment": {"type": "string", "enum": ["outdoor", "indoor", "unknown"]},
    "sensitivities": {"type": "array", "items": {"type": "string", "enum": list(SENSITIVITIES)}},
    "time": {"type": "string", "enum": list(ACTIVITY_TIMES)},
}
ACTIVITY_SCHEMA = {
    "type": "object", "properties": ACTIVITY_PROPERTIES,
    "required": list(ACTIVITY_PROPERTIES), "additionalProperties": False,
}


@dataclass(frozen=True)
class Activity:
    phrase: str
    search: str
    sensitivities: tuple[str, ...]
    time: str
    action: str = ""


def recognize_activities(model, query, phrases):
    if not isinstance(phrases, list):
        return []
    requests = {}
    seen = set()
    for phrase in phrases[:MAX_ACTIVITIES]:
        if not isinstance(phrase, str):
            continue
        quote = phrase.strip().casefold()
        if quote and quote in query.casefold() and quote not in seen:
            requests[f"activity_{len(requests) + 1}"] = phrase.strip()
            seen.add(quote)
    if not requests:
        return []

    try:
        result = model.ask(
            "Определи условия для каждого переданного занятия. Используй тот же ключ. "
            "environment — outdoor для открытого воздуха, indoor для помещения, unknown при сомнении. "
            "action — короткая фраза, начинающаяся с глагола в неопределённой форме, "
            "например «погулять по набережной» или «встретить рассвет на смотровой». "
            "Сохрани названное место и не добавляй деталей. Не начинай со слов «можно», «хочу» или «лучше». "
            "search — до четырёх слов для поиска объекта. sensitivities — только подходящие признаки. "
            "wind — порывы, visibility — видимость, slippery — сцепление, effort — физическая нагрузка, "
            "site — нужен прогноз для отдельной местности или данные о состоянии воды или тропы. "
            "Обычной пешей прогулке по городу или набережной достаточно городского прогноза. "
            "time — sunrise для встречи рассвета, "
            "sunset для наблюдения заката, иначе any. Погоду не оценивай.",
            requests, dict.fromkeys(requests, ACTIVITY_SCHEMA),
        )
    except ServiceError:
        result = {}

    activities = []
    for key, phrase in requests.items():
        row = result.get(key, {})
        if not isinstance(row, dict):
            row = {}
        environment = row.get("environment")
        if environment == "indoor":
            continue
        action = row.get("action")
        action = " ".join(action.split()).rstrip(".!?") if isinstance(action, str) else ""
        action = re.sub(r"^(?:(?:можно|хочу|лучше)\s+)+", "", action, flags=re.I)
        if action and phrase.casefold().startswith(action.casefold() + " "):
            action = phrase
        if action:
            action = action[0].lower() + action[1:]
        search, sensitivities, time = (row.get(name) for name in ("search", "sensitivities", "time"))
        if (environment == "outdoor" and isinstance(search, str) and isinstance(sensitivities, list)
                and time in ACTIVITY_TIMES):
            if WATERFRONT_WALK.search(phrase):
                sensitivities = [tag for tag in sensitivities if tag != "site"]
            tags = tuple(tag for tag in SENSITIVITIES if tag in sensitivities)
            activities.append(Activity(phrase, " ".join(search.split()[:4]), tags, time, action))
        else:
            activities.append(Activity(phrase, "", ("unknown_requirements",), "any", action))
    return activities
