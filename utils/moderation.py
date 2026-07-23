"""
utils/moderation.py
--------------------
Простая, но расширяемая система модерации контента.

Подход:
1. Текстовая модерация — по ключевым словам/шаблонам (18+, насилие, политика,
   реклама) + эвристики (капс, мат, спам-повторения символов).
2. Модерация изображений/видео — заглушка под внешний API компьютерного зрения
   (например, OpenAI Vision, Google Cloud Vision SafeSearch, Sightengine,
   Yandex Vision и т.д.). Если ENABLE_IMAGE_MODERATION_API=False — картинки
   пропускаются по умолчанию (модерация идёт только по подписи/caption),
   что соответствует ТЗ "можно на основе ключевых слов + описание изображения
   через API, если нужно".

Все функции возвращают ModerationResult(allowed: bool, reason: Optional[str]).
"""

import re
import logging
from dataclasses import dataclass
from typing import Optional

from config import (
    BANNED_18PLUS_KEYWORDS,
    BANNED_VIOLENCE_KEYWORDS,
    BANNED_POLITICAL_KEYWORDS,
    BANNED_AD_PATTERNS,
    WHITELISTED_LINK_PATTERNS,
    PROFANITY_KEYWORDS,
    PROFANITY_RATIO_THRESHOLD,
    CAPS_RATIO_THRESHOLD,
    CAPS_MIN_LENGTH_TO_CHECK,
    MAX_REPEATED_CHARS,
    ENABLE_IMAGE_MODERATION_API,
    IMAGE_MODERATION_API_KEY,
)

logger = logging.getLogger("bot.moderation")


@dataclass
class ModerationResult:
    allowed: bool
    reason: Optional[str] = None  # человекочитаемая причина отказа (для пользователя)


def _normalize(text: str) -> str:
    return text.lower().strip()


def _contains_any(text: str, patterns: list[str]) -> Optional[str]:
    """Возвращает первый найденный паттерн, если он встречается в тексте, иначе None."""
    for pattern in patterns:
        if pattern in text:
            return pattern
    return None


def _check_repeated_chars(text: str) -> bool:
    """True, если в тексте есть подряд идущие повторы одного символа длиннее лимита (спам вида '!!!!!!!!!')."""
    return bool(re.search(r"(.)\1{" + str(MAX_REPEATED_CHARS - 1) + r",}", text))


def _check_caps(text: str) -> bool:
    """Проверка на избыточный КАПС. Игнорируем короткие сообщения и строки без букв."""
    letters = [c for c in text if c.isalpha()]
    if len(letters) < CAPS_MIN_LENGTH_TO_CHECK:
        return False
    upper_count = sum(1 for c in letters if c.isupper())
    return (upper_count / len(letters)) >= CAPS_RATIO_THRESHOLD


def _check_profanity_ratio(text: str) -> bool:
    words = re.findall(r"\w+", text.lower())
    if not words:
        return False
    profane_count = sum(1 for w in words if any(bad in w for bad in PROFANITY_KEYWORDS))
    return (profane_count / len(words)) >= PROFANITY_RATIO_THRESHOLD


def _is_whitelisted_link(text: str) -> bool:
    return any(pattern in text for pattern in WHITELISTED_LINK_PATTERNS)


def moderate_text(text: Optional[str]) -> ModerationResult:
    """
    Основная функция текстовой модерации.
    Используется и для обычных текстовых постов, и для caption у медиа.
    """
    if not text:
        # Пустой текст (например, фото без подписи) — текстовых нарушений нет
        return ModerationResult(allowed=True)

    normalized = _normalize(text)

    # 1. 18+ контент
    hit = _contains_any(normalized, BANNED_18PLUS_KEYWORDS)
    if hit:
        return ModerationResult(False, "Обнаружен 18+ / эротический контент, публикация таких постов запрещена.")

    # 2. Насилие / жестокость
    hit = _contains_any(normalized, BANNED_VIOLENCE_KEYWORDS)
    if hit:
        return ModerationResult(False, "Обнаружены признаки насилия/жестокого контента.")

    # 3. Политика / экстремизм
    hit = _contains_any(normalized, BANNED_POLITICAL_KEYWORDS)
    if hit:
        return ModerationResult(False, "Политический или экстремистский контент не публикуется.")

    # 4. Реклама сторонних каналов/ботов/услуг (с учётом белого списка ссылок)
    if not _is_whitelisted_link(normalized):
        hit = _contains_any(normalized, BANNED_AD_PATTERNS)
        if hit:
            return ModerationResult(
                False, "Похоже на рекламу стороннего канала/бота/услуги — такие посты не публикуются."
            )

    # 5. Чрезмерный мат
    if _check_profanity_ratio(normalized):
        return ModerationResult(False, "Слишком много нецензурной лексики в тексте.")

    # 6. КАПС
    if _check_caps(text):
        return ModerationResult(False, "Сообщение написано преимущественно заглавными буквами (КАПС).")

    # 7. Спам-повторения символов
    if _check_repeated_chars(text):
        return ModerationResult(False, "Обнаружен спам из повторяющихся символов.")

    return ModerationResult(allowed=True)


async def moderate_image_bytes(image_bytes: bytes) -> ModerationResult:
    """
    Заглушка модерации изображения через внешний Vision API.

    Если ENABLE_IMAGE_MODERATION_API выключен в конфиге — изображение автоматически
    считается допустимым (модерация идёт только по тексту/caption).

    Чтобы подключить реальный сервис:
      1. Установите нужный SDK (например, `openai`, `google-cloud-vision`, `requests` для Sightengine).
      2. Замените тело функции ниже на реальный вызов API.
      3. Верните ModerationResult(False, "<причина>") при обнаружении запрещённого контента.

    Пример интеграции с Sightengine (закомментировано, для справки):

        import requests
        resp = requests.post(
            "https://api.sightengine.com/1.0/check.json",
            files={"media": image_bytes},
            data={
                "models": "nudity-2.1,violence,gore",
                "api_user": "YOUR_USER",
                "api_secret": IMAGE_MODERATION_API_KEY,
            },
        )
        data = resp.json()
        if data["nudity"]["raw"] > 0.5:
            return ModerationResult(False, "Обнаружен 18+ контент на изображении.")
    """
    if not ENABLE_IMAGE_MODERATION_API:
        return ModerationResult(allowed=True)

    if not IMAGE_MODERATION_API_KEY:
        logger.warning("ENABLE_IMAGE_MODERATION_API=True, но IMAGE_MODERATION_API_KEY не задан — пропускаем проверку.")
        return ModerationResult(allowed=True)

    # TODO: реальная интеграция с выбранным Vision API.
    # Пока что, при включённом флаге без реализации, безопаснее не блокировать посты,
    # а только логировать факт того, что проверка изображения не выполнена по-настоящему.
    logger.info("Заглушка: проверка изображения через внешний API не реализована, пост пропущен.")
    return ModerationResult(allowed=True)


def moderate_post(text: Optional[str], content_type: str) -> ModerationResult:
    """
    Точка входа для модерации поста целиком (без учёта картинки — картинка проверяется
    отдельно асинхронно в handlers, т.к. требует скачивания файла).
    """
    result = moderate_text(text)
    if not result.allowed:
        logger.info("Пост отклонён текстовой модерацией (%s): %s", content_type, result.reason)
    return result
