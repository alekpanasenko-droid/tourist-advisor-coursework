from dataclasses import replace
from datetime import date
from unittest import TestCase
from unittest.mock import patch

from tourist_advisor.attractions import Place
from tourist_advisor.itinerary import day_window, schedule
from tourist_advisor.trip_dates import trip_days
from tourist_advisor.weather import WeatherReport


class ScheduleTests(TestCase):
    def setUp(self):
        self.weather = WeatherReport(date(2026, 11, 29), "clear")
        self.museum = Place(1, "Музей", "indoor", 500, "", hours="Su 11:00-18:00")
        self.food = Place(2, "Ресторан", "indoor", 700, "", "restaurant", hours="Su 12:00-16:00")

    def test_custom_window_with_lunch_hours_and_travel(self):
        window = day_window("С 11:00 до 15:00")
        stops = schedule([(self.food, ""), (self.museum, "")], self.weather, window, None)
        self.assertEqual([self.museum, self.food], [s.place for s in stops])
        self.assertEqual(780, stops[1].start)
        self.assertLessEqual(stops[0].end + stops[1].travel, stops[1].start)
        self.assertTrue(all(s.hours_known for s in stops))

    def test_closed_day_and_visit_crossing_closure(self):
        for hours in ("Mo-Sa 09:00-18:00", "Su 10:00-10:45"):
            self.assertFalse(schedule([(replace(self.museum, hours=hours), "")], self.weather, (600, 1080), None))

    def test_outdoor_visit_waits_until_hourly_rain_ends(self):
        weather = replace(self.weather, hourly={10: {"hazards": ["rain"]}})
        park = replace(self.museum, kind="outdoor", hours="")
        stop, = schedule([(park, "")], weather, (600, 900), None)
        self.assertEqual(660, stop.start)

    def test_distant_road_leg_excluded_in_rain(self):
        weather = replace(self.weather, status="restricted")
        with patch("tourist_advisor.itinerary.road_table", return_value={
                (1, 2): (600, 4000), (2, 1): (600, 4100)}):
            stops = schedule([(self.museum, ""), (self.food, "")], weather, (600, 1080), 3000)
        self.assertEqual(1, len(stops))

    def test_default_and_explicit_window(self):
        self.assertEqual((600, 1080), day_window("Воронеж завтра"))
        self.assertEqual((735, 960), day_window("12:15–16:00"))
        self.assertEqual((780, 900), day_window("С 13:00 до 15:00. Если будет снег, хочу в музей."))
        self.assertEqual((600, 1080), day_window("Хочу в музей до 15.12.2026"))
        with self.assertRaises(ValueError):
            day_window("с 15 до 11")

    def test_calendar_ranges_include_end_and_cross_year(self):
        today = date(2026, 11, 28)
        days = trip_days("с 31 декабря по 2 января", "", today)
        self.assertEqual([date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2)], days)
        self.assertEqual(3, len(trip_days("с 1 по 3 декабря", "", today)))
        self.assertEqual(3, len(trip_days("завтра на три дня", "завтра", today)))
        with self.assertRaises(ValueError):
            trip_days("с 4 по 2 декабря", "", today)
