import argparse
import sys

from .attractions import AttractionsAgent
from .orchestrator import Orchestrator
from .services import Ollama, ServiceError
from .weather import WeatherAgent


def choose_city(cities):
    print("Какой город вы имеете в виду?")
    for number, city in enumerate(cities, 1):
        print(f"{number}. {city.label}")
    try:
        number = int(input("Введите номер города: ").strip())
    except (EOFError, ValueError):
        return None
    return cities[number - 1] if 1 <= number <= len(cities) else None


def main():
    parser = argparse.ArgumentParser(description="Туристический советник с учётом погоды")
    parser.add_argument("query", nargs="?", help="город, одна дата и интересы в свободной форме")
    args = parser.parse_args()
    query = args.query
    if not query:
        try:
            query = input("Куда и когда вы хотите поехать? ")
        except EOFError:
            parser.error("укажите запрос аргументом командной строки")
    model = Ollama()
    advisor = Orchestrator(model, AttractionsAgent(model), WeatherAgent(model))
    try:
        print(advisor.advise(query, choose_city))
    except ServiceError as exc:
        print(f"Не удалось обработать запрос. Проверьте запуск Ollama и наличие модели. {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
