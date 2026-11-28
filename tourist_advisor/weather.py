from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from .mcp_client import call_tool
from .services import ServiceError


DAILY_FIELDS = (
    "temperature_2m_min", "temperature_2m_max", "precipitation_sum",
    "precipitation_probability_max", "wind_gusts_10m_max", "weather_code",
)
HOURLY_FIELDS = ("temperature_2m", "weather_code", "precipitation", "precipitation_probability",
                 "wind_gusts_10m", "visibility", "apparent_temperature")
FREEZING_CODES = {56, 57, 66, 67}
RAIN_CODES = {51, 53, 55, 61, 63, 65, 80, 81, 82}
SNOW_CODES = {71, 73, 75, 77, 85, 86}
STORM_CODES = {95, 96, 97, 99}
KNOWN_CODES = {0, 1, 2, 3, 45, 48} | FREEZING_CODES | RAIN_CODES | SNOW_CODES | STORM_CODES
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
PRECIPITATION_HAZARDS = {"rain", "snow", "ice", "storm", "precipitation", "probability"}
REASONS = {
    "storm": "по прогнозу возможна гроза",
    "ice": "возможен гололёд из-за замерзающих осадков",
    "rain": "по прогнозу возможен дождь",
    "snow": "по прогнозу возможен снег",
    "precipitation": "в прогнозе указаны осадки",
    "probability": "вероятность осадков достигает порога 60 %",
    "wind": "прогнозируются порывы ветра от 60 км/ч",
    "cold": "минимальная температура достигает −20 °C или ниже",
    "heat": "максимальная температура достигает +35 °C или выше",
    "fog": "по прогнозу возможен туман",
    "exposed_wind": "порывы ветра достигают порога 40 км/ч для этого занятия",
    "poor_visibility": "видимость по прогнозу ниже 1 км",
    "unknown_visibility": "на часть этого времени нет данных о видимости",
    "slippery": "из-за осадков и температуры около нуля покрытие может быть скользким",
    "effort_temperature": "по прогнозу ощущаемая температура неблагоприятна для нагрузки",
    "unknown": "прогноз на запрошенную дату недоступен",
}


@dataclass(frozen=True)
class WeatherReport:
    date: date
    status: str
    values: dict | None = None
    reason: str = ""
    hourly: dict | None = None
    solar: dict | None = None

    def conditions(self, start, end, sensitivities=()):
        """Return the union of conditions over a half-open interval in local minutes."""
        if self.status == "unavailable" or (self.status == "restricted" and not self.values):
            return {"unknown"}
        hourly = self.hourly or {}
        daily_hazards = set(WeatherAgent.hazards(self.values)) if self.values else set()
        conditions = set()
        for hour in range(start // 60, (end - 1) // 60 + 1):
            row = hourly.get(hour)
            hazards = set(row["hazards"]) if row is not None else daily_hazards
            conditions.update(hazards)
            wind = row.get("wind") if row is not None else (self.values or {}).get("wind_gusts_10m_max")
            if "wind" in sensitivities and wind is not None and wind >= 40 and "wind" not in hazards:
                conditions.add("exposed_wind")
            if "visibility" in sensitivities and "fog" not in hazards:
                visibility = row.get("visibility") if row is not None else None
                if visibility is None:
                    conditions.add("unknown_visibility")
                elif visibility < 1000:
                    conditions.add("poor_visibility")
            if "effort" in sensitivities:
                temperatures = ((row.get("apparent_temperature", row.get("temperature")),)
                                if row is not None else tuple((self.values or {}).get(key) for key in DAILY_FIELDS[:2]))
                if any(t is not None and (t <= -10 or t >= 30) for t in temperatures):
                    conditions.add("effort_temperature")
            if "slippery" in sensitivities and row is not None:
                temperature = row.get("temperature")
                recent = (hourly.get(previous, {}).get("hazards", ()) for previous in range(hour - 3, hour))
                if (temperature is not None and temperature <= 1
                        and any(PRECIPITATION_HAZARDS.intersection(prior_hazards) for prior_hazards in recent)):
                    conditions.add("slippery")
        return conditions

    def explain(self, hazards):
        hazards = set(hazards)
        if hazards.intersection({"storm", "ice", "rain", "snow"}):
            hazards.difference_update({"precipitation", "probability"})
        elif "precipitation" in hazards:
            hazards.discard("probability")
        reasons = [(self.reason or reason) if key == "unknown" else reason
                   for key, reason in REASONS.items() if key in hazards]
        return ". ".join(reasons[:1] + [reason[0].upper() + reason[1:] for reason in reasons[1:]])


class WeatherAgent:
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

        solar = {}
        for event in ("sunrise", "sunset"):
            try:
                moment = datetime.fromisoformat(daily[event][index])
                if moment.date() == day:
                    solar[event] = moment.hour * 60 + moment.minute
            except (IndexError, ValueError, TypeError, KeyError):
                pass

        hazards = self.hazards(values)
        return WeatherReport(day, "restricted" if hazards else "clear", values,
                             hourly=self.hourly_report(day, data.get("hourly")), solar=solar)

    @classmethod
    def hourly_report(cls, day, raw):
        if not isinstance(raw, dict) or not isinstance(raw.get("time"), list):
            return {}
        samples = {}
        for i, stamp in enumerate(raw["time"]):
            try:
                moment = datetime.fromisoformat(stamp)
                hour = (moment.date() - day).days * 24 + moment.hour
                if not -3 <= hour <= 24 or moment.minute or moment.second:
                    continue
            except (TypeError, ValueError):
                continue
            values = {}
            for field in HOURLY_FIELDS:
                try:
                    value = raw[field][i]
                except (KeyError, IndexError, TypeError):
                    continue
                if type(value) in (int, float) and isfinite(value):
                    values[field] = value
            samples[moment] = values

        hourly = {}
        for moment, instant in samples.items():
            hour = (moment.date() - day).days * 24 + moment.hour
            if hour == 24:
                continue
            # The accumulation fields at 11:00 describe 10:00–11:00.
            following = samples.get(moment + timedelta(hours=1), {})
            temp, code = instant.get("temperature_2m"), instant.get("weather_code")
            rain, probability, wind = (following.get(field) for field in HOURLY_FIELDS[2:5])
            if (temp is None or code not in KNOWN_CODES or rain is None or rain < 0
                    or probability is None or not 0 <= probability <= 100 or wind is None or wind < 0):
                continue
            hourly[hour] = {
                "temperature": temp, "wind": wind,
                "hazards": cls.hazards(dict(zip(DAILY_FIELDS, (temp, temp, rain, probability, wind, code)))),
                "apparent_temperature": instant.get("apparent_temperature", temp),
                "visibility": instant.get("visibility"),
            }
        return hourly

    @staticmethod
    def hazards(values):
        weather_code = values["weather_code"]
        conditions = {
            "storm": weather_code in STORM_CODES,
            "ice": weather_code in FREEZING_CODES,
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
