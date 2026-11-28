from dataclasses import asdict
from datetime import date, datetime, timedelta
from io import BytesIO
from ssl import SSLEOFError
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from tourist_advisor.attractions import AttractionsAgent, Place, classify
from tourist_advisor.orchestrator import Orchestrator, checked_description, resolve_day, source_description
from tourist_advisor.services import City, ServiceError, YandexHTTPSConnection
from tourist_advisor.weather import WeatherAgent


CITY = City(1, "Ростов-на-Дону", 47.22, 39.71, "Ростовская область", "Россия", "Europe/Moscow")
OTHER_CITY = City(2, "Ростов Великий", 57.19, 39.42, "Ярославская область", "Россия", "Europe/Moscow")
MUSEUM = Place(10, "Музей истории", "indoor", 600, "В музее собраны фотографии города. Здесь есть архивные карты.")
PARK = Place(20, "Городской парк", "outdoor", 200, "Парк")
UNKNOWN = Place(30, "Историческое здание", "unknown", 300, "Здание")
DISTANT_MUSEUM = Place(40, "Дальний музей", "indoor", 7200, "Историческая экспозиция.")
EMBANKMENT = Place(50, "Городская набережная", "outdoor", 400, "Набережная реки.")
EDGE_MUSEUM = Place(60, "Музей на границе", "indoor", 3000, "Историческая экспозиция.")
OUTSIDE_RADIUS_MUSEUM = Place(61, "Музей за границей поиска", "indoor", 3001, "Историческая экспозиция.")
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
                "waterfront": "по набережной" in data["query"],
                "mountain_hike": "поход в горы" in data["query"],
            }
        if "hazards" in data:
            return {"primary_hazard": "rain"}
        if "weather" in data:
            return {"steps": [
                {"id": 40},
                {"id": 50},
                {"id": 61},
                {"id": 60},
                {"id": 20},
                {"id": 30},
                {"id": 10, "description": "Потом сходите в Городской парк." if data["weather"]["restricted"]
                 else "Фотографии и архивные карты помогут увидеть, как менялся город."},
                {"id": 9999, "description": "Несуществующее место."},
                {"id": 10, "description": "Дубликат."},
            ]}
        return {"ids": [40, 50, 61, 60, 20, 30, 10, 9999, 10]}

    def run_query(self, weather_data=None, places=(MUSEUM, PARK, UNKNOWN), query=None):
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
            return self.advisor.advise(query or "Что посмотреть в Ростове-на-Дону сегодня? Интересует история", self.choose_city)

    def rain(self):
        return {"daily": {"time": [self.day.isoformat()], **{key: [value] for key, value in VALUES.items()},
                          "weather_code": [61], "precipitation_sum": [3]}}

    def test_trip_assigns_waterfront_to_dry_day_and_museum_to_rainy_day(self):
        tomorrow = self.day + timedelta(days=1)
        daily = {"time": [self.day.isoformat(), tomorrow.isoformat()],
                 **{key: [value, value] for key, value in VALUES.items()}}
        daily["weather_code"] = [0, 61]
        result = self.run_query({"daily": daily}, (MUSEUM, EMBANKMENT),
                                "Ростове-на-Дону сегодня на два дня с 11:00 до 17:00")
        dry, wet = result.split("День 2.")
        self.assertIn("День 1.", dry)
        self.assertIn("с 11:00 до 17:00", dry)
        self.assertIn(EMBANKMENT.title, dry)
        self.assertNotIn(EMBANKMENT.title, wet)
        self.assertIn(MUSEUM.title, wet)
        self.assertNotIn(MUSEUM.title, dry)

    def test_museum_description_keeps_full_name_after_abbreviations(self):
        fact = "Музей им. И. С. Никитина рассказывает о писателях края."
        self.assertEqual(fact, source_description(fact))
        self.assertEqual("", checked_description("Музей им. И. С.", fact))

    def test_snow_discourages_mountain_hike_and_offers_nearby_museum(self):
        trail = Place(20, "Тропа к перевалу", "outdoor", 900, "Горная тропа.")
        forecast = self.rain()
        forecast["daily"].update(weather_code=[73], temperature_2m_min=[-6], temperature_2m_max=[-2])
        query = "Сегодня в Ростове-на-Дону хочу в поход в горы. Люблю историю."
        result = self.run_query(forecast, (trail, DISTANT_MUSEUM, MUSEUM), query)
        self.assertIn("Поход в горы лучше отложить", result)
        self.assertIn("снег", result)
        self.assertIn(MUSEUM.title, result)
        self.assertNotIn(trail.title, result)
        self.assertNotIn(DISTANT_MUSEUM.title, result)
        empty = self.run_query(forecast, (trail,), query)
        self.assertIn("Поход в горы лучше отложить", empty)
        self.assertIn("не нашлось", empty)
        self.assertNotIn(MUSEUM.title, empty)

    def test_weather_advice_for_requested_waterfront(self):
        query = "Хочу погулять по набережной в Ростове-на-Дону сегодня. Люблю историю."
        forecast = {"daily": {"time": [self.day.isoformat()], **{k: [v] for k, v in VALUES.items()},
                              "temperature_2m_min": [-6.8], "temperature_2m_max": [-4.6]}}
        answer = self.run_query(forecast, (MUSEUM, EMBANKMENT), query)
        self.assertIn("Для прогулки по набережной оденьтесь потеплее", answer)
        self.assertIn(EMBANKMENT.title, answer)
        for code in (61, 73):
            wet = self.rain()
            wet["daily"]["weather_code"] = [code]
            answer = self.run_query(wet, (MUSEUM, EMBANKMENT), query)
            self.assertIn("Прогулку по набережной я бы отложил", answer)
            self.assertNotIn(EMBANKMENT.title, answer)
            self.assertIn(MUSEUM.title, answer)

    def test_mixed_request_keeps_nearby_restaurant_even_if_model_omits_it(self):
        food = Place(-2, "Бистро", "indoor", 900, "Здесь предлагают балканскую кухню.", "restaurant")
        far = Place(-3, "Дальний ресторан", "indoor", 3100, "Ресторан.", "restaurant")
        patio = Place(-4, "Летний ресторан", "unknown", 200, "Ресторан.", "restaurant")
        query = "Что посмотреть в Ростове-на-Дону сегодня? И посоветуйте ресторан."
        answer = self.run_query(self.rain(), (food, far, patio, MUSEUM), query)
        for expected in (MUSEUM.title, food.title, food.extract, food.url):
            self.assertIn(expected, answer)
        for excluded in (far.title, patio.title):
            self.assertNotIn(excluded, answer)
        self.assertIn("ресторан", self.run_query(self.rain(), (MUSEUM,), query).lower())

    def test_initials_remain_part_of_museum_description(self):
        fact = "Дом-музей И. С. Никитина посвящён поэту."
        self.assertEqual(fact, source_description(fact))

    def test_rain_ignores_outdoor_and_fabricated_ids(self):
        result = self.run_query(self.rain())
        self.assertIn("Музей истории", result)
        self.assertIn("возможен дождь", result)
        self.assertNotIn("Городской парк", result)
        self.assertNotIn("Историческое здание", result)
        self.assertNotIn("9999", result)
        self.assertIn("В музее собраны фотографии города.", result)
        prompt = self.model.ask.call_args.args[1]
        self.assertEqual([10], [row["id"] for row in prompt["places"]])

    def test_in_rain_and_snow_only_nearby_indoor_choices_reach_model_and_answer(self):
        places = (DISTANT_MUSEUM, EMBANKMENT, EDGE_MUSEUM, OUTSIDE_RADIUS_MUSEUM, MUSEUM)
        for weather_code, weather_name in ((61, "дождь"), (73, "снег")):
            with self.subTest(weather=weather_name):
                forecast = self.rain()
                forecast["daily"]["weather_code"] = [weather_code]
                result = self.run_query(forecast, places)
                self.assertIn(weather_name, result)
                # Both reach the planner, but the transfer cannot be verified within 3 km.
                self.assertIn(EDGE_MUSEUM.title, result)
                self.assertNotIn("Дорога до", result)
                self.assertNotIn("Затем можно добавить", result)
                for excluded in (DISTANT_MUSEUM, EMBANKMENT, OUTSIDE_RADIUS_MUSEUM):
                    self.assertNotIn(excluded.title, result)
                prompt = self.model.ask.call_args.args[1]
                self.assertEqual({10, 60}, {row["id"] for row in prompt["places"]})

    def test_in_snow_without_nearby_indoor_choices_reports_no_match(self):
        forecast = self.rain()
        forecast["daily"]["weather_code"] = [73]
        result = self.run_query(forecast, (DISTANT_MUSEUM, EMBANKMENT))
        self.assertIn("Подтверждённых вариантов в помещении", result)
        self.assertIn("3 км", result)
        self.assertNotIn(DISTANT_MUSEUM.title, result)
        self.assertNotIn(EMBANKMENT.title, result)
        self.assertFalse(any("weather" in call.args[1] for call in self.model.ask.call_args_list))

    def test_dry_forecast_can_still_recommend_distant_indoor_places(self):
        self.assertIn(DISTANT_MUSEUM.title, self.run_query(places=(DISTANT_MUSEUM,)))

    def test_dry_forecast_allows_a_park(self):
        self.assertIn("Городской парк", self.run_query())

    def test_answer_uses_order_and_expanded_model_description(self):
        result = self.run_query()
        for technical_label in ("Дорога до", "Посещение «", "OSRM", "Заложите около"):
            self.assertNotIn(technical_label, result)
        self.assertIn("10:00 — Городской парк", result)
        self.assertIn("— Музей истории\nФотографии и архивные карты", result)
        self.assertIn("Источники\n«Городской парк»", result.replace(
            "прогноз Open-Meteo — https://api.open-meteo.com/v1/forecast\n", ""))
        self.assertNotIn("Несуществующее место", result)
        self.assertNotIn("Дубликат.", result)

    def test_unverified_view_and_height_are_omitted_from_model_description(self):
        extract = "Это возвышенность на северо-востоке города."
        self.assertEqual("", checked_description("Здесь открывается вид на город.", extract))
        self.assertEqual("", checked_description("Высота возвышенности составляет 165 метров.", extract))

    def test_attraction_agent_passes_interests_to_search(self):
        with patch("tourist_advisor.attractions.call_tool", return_value={"places": [], "partial": False}) as search:
            self.advisor.attractions.find(CITY, "горы")
        self.assertEqual("горы", search.call_args.kwargs["interests"])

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
        self.assertIn("Open-Meteo", result)
        self.assertIn("достопримечательности в доступной выдаче не найдены", result)

    def test_search_failure_preserves_forecast(self):
        result = self.run_query(places=[])
        self.assertIn("Open-Meteo", result)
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


class YandexConnectionTests(TestCase):
    def test_tls_retry_preserves_the_in_flight_request_state(self):
        dropped_socket = Mock()
        working_socket = Mock()
        working_socket.makefile.return_value = BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"
        )
        connection = YandexHTTPSConnection("ai.api.cloud.yandex.net")

        def interrupted_connect():
            connection.sock = dropped_socket
            raise SSLEOFError("test handshake interruption")

        def successful_connect():
            connection.sock = working_socket

        with patch("tourist_advisor.services.sleep"), patch(
            "http.client.HTTPSConnection.connect",
        ) as connect:
            attempts = iter((interrupted_connect, successful_connect))
            connect.side_effect = lambda: next(attempts)()
            connection.request("POST", "/v1/chat/completions", body=b"{}")
            with connection.getresponse() as response:
                self.assertEqual(b"{}", response.read())
        dropped_socket.close.assert_called_once()
