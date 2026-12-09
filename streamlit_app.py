import re
from html import escape
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv
from streamlit.errors import StreamlitSecretNotFoundError

from tourist_advisor.orchestrator import create_advisor
from tourist_advisor.services import ServiceError


EXAMPLE = "Что посмотреть в Ростове-на-Дону завтра с 11:00 до 17:00? Хочу посетить музеи и пообедать в ресторане."


def fill_example():
    st.session_state.query = EXAMPLE


def request_advice(query, trip=None, city=None):
    state = st.session_state
    state.pop("error", None)
    if not query:
        state.error = "Введите город и даты поездки."
        return

    try:
        settings = st.secrets.to_dict()
    except StreamlitSecretNotFoundError:
        settings = None

    try:
        advisor = create_advisor(settings=settings)
    except ServiceError:
        state.error = "Для запуска советника задайте YANDEX_API_KEY и YANDEX_FOLDER_ID в настройках сервера."
        return

    try:
        with st.spinner("Обрабатываем запрос…"):
            if trip is None:
                trip = advisor.prepare_request(query)
            if isinstance(trip, str):
                answer = trip
            elif city is None and len(trip.cities) > 1:
                state.pending = trip
                return
            else:
                city = city or trip.cities[0]
                answer = advisor.complete_request(trip, city)
    except ServiceError:
        state.error = "Не удалось получить ответ от внешнего сервиса. Повторите запрос чуть позже."
        return

    state.pop("pending", None)
    state.response = (query, city.label if city else None, answer)


def render_answer(answer):
    paragraphs = []
    for paragraph in answer.split("\n\n"):
        first, _, rest = paragraph.partition("\n")
        if first == "Источники" and rest:
            links = []
            for source in rest.splitlines():
                label, _, url = source.rpartition(" — ")
                if re.fullmatch(r"https?://[^\s<>]+", url):
                    source = f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{escape(label)}</a>'
                else:
                    source = escape(source)
                links.append(f"<li>{source}</li>")
            paragraphs.append("<p><strong>Источники</strong></p><ul>" + "".join(links) + "</ul>")
        elif re.match(r"\d{2}:\d{2} — ", first):
            description = "<br>" + escape(rest).replace("\n", "<br>") if rest else ""
            paragraphs.append(f"<p><strong>{escape(first)}</strong>{description}</p>")
        else:
            text = escape(paragraph).replace("\n", "<br>")
            paragraphs.append(f"<p>{text}</p>")
    st.html("".join(paragraphs))


def main():
    st.set_page_config(page_title="Туристический советник", page_icon="🧭")
    load_dotenv(Path(__file__).with_name(".env"), encoding="utf-8-sig", interpolate=False)

    st.title("Туристический советник")
    st.markdown("Составьте маршрут с учётом прогноза погоды, интересов и часов работы мест.")
    st.button("Подставить пример", on_click=fill_example)
    with st.form("trip_query", enter_to_submit=False):
        query = st.text_area("Куда и когда вы хотите поехать?", key="query", max_chars=1200, height=128,
                             placeholder="Например, Казань завтра на два дня. Хочу в музеи и на набережную.")
        submitted = st.form_submit_button("Составить маршрут", type="primary")
    state = st.session_state
    if submitted:
        state.pop("response", None)
        state.pop("pending", None)
        state.pop("city_choice", None)
        request_advice(query.strip())

    if "pending" in state:
        trip = state.pending
        with st.form("choose_city", enter_to_submit=False):
            city = st.selectbox("Уточните город", trip.cities, index=None, format_func=lambda item: item.label,
                                placeholder="Выберите город из списка", key="city_choice")
            confirmed = st.form_submit_button("Подтвердить город", type="primary")
        if confirmed:
            if city is None:
                state.error = "Выберите город из списка."
            else:
                request_advice(trip.query, trip, city)
                if "pending" not in state:
                    st.rerun()

    if "error" in state:
        st.error(state.error)
    if "response" in state:
        query, chosen_city, answer = state.response
        with st.container(border=True):
            st.subheader("Ответ советника")
            render_answer(answer)
            city_line = f"Выбранный город: {chosen_city}\n" if chosen_city else ""
            st.download_button("Скачать запрос и ответ", f"Запрос: {query}\n{city_line}\n{answer}\n",
                               file_name="tourist-advisor-test.txt", mime="text/plain; charset=utf-8",
                               on_click="ignore")


if __name__ == "__main__":
    main()
