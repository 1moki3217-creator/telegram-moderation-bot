"""
utils/logger.py
----------------
Централизованная настройка логирования: пишем и в консоль, и в файл bot.log.
Логируются все ключевые действия: получение поста, результат модерации,
публикация в канал, ошибки, действия админов.
"""

import logging
import sys
from logging.handlers import RotatingFileHandler


def setup_logging(log_file: str = "bot.log", level: int = logging.INFO) -> None:
    root_logger = logging.getLogger("bot")
    root_logger.setLevel(level)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Вывод в консоль
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    root_logger.addHandler(console_handler)

    # Вывод в файл с ротацией (не даём логам разрастись бесконечно)
    file_handler = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    # Приглушаем излишне многословные логи самой aiogram/aiohttp на уровне DEBUG
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
