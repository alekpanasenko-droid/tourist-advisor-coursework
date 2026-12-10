import re
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from uuid import uuid4

import streamlit as st
from dotenv import load_dotenv
from streamlit.errors import StreamlitSecretNotFoundError

from tourist_advisor.orchestrator import TripRequest, create_advisor
from tourist_advisor.services import ServiceError


EXAMPLE = "Что посмотреть в Ростове-на-Дону завтра с 11:00 до 17:00? Хочу посетить музеи и пообедать в ресторане."


@dataclass
class Reply:
    text: str
    query: str | None = None
    city: str | None = None


@dataclass
class Chat:
    title: str = "Чат без названия"
    messages: list[str | Reply] = field(default_factory=list)
    pending: TripRequest | None = None
    error: str | None = None


def select_chat(chat_id):
    st.session_state.active_chat = chat_id
    st.session_state.confirm_delete = False


def new_chat():
    chat_id = uuid4().hex
    st.session_state.chats[chat_id] = Chat()
    select_chat(chat_id)


def delete_chat():
    state = st.session_state
    del state.chats[state.active_chat]
    if state.chats:
        select_chat(next(reversed(state.chats)))
    else:
        new_chat()


def set_delete_confirmation(confirm):
    st.session_state.confirm_delete = confirm


def render_sidebar():
    state = st.session_state
    with st.sidebar:
        st.header("Чаты")
        st.button("Новый чат", icon=":material/add:", on_click=new_chat, width="stretch", key="new_chat")
        for chat_id, chat in reversed(state.chats.items()):
            title = re.sub(r"([\\`*_{}\[\]()!~])", r"\\\1", chat.title)
            st.button(title, key=f"open_{chat_id}", on_click=select_chat, args=(chat_id,),
                      type="primary" if chat_id == state.active_chat else "secondary", width="stretch")
        if state.confirm_delete:
            st.write("Удалить текущий чат вместе со всеми сообщениями?")
            confirm, cancel = st.columns(2)
            confirm.button("Удалить", key="delete_chat", on_click=delete_chat)
            cancel.button("Отмена", on_click=set_delete_confirmation, args=(False,))
        else:
            st.button("Удалить текущий чат", icon=":material/delete:", key="ask_delete",
                      on_click=set_delete_confirmation, args=(True,), width="stretch")
        st.caption("История доступна в этой вкладке до её обновления или закрытия.")


def fill_example(input_key):
    st.session_state[input_key] = EXAMPLE


def request_advice(chat, query, city=None):
    chat.error = None
    try:
        settings = st.secrets.to_dict()
    except StreamlitSecretNotFoundError:
        settings = None

    try:
        advisor = create_advisor(settings=settings)
    except ServiceError:
        chat.error = "Для запуска советника задайте YANDEX_API_KEY и YANDEX_FOLDER_ID в настройках сервера."
        return

    try:
        with st.spinner("Обрабатываем запрос…"):
            trip = chat.pending if city is not None else advisor.prepare_request(query)
            if isinstance(trip, str):
                answer = trip
            elif city is None and len(trip.cities) > 1:
                chat.pending = trip
                return
            else:
                city = city or trip.cities[0]
                answer = advisor.complete_request(trip, city)
    except ServiceError:
        chat.error = "Не удалось получить ответ от внешнего сервиса. Попробуйте ещё раз."
        return

    chat.pending = None
    chat.messages.append(Reply(answer, query, city.label if city else None))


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


def render_message(message, key=None):
    if isinstance(message, str):
        with st.chat_message("user"):
            st.html(f'<p style="white-space: pre-wrap">{escape(message)}</p>')
        return

    with st.chat_message("assistant", avatar="🧭"):
        render_answer(message.text)
        if message.query is not None:
            city_line = f"Выбранный город: {message.city}\n" if message.city else ""
            st.download_button("Скачать запрос и ответ", f"Запрос: {message.query}\n{city_line}\n{message.text}\n",
                               file_name="tourist-advisor-test.txt", mime="text/plain; charset=utf-8",
                               key=key, on_click="ignore")


def render_city_choice(chat, chat_id):
    trip = chat.pending
    with st.chat_message("assistant", avatar="🧭"):
        st.write("Я нашёл несколько городов с таким названием. Куда вы собираетесь?")
        with st.form(f"choose_city_{chat_id}", enter_to_submit=False):
            city = st.selectbox("Уточните город", trip.cities, index=None, format_func=lambda item: item.label,
                                placeholder="Выберите город из списка")
            confirm = st.form_submit_button("Подтвердить город", type="primary")
            cancel = st.form_submit_button("Отменить запрос")
        if confirm:
            if city is None:
                chat.error = "Выберите город из списка."
            else:
                request_advice(chat, trip.query, city)
                if chat.pending is None:
                    st.rerun()
        if cancel:
            chat.pending = None
            chat.error = None
            chat.messages.append(Reply("Запрос отменён. Можете отправить новый."))
            st.rerun()
        if chat.error:
            st.warning(chat.error)


def main():
    st.set_page_config(page_title="Туристический советник", page_icon="🧭")
    load_dotenv(Path(__file__).with_name(".env"), encoding="utf-8-sig", interpolate=False)

    state = st.session_state
    if "chats" not in state:
        state.chats = {}
        new_chat()
    render_sidebar()
    chat_id = state.active_chat
    chat = state.chats[chat_id]

    st.title("Туристический советник")
    input_key = f"query_{chat_id}"
    if not chat.messages:
        st.markdown("Куда и когда вы хотите поехать? Укажите город, даты и что вам интересно.")
        st.button("Подставить пример", on_click=fill_example, args=(input_key,))
    for index, message in enumerate(chat.messages):
        render_message(message, f"download_{chat_id}_{index}")
    if chat.pending is not None:
        render_city_choice(chat, chat_id)

    query = st.chat_input("Напишите запрос о поездке", key=input_key, max_chars=1200,
                          disabled=chat.pending is not None)
    if query and query.strip():
        query = query.strip()
        if not chat.messages:
            title = " ".join(query.split())
            chat.title = title if len(title) <= 38 else f"{title[:37].rstrip()}…"
        chat.messages.append(query)
        render_message(query)
        with st.chat_message("assistant", avatar="🧭"):
            request_advice(chat, query)
        if chat.error:
            chat.messages.append(Reply(chat.error))
            chat.error = None
        st.rerun()


if __name__ == "__main__":
    main()
