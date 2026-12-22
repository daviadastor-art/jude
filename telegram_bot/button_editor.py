"""Secure, live editor for non-transaction Telegram inline keyboards."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections import defaultdict
from urllib.parse import urlsplit

from aiogram.types import InlineKeyboardMarkup as TelegramInlineKeyboardMarkup
from aiohttp import web

from config import settings
from database.connection import DatabaseManager

logger = logging.getLogger(__name__)

VALID_STYLES = {"primary", "success", "danger"}
SESSION_COOKIE = "jude_button_editor"
SESSION_TTL = 6 * 60 * 60
SENSITIVE_ACTION = re.compile(
    r"^(?:approve|reject)_(?:dep|withdraw|contest)(?:_|$)|^(?:dep|withdraw|contest)_reject_reason(?:\||$)|^(?:recheck_dep|recheck_oxapay)(?:_|$)",
    re.IGNORECASE,
)

# Runtime config is refreshed on save and loaded from PostgreSQL on startup.
_RUNTIME_CONFIG: dict = {"version": 1, "buttons": {}, "layouts": {}, "hidden_buttons": {}}
_SEEN_KEYBOARDS: dict[str, dict] = {}
_SEEN_BUTTONS: dict[str, dict] = {}
_RATE_LIMIT: dict[str, list[float]] = defaultdict(list)


def _admin_ids() -> set[str]:
    raw = str(getattr(settings, "ADMIN_IDS", getattr(settings, "ADMIN_ID", "")) or "")
    return {part.strip() for part in raw.split(",") if part.strip()}


def button_key(callback=None, url=None, web_app=None) -> tuple[str | None, str | None]:
    if callback:
        value = str(callback)
        if SENSITIVE_ACTION.match(value):
            return None, value
        return "cb:" + re.sub(r"\d+", "*", value), value
    if url:
        return "url:" + str(url), None
    web_app_url = getattr(web_app, "url", None) if web_app else None
    if web_app_url:
        return "webapp:" + str(web_app_url), None
    return None, None


def callback_has_dynamic_payload(callback: str | None) -> bool:
    value = str(callback or "")
    return bool(re.search(r"\d|[|:]", value))


def _button_key(button) -> tuple[str | None, str | None]:
    return button_key(
        callback=getattr(button, "callback_data", None),
        url=getattr(button, "url", None),
        web_app=getattr(button, "web_app", None),
    )


def _group_id(base_keys: list[str]) -> str:
    signature = "\n".join(sorted(base_keys))
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:20]


def register_button(
    base_key: str | None,
    text: str,
    style: str | None,
    *,
    text_editable: bool = True,
    icon_custom_emoji_id: str | None = None,
):
    if not base_key:
        return
    current = _SEEN_BUTTONS.get(base_key)
    if current is None:
        _SEEN_BUTTONS[base_key] = {
            "key": base_key,
            "text": str(text),
            "style": style or "primary",
            "text_editable": text_editable,
            "icon_custom_emoji_id": icon_custom_emoji_id,
        }
    else:
        # Keep the first source label as the reset/default value.
        current["text_editable"] = bool(current.get("text_editable", True) and text_editable)
        if not current.get("icon_custom_emoji_id") and icon_custom_emoji_id:
            current["icon_custom_emoji_id"] = icon_custom_emoji_id


def get_button_override(base_key: str | None) -> dict:
    if not base_key:
        return {}
    value = (_RUNTIME_CONFIG.get("buttons") or {}).get(base_key)
    if not isinstance(value, dict):
        return {}
    if not _SEEN_BUTTONS.get(base_key, {}).get("text_editable", True) and "text" in value:
        return {key: item for key, item in value.items() if key != "text"}
    return value


def make_keyboard_markup(inline_keyboard, **kwargs):
    """Aiogram-compatible InlineKeyboardMarkup factory with live layout support."""
    rows = [list(row) for row in (inline_keyboard or [])]
    all_keys: list[str] = []
    editable = True

    for row in rows:
        for button in row:
            key, callback = _button_key(button)
            if callback and SENSITIVE_ACTION.match(callback):
                editable = False
            if not key:
                editable = False
                continue
            all_keys.append(key)

    if editable and all_keys:
        group_id = _group_id(all_keys)
        # Assign stable occurrence IDs when a keyboard intentionally repeats a button.
        occurrences: dict[str, int] = defaultdict(int)
        item_rows: list[list[str]] = []
        button_map: dict[str, object] = {}
        for row in rows:
            item_row = []
            for button in row:
                key, _ = _button_key(button)
                if not key:
                    continue
                occurrences[key] += 1
                item_id = f"{key}#{occurrences[key]}"
                item_row.append(item_id)
                button_map[item_id] = button
            if item_row:
                item_rows.append(item_row)

        existing = _SEEN_KEYBOARDS.get(group_id)
        labels = {}
        for item_row in item_rows:
            for item_id in item_row:
                key = item_id.rsplit("#", 1)[0]
                source = _SEEN_BUTTONS.get(key, {})
                button = button_map[item_id]
                labels[item_id] = {
                    "key": key,
                    # Dynamic callbacks can share a normalized key while their
                    # visible labels differ (for example, contest titles/IDs).
                    "text": str(getattr(button, "text", source.get("text", key))),
                    "style": str(getattr(button, "style", None) or source.get("style", "primary")),
                    "text_editable": bool(source.get("text_editable", True)),
                    "icon_custom_emoji_id": source.get("icon_custom_emoji_id"),
                }
        if existing is None:
            _SEEN_KEYBOARDS[group_id] = {"id": group_id, "rows": item_rows, "buttons": labels}
        else:
            # Refresh displayed labels/styles for dynamic menus on each build,
            # while keeping occurrence IDs and the group's saved layout stable.
            existing["buttons"].update(labels)

        saved_rows = (_RUNTIME_CONFIG.get("layouts") or {}).get(group_id)
        if isinstance(saved_rows, list):
            expected = sorted(button_map)
            proposed = [item for row in saved_rows if isinstance(row, list) for item in row if isinstance(item, str)]
            if sorted(proposed) == expected and all(row for row in saved_rows if isinstance(row, list)):
                rows = [[button_map[item] for item in row] for row in saved_rows]
        hidden_items = set((_RUNTIME_CONFIG.get("hidden_buttons") or {}).get(group_id, []))
        if hidden_items:
            rows = [
                [button for button in row if _item_id_for_button(button, button_map) not in hidden_items]
                for row in rows
            ]
            rows = [row for row in rows if row]

    return TelegramInlineKeyboardMarkup(inline_keyboard=rows, **kwargs)


def _item_id_for_button(button, button_map):
    for item_id, candidate in button_map.items():
        if candidate is button:
            return item_id
    return None


def get_editor_catalog() -> dict:
    groups = []
    for group in _SEEN_KEYBOARDS.values():
        buttons = {}
        for row in group["rows"]:
            for item_id in row:
                source = group["buttons"][item_id]
                override = get_button_override(source["key"])
                buttons[item_id] = {
                    "key": source["key"],
                    "text": str(override.get("text", source["text"])),
                    "style": str(override.get("style", source["style"])),
                    "text_editable": bool(source.get("text_editable", True)),
                    "icon_custom_emoji_id": override.get(
                        "icon_custom_emoji_id", source.get("icon_custom_emoji_id")
                    ),
                    "hidden": item_id in set(
                        (_RUNTIME_CONFIG.get("hidden_buttons") or {}).get(group["id"], [])
                    ),
                }
        current_rows = (_RUNTIME_CONFIG.get("layouts") or {}).get(group["id"], group["rows"])
        # A keyboard might have been discovered before an override was saved.
        if not isinstance(current_rows, list) or sorted(x for r in current_rows for x in r) != sorted(x for r in group["rows"] for x in r):
            current_rows = group["rows"]
        title = " · ".join(buttons[row[0]]["text"] for row in current_rows if row)[:90]
        groups.append({"id": group["id"], "title": title or "قائمة أزرار", "rows": current_rows, "buttons": buttons})
    groups.sort(key=lambda item: item["title"])
    return {"groups": groups, "button_count": sum(len(g["buttons"]) for g in groups)}


def _sanitize_config(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("invalid config")
    buttons = payload.get("buttons", {})
    layouts = payload.get("layouts", {})
    hidden_buttons = payload.get("hidden_buttons", {})
    if not isinstance(buttons, dict) or not isinstance(layouts, dict) or not isinstance(hidden_buttons, dict):
        raise ValueError("invalid config shape")
    clean_buttons = {}
    for key, value in buttons.items():
        if not isinstance(key, str) or len(key) > 400 or not isinstance(value, dict):
            raise ValueError("invalid button")
        item = {}
        if "text" in value:
            text = value["text"]
            if not isinstance(text, str) or not text.strip() or len(text) > 64:
                raise ValueError("button text must be 1–64 characters")
            item["text"] = text.strip()
        if "style" in value:
            style = value["style"]
            if style not in VALID_STYLES:
                raise ValueError("invalid button style")
            item["style"] = style
        if "icon_custom_emoji_id" in value:
            emoji_id = value["icon_custom_emoji_id"]
            if emoji_id is None:
                item["icon_custom_emoji_id"] = None
            elif isinstance(emoji_id, str) and re.fullmatch(r"[0-9]{1,32}", emoji_id.strip()):
                item["icon_custom_emoji_id"] = emoji_id.strip()
            else:
                raise ValueError("custom emoji ID must contain 1–32 digits")
        if item:
            clean_buttons[key] = item
    clean_layouts = {}
    for group_id, rows in layouts.items():
        if not isinstance(group_id, str) or not re.fullmatch(r"[a-f0-9]{20}", group_id) or not isinstance(rows, list):
            raise ValueError("invalid keyboard layout")
        total_buttons = sum(len(row) for row in rows if isinstance(row, list))
        if len(rows) > 100 or total_buttons > 100 or any(not isinstance(row, list) or not row or len(row) > 8 for row in rows):
            raise ValueError("invalid keyboard rows")
        if any(not isinstance(item, str) or len(item) > 400 for row in rows for item in row):
            raise ValueError("invalid layout item")
        clean_layouts[group_id] = rows
    clean_hidden = {}
    for group_id, item_ids in hidden_buttons.items():
        if not isinstance(group_id, str) or not re.fullmatch(r"[a-f0-9]{20}", group_id) or not isinstance(item_ids, list):
            raise ValueError("invalid hidden button group")
        if len(item_ids) > 128 or any(not isinstance(item_id, str) or len(item_id) > 400 for item_id in item_ids):
            raise ValueError("invalid hidden button")
        clean_hidden[group_id] = list(dict.fromkeys(item_ids))
    return {"version": 1, "buttons": clean_buttons, "layouts": clean_layouts, "hidden_buttons": clean_hidden}


def load_config_from_db() -> None:
    global _RUNTIME_CONFIG
    try:
        row = DatabaseManager.execute_query(
            "SELECT config_json FROM button_editor_settings WHERE id = 1", fetch="one"
        )
        raw = row[0] if row else "{}"
        if isinstance(raw, str):
            raw = json.loads(raw or "{}")
        config = _sanitize_config(raw)
        _RUNTIME_CONFIG = config
        logger.info("Loaded button editor configuration.")
    except Exception:
        logger.exception("Could not load button editor configuration; using defaults.")


def save_config_to_db(config: dict, admin_id: str) -> None:
    global _RUNTIME_CONFIG
    serialized = json.dumps(config, ensure_ascii=False, separators=(",", ":"))
    DatabaseManager.execute_query(
        "INSERT INTO button_editor_settings (id, config_json, updated_by, updated_at) "
        "VALUES (1, %s, %s, CURRENT_TIMESTAMP) "
        "ON CONFLICT (id) DO UPDATE SET config_json=EXCLUDED.config_json, "
        "updated_by=EXCLUDED.updated_by, updated_at=CURRENT_TIMESTAMP",
        (serialized, str(admin_id)),
    )
    _RUNTIME_CONFIG = config


def _session_key() -> bytes:
    return str(getattr(settings, "BUTTON_EDITOR_SESSION_SECRET", "") or "").encode("utf-8")


def _make_session(admin_id: str) -> str:
    expires = int(time.time()) + SESSION_TTL
    nonce = secrets.token_urlsafe(12)
    payload = f"{admin_id}.{expires}.{nonce}"
    signature = hmac.new(_session_key(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def _read_session(request: web.Request) -> str | None:
    if not _login_configured():
        return None
    token = request.cookies.get(SESSION_COOKIE, "")
    try:
        admin_id, expires, nonce, signature = token.split(".", 3)
        payload = f"{admin_id}.{expires}.{nonce}"
        expected = hmac.new(_session_key(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected) or int(expires) < int(time.time()):
            return None
        if admin_id not in _admin_ids():
            return None
        return admin_id
    except (ValueError, TypeError):
        return None


def _same_origin(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    if not origin:
        return False
    try:
        return urlsplit(origin).netloc.lower() == request.headers.get("Host", "").lower()
    except Exception:
        return False


def _login_configured() -> bool:
    password = str(getattr(settings, "BUTTON_EDITOR_PASSWORD", "") or "")
    return len(password) >= 12 and len(_session_key()) >= 32


async def serve_editor(request: web.Request):
    return web.FileResponse(request.app["button_editor_file"], headers={"Cache-Control": "no-store"})


async def login(request: web.Request):
    if not _login_configured():
        return web.json_response({"error": "المحرر غير مهيأ: يلزم إعداد كلمة مرور قوية ومفتاح جلسة في الاستضافة."}, status=503)
    if not _same_origin(request):
        return web.json_response({"error": "طلب غير موثوق."}, status=403)
    ip = request.remote or "unknown"
    now = time.time()
    recent = [stamp for stamp in _RATE_LIMIT[ip] if now - stamp < 15 * 60]
    _RATE_LIMIT[ip] = recent
    if len(recent) >= 8:
        return web.json_response({"error": "محاولات كثيرة. حاول بعد 15 دقيقة."}, status=429)
    try:
        body = await request.json()
        admin_id = str(body.get("admin_id", "")).strip()
        password = str(body.get("password", ""))
    except Exception:
        return web.json_response({"error": "بيانات تسجيل الدخول غير صالحة."}, status=400)
    _RATE_LIMIT[ip].append(now)
    expected_password = str(getattr(settings, "BUTTON_EDITOR_PASSWORD", "") or "")
    if admin_id not in _admin_ids() or not hmac.compare_digest(password, expected_password):
        return web.json_response({"error": "رقم الأدمن أو كلمة المرور غير صحيحة."}, status=401)
    _RATE_LIMIT.pop(ip, None)
    response = web.json_response({"ok": True, "admin_id": admin_id})
    secure = str(getattr(settings, "PUBLIC_APP_URL", getattr(settings, "RENDER_EXTERNAL_URL", ""))).startswith("https://") or request.scheme == "https"
    response.set_cookie(SESSION_COOKIE, _make_session(admin_id), max_age=SESSION_TTL, httponly=True, secure=secure, samesite="Strict", path="/")
    return response


async def session(request: web.Request):
    admin_id = _read_session(request)
    if not admin_id:
        return web.json_response({"authenticated": False}, status=401)
    return web.json_response({"authenticated": True, "admin_id": admin_id})


async def logout(request: web.Request):
    if not _same_origin(request):
        return web.json_response({"error": "طلب غير موثوق."}, status=403)
    response = web.json_response({"ok": True})
    response.del_cookie(SESSION_COOKIE, path="/")
    return response


async def catalog(request: web.Request):
    if not _read_session(request):
        return web.json_response({"error": "انتهت الجلسة."}, status=401)
    return web.json_response(get_editor_catalog())


async def save(request: web.Request):
    admin_id = _read_session(request)
    if not admin_id:
        return web.json_response({"error": "انتهت الجلسة."}, status=401)
    if not _same_origin(request):
        return web.json_response({"error": "طلب غير موثوق."}, status=403)
    try:
        submitted = _sanitize_config(await request.json())
        catalog_ids = set(_SEEN_BUTTONS)
        # Only buttons observed in an editable keyboard may be changed.
        if any(key not in catalog_ids for key in submitted["buttons"]):
            return web.json_response({"error": "تحتوي الإعدادات على زر غير معروف."}, status=400)
        if any("text" in value and not _SEEN_BUTTONS[key].get("text_editable", True) for key, value in submitted["buttons"].items()):
            return web.json_response({"error": "نص هذا الزر متغير حسب الطلب؛ يمكن تغيير لونه وترتيبه فقط."}, status=400)
        for group_id, rows in submitted["layouts"].items():
            group = _SEEN_KEYBOARDS.get(group_id)
            if not group:
                return web.json_response({"error": "أُعيد تحميل قائمة قديمة؛ حدّث الصفحة ثم أعد الحفظ."}, status=409)
            expected = sorted(item for row in group["rows"] for item in row)
            proposed = sorted(item for row in rows for item in row)
            if proposed != expected:
                return web.json_response({"error": "تغيّر ترتيب غير صالح؛ حدّث الصفحة وأعد المحاولة."}, status=400)
        clean = {
            "version": 1,
            "buttons": dict(_RUNTIME_CONFIG.get("buttons") or {}),
            "layouts": dict(_RUNTIME_CONFIG.get("layouts") or {}),
            "hidden_buttons": dict(_RUNTIME_CONFIG.get("hidden_buttons") or {}),
        }
        clean["buttons"].update(submitted["buttons"])
        clean["layouts"].update(submitted["layouts"])
        for group_id, item_ids in submitted["hidden_buttons"].items():
            group = _SEEN_KEYBOARDS.get(group_id)
            if not group:
                return web.json_response({"error": "أُعيد تحميل قائمة قديمة؛ حدّث الصفحة ثم أعد الحفظ."}, status=409)
            known_items = {item for row in group["rows"] for item in row}
            if any(item_id not in known_items for item_id in item_ids):
                return web.json_response({"error": "تحتوي الإعدادات على زر مخفي غير معروف."}, status=400)
            clean["hidden_buttons"][group_id] = item_ids
        await asyncio.to_thread(save_config_to_db, clean, admin_id)
        return web.json_response({"ok": True, "saved_at": int(time.time())})
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception:
        logger.exception("Button editor save failed for admin %s", admin_id)
        return web.json_response({"error": "تعذر حفظ التغييرات في قاعدة البيانات."}, status=500)


def add_routes(app: web.Application, webapp_dir: str) -> None:
    app["button_editor_file"] = f"{webapp_dir}/button_editor.html"
    app.router.add_get("/button-editor", serve_editor)
    app.router.add_post("/api/button-editor/login", login)
    app.router.add_get("/api/button-editor/session", session)
    app.router.add_post("/api/button-editor/logout", logout)
    app.router.add_get("/api/button-editor/catalog", catalog)
    app.router.add_post("/api/button-editor/save", save)


def seed_common_catalog() -> None:
    """Register the most-used menus without sending messages or changing data."""
    try:
        from telegram_bot.keyboards.inline import (
            get_terms_keyboard, get_captcha_keyboard, get_main_menu_keyboard,
            get_ichancy_submenu, get_deposit_followup_keyboard,
        )
        from telegram_bot.handlers.admin import get_admin_keyboard, get_admin_dashboard_keyboard

        builders = (
            get_terms_keyboard,
            get_deposit_followup_keyboard,
            get_captcha_keyboard,
            lambda: get_main_menu_keyboard(False),
            lambda: get_main_menu_keyboard(True),
            lambda: get_ichancy_submenu(False),
            lambda: get_ichancy_submenu(True),
            get_admin_keyboard,
            get_admin_dashboard_keyboard,
        )
        for builder in builders:
            try:
                builder()
            except Exception:
                logger.debug("Could not seed a button editor menu", exc_info=True)
    except Exception:
        logger.debug("Could not seed common button editor menus", exc_info=True)
