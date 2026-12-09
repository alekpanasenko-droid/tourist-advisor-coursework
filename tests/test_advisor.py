from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from io import BytesIO
from ssl import SSLEOFError
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from tourist_advisor.attractions import AttractionsAgent, Place, classify
from tourist_advisor.orchestrator import Orchestrator, checked_description, source_description
from tourist_advisor.services import City, ServiceError, YandexHTTPSConnection
from tourist_advisor.trip_dates import resolve_day
from tourist_advisor.weather import WeatherAgent


CITY = City(1, "Ростов-на-Дону", 47.22, 39.71, "Ростовская область", "Россия", "Europe/Moscow")
OTHER_CITY = City(2, "Ростов Великий", 57.19, 39.42, "Ярославская область", "Россия", "Europe/Moscow")
MUSEUM = Place(10, "Музей истории", "indoor", 600, "В музее собраны фотографии города. Здесь есть архивные карты.")
PARK = Place(20, "Городской парк", "outdoor", 200, "Парк")
UNKNOWN = Place(30, "Историческое здание", "unknown", 300, "Здание")
DISTANT_MUSEUM = Place(40, "Дальний музей", "indoor", 7200, "Историческая экспозиция.")
EMBANKMENT = Place(50, "Городская набережная", "outdoor", 400, "Набережная реки.")
VIEWPOINT = Place(70, "Смотровая площадка", "outdoor", 500, "Панорама города.")
BIKE_PATH = Place(71, "Велодорожка на дамбе", "outdoor", 500, "Велодорожка вдоль водохранилища.")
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
        self.advisor = Orchestrator(self.model, AttractionsAgent(self.model), WeatherAgent(), self.geocode)

    @staticmethod
    def respond(task, data, _schema):
        profiles = {
            phrase: {"action": action or phrase, "search": search, "sensitivities": tags,
                     "time": time, "environment": environment}
            for phrase, action, search, tags, time, environment in (
                ("погулять по набережной", "можно погулять", "набережная", ["wind", "site"], "any", "outdoor"),
                ("поход в горы", "пойти в горы", "перевал", ["site", "effort"], "any", "outdoor"),
                ("встретить рассвет на смотровой", "", "смотровая площадка", ["visibility"], "sunrise", "outdoor"),
                ("посмотреть панораму", "", "смотровая площадка", ["visibility"], "any", "outdoor"),
                ("проехать на велосипеде по дамбе", "", "велодорожка", ["wind", "slippery"], "any", "outdoor"),
                ("сходить в музей истории", "", "музей истории", [], "any", "indoor"),
            )
        }
        if "query" in data:
            query = data["query"]
            ambiguous = "Ростове сегодня" in query
            return {
                "city_mention": "Ростове" if ambiguous else "Ростове-на-Дону",
                "city": "Ростов-на-Дону",
                "date_expression": "сегодня",
                "interests": "история",
                "outdoor_phrases": [phrase for phrase in profiles if phrase in query],
            }
        if "activity_1" in data:
            return {key: profiles[phrase] for key, phrase in data.items()}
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
        matching_places = {
            "погулять по набережной": EMBANKMENT.id,
            "поход в горы": 20,
            "встретить рассвет на смотровой": VIEWPOINT.id,
            "посмотреть панораму": VIEWPOINT.id,
            "проехать на велосипеде по дамбе": BIKE_PATH.id,
        }
        return {"ids": [40, 50, 61, 60, 70, 71, 20, 30, 10, 9999, 10], "matches": [
            {"place_id": matching_places[phrase], "activity_index": i}
            for i, phrase in enumerate(data["activities"]) if phrase in matching_places
        ]}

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

    def hourly_forecast(self, changes=None, **daily_overrides):
        midnight = datetime.combine(self.day, datetime.min.time())
        changes = changes or {}
        baseline = {"temperature_2m": 15, "weather_code": 0, "precipitation": 0,
                    "precipitation_probability": 0, "wind_gusts_10m": 18, "visibility": 10_000,
                    "apparent_temperature": 15}
        return {"daily": {"time": [self.day.isoformat()], **{k: [v] for k, v in VALUES.items()},
                          "sunrise": [f"{self.day}T06:20"], **daily_overrides},
                "hourly": {"time": [(midnight + timedelta(hours=h)).isoformat(timespec="minutes") for h in range(25)],
                           **{key: [changes.get(h, {}).get(key, value) for h in range(25)]
                              for key, value in baseline.items()}}}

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

    def test_web_search_adds_new_details_and_cited_links_for_scheduled_museums(self):
        source = "https://museum.example/collection/"
        detail = "В археологической коллекции есть найденные при раскопках средневековые печати."
        search = Mock(return_value=(detail, (MUSEUM.url, source, source.rstrip("/"))))
        self.advisor.attractions.web_search = search
        result = self.run_query(self.rain(), (MUSEUM, PARK, DISTANT_MUSEUM))
        search.assert_called_once()
        search_input = search.call_args.args[1]
        self.assertEqual(MUSEUM.title, search_input["музей"])
        self.assertEqual(CITY.label, search_input["город"])
        self.assertIn(MUSEUM.extract, result)
        self.assertIn(detail, result)
        self.assertIn(f"Коллекция «{MUSEUM.title}» (museum.example) — {source}", result)
        self.assertEqual(1, result.count("Коллекция «"))

    def test_museum_description_falls_back_when_web_search_has_no_verified_source(self):
        source = "https://museum.example/collection/"
        detail = "В археологической коллекции есть найденные при раскопках средневековые печати."
        search = Mock(side_effect=[
            (detail, (MUSEUM.url, "javascript:alert(1)")),
            ServiceError("Веб-поиск недоступен"),
            (f"На выставке «Неподтверждённое название» можно увидеть печати. {detail}", (source,)),
        ])
        self.advisor.attractions.web_search = search
        for _ in range(3):
            result = self.run_query(self.rain(), (MUSEUM,))
            self.assertIn(MUSEUM.extract, result)
            self.assertNotIn(detail, result)
            self.assertNotIn(source, result)

    def test_snow_discourages_mountain_hike_and_offers_nearby_museum(self):
        trail = Place(20, "Тропа к перевалу", "outdoor", 900, "Горная тропа.")
        forecast = self.rain()
        forecast["daily"].update(weather_code=[73], temperature_2m_min=[-6], temperature_2m_max=[-2])
        query = "Сегодня в Ростове-на-Дону хочу в поход в горы. Люблю историю."
        result = self.run_query(forecast, (trail, DISTANT_MUSEUM, MUSEUM), query)
        self.assertIn("Я бы отложил идею пойти в горы", result)
        self.assertIn("Доступен только городской прогноз", result)
        self.assertIn("снег", result)
        self.assertIn(MUSEUM.title, result)
        self.assertNotIn(trail.title, result)
        self.assertNotIn(DISTANT_MUSEUM.title, result)
        empty = self.run_query(forecast, (trail,), query)
        self.assertIn("Я бы отложил идею пойти в горы", empty)
        self.assertIn("не нашлось", empty)
        self.assertNotIn(MUSEUM.title, empty)
        dry = self.run_query(self.hourly_forecast(), (trail, MUSEUM), query)
        self.assertIn("Доступен только городской прогноз", dry)
        self.assertNotIn(trail.title, dry)
        self.assertIn(MUSEUM.title, dry)

    def test_weather_advice_for_requested_waterfront(self):
        query = "Хочу погулять по набережной в Ростове-на-Дону сегодня. Люблю историю."
        forecast = {"daily": {"time": [self.day.isoformat()], **{k: [v] for k, v in VALUES.items()},
                              "temperature_2m_min": [-6.8], "temperature_2m_max": [-4.6]}}
        answer = self.run_query(forecast, (MUSEUM, EMBANKMENT), query)
        self.assertIn("Для прогулки оденьтесь потеплее", answer)
        self.assertIn("Можно погулять по набережной с ", answer)
        self.assertIn(EMBANKMENT.title, answer)
        for code, reason in ((61, "возможен дождь"), (73, "возможен снег")):
            wet = self.rain()
            wet["daily"]["weather_code"] = [code]
            answer = self.run_query(wet, (MUSEUM, EMBANKMENT), query)
            opening = answer.split("\n\n")[1]
            self.assertIn("Я бы отложил идею погулять по набережной", opening)
            self.assertIn(reason, opening)
            self.assertNotIn(EMBANKMENT.title, answer)
            self.assertIn(f"Вместо этого можно посетить «{MUSEUM.title}».", answer)

    def test_waterfront_explains_missed_stop_when_the_weather_allows_it(self):
        query = "Спланируй поездку в Ростове-на-Дону сегодня. Хочу погулять по набережной."
        missing = self.run_query(places=(MUSEUM,), query=query).split("\n\n")[1]
        self.assertEqual("По погоде можно погулять по набережной, но я не нашёл подходящего места.", missing)
        closed = self.run_query(places=(MUSEUM, replace(EMBANKMENT, hours="off")), query=query).split("\n\n")[1]
        self.assertEqual("По погоде можно погулять по набережной, но вписать это в маршрут на этот день не получилось.",
                         closed)

    def test_combo_with_museum_does_not_treat_the_indoor_visit_as_outdoor(self):
        query = "Хочу погулять по набережной и сходить в музей истории в Ростове-на-Дону сегодня."
        result = self.run_query(self.rain(), (MUSEUM, EMBANKMENT), query)
        self.assertIn("Я бы отложил идею погулять по набережной", result)
        self.assertNotIn("«сходить в музей истории»", result)
        self.assertIn(MUSEUM.title, result)

    def test_night_rain_keeps_daytime_walk_and_removes_indoor_radius(self):
        forecast = self.hourly_forecast({2: {"weather_code": 61}, 3: {"precipitation": 3}},
                                        weather_code=[61], precipitation_sum=[3])
        result = self.run_query(forecast, (PARK, DISTANT_MUSEUM))
        self.assertIn(PARK.title, result)
        self.assertIn(DISTANT_MUSEUM.title, result)

    def test_weak_visibility_moves_an_open_time_viewing_beyond_the_fog(self):
        forecast = self.hourly_forecast({h: {"visibility": 400} for h in (10, 11)})
        query = "Хочу посмотреть панораму в Ростове-на-Дону сегодня с 10:00 до 14:00."
        result = self.run_query(forecast, (VIEWPOINT, MUSEUM), query)
        self.assertIn("12:00 — Смотровая площадка", result)
        self.assertIn("с 12:00 до 13:30", result)
        self.assertIn(MUSEUM.title, result)

    def test_sunrise_is_checked_at_real_time_without_shifting_to_clear_afternoon(self):
        query = "Хочу встретить рассвет на смотровой в Ростове-на-Дону сегодня."
        clear = self.run_query(self.hourly_forecast(), (VIEWPOINT, MUSEUM), query)
        self.assertIn("06:10 — Смотровая площадка", clear)
        self.assertIn("с 06:10 до 06:40", clear)
        for visibility, reason in ((400, "видимость по прогнозу ниже 1 км"), (None, "нет данных о видимости")):
            with self.subTest(visibility=visibility):
                forecast = self.hourly_forecast({6: {"visibility": visibility}})
                result = self.run_query(forecast, (VIEWPOINT, MUSEUM), query)
                self.assertIn(reason, result.lower())
                self.assertNotIn(VIEWPOINT.title, result)
                self.assertIn("10:00 — Музей истории", result)
        late = self.run_query(self.hourly_forecast(), (VIEWPOINT, MUSEUM), query + " С 11:00 до 15:00.")
        self.assertIn("рассвет в 06:20 выходит за заданные часы", late.lower())
        self.assertNotIn(VIEWPOINT.title, late)

    def test_exposure_only_excludes_the_matching_bike_route(self):
        forecast = self.hourly_forecast({h: {"wind_gusts_10m": 45} for h in range(11, 19)},
                                        wind_gusts_10m_max=[45])
        query = "Хочу проехать на велосипеде по дамбе в Ростове-на-Дону сегодня."
        result = self.run_query(forecast, (BIKE_PATH, PARK, MUSEUM), query)
        self.assertIn("порывы ветра достигают порога 40 км/ч", result.lower())
        self.assertNotIn(BIKE_PATH.title, result)
        self.assertIn(PARK.title, result)
        self.assertIn(MUSEUM.title, result)

    def test_freezing_rain_and_thunderstorm_are_reported_separately(self):
        forecast = self.hourly_forecast({h: {"weather_code": 66 if h < 14 else 97} for h in range(10, 18)},
                                        weather_code=[97])
        result = self.run_query(forecast)
        self.assertIn("гололёд", result.lower())
        self.assertIn("гроза", result.lower())
        self.assertNotIn(PARK.title, result)
        self.assertIn(MUSEUM.title, result)

    def test_cold_after_rain_delays_a_bike_ride_after_the_rain_ends(self):
        forecast = self.hourly_forecast({10: {"precipitation": 2}, 11: {"temperature_2m": 0}},
                                        precipitation_sum=[2], temperature_2m_min=[0])
        query = "Хочу проехать на велосипеде по дамбе в Ростове-на-Дону сегодня с 10:00 до 14:00."
        result = self.run_query(forecast, (BIKE_PATH,), query)
        self.assertIn("12:00 — Велодорожка на дамбе", result)

    def test_hourly_accumulation_applies_to_the_preceding_interval(self):
        forecast = self.hourly_forecast({11: {"precipitation": 2}}, precipitation_sum=[2])
        query = "Что посмотреть в Ростове-на-Дону сегодня с 10:00 до 12:30?"
        result = self.run_query(forecast, (PARK,), query)
        self.assertIn("11:00 — Городской парк", result)

    def test_gap_in_hourly_data_keeps_the_daily_restriction_for_that_hour(self):
        forecast = self.hourly_forecast({11: {"precipitation": None}},
                                        weather_code=[61], precipitation_sum=[3])
        query = "Что посмотреть в Ростове-на-Дону сегодня с 10:00 до 12:30?"
        result = self.run_query(forecast, (PARK,), query)
        self.assertIn("11:00 — Городской парк", result)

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
