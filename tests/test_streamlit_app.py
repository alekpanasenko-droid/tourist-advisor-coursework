from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from tourist_advisor.orchestrator import TripRequest
from tourist_advisor.services import City


APP = Path(__file__).resolve().parents[1] / "streamlit_app.py"


class ChatTests(TestCase):
    def setUp(self):
        mock = patch("tourist_advisor.orchestrator.create_advisor")
        self.addCleanup(mock.stop)
        self.advisor = mock.start().return_value
        self.advisor.prepare_request.side_effect = lambda text: f"Маршрут для запроса «{text}»"
        self.app = AppTest.from_file(str(APP)).run()

    def send(self, query):
        self.app.chat_input[0].set_value(query).run()
        self.assertFalse(self.app.exception)

    def test_chats_keep_separate_histories_when_switching_and_deleting(self):
        first = self.app.session_state.active_chat
        self.send("Первый маршрут")
        self.send("Следующий маршрут")
        self.assertEqual(len(self.app.chat_message), 4)

        self.app.button(key="new_chat").click().run()
        self.assertEqual(len(self.app.chat_message), 0)
        second = self.app.session_state.active_chat
        self.send("Маршрут в новом чате")

        self.app.button(key=f"open_{first}").click().run()
        self.assertEqual(len(self.app.chat_message), 4)
        self.app.button(key=f"open_{second}").click().run()
        self.assertEqual(len(self.app.chat_message), 2)
        self.app.button(key="ask_delete").click().run()
        self.app.button(key="delete_chat").click().run()
        self.assertEqual(self.app.session_state.active_chat, first)
        self.assertNotIn(second, self.app.session_state.chats)
        self.assertEqual(len(self.app.chat_message), 4)
        self.assertEqual(self.advisor.prepare_request.call_count, 3)

    def test_city_selection_stays_with_its_chat(self):
        query = "Александровск завтра"
        cities = (
            City(1, "Александровск", 1, 1, "Первый регион", "Россия", "Europe/Moscow"),
            City(2, "Александровск", 2, 2, "Второй регион", "Россия", "Europe/Moscow"),
        )
        trip = TripRequest(query, "завтра", "", (), (600, 1080), (600, 1080), cities)
        self.advisor.prepare_request.side_effect = None
        self.advisor.prepare_request.return_value = trip
        self.advisor.complete_request.return_value = "Маршрут по выбранному городу"
        first = self.app.session_state.active_chat
        self.send(query)
        self.assertTrue(self.app.chat_input[0].disabled)

        self.app.button(key="new_chat").click().run()
        self.assertEqual(len(self.app.selectbox), 0)
        self.assertFalse(self.app.chat_input[0].disabled)
        self.app.button(key=f"open_{first}").click().run()
        self.app.selectbox[0].select(cities[1])
        next(button for button in self.app.button if button.label == "Подтвердить город").click().run()

        self.assertFalse(self.app.exception)
        self.assertFalse(self.app.chat_input[0].disabled)
        self.assertEqual(len(self.app.selectbox), 0)
        self.assertEqual(len(self.app.chat_message), 2)
        self.advisor.prepare_request.assert_called_once_with(query)
        self.advisor.complete_request.assert_called_once_with(trip, cities[1])

    def test_deleting_last_chat_opens_an_empty_chat(self):
        first = self.app.session_state.active_chat
        self.send("Маршрут для удаления")
        self.app.button(key="ask_delete").click().run()
        self.app.button(key="delete_chat").click().run()

        self.assertFalse(self.app.exception)
        self.assertNotIn(first, self.app.session_state.chats)
        self.assertEqual(len(self.app.session_state.chats), 1)
        self.assertEqual(len(self.app.chat_message), 0)
        self.assertFalse(self.app.chat_input[0].disabled)
