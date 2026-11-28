from dataclasses import dataclass, replace
from datetime import date, datetime
from math import isfinite
from zoneinfo import ZoneInfo

from .mcp_client import call_tool
from .services import ServiceError


DAILY_FIELDS = (
    "temperature_2m_min", "temperature_2m_max", "precipitation_sum",
    "precipitation_probability_max", "wind_gusts_10m_max", "weather_code",
)
RAIN_CODES = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82}
SNOW_CODES = {71, 73, 75, 77, 85, 86}
STORM_CODES = {95, 96, 99}
KNOWN_CODES = {0, 1, 2, 3, 45, 48} | RAIN_CODES | SNOW_CODES | STORM_CODES
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
REASONS = {
    "rain": "по прогнозу возможен дождь",
    "snow": "по прогнозу возможен снег",
    "storm": "по прогнозу возможна гроза",
    "precipitation": "в прогнозе указаны осадки",
    "probability": "вероятность осадков достигает порога 60 %",
    "wind": "прогнозируются порывы ветра от 60 км/ч",
    "cold": "минимальная температура достигает −20 °C или ниже",
    "heat": "максимальная температура достигает +35 °C или выше",
    "fog": "по прогнозу возможен туман",
}


@dataclass(frozen=True)
class WeatherReport:
    date: date
    status: str
    values: dict | None = None
    reason: str = ""
    hourly: dict | None = None


class WeatherAgent:
    def __init__(self, model):
        self.model = model

    def forecast(self, city, day):
        return self.forecasts(city, [day])[0]

    def forecasts(self, city, days):
        local_today = datetime.now(ZoneInfo(city.timezone)).date()
        covered = {day for day in days if 0 <= (day - local_today).days < 16}
        data = {}
        if covered:
            try:
                data = call_tool("tourist_advisor.weather_server", "get_forecast",
                                 latitude=city.latitude, longitude=city.longitude, timezone=city.timezone)
            except ServiceError:
                pass
        return [self.report(day, data) if day in covered else
                WeatherReport(day, "unavailable", reason="дата вне доступного горизонта прогноза")
                for day in days]

    def report(self, day, data):
        try:
            daily = data["daily"]
            index = daily["time"].index(day.isoformat())
            values = {field: daily[field][index] for field in DAILY_FIELDS}
        except (ServiceError, KeyError, IndexError, TypeError, ValueError, AttributeError):
            return WeatherReport(day, "unavailable", reason="прогноз на запрошенную дату недоступен")
        if any(type(value) not in (int, float) or not isfinite(value) for value in values.values()):
            return WeatherReport(day, "unavailable", reason="в прогнозе отсутствуют обязательные значения")
        if (values["weather_code"] not in KNOWN_CODES
                or values["temperature_2m_min"] > values["temperature_2m_max"]
                or values["precipitation_sum"] < 0
                or not 0 <= values["precipitation_probability_max"] <= 100
                or values["wind_gusts_10m_max"] < 0):
            return WeatherReport(day, "unavailable", reason="прогноз содержит некорректные значения")

        hourly = {}
        raw = data.get("hourly") or {}
        fields = ["temperature_2m", "weather_code", "precipitation", "precipitation_probability", "wind_gusts_10m"]
        for i, stamp in enumerate(raw.get("time", [])):
            if not stamp.startswith(day.isoformat() + "T"):
                continue
            try:
                temp, code, rain, probability, wind = [raw[k][i] for k in fields]
                if code not in KNOWN_CODES or not all(isinstance(v, (float, int)) and isfinite(v)
                                                      for v in (temp, rain, probability, wind)):
                    continue
                hourly[int(stamp[11:13])] = {"temperature": temp, "hazards": self.hazards({
                    "temperature_2m_min": temp, "temperature_2m_max": temp, "weather_code": code,
                    "precipitation_sum": rain, "precipitation_probability_max": probability, "wind_gusts_10m_max": wind,
                })}
            except (IndexError, ValueError, TypeError, KeyError):
                continue

        hazards = self.hazards(values)
        if not hazards:
            return WeatherReport(day, "clear", values, hourly=hourly)
        report = WeatherReport(day, "restricted", values, REASONS[hazards[0]], hourly)
        try:
            response = self.model.ask(
                "Выбери самое существенное условие, из-за которого стоит предпочесть помещение. "
                "Верни код ровно из списка hazards.",
                {"measurements": values, "hazards": {key: REASONS[key] for key in hazards}},
                {"primary_hazard": {"type": "string", "enum": hazards}},
            )
            choice = response.get("primary_hazard")
            if choice in hazards:
                return replace(report, reason=REASONS[choice])
        except ServiceError:
            pass
        return report

    @staticmethod
    def hazards(values):
        weather_code = values["weather_code"]
        conditions = {
            "storm": weather_code in STORM_CODES,
            "rain": weather_code in RAIN_CODES,
            "snow": weather_code in SNOW_CODES,
            "precipitation": values["precipitation_sum"] > 0,
            "probability": values["precipitation_probability_max"] >= 60,
            "wind": values["wind_gusts_10m_max"] >= 60,
            "cold": values["temperature_2m_min"] <= -20,
            "heat": values["temperature_2m_max"] >= 35,
            "fog": weather_code in {45, 48},
        }
        return [key for key, present in conditions.items() if present]
