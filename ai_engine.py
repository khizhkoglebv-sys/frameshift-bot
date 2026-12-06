"""Изолированный движок генерации через GenAPI.

Чтобы перейти на другой сервис (RunPod / FaceFusion / ...), достаточно
переписать только этот файл, сохранив публичный интерфейс:

    generate_first_pass(user_photo_bytes, ref_photo_bytes, resolution) -> bytes
    refine_face(user_photo_bytes, generated_photo_bytes, gender="male") -> bytes
    get_site_balance() -> str
"""
import asyncio
import io
import json
import logging
import time
from typing import Any, Optional

import aiohttp
from PIL import Image

from config import GENAPI_KEY

BASE_URL = "https://api.gen-api.ru"
POLL_INTERVAL_SECONDS = 3
POLL_TIMEOUT_SECONDS = 180

NETWORK_FIRST_PASS = "nano-banana-2-1"
NETWORK_REFINE = "easel-faceswap"

ASPECT_RATIOS = {
    "1:1": 1.0,
    "2:3": 2 / 3,
    "3:2": 1.5,
    "3:4": 0.75,
    "4:3": 4 / 3,
    "4:5": 0.8,
    "5:4": 1.25,
    "9:16": 9 / 16,
    "16:9": 16 / 9,
}

PROMPT = (
    "Replace the person in the second image with the exact person from the first image. "
    "Strictly preserve every microscopic facial detail from the first image: exact eye color, "
    "iris pattern, eye shape, eyebrows, nose, lips, moles, skin texture, and hairstyle. "
    "Crucially, match the exact natural skin tone and complexion of the person from the first "
    "image across the ENTIRE body — including face, neck, shoulders, chest, arms, hands, and "
    "legs — completely replacing any tan or skin color of the person in the second image while "
    "preserving realistic studio lighting, shadows, and muscle definition. Keep the exact pose, "
    "outfit, framing, and background from the second image. Photorealistic studio photograph, "
    "sharp focus on the eyes, natural skin pores, no plastic smoothing."
)

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")


def _auth_headers() -> dict:
    return {"Authorization": f"Bearer {GENAPI_KEY}", "Accept": "application/json"}


def _pick_aspect_ratio(ref_photo_bytes: bytes) -> str:
    """Измеряет пропорции референса и выбирает ближайший стандартный aspect_ratio."""
    try:
        with Image.open(io.BytesIO(ref_photo_bytes)) as image:
            width, height = image.size
        target = width / height
    except Exception:
        return "1:1"
    return min(ASPECT_RATIOS, key=lambda name: abs(ASPECT_RATIOS[name] - target))


def _walk_strings(value: Any):
    """Рекурсивно собирает все строки из JSON-структуры."""
    if isinstance(value, dict):
        for item in value.values():
            yield from _walk_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk_strings(item)
    elif isinstance(value, str):
        yield value


def _find_image_url(payload: Any) -> Optional[str]:
    """Рекурсивно ищет первый URL изображения (http...) в ответе GenAPI."""
    candidates = [s for s in _walk_strings(payload) if s.startswith("http")]
    if not candidates:
        return None
    for candidate in candidates:
        path = candidate.split("?", 1)[0].lower()
        if path.endswith(IMAGE_EXTENSIONS):
            return candidate
    return candidates[0]


def _find_request_id(payload: Any) -> Optional[str]:
    """Рекурсивно ищет request_id / requestId (fallback: ключ id при наличии status)."""

    def walk(value: Any) -> Optional[str]:
        if isinstance(value, dict):
            for key in ("request_id", "requestId"):
                if value.get(key):
                    return str(value[key])
            for item in value.values():
                found = walk(item)
                if found:
                    return found
        elif isinstance(value, (list, tuple)):
            for item in value:
                found = walk(item)
                if found:
                    return found
        return None

    found = walk(payload)
    if found:
        return found
    if isinstance(payload, dict) and "status" in payload and payload.get("id"):
        return str(payload["id"])
    return None


def _error_message(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("message", "error", "detail"):
            if payload.get(key):
                return str(payload[key])[:300]
    return ""


async def _download(session: aiohttp.ClientSession, url: str) -> bytes:
    async with session.get(url, headers=_auth_headers()) as response:
        if response.status >= 400:
            raise RuntimeError(f"Не удалось скачать изображение: HTTP {response.status}")
        data = await response.read()
    if not data:
        raise RuntimeError("GenAPI: получен пустой файл изображения")
    return data


async def _poll_request(session: aiohttp.ClientSession, request_id: str) -> Optional[str]:
    """Один опрос статуса задачи. Возвращает URL результата или None."""
    url = f"{BASE_URL}/api/v1/request/get/{request_id}"
    async with session.get(url, headers=_auth_headers()) as response:
        body = await response.text()
    if response.status >= 400:
        return None
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return None

    status = str(data.get("status", "")).lower() if isinstance(data, dict) else ""
    if status in ("error", "failed", "fail", "canceled", "cancelled", "rejected"):
        logging.error(f"GenAPI error payload: {data}")
        raise RuntimeError(f"GenAPI: задача завершилась с ошибкой (status={status})")
    if status in ("success", "done", "completed", "succeeded", "ready"):
        image_url = _find_image_url(data)
        if not image_url:
            raise RuntimeError("GenAPI: задача завершена, но URL изображения не найден")
        return image_url
    # статус в процессе (queued / in_progress / processing / ...)
    return None


async def _submit_and_fetch(form: aiohttp.FormData, network: str) -> bytes:
    """Отправляет форму, ждёт результат (прямой URL или опрос по request_id) и качает байты."""
    timeout = aiohttp.ClientTimeout(total=300, connect=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        url = f"{BASE_URL}/api/v1/networks/{network}"
        async with session.post(url, data=form, headers=_auth_headers()) as response:
            body = await response.text()
        if response.status >= 400:
            raise RuntimeError(f"GenAPI вернул ошибку HTTP {response.status}: {body[:300]}")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            raise RuntimeError(f"GenAPI: не удалось разобрать ответ: {body[:300]}")

        # 1) готовый URL сразу в ответе (result / output / ...)
        direct_url = _find_image_url(payload)
        if direct_url:
            return await _download(session, direct_url)

        # 2) иначе — опрос по request_id
        request_id = _find_request_id(payload)
        if not request_id:
            error = _error_message(payload)
            raise RuntimeError(
                "GenAPI: в ответе нет ни URL результата, ни request_id"
                + (f" ({error})" if error else "")
            )

        deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
        while True:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            image_url = await _poll_request(session, request_id)
            if image_url:
                return await _download(session, image_url)
            if time.monotonic() > deadline:
                raise TimeoutError(f"GenAPI: превышено время ожидания ({POLL_TIMEOUT_SECONDS} сек)")


async def generate_first_pass(
    user_photo_bytes: bytes, ref_photo_bytes: bytes, resolution: str
) -> bytes:
    """Шаг 1: перенос внешности с user.jpg на reference.jpg (nano-banana-2-1)."""
    form = aiohttp.FormData()
    form.add_field(
        "image_urls[]", user_photo_bytes, filename="user.jpg", content_type="image/jpeg"
    )
    form.add_field(
        "image_urls[]", ref_photo_bytes, filename="reference.jpg", content_type="image/jpeg"
    )
    form.add_field("resolution", resolution)
    form.add_field("aspect_ratio", _pick_aspect_ratio(ref_photo_bytes))
    form.add_field("num_images", "1")
    form.add_field("output_format", "png")
    form.add_field("prompt", PROMPT)
    return await _submit_and_fetch(form, NETWORK_FIRST_PASS)


def _prepare_face_jpeg(photo_bytes: bytes) -> bytes:
    """Готовит изображение для easel-faceswap: RGB без альфы, ≤1536 px, JPEG q=95."""
    with Image.open(io.BytesIO(photo_bytes)) as image:
        image = image.convert("RGB")
        width, height = image.size
        long_side = max(width, height)
        if long_side > 1536:
            scale = 1536 / long_side
            new_size = (max(1, round(width * scale)), max(1, round(height * scale)))
            image = image.resize(new_size, Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


async def refine_face(
    user_photo_bytes: bytes, generated_photo_bytes: bytes, gender: str = "male"
) -> bytes:
    """Доработка лица (easel-faceswap) с сохранением волос и света первого шага.

    gender: "male" или "female" — точная подгонка черт лица (поле gender_0).
    Оба изображения конвертируются в RGB-JPEG (quality=95) с уменьшением
    длинной стороны до 1536 px, чтобы не переполнять память на стороне API.
    """
    if gender not in ("male", "female"):
        gender = "male"
    user_jpeg = _prepare_face_jpeg(user_photo_bytes)
    target_jpeg = _prepare_face_jpeg(generated_photo_bytes)
    form = aiohttp.FormData()
    form.add_field(
        "face_image_0", user_jpeg, filename="user.jpg", content_type="image/jpeg"
    )
    form.add_field(
        "target_image", target_jpeg, filename="target.jpg", content_type="image/jpeg"
    )
    form.add_field("gender_0", gender)
    form.add_field("workflow_type", "target_hair")
    form.add_field("upscale", "false")
    form.add_field("detailer", "false")
    return await _submit_and_fetch(form, NETWORK_REFINE)


async def get_site_balance() -> str:
    """Баланс аккаунта GenAPI. При любой ошибке возвращает «не удалось получить»."""
    timeout = aiohttp.ClientTimeout(total=30, connect=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            url = f"{BASE_URL}/api/v1/user"
            async with session.get(url, headers=_auth_headers()) as response:
                if response.status >= 400:
                    return "не удалось получить"
                payload = json.loads(await response.text())
        value = _extract_balance(payload)
        if value is None:
            return "не удалось получить"
        return _format_balance(value)
    except Exception:
        return "не удалось получить"


def _extract_balance(payload: Any) -> Optional[float]:
    """Безопасно ищет число в поле balance на любой глубине JSON-структуры."""

    def walk(value: Any) -> Optional[float]:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "balance" and item is not None:
                    parsed = _to_float(item)
                    if parsed is not None:
                        return parsed
            for item in value.values():
                found = walk(item)
                if found is not None:
                    return found
        elif isinstance(value, (list, tuple)):
            for item in value:
                found = walk(item)
                if found is not None:
                    return found
        return None

    return walk(payload)


def _to_float(value: Any) -> Optional[float]:
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            cleaned = value.replace("₽", "").replace(" ", "").replace("\xa0", "").replace(",", ".")
            return float(cleaned)
    except (TypeError, ValueError):
        pass
    return None


def _format_balance(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")
