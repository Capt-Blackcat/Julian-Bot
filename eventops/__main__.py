import logging
import sys

from .bot import EventBot
from .config import Config


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        config = Config.from_env()
    except (ValueError, KeyError) as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    bot = EventBot(config)
    bot.run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
