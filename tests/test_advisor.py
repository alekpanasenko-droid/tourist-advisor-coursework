from dataclasses import asdict
from datetime import date, datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from tourist_advisor.attractions import AttractionsAgent, Place, classify
from tourist_advisor.orchestrator import Orchestrator, resolve_day
from tourist_advisor.services import City, ServiceError
from tourist_advisor.weather import WeatherAgent


CITY = City(1, "Ростов-на-Дону", 47.22, 39.71, "Ростовская область", "Россия", "Europe/Moscow")
OTHER_CITY = City(2, "Ростов Великий", 57.19, 39.42, "Ярославская область", "Россия", "Europe/Moscow")
MUSEUM = Place(10, "Музей истории", "indoor", 600, "Музей")
PARK = Place(20, "Городской парк", "outdoor", 200, "Парк")
UNKNOWN = Place(30, "Историческое здание", "unknown", 300, "Здание")
VALUES = {
    "temperature_2m_min": 12,
    "temperature_2m_max": 19,
    "precipitation_sum": 0,
    "precipitation_probability_max": 15,
    "wind_gusts_10m_max": 18,
    "weather_code": 0,
}


class AdvisorTests(TestCase):
    def setUp(self):
        self.day = datetime.now(ZoneInfo(CITY.timezone)).date()
        self.model = Mock()
        self.model.ask.side_effect = self.respond
        self.geocode = Mock(return_value=[CITY])
        self.choose_city = Mock(return_value=None)
        self.advisor = Orchestrator(self.model, AttractionsAgent(self.model), WeatherAgent(self.model), self.geocode)

    @staticmethod
    def respond(task, data, _schema):
        if "query" in data:
            ambiguous = "Ростове сегодня" in data["query"]
            return {
                "city_mention": "Ростове" if ambiguous else "Ростове-на-Дону",
                "city": "Ростов-на-Дону",
                "date_expression": "сегодня",
                "interests": "история",
            }
        if "hazards" in data:
            return {"primary_hazard": "rain"}
        return {"ids": [20, 30, 10, 9999, 10]}

    def run_query(self, weather_data=None, places=(MUSEUM, PARK, UNKNOWN)):
        forecast = {"daily": {"time": [self.day.isoformat()],
                              **{key: [value] for key, value in VALUES.items()}}}
        forecast = forecast if weather_data is None else weather_data
        listing = {"places": [asdict(place) for place in places], "partial": False}
        with patch("tourist_advisor.weather.call_tool") as weather, patch("tourist_advisor.attractions.call_tool") as search:
            if isinstance(forecast, Exception):
                weather.side_effect = forecast
            else:
                weather.return_value = forecast
            if isinstance(places, tuple):
                search.return_value = listing
            else:
                search.side_effect = ServiceError("ошибка поиска")
            return self.advisor.advise("Что посмотреть в Ростове-на-Дону сегодня? Интересует история", self.choose_city)

    def rain(self):
        return {"daily": {"time": [self.day.isoformat()], **{key: [value] for key, value in VALUES.items()},
                          "weather_code": [61], "precipitation_sum": [3]}}

    def test_rain_ignores_outdoor_and_fabricated_ids(self):
        result = self.run_query(self.rain())
        self.assertIn("Музей истории", result)
        self.assertIn("возможен дождь", result)
        self.assertNotIn("Городской парк", result)
        self.assertNotIn("Историческое здание", result)
        self.assertNotIn("9999", result)
        prompt = self.model.ask.call_args.args[1]
        self.assertEqual([10], [row["id"] for row in prompt["places"]])

    def test_dry_forecast_allows_a_park(self):
        self.assertIn("Городской парк", self.run_query())

    def test_rain_without_indoor_candidate_returns_no_place(self):
        result = self.run_query(self.rain(), (PARK, UNKNOWN))
        self.assertIn("Подтверждённых вариантов в помещении", result)
        self.assertNotIn("Городской парк", result)

    def test_unavailable_forecast_keeps_only_indoor(self):
        result = self.run_query(ServiceError("ошибка прогноза"))
        self.assertIn("прогноз на запрошенную дату недоступен", result)
        self.assertIn("Музей истории", result)
        self.assertNotIn("Городской парк", result)

    def test_missing_day_changes_forecast_status(self):
        result = self.run_query({"daily": {"time": []}})
        self.assertIn("прогноз на запрошенную дату недоступен", result)
        self.assertNotIn("Городской парк", result)

    def test_empty_search_preserves_forecast(self):
        result = self.run_query(places=())
        self.assertIn("Прогноз Open-Meteo", result)
        self.assertIn("достопримечательности в доступной выдаче не найдены", result)

    def test_search_failure_preserves_forecast(self):
        result = self.run_query(places=[])
        self.assertIn("Прогноз Open-Meteo", result)
        self.assertIn("Часть результатов поиска мест недоступна", result)

    def test_ambiguous_city_requires_confirmation_before_both_agents(self):
        self.geocode.side_effect = [[CITY], [OTHER_CITY]]
        with patch.object(self.advisor.weather, "forecast") as weather, patch.object(self.advisor.attractions, "find") as search:
            result = self.advisor.advise("Что посмотреть в Ростове сегодня?", self.choose_city)
            self.choose_city.assert_called_once_with([OTHER_CITY, CITY])
            weather.assert_not_called()
            search.assert_not_called()
        self.assertIn("Уточните город", result)

    def test_date_beyond_horizon_does_not_call_forecast_server(self):
        with patch("tourist_advisor.weather.call_tool") as weather:
            report = self.advisor.weather.forecast(CITY, self.day + timedelta(days=16))
            weather.assert_not_called()
        self.assertEqual("unavailable", report.status)

    def test_relative_date_crosses_year(self):
        self.assertEqual(resolve_day("завтра", date(2026, 12, 31)), date(2027, 1, 1))

    def test_open_air_museum_not_classified_as_indoor(self):
        self.assertIsNone(classify("Музей под открытым небом", "", ["Музеи России"]))
