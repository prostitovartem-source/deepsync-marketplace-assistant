"""Опциональные интеграции сводки. Офлайн-запуск не обращается к сети."""

import http.client
from html import unescape
import json
import os
import re
import urllib.error
import urllib.request


AITUNNEL_URL = "https://api.aitunnel.ru/v1/chat/completions"
AITUNNEL_MODEL = "gpt-4.1-mini"
MAX_OUTPUT_TOKENS = 384
TELEGRAM_TEXT_LIMIT = 4096
HTTP_TIMEOUT = 10
MAX_RESPONSE_BYTES = 64 * 1024

CHOICES_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "report_action_choices",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "choices": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "signal_id": {"type": "string"},
                            "action_id": {"type": "string"},
                        },
                        "required": ["signal_id", "action_id"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["choices"],
            "additionalProperties": False,
        },
    },
}


class DeliveryError(Exception):
    """Безопасное для вывода сообщение о проблеме с Telegram."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Повторяющийся ключ JSON")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> None:
    raise ValueError("Недопустимая константа JSON")


def _load_json(text: str | bytes) -> object:
    return json.loads(
        text, object_pairs_hook=_unique_object, parse_constant=_reject_json_constant
    )


def _post_json(url: str, payload: dict, headers: dict[str, str]) -> object:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        error.close()
        raise
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError("Ответ превышает лимит")
    return _load_json(body)


def _validated_actions(response: object, cards: list[dict]) -> dict[str, str]:
    if not isinstance(response, dict):
        raise ValueError("Некорректный ответ модели")
    choices = response.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise ValueError("Ожидался один ответ модели")
    choice = choices[0]
    if not isinstance(choice, dict) or choice.get("finish_reason") != "stop":
        raise ValueError("Модель не завершила ответ")
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("refusal") is not None:
        raise ValueError("Модель не вернула результат")
    content = message.get("content")
    if not isinstance(content, str):
        raise ValueError("В ответе модели нет текста")

    selection = _load_json(content)
    if not isinstance(selection, dict) or set(selection) != {"choices"}:
        raise ValueError("Некорректная схема выбора действий")
    actions = selection["choices"]
    if not isinstance(actions, list) or len(actions) != len(cards):
        raise ValueError("Неполный список действий")
    allowed = {card["signal_id"]: card["allowed_actions"] for card in cards}
    verified = {}
    for action in actions:
        if not isinstance(action, dict) or set(action) != {"signal_id", "action_id"}:
            raise ValueError("Некорректная схема действия")
        signal_id, action_id = action["signal_id"], action["action_id"]
        if not isinstance(signal_id, str) or not isinstance(action_id, str):
            raise ValueError("Идентификаторы должны быть строками")
        if signal_id in verified or action_id not in allowed.get(signal_id, ()):
            raise ValueError("Повтор или недопустимое действие")
        verified[signal_id] = action_id
    return verified


def choose_actions(
    cards: list[dict], defaults: dict[str, str], prompt: str
) -> tuple[dict[str, str], bool]:
    """Возвращает только проверенные действия либо полный набор по умолчанию."""
    token = os.environ.get("AITUNNEL_API_KEY", "")
    if not cards or not re.fullmatch(r"[!-~]{1,512}", token):
        return defaults, False
    payload = {
        "model": AITUNNEL_MODEL,
        "messages": [
            {"role": "system", "content": prompt},
            {
                "role": "user",
                "content": json.dumps({"cards": cards}, ensure_ascii=False, separators=(",", ":")),
            },
        ],
        "max_tokens": MAX_OUTPUT_TOKENS,
        "stream": False,
        "response_format": CHOICES_SCHEMA,
    }
    try:
        response = _post_json(AITUNNEL_URL, payload, {"Authorization": f"Bearer {token}"})
        return _validated_actions(response, cards), True
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return defaults, False


def send_telegram(text: str) -> int:
    """Отправляет сводку одним запросом и возвращает идентификатор сообщения."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not re.fullmatch(r"[0-9]{1,20}:[A-Za-z0-9_-]{1,128}", token):
        raise DeliveryError("Укажите токен бота в TELEGRAM_BOT_TOKEN.")
    if not re.fullmatch(r"-?[1-9][0-9]{0,15}|@[A-Za-z0-9_]{5,32}", chat_id):
        raise DeliveryError("Укажите ID чата или имя канала в TELEGRAM_CHAT_ID.")
    visible = unescape(text.replace("<b>", "").replace("</b>", ""))
    if not 0 < len(visible.encode("utf-16-le")) // 2 <= TELEGRAM_TEXT_LIMIT:
        raise DeliveryError("Длина сводки выходит за лимит Telegram.")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": int(chat_id) if not chat_id.startswith("@") else chat_id,
        "text": text,
        "parse_mode": "HTML",
    }
    try:
        response = _post_json(url, payload, {})
    except urllib.error.HTTPError as error:
        raise DeliveryError(
            f"Telegram вернул HTTP {error.code}. Проверьте чат перед повтором."
        ) from None
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        raise DeliveryError(
            "Telegram не подтвердил отправку. Проверьте чат перед повтором."
        ) from None
    if isinstance(response, dict) and response.get("ok") is False:
        raise DeliveryError("Telegram отклонил отправку. Проверьте настройки бота и чата.")
    if isinstance(response, dict) and response.get("ok") is True:
        result = response.get("result")
        if isinstance(result, dict):
            message_id = result.get("message_id")
            if type(message_id) is int and message_id > 0:
                return message_id
    raise DeliveryError("Telegram не подтвердил отправку. Проверьте чат перед повтором.")
