"""Сетевой доступ: PIN-защита /api/* для нелокальных клиентов (Tailscale / LAN).

Локальные запросы (127.0.0.1 / ::1 / localhost) проходят без проверки.
Внешние клиенты должны передать заголовок X-Access-Pin или подписанную
cookie ``las_session`` (HMAC-SHA256 от PIN + pinEpoch — валидна, пока PIN
и версия сессии не изменены).

Доверенные устройства: клиент хранит deviceId в localStorage и шлёт его
заголовком X-Device-Id. Локальный ПК всегда доверенный; доверенное
устройство может менять PIN и помечать новые устройства доверенными.
Новые внешние устройства НИКОГДА не получают доверие автоматически —
только явным нажатием «Доверять» с локального ПК / доверенного устройства.
При каждой смене/сбросе PIN увеличивается pinEpoch — все старые сессии
на других устройствах мгновенно становятся недействительными.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from ..config import load_settings, save_settings
from ..utils import utc_now_iso

router = APIRouter(prefix="/api/auth", tags=["auth"])

SESSION_COOKIE = "las_session"
DEVICE_COOKIE = "las_device_id"
SESSION_MAX_AGE = 30 * 24 * 3600  # 30 дней
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}
MAX_DEVICES = 24  # журнал последних устройств (старые вытесняются)


def session_token(pin: str, epoch: int = 1) -> str:
    """Подписанная сессионная cookie: HMAC-SHA256(pin, "las-session-v1:<epoch>").

    Версия сессии (pinEpoch) входит в подписываемое сообщение: при смене PIN
    epoch += 1, и все ранее выданные cookie становятся недействительными.
    """
    message = f"las-session-v1:{int(epoch)}".encode("utf-8")
    return hmac.new(pin.encode("utf-8"), message, hashlib.sha256).hexdigest()


def is_local_request(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in LOCAL_HOSTS


def request_pin_ok(request: Request, pin: str, epoch: int = 1) -> bool:
    """Заголовок X-Access-Pin или cookie las_session совпадают с PIN (и epoch)."""
    header = request.headers.get("x-access-pin") or ""
    if header and hmac.compare_digest(header, pin):
        return True
    cookie = request.cookies.get(SESSION_COOKIE) or ""
    return bool(cookie) and hmac.compare_digest(cookie, session_token(pin, epoch))


def get_device_id(request: Request) -> str:
    """deviceId клиента: заголовок X-Device-Id (localStorage) или cookie."""
    header = (request.headers.get("x-device-id") or "").strip()
    if header:
        return header[:64]
    cookie = (request.cookies.get(DEVICE_COOKIE) or "").strip()
    return cookie[:64]


def device_name(user_agent: str) -> str:
    """Человекочитаемое имя устройства из User-Agent (Redmi 14C, Windows и т.п.).

    Chrome на Android с User-Agent Reduction присылает «Android 10; K» —
    модель сводится к «K». В этом случае (или если модель пуста) возвращаем
    понятное имя вида «Android (Chrome)» / «Android Смартфон», а не «K».
    """
    ua = user_agent or ""
    # Модель телефона: скобки после "Android" или "iPhone", например
    # "... Android 14; 2409BRN2CA) ..." → ищем модель в первых скобках.
    match = re.search(r"Android[^);]*;\s*([^);]+?)\s*(?:Build|\))", ua)
    model = (match.group(1).strip() if match else "")
    if "Android" in ua:
        # «K» — заглушка User-Agent Reduction, а не модель устройства.
        if model and model.upper() != "K":
            return model[:48]
        if "Chrome" in ua or "CriOS" in ua:
            return "Android (Chrome)"
        return "Android Смартфон"
    if "iPhone" in ua:
        return "iPhone"
    if "iPad" in ua:
        return "iPad"
    if "Windows" in ua:
        return "Windows ПК (Браузер)"
    if "Mac OS X" in ua or "Macintosh" in ua:
        return "Mac"
    if "Linux" in ua:
        return "Linux"
    return "Устройство"


def _trusted_ids(settings: dict[str, Any]) -> list[str]:
    raw = settings.get("trustedDeviceIds")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if str(item).strip()]


def is_trusted_device(request: Request, settings: dict[str, Any]) -> bool:
    """Доверен ли клиент: локальный ПК всегда, иначе — deviceId в списке."""
    if is_local_request(request):
        return True
    device_id = get_device_id(request)
    return bool(device_id) and device_id in _trusted_ids(settings)


def upsert_device(
    settings: dict[str, Any],
    request: Request,
    device_id: str,
    trusted: bool | None = None,
) -> dict[str, Any]:
    """Записывает/обновляет устройство в журнале devices (IP, UA, дата входа).

    Локальный ПК всегда trusted=True. trustedDeviceIds — источник истины
    для флага доверия; журнал хранит снимок для отображения в UI.
    """
    trusted_ids = _trusted_ids(settings)
    local = is_local_request(request)
    if trusted is None:
        # Новое внешнее устройство НИКОГДА не получает доверие автоматически
        # (даже при пустом trustedDeviceIds): доверие выдаётся только явным
        # POST /devices/trust с локального ПК или уже доверенного устройства.
        # Уже доверенное внешнее устройство сохраняет ранее выданный статус.
        trusted = local or (bool(device_id) and device_id in trusted_ids)
    record = {
        "deviceId": device_id or ("local" if local else ""),
        "ip": (request.client.host if request.client else "") or "",
        "userAgent": (request.headers.get("user-agent") or "")[:200],
        "name": device_name(request.headers.get("user-agent") or ""),
        "lastLogin": utc_now_iso(),
        "trusted": bool(local or trusted),
        "isLocal": local,
    }
    devices = settings.get("devices")
    devices = devices if isinstance(devices, list) else []
    devices = [item for item in devices if isinstance(item, dict)]
    key = record["deviceId"]
    devices = [item for item in devices if str(item.get("deviceId") or "") != key]
    devices.insert(0, record)
    settings["devices"] = devices[:MAX_DEVICES]
    # Доверенный флаг держим и в trustedDeviceIds (источник истины middleware).
    if record["trusted"] and key and key not in trusted_ids:
        trusted_ids.append(key)
    settings["trustedDeviceIds"] = trusted_ids
    return record


def auth_state(request: Request) -> dict[str, Any]:
    """Единый снимок состояния авторизации для middleware и /api/auth/status."""
    settings = load_settings()
    enabled = bool(settings.get("networkAccessEnabled", True))
    pin = str(settings.get("networkPin") or "").strip()
    epoch = int(settings.get("pinEpoch") or 1)
    local = is_local_request(request)
    authenticated = local or (bool(pin) and request_pin_ok(request, pin, epoch))
    return {
        "isLocal": local,
        "pinRequired": enabled and bool(pin),
        "authenticated": authenticated,
        "networkAccessEnabled": enabled,
        "hasPin": bool(pin),
        "isTrusted": is_trusted_device(request, settings),
        "pinEpoch": epoch,
        "deviceId": get_device_id(request),
    }


@router.get("/status")
def auth_status(request: Request) -> dict[str, Any]:
    """Состояние доступа для фронтенда: нужен ли PIN и авторизован ли клиент.
    Локальный ПК регистрируется в журнале устройств как доверенный; внешнее
    устройство регистрируется строго с trusted=False (авто-доверия нет)."""
    state = auth_state(request)
    settings = load_settings()
    changed = False
    if state["isLocal"]:
        device_id = state["deviceId"] or "local-pc"
        upsert_device(settings, request, device_id, trusted=True)
        state["deviceId"] = device_id
        changed = True
    else:
        # Новое внешнее устройство всегда создаётся с trusted=False: доверие
        # выдаётся только явной кнопкой «Доверять» с локального ПК или уже
        # доверенного устройства. Уже доверенное сохраняет статус.
        device_id = state["deviceId"]
        if device_id:
            upsert_device(
                settings,
                request,
                device_id,
                trusted=bool(device_id) and device_id in _trusted_ids(settings),
            )
            changed = True
    if changed:
        save_settings(settings)
    # Гость (не локальный ПК и не доверенное устройство) не должен видеть
    # список домашних устройств и их IP — возвращаем пустой массив.
    if not (state["isLocal"] or state["isTrusted"]):
        state["devices"] = []
    else:
        state["devices"] = [
            item for item in settings.get("devices", []) if isinstance(item, dict)
        ]
    return state


class VerifyBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    pin: str = ""
    deviceId: str = ""


@router.post("/verify")
def verify_pin(payload: VerifyBody, request: Request, response: Response) -> dict[str, Any]:
    """Проверяет PIN, ставит HttpOnly cookie las_session (подписанную текущим
    pinEpoch) и записывает устройство в журнал. deviceId приходит из
    localStorage клиента (заголовок X-Device-Id или тело запроса)."""
    settings = load_settings()
    pin = str(settings.get("networkPin") or "").strip()
    epoch = int(settings.get("pinEpoch") or 1)
    if not pin:
        # PIN не задан — защита не требуется.
        return {"ok": True, "pinEpoch": epoch}
    if not hmac.compare_digest(str(payload.pin or "").strip(), pin):
        raise HTTPException(401, "Неверный PIN-код")
    device_id = get_device_id(request) or str(payload.deviceId or "").strip()[:64]
    # Новое внешнее устройство всегда создаётся с trusted=False — доверие
    # выдаётся только явной кнопкой «Доверять» (POST /devices/trust) с
    # локального ПК или уже доверенного устройства. Уже доверенное внешнее
    # устройство сохраняет ранее выданный статус.
    local = is_local_request(request)
    trusted = True if local else (bool(device_id) and device_id in _trusted_ids(settings))
    record = upsert_device(settings, request, device_id, trusted=trusted)
    save_settings(settings)
    response.set_cookie(
        SESSION_COOKIE,
        session_token(pin, epoch),
        httponly=True,
        samesite="lax",
        max_age=SESSION_MAX_AGE,
    )
    if device_id:
        # deviceId клиенту не нужен в HttpOnly — дублируем читаемой cookie.
        response.set_cookie(
            DEVICE_COOKIE,
            device_id,
            httponly=False,
            samesite="lax",
            max_age=SESSION_MAX_AGE,
        )
    return {"ok": True, "pinEpoch": epoch, "device": record}


class NetworkBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    networkAccessEnabled: bool | None = None
    networkPin: str | None = None
    clearPin: bool = False


@router.post("/pin")
def save_network_settings(payload: NetworkBody, request: Request) -> dict[str, Any]:
    """Сохраняет networkAccessEnabled / networkPin. Менять настройки могут
    ТОЛЬКО локальный ПК или доверенные устройства (isLocal or isTrusted);
    гость (вошёл по PIN, но не доверен) получает 403 TRUSTED_ONLY. При каждой
    смене или сбросе PIN увеличивается pinEpoch — старые сессии на других
    устройствах мгновенно становятся недействительными."""
    settings = load_settings()
    state = auth_state(request)
    # Строгая проверка: ни смена PIN, ни тумблер networkAccessEnabled гостю
    # недоступны — иначе гость мог бы отключить защиту или сменить PIN.
    if not (state["isLocal"] or state["isTrusted"]):
        raise HTTPException(403, "TRUSTED_ONLY")
    pin_changed = False
    if payload.clearPin:
        pin_changed = bool(str(settings.get("networkPin") or "").strip())
    elif payload.networkPin is not None:
        pin = str(payload.networkPin).strip()
        if pin and not (4 <= len(pin) <= 8):
            raise HTTPException(400, "PIN-код должен содержать 4–8 символов")
        pin_changed = pin != str(settings.get("networkPin") or "").strip()

    if payload.networkAccessEnabled is not None:
        settings["networkAccessEnabled"] = bool(payload.networkAccessEnabled)
    if payload.clearPin:
        settings["networkPin"] = ""
    elif payload.networkPin is not None:
        pin = str(payload.networkPin).strip()
        settings["networkPin"] = pin
    if pin_changed:
        settings["pinEpoch"] = int(settings.get("pinEpoch") or 1) + 1
    saved = save_settings(settings)
    return {
        "ok": True,
        "networkAccessEnabled": bool(saved.get("networkAccessEnabled", True)),
        "hasPin": bool(str(saved.get("networkPin") or "").strip()),
        "pinEpoch": int(saved.get("pinEpoch") or 1),
    }


# ─── Доверенные устройства ──────────────────────────────────────────────────


@router.get("/devices")
def list_devices(request: Request) -> dict[str, Any]:
    """Журнал устройств, входивших по PIN. Только локальный ПК или доверенное
    устройство: гость (не доверен) список домашних устройств и их IP не видит."""
    settings = load_settings()
    state = auth_state(request)
    if not (state["isLocal"] or state["isTrusted"]):
        raise HTTPException(403, "TRUSTED_ONLY")
    devices = [item for item in settings.get("devices", []) if isinstance(item, dict)]
    trusted_ids = set(_trusted_ids(settings))
    # «Текущее устройство» определяется СТРОГО по совпадению deviceId с
    # deviceId запроса (а не по ip == 127.0.0.1): старые дубли записей
    # локального ПК с другим deviceId получают isCurrent=false и могут быть
    # удалены из UI корзиной.
    current_id = str(state.get("deviceId") or "").strip()
    for item in devices:
        item["trusted"] = bool(item.get("isLocal")) or str(item.get("deviceId") or "") in trusted_ids
        item["isCurrent"] = bool(current_id) and str(item.get("deviceId") or "") == current_id
    return {"devices": devices, "trustedDeviceIds": sorted(trusted_ids)}


class TrustBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    deviceId: str = ""
    trusted: bool = True


@router.post("/devices/trust")
def trust_device(payload: TrustBody, request: Request) -> dict[str, Any]:
    """Помечает устройство доверенным (или снимает метку). Только локальный
    ПК или уже доверенное устройство."""
    settings = load_settings()
    state = auth_state(request)
    if not (state["isLocal"] or state["isTrusted"]):
        raise HTTPException(403, "Помечать устройства могут только локальный ПК или доверенные устройства")
    device_id = str(payload.deviceId or "").strip()[:64]
    if not device_id or device_id == "local-pc":
        raise HTTPException(400, "Локальный ПК всегда доверенный")
    trusted_ids = _trusted_ids(settings)
    if payload.trusted:
        if device_id not in trusted_ids:
            trusted_ids.append(device_id)
    else:
        trusted_ids = [item for item in trusted_ids if item != device_id]
    settings["trustedDeviceIds"] = trusted_ids
    devices = [item for item in settings.get("devices", []) if isinstance(item, dict)]
    for item in devices:
        if str(item.get("deviceId") or "") == device_id:
            item["trusted"] = bool(payload.trusted)
    settings["devices"] = devices
    save_settings(settings)
    return {"ok": True, "deviceId": device_id, "trusted": bool(payload.trusted)}


@router.delete("/devices/{device_id}")
def delete_device(device_id: str, request: Request) -> dict[str, Any]:
    """Удаляет запись устройства из журнала (чистка старых дублей). Только
    локальный ПК или доверенное устройство; текущее активное устройство
    удалить нельзя — иначе оно тут же пересоздалось бы при следующем входе."""
    settings = load_settings()
    state = auth_state(request)
    if not (state["isLocal"] or state["isTrusted"]):
        raise HTTPException(
            403,
            "Удалять устройства могут только локальный ПК или доверенные устройства",
        )
    target = str(device_id or "").strip()[:64]
    if not target:
        raise HTTPException(400, "Не указан deviceId устройства")
    current = str(state["deviceId"] or "").strip()
    # Удаляем ТОЛЬКО текущее активное устройство клиента (совпадение deviceId
    # с deviceId запроса). Старые дубли записей локального ПК (127.0.0.1,
    # в т.ч. «local-pc») с ДРУГИМ deviceId — это устаревшие записи прошлых
    # сессий/браузеров: их удаление разрешено, иначе журнал засорялся
    # дублями и чистить его было нельзя.
    if target == current:
        raise HTTPException(400, "Нельзя удалить текущее активное устройство")
    devices = [
        item
        for item in settings.get("devices", [])
        if isinstance(item, dict) and str(item.get("deviceId") or "") != target
    ]
    settings["devices"] = devices
    settings["trustedDeviceIds"] = [
        item for item in _trusted_ids(settings) if item != target
    ]
    save_settings(settings)
    return {"ok": True, "deviceId": target}