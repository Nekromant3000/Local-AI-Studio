"""Сетевой доступ: PIN-защита /api/* для нелокальных клиентов (Tailscale / LAN).

Локальные запросы (127.0.0.1 / ::1 / localhost) проходят без проверки.
Внешние клиенты должны передать заголовок X-Access-Pin или подписанную
cookie ``las_session`` (HMAC-SHA256 от PIN — валидна, пока PIN не изменён).
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from ..config import load_settings, save_settings

router = APIRouter(prefix="/api/auth", tags=["auth"])

SESSION_COOKIE = "las_session"
SESSION_MAX_AGE = 30 * 24 * 3600  # 30 дней
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def session_token(pin: str) -> str:
    """Подписанная сессионная cookie: HMAC-SHA256(pin, "las-session-v1")."""
    return hmac.new(pin.encode("utf-8"), b"las-session-v1", hashlib.sha256).hexdigest()


def is_local_request(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in LOCAL_HOSTS


def request_pin_ok(request: Request, pin: str) -> bool:
    """Заголовок X-Access-Pin или cookie las_session совпадают с PIN."""
    header = request.headers.get("x-access-pin") or ""
    if header and hmac.compare_digest(header, pin):
        return True
    cookie = request.cookies.get(SESSION_COOKIE) or ""
    return bool(cookie) and hmac.compare_digest(cookie, session_token(pin))


def auth_state(request: Request) -> dict[str, Any]:
    """Единый снимок состояния авторизации для middleware и /api/auth/status."""
    settings = load_settings()
    enabled = bool(settings.get("networkAccessEnabled", True))
    pin = str(settings.get("networkPin") or "").strip()
    local = is_local_request(request)
    authenticated = local or (bool(pin) and request_pin_ok(request, pin))
    return {
        "isLocal": local,
        "pinRequired": enabled and bool(pin),
        "authenticated": authenticated,
        "networkAccessEnabled": enabled,
        "hasPin": bool(pin),
    }


@router.get("/status")
def auth_status(request: Request) -> dict[str, Any]:
    """Состояние доступа для фронтенда: нужен ли PIN и авторизован ли клиент."""
    return auth_state(request)


class VerifyBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    pin: str = ""


@router.post("/verify")
def verify_pin(payload: VerifyBody, request: Request, response: Response) -> dict[str, Any]:
    """Проверяет PIN и ставит HttpOnly cookie las_session (для браузера)."""
    settings = load_settings()
    pin = str(settings.get("networkPin") or "").strip()
    if not pin:
        # PIN не задан — защита не требуется.
        return {"ok": True}
    if not hmac.compare_digest(str(payload.pin or "").strip(), pin):
        raise HTTPException(401, "Неверный PIN-код")
    response.set_cookie(
        SESSION_COOKIE,
        session_token(pin),
        httponly=True,
        samesite="lax",
        max_age=SESSION_MAX_AGE,
    )
    return {"ok": True}


class NetworkBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    networkAccessEnabled: bool | None = None
    networkPin: str | None = None
    clearPin: bool = False


@router.post("/pin")
def save_network_settings(payload: NetworkBody, request: Request) -> dict[str, Any]:
    """Сохраняет networkAccessEnabled / networkPin. Только с локального ПК
    или после авторизации (валидный X-Access-Pin / cookie)."""
    state = auth_state(request)
    if not state["isLocal"] and not state["authenticated"]:
        raise HTTPException(403, "Изменение сетевых настроек доступно только с локального ПК или после ввода PIN")

    settings = load_settings()
    if payload.networkAccessEnabled is not None:
        settings["networkAccessEnabled"] = bool(payload.networkAccessEnabled)
    if payload.clearPin:
        settings["networkPin"] = ""
    elif payload.networkPin is not None:
        pin = str(payload.networkPin).strip()
        if pin and not (4 <= len(pin) <= 8):
            raise HTTPException(400, "PIN-код должен содержать 4–8 символов")
        settings["networkPin"] = pin
    saved = save_settings(settings)
    return {
        "ok": True,
        "networkAccessEnabled": bool(saved.get("networkAccessEnabled", True)),
        "hasPin": bool(str(saved.get("networkPin") or "").strip()),
    }