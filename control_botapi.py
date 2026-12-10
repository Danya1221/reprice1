"""Control bot over Telegram Bot API.

The control bot must not use an MTProto bot session: repeated Railway deploys can
trigger ImportBotAuthorizationRequest FloodWait. Supplier/user access still uses
Telethon separately.
"""
import asyncio
import hashlib
import io
import logging
import re
from contextlib import suppress
from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import aiohttp
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession

from config import decimal_value
from prices import marked_price, price_text

log = logging.getLogger(__name__)

HI_MARKUP_CHOICES = {"0": "0 ₽", "-200": "−200 ₽", "-300": "−300 ₽", "default": "Общие правила"}


def moscow_time(value):
    if value is None or value == "":
        return "неизвестно"
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            dt = datetime.fromtimestamp(value, timezone.utc)
        else:
            dt = datetime.fromisoformat(str(value))
            if dt.tzinfo is None:
                return "неизвестно"
        return dt.astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК")
    except (ValueError, TypeError, OverflowError, OSError):
        return "неизвестно"


class BotAPIController:
    def __init__(self, token, service, admins):
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}"
        self.service = service
        self.admins = set(admins)
        self.username = ""
        self.http = None
        self.offset = 0
        self.task = None
        self.block_choices = {}
        self.login_flows = {}
        self.markup_flows = {}
        self.price_source_flows = set()
        self.closed = False

    async def api(self, method, **payload):
        if self.http is None or self.http.closed:
            self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40))
        async with self.http.post(f"{self.base}/{method}", json=payload) as response:
            data = await response.json(content_type=None)
        if not data.get("ok"):
            raise RuntimeError(f"Bot API {method}: {data.get('description', data)}")
        return data.get("result")

    async def start(self):
        me = await self.api("getMe")
        self.username = (me.get("username") or "").lower()
        # Long polling and webhooks are mutually exclusive.
        with suppress(Exception):
            await self.api("deleteWebhook", drop_pending_updates=False)
        log.info("Управляющий бот @%s готов через Bot API", self.username)
        print(f"🤖 Управляющий бот @{self.username} готов через Bot API — /start должен отвечать", flush=True)

    def menu(self):
        hidden = getattr(self.service, "options", lambda: {})().get("availability_hidden", False)
        return {"inline_keyboard": [
            [{"text": "▶️ Запустить", "callback_data": "resume"}, {"text": "⏸ Остановить", "callback_data": "pause"}],
            [{"text": "🔄 Запросить сейчас", "callback_data": "sync"}, {"text": "📊 Статус", "callback_data": "status"}],
            [{"text": "🔎 Откуда цена", "callback_data": "price_source"}],
            [{"text": "📦 Включить наличие" if hidden else "🚫 Скрыть наличие", "callback_data": "availability:toggle"}],
            [{"text": "👥 Telegram-аккаунты", "callback_data": "accounts"}],
            [{"text": "⏱ Интервал", "callback_data": "interval"}, {"text": "💰 Наценка", "callback_data": "markup"}],
            [{"text": "💰 Наценка HI", "callback_data": "markup:hi"}],
            [{"text": "📦 Блоки", "callback_data": "blocks:0"}, {"text": "📱 SIM / eSIM", "callback_data": "sim"}],
        ]}

    async def send(self, chat_id, text, reply_markup=None):
        payload = {"chat_id": chat_id, "text": str(text), "disable_web_page_preview": True}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return await self.api("sendMessage", **payload)

    async def answer_callback(self, callback_id, text=None, alert=False):
        payload = {"callback_query_id": callback_id, "show_alert": alert}
        if text:
            payload["text"] = text[:180]
        with suppress(Exception):
            await self.api("answerCallbackQuery", **payload)

    def allowed(self, user_id, chat_type="private"):
        return chat_type == "private" and user_id in self.admins

    async def explain_access(self, chat_id, user_id, chat_type):
        if chat_type != "private":
            markup = None
            if self.username:
                markup = {"inline_keyboard": [[{"text": "Открыть бота", "url": f"https://t.me/{self.username}?start=menu"}]]}
            await self.send(chat_id, "Управление прайсом работает в личных сообщениях с ботом. Открой бота и отправь /start.", markup)
            return
        await self.send(
            chat_id,
            "Бот работает, но для этого аккаунта ещё не настроен доступ.\n"
            f"Твой Telegram ID: {user_id}\n"
            "Добавь этот ID в ADMIN_IDS (или ADMIN_ID) в Railway и сделай Redeploy.\n"
            "После этого отправь /login, чтобы войти в Telegram-аккаунт, которому доступны прайсы.",
        )

    async def _close_login(self, user_id):
        flow = self.login_flows.pop(user_id, None)
        task = flow.get("qr_task") if flow else None
        if task and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if flow and flow.get("qr_message_id"):
            with suppress(Exception):
                await self.api("deleteMessage", chat_id=flow["chat_id"], message_id=flow["qr_message_id"])
        client = flow.get("client") if flow else None
        if client is not None:
            with suppress(Exception):
                await client.disconnect()

    async def account_identity(self, slot):
        """Show an operator enough information to distinguish connected accounts."""
        client = getattr(self.service, "clients", {}).get(slot)
        if client is None:
            return ""
        try:
            me = await asyncio.wait_for(client.get_me(), timeout=3)
        except Exception:
            return "данные аккаунта временно недоступны"
        if me is None:
            return "данные аккаунта временно недоступны"
        name = " ".join(str(value).strip() for value in
                        (getattr(me, "first_name", None), getattr(me, "last_name", None)) if value)
        username = getattr(me, "username", None)
        phone = str(getattr(me, "phone", "") or "")
        details = [part for part in (name, "@" + username if username else "",
                                     "телефон ••••" + phone[-4:] if len(phone) >= 4 else "") if part]
        if getattr(me, "id", None):
            details.append("ID " + str(me.id))
        return " · ".join(details) or "имя аккаунта недоступно"

    async def accounts_menu(self, chat_id):
        connected_1 = bool(1 in getattr(self.service, "clients", {}) and self.service.ready)
        connected_2 = bool(2 in getattr(self.service, "clients", {}))
        saved_1 = bool(self.service.state.get("session_string", "") or self.service.settings.session)
        saved_2 = bool(self.service.state.get("session_string_2", "") or getattr(self.service.settings, "session_2", ""))
        identity_1, identity_2 = await asyncio.gather(self.account_identity(1), self.account_identity(2))
        detail_1 = " — " + identity_1 if identity_1 else ""
        detail_2 = " — " + identity_2 if identity_2 else ""
        text = (
            "👥 Telegram-аккаунты поставщиков\n\n"
            f"1. {'🟢 подключён' if connected_1 else ('🟡 сохранён' if saved_1 else '⚪ не подключён')}{detail_1}\n"
            f"2. {'🟢 подключён' if connected_2 else ('🟡 сохранён' if saved_2 else '⚪ не подключён')}{detail_2}\n\n"
            "Аккаунт 1 читает все источники. Аккаунт 2 читает только HI (Поставщик 1). "
            "Если цена HI отличается, в итоговый прайс попадёт меньшая закупочная цена."
        )
        await self.send(chat_id, text, {"inline_keyboard": [
            [{"text": "🔑 Войти в аккаунт 1", "callback_data": "account:login:1"}],
            [{"text": "🔑 Войти в аккаунт 2", "callback_data": "account:login:2"}],
            [{"text": "📷 QR · аккаунт 1", "callback_data": "account:qr:1"},
             {"text": "📷 QR · аккаунт 2", "callback_data": "account:qr:2"}],
        ]})

    async def show_markup(self, chat_id, notice=""):
        options = self.service.options()
        base = options.get("markup_base_rub", options.get("markup", str(self.service.settings.markup)))
        percent = options.get("markup_percent", str(self.service.settings.markup_percent))
        rules = options.get("markup_rules", [])
        lines = ["💰 Наценка", "", f"Остальные товары: +{base} ₽", f"Общий процент: {percent}%", "",
                 "Наценка категории заменяет базовую. Если подходят несколько правил, применяется более точное.",
                 "Процент, если задан, добавляется отдельно."]
        if rules:
            lines += ["", "Правила:"] + [f"• {rule['pattern']}: +{rule['amount']} ₽" for rule in rules]
        rows = [
            [{"text": "📱 iPhone", "callback_data": "markup:set:iphone"},
             {"text": "📱 Samsung Ultra", "callback_data": "markup:set:samsung_ultra"}],
            [{"text": "✏️ Другая категория или модель", "callback_data": "markup:set:custom"}],
            [{"text": "🌍 Остальные товары", "callback_data": "markup:set:base"}],
        ]
        for rule in rules:
            key = hashlib.sha256(rule["pattern"].casefold().encode()).hexdigest()[:16]
            rows.append([{"text": "🗑 " + rule["pattern"][:40], "callback_data": "markup:delete:" + key}])
        rows.append([{"text": "⬅️ Главное меню", "callback_data": "markup:back"}])
        await self.send(chat_id, (notice + "\n\n" if notice else "") + "\n".join(lines), {"inline_keyboard": rows})

    async def show_hi_markup(self, chat_id, notice=""):
        selected = self.service.options().get("hi_markup_rub")
        selected = str(selected) if selected is not None else "default"
        rows = [
            [{"text": ("✅ " if choice == selected else "") + label, "callback_data": f"markup:hi:{choice}"}]
            for choice, label in HI_MARKUP_CHOICES.items()
        ]
        rows.append([{"text": "⬅️ Главное меню", "callback_data": "markup:back"}])
        text = "💰 Наценка HI\n\nПоправка применяется, когда для позиции выбрана цена из прайса HI."
        await self.send(chat_id, text + ("\n\n" + notice if notice else ""), {"inline_keyboard": rows})

    async def refresh_hi_markup(self, chat_id, value, previous):
        if previous and not previous.done():
            await asyncio.gather(previous, return_exceptions=True)
        if self.service.options().get("hi_markup_rub") != value:
            return
        try:
            await self.service.refresh_format()
        except Exception:
            log.exception("Не удалось обновить прайс после изменения наценки HI")
            await self.send(chat_id, "⚠️ Наценка HI сохранена. Обновление прайса не завершилось.")
        else:
            if self.service.options().get("hi_markup_rub") == value:
                await self.send(chat_id, "✅ Наценка HI применена.")

    async def handle_markup_input(self, chat_id, user_id, text):
        flow = self.markup_flows.get(user_id)
        if not flow or flow.get("chat_id") != chat_id:
            return
        if flow["stage"] == "pattern":
            pattern = " ".join(text.split())
            if not 2 <= len(pattern) <= 60 or not re.search(r"[a-zа-яё0-9]", pattern, re.I):
                await self.send(chat_id, "Укажи название категории или модели, например Samsung Ultra. Для отмены /cancel.")
                return
            flow.update(stage="amount", pattern=pattern)
            await self.send(chat_id, f"Наценка для «{pattern}»: отправь сумму в рублях, например 1000. Для отмены /cancel.")
            return
        saved = False
        try:
            amount = decimal_value(text.replace(" ", ""))
            if not 0 <= amount <= 10_000_000:
                raise ValueError("Введи сумму от 0 до 10 000 000 рублей.")
            options = self.service.options()
            pattern = flow.get("pattern")
            if pattern is None:
                key, value = "markup_base_rub", str(amount)
            else:
                key = "markup_rules"
                value = [rule for rule in options.get(key, []) if rule.get("pattern", "").casefold() != pattern.casefold()]
                if len(value) >= 40:
                    raise ValueError("Можно сохранить до 40 правил наценки.")
                value.append({"pattern": pattern, "amount": str(amount)})
            proposed = {**options, key: value}
            for item in self.service.cached_items(include_closed=True):
                marked_price(item, self.service.settings, proposed)
            self.service.set_option(key, value)
            saved = True
            self.markup_flows.pop(user_id, None)
            await self.service.refresh_format()
            await self.show_markup(chat_id, f"✅ Сохранено: {pattern or 'остальные товары'} +{amount} ₽.")
        except (ValueError, ArithmeticError) as exc:
            if saved:
                await self.send(chat_id, f"⚠️ Наценка сохранена, но прайс не удалось обновить: {exc}")
            else:
                await self.send(chat_id, f"{exc} Попробуй ещё раз или /cancel.")
        except Exception:
            log.exception("Не удалось обновить прайс после настройки наценки")
            await self.send(chat_id, "⚠️ Наценка сохранена, но прайс не удалось обновить. Проверь статус бота." if saved
                            else "⚠️ Не удалось сохранить наценку. Проверь статус бота.")

    async def begin_login(self, chat_id, user_id, slot=1):
        self.markup_flows.pop(user_id, None)
        slot = int(slot)
        if slot not in {1, 2}:
            raise ValueError("Аккаунт может быть только 1 или 2")
        await self._close_login(user_id)
        self.login_flows[user_id] = {"stage": "phone", "client": None, "chat_id": chat_id, "slot": slot}
        await self.send(chat_id, f"🔐 Вход в Telegram-аккаунт {slot}\n\nОтправь номер телефона в международном формате, например:\n+79991234567\n\nДля отмены: /cancel")

    async def send_login_qr(self, chat_id, url, slot):
        import qrcode
        image = qrcode.make(url)
        data = io.BytesIO()
        image.save(data, format="PNG")
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        form.add_field("caption", f"🔐 Вход в аккаунт {slot}. В Telegram открой Настройки → Устройства → Подключить устройство и отсканируй QR. Код действует недолго. /cancel — отмена.")
        form.add_field("photo", data.getvalue(), filename="login.png", content_type="image/png")
        if self.http is None or self.http.closed:
            self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40))
        async with self.http.post(f"{self.base}/sendPhoto", data=form) as response:
            result = await response.json(content_type=None)
        if not result.get("ok"):
            raise RuntimeError("Telegram не принял QR-код")
        return result["result"]["message_id"]

    async def begin_qr_login(self, chat_id, user_id, slot):
        slot = int(slot)
        if slot not in {1, 2}:
            raise ValueError("Аккаунт может быть только 1 или 2")
        await self._close_login(user_id)
        self.markup_flows.pop(user_id, None)
        temp = TelegramClient(StringSession(), self.service.settings.api_id, self.service.settings.api_hash,
                              auto_reconnect=False, connection_retries=2, request_retries=2,
                              flood_sleep_threshold=0)
        flow = {"stage": "qr", "client": temp, "chat_id": chat_id, "slot": slot}
        self.login_flows[user_id] = flow
        try:
            await temp.connect()
            qr = await temp.qr_login()
            flow["qr_message_id"] = await self.send_login_qr(chat_id, qr.url, slot)
            flow["qr_task"] = asyncio.create_task(self._wait_qr_login(chat_id, user_id, flow, qr))
        except Exception:
            await self._close_login(user_id)
            raise

    async def _wait_qr_login(self, chat_id, user_id, flow, qr):
        try:
            await qr.wait()
            if self.login_flows.get(user_id) is flow:
                await self.finish_login(chat_id, user_id, flow)
        except SessionPasswordNeededError:
            if self.login_flows.get(user_id) is flow:
                flow["stage"] = "password"
                if flow.get("qr_message_id"):
                    with suppress(Exception):
                        await self.api("deleteMessage", chat_id=chat_id, message_id=flow.pop("qr_message_id"))
                await self.send(chat_id, "🔑 QR подтверждён. На аккаунте включена двухэтапная защита: отправь облачный пароль. /cancel — отмена.")
        except asyncio.TimeoutError:
            if self.login_flows.get(user_id) is flow:
                await self._close_login(user_id)
                await self.send(chat_id, "⌛ QR-код истёк. Открой «Telegram-аккаунты» и запроси новый.")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка входа по QR")
            if self.login_flows.get(user_id) is flow:
                await self._close_login(user_id)
                await self.send(chat_id, "❌ Не удалось войти по QR. Запроси новый код или используй вход по номеру.")

    async def finish_login(self, chat_id, user_id, flow):
        slot = int(flow.get("slot", 1))
        session_string = flow["client"].session.save()
        state_key = "session_string" if slot == 1 else "session_string_2"
        attr = "session" if slot == 1 else "session_2"
        self.service.state.set(state_key, session_string)
        setattr(self.service.settings, attr, session_string)
        self.service.startup_error = None
        if hasattr(self.service, "account_errors"):
            self.service.account_errors.pop(slot, None)
        if hasattr(self.service, "request_reconnect"):
            self.service.request_reconnect()
        await self._close_login(user_id)
        await self.send(chat_id, f"✅ Аккаунт {slot} подключён, сессия сохранена в базе.\nПереподключаю чтение поставщиков автоматически.\n\nПосле подключения нажми «🔄 Запросить сейчас».", self.menu())

    async def handle_login_input(self, chat_id, user_id, text):
        flow = self.login_flows.get(user_id)
        if not flow:
            return False
        try:
            if flow["stage"] == "phone":
                phone = re.sub(r"[\s()\-]", "", text)
                if not re.fullmatch(r"\+\d{7,15}", phone):
                    await self.send(chat_id, "Номер нужен в формате +79991234567. Попробуй ещё раз или /cancel")
                    return True
                temp = TelegramClient(StringSession(), self.service.settings.api_id, self.service.settings.api_hash,
                                      auto_reconnect=False, connection_retries=2, request_retries=2,
                                      flood_sleep_threshold=0)
                await temp.connect()
                sent = await temp.send_code_request(phone)
                flow.update(stage="code", client=temp, phone=phone, phone_code_hash=sent.phone_code_hash)
                await self.send(chat_id, "📩 Код отправлен Telegram. Пришли код сюда цифрами.\nДля отмены: /cancel")
                return True
            if flow["stage"] == "qr":
                await self.send(chat_id, "Отсканируй QR-код в настройках Telegram или отправь /cancel.")
                return True
            if flow["stage"] == "code":
                code = re.sub(r"\D", "", text)
                if not code:
                    await self.send(chat_id, "Пришли код только цифрами или /cancel")
                    return True
                try:
                    await flow["client"].sign_in(phone=flow["phone"], code=code,
                                                 phone_code_hash=flow["phone_code_hash"])
                except SessionPasswordNeededError:
                    flow["stage"] = "password"
                    await self.send(chat_id, "🔑 На аккаунте включена 2FA. Отправь облачный пароль.\nДля отмены: /cancel")
                    return True
                await self.finish_login(chat_id, user_id, flow)
                return True
            if flow["stage"] == "password":
                await flow["client"].sign_in(password=text)
                await self.finish_login(chat_id, user_id, flow)
                return True
        except PhoneNumberInvalidError:
            await self._close_login(user_id)
            await self.send(chat_id, "❌ Telegram не принял номер. Отправь /login и введи номер заново.")
        except PhoneCodeInvalidError:
            await self.send(chat_id, "❌ Неверный код. Пришли правильный код ещё раз или /cancel")
        except PhoneCodeExpiredError:
            await self._close_login(user_id)
            await self.send(chat_id, "❌ Код истёк. Отправь /login, чтобы получить новый.")
        except PasswordHashInvalidError:
            await self.send(chat_id, "❌ Неверный пароль 2FA. Попробуй ещё раз или /cancel")
        except FloodWaitError as exc:
            await self._close_login(user_id)
            await self.send(chat_id, f"⏳ Telegram просит подождать {exc.seconds} сек. Потом повтори /login")
        except Exception as exc:
            log.exception("Ошибка входа через управляющего бота")
            await self._close_login(user_id)
            await self.send(chat_id, f"❌ Вход не завершён: {type(exc).__name__}: {exc}\nПовтори /login")
        return True

    async def background_sync(self, chat_id):
        task = asyncio.create_task(self.service.sync(force=True))
        try:
            try:
                result = await asyncio.wait_for(asyncio.shield(task), timeout=25)
            except asyncio.TimeoutError:
                with suppress(Exception):
                    await self.send(chat_id, "⏳ Обновление ещё идёт: " + self.service.sync_progress() + ". Сообщу результат.")
                result = await task
            await self.send(chat_id, result, self.menu())
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except Exception:
            log.exception("Ошибка ручного обновления")
            await self.send(chat_id, "Ошибка обновления. Проверь /status и журнал Railway", self.menu())

    async def request_sync(self, chat_id):
        if self.service.busy or (self.task and not self.task.done()):
            await self.send(chat_id, "Обновление уже выполняется: " + self.service.sync_progress())
            return
        await self.send(chat_id, "Запрашиваю прайс…")
        self.task = asyncio.create_task(self.background_sync(chat_id))

    async def show_blocks(self, chat_id, page=0):
        blocks = sorted({i.block for i in self.service.cached_items(include_closed=True)})
        block_id = lambda block: hashlib.sha256(block.encode()).hexdigest()[:16]
        self.block_choices = {block_id(block): block for block in blocks}
        disabled = set(self.service.options().get("disabled_blocks", []))
        page = max(0, min(page, max(0, (len(blocks) - 1) // 8)))
        rows = []
        for n, block in enumerate(blocks):
            if page * 8 <= n < (page + 1) * 8:
                rows.append([{"text": ("☑️ " if block not in disabled else "⬜ ") + block,
                              "callback_data": f"toggle:{block_id(block)}:{page}"}])
        nav = []
        if page:
            nav.append({"text": "←", "callback_data": f"blocks:{page-1}"})
        if (page + 1) * 8 < len(blocks):
            nav.append({"text": "→", "callback_data": f"blocks:{page+1}"})
        if nav:
            rows.append(nav)
        await self.send(chat_id, "Выбери блоки для своего прайса" if blocks else "Сначала запроси прайс",
                        {"inline_keyboard": rows} if rows else None)

    async def handle_callback(self, callback):
        user_id = callback.get("from", {}).get("id")
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        chat_type = chat.get("type", "private")
        if not self.allowed(user_id, chat_type):
            await self.answer_callback(callback["id"], f"Нет доступа. Твой ID: {user_id}", True)
            return
        data = callback.get("data") or ""
        if data == "sync" and (self.service.busy or (self.task and not self.task.done())):
            await self.answer_callback(callback["id"], "Обновление уже выполняется. Я сообщу, когда оно закончится.")
            return
        await self.answer_callback(callback["id"])
        try:
            if data == "resume":
                self.service.set_option("enabled", True)
                self.service.last_attempt = 0
                await self.send(chat_id, "Синхронизация включена", self.menu())
            elif data == "pause":
                await self.service.pause()
                await self.send(chat_id, "Синхронизация остановлена", self.menu())
            elif data == "sync":
                await self.request_sync(chat_id)
            elif data == "price_source":
                self.price_source_flows.add(user_id)
                self.markup_flows.pop(user_id, None)
                getattr(self, "order_selected", {}).pop(user_id, None)
                await self.send(chat_id, "🔎 Пришли название товара или его часть, например: iPhone 18 Pro 256 Black. /cancel — отмена.")
            elif data == "availability:toggle":
                hidden = not self.service.options().get("availability_hidden", False)
                await self.service.set_availability_hidden(hidden)
                if hidden:
                    await self.send(chat_id, f"🚫 Наличие скрыто. Бот сам проверит поставщиков после {self.service.settings.open_hour:02d}:00 и включит показ, когда это возможно.", self.menu())
                else:
                    await self.send(chat_id, "📦 Показ включён. Сначала проверю свежие цены и статусы поставщиков.", self.menu())
                    await self.request_sync(chat_id)
            elif data == "status":
                await self.send(chat_id, self.service.status(), self.menu())
            elif data == "accounts":
                await self.accounts_menu(chat_id)
            elif data.startswith("account:login:"):
                await self.begin_login(chat_id, user_id, int(data.rsplit(":", 1)[1]))
            elif data.startswith("account:qr:"):
                await self.begin_qr_login(chat_id, user_id, int(data.rsplit(":", 1)[1]))
            elif data == "markup":
                await self.show_markup(chat_id)
            elif data == "markup:hi":
                self.markup_flows.pop(user_id, None)
                await self.show_hi_markup(chat_id)
            elif data.startswith("markup:hi:"):
                choice = data.rsplit(":", 1)[1]
                if choice not in HI_MARKUP_CHOICES:
                    raise ValueError("Неизвестная наценка HI")
                value = None if choice == "default" else choice
                options = self.service.options()
                if options.get("hi_markup_rub") == value:
                    await self.show_hi_markup(chat_id)
                    return
                if choice in {"-200", "-300"}:
                    proposed = {**options, "hi_markup_rub": value}
                    for item in self.service.cached_items():
                        if item.from_hi and item.currency == "RUB":
                            marked_price(item, self.service.settings, proposed)
                self.service.set_option("hi_markup_rub", value)
                await self.show_hi_markup(chat_id, "Сохранил. Обновляю прайс…")
                self.task = asyncio.create_task(self.refresh_hi_markup(chat_id, value, self.task))
            elif data == "markup:back":
                self.markup_flows.pop(user_id, None)
                await self.send(chat_id, "🛠 Управление прайсом", self.menu())
            elif data.startswith("markup:set:"):
                if user_id in self.login_flows:
                    raise ValueError("Сначала заверши вход или отправь /cancel")
                getattr(self, "channel_waiting", set()).discard(user_id)
                getattr(self, "first_message_waiting", set()).discard(user_id)
                getattr(self, "order_selected", {}).pop(user_id, None)
                choice = data.rsplit(":", 1)[1]
                choices = {"iphone": "iPhone", "samsung_ultra": "Samsung Ultra", "base": None}
                if choice == "custom":
                    self.markup_flows[user_id] = {"stage": "pattern", "chat_id": chat_id}
                    await self.send(chat_id, "Отправь название категории или модели, например Samsung Ultra или iPhone 17 Pro. Для отмены /cancel.")
                elif choice in choices:
                    pattern = choices[choice]
                    self.markup_flows[user_id] = {"stage": "amount", "pattern": pattern, "chat_id": chat_id}
                    await self.send(chat_id, f"Наценка для «{pattern or 'остальные товары'}»: отправь сумму, например 1000. Для отмены /cancel.")
                else:
                    raise ValueError("Неизвестная категория")
            elif data.startswith("markup:delete:"):
                rule_id = data.rsplit(":", 1)[1]
                rules = self.service.options().get("markup_rules", [])
                remaining = [rule for rule in rules if hashlib.sha256(rule["pattern"].casefold().encode()).hexdigest()[:16] != rule_id]
                if len(remaining) == len(rules):
                    raise ValueError("Правило уже удалено")
                self.service.set_option("markup_rules", remaining)
                await self.service.refresh_format()
                await self.show_markup(chat_id, "✅ Правило удалено.")
            elif data == "interval":
                await self.send(chat_id, "Интервал обновления:", {"inline_keyboard": [
                    [{"text": "5 мин.", "callback_data": "every:5"}, {"text": "15 мин.", "callback_data": "every:15"}, {"text": "30 мин.", "callback_data": "every:30"}],
                    [{"text": "1 час", "callback_data": "every:60"}, {"text": "2 часа", "callback_data": "every:120"}],
                ]})
            elif data.startswith("every:"):
                minutes = int(data.split(":", 1)[1])
                if minutes not in {5, 15, 30, 60, 120}:
                    raise ValueError("Недопустимый интервал")
                self.service.set_option("poll_seconds", minutes * 60)
                await self.send(chat_id, f"Интервал: {minutes} мин.", self.menu())
            elif data == "sim":
                await self.send(chat_id, "Фильтр iPhone; страна не используется для угадывания SIM:", {"inline_keyboard": [
                    [{"text": "Все", "callback_data": "sim:all"}, {"text": "SIM", "callback_data": "sim:sim"}],
                    [{"text": "eSIM", "callback_data": "sim:esim"}, {"text": "2 SIM", "callback_data": "sim:dual"}],
                    [{"text": "Не указан", "callback_data": "sim:unknown"}],
                ]})
            elif data.startswith("sim:"):
                choice = data.split(":", 1)[1]
                if choice not in {"all", "sim", "esim", "dual", "unknown"}:
                    raise ValueError("Неизвестный фильтр")
                self.service.set_option("sim_filter", choice)
                await self.service.refresh_format()
                await self.send(chat_id, "Фильтр применён: " + choice, self.menu())
            elif data.startswith("blocks:"):
                await self.show_blocks(chat_id, int(data.split(":", 1)[1]))
            elif data.startswith("toggle:"):
                _, number, page = data.split(":")
                block = self.block_choices.get(number)
                if not block:
                    await self.show_blocks(chat_id)
                    return
                disabled = set(self.service.options().get("disabled_blocks", []))
                disabled.symmetric_difference_update({block})
                self.service.set_option("disabled_blocks", sorted(disabled))
                await self.service.refresh_format()
                await self.show_blocks(chat_id, int(page))
        except Exception as exc:
            log.exception("Ошибка callback")
            await self.send(chat_id, "Не удалось применить: " + str(exc))

    async def show_price_history(self, chat_id, value):
        day, _, query = value.strip().partition(" ")
        tokens = re.findall(r"\w+", query.casefold())
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            tokens = []
        if not tokens:
            await self.send(chat_id, "Формат поиска — /history 2026-12-10 Samsung S26")
            return
        history = self.service.state.get_price_history(day)
        matches = []
        for source in history.values():
            for offer in source["offers"].values():
                title = offer["title"].casefold()
                if all(token in title for token in tokens):
                    matches.append((source["label"], offer))
        if not matches:
            await self.send(chat_id, f"За {day} цены по этой позиции не найдены.")
            return
        lines = [f"Закупочные цены за {day}"]
        for label, offer in matches[:8]:
            lines.extend(("", offer["title"], label))
            for row in offer["prices"]:
                observed = moscow_time(row["observed"]).split(" ", 1)[-1]
                lines.append(f"{observed} · {price_text(Decimal(row['price']), offer['currency'])}")
        if len(matches) > 8:
            lines.extend(("", f"Показано 8 из {len(matches)}. Уточни модель, память или цвет."))
        message = ""
        for line in lines:
            if len(message) + len(line) > 3800:
                await self.send(chat_id, message)
                message = ""
            message += line + "\n"
        await self.send(chat_id, message.rstrip())

    async def handle_message(self, message):
        text = (message.get("text") or "").strip()
        if not text:
            return
        user_id = message.get("from", {}).get("id")
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        chat_type = chat.get("type", "private")
        words = text.split(maxsplit=1)
        command, _, recipient = words[0].lower().partition("@")
        if recipient and self.username and recipient != self.username:
            return

        if user_id in self.price_source_flows and not command.startswith("/"):
            if not self.allowed(user_id, chat_type):
                await self.explain_access(chat_id, user_id, chat_type)
                return
            snapshot = self.service.state.get("published_price_sources")
            if self.service.options().get("availability_hidden") or self.service.state.get("published_items") == 0:
                await self.send(chat_id, "Сейчас наличие скрыто. Источник цены можно посмотреть после публикации свежего прайса.")
                return
            if not snapshot or snapshot.get("day") != self.service.price_day():
                await self.send(chat_id, "Данные об источниках появятся после следующего успешного обновления прайса.")
                return
            query = re.split(r"\s+[—–]\s+", text, maxsplit=1)[0].casefold()
            tokens = re.findall(r"[\w]+", query)
            rows = [row for row in snapshot.get("rows", []) if tokens and all(
                token in row.get("title", "").casefold() for token in tokens)]
            if not rows:
                await self.send(chat_id, "В последнем опубликованном прайсе не нашёл. Попробуй часть названия.")
                return
            parts = [f"🔎 Последняя публикация: {moscow_time(snapshot.get('time'))}"]
            for row in rows[:8]:
                sources = row.get("sources", [])
                detail = []
                for source in sources[:5]:
                    warning = " · ошибка последней проверки" if source.get("error") else ""
                    detail.append(f"  {source['source']}{warning}\n  У поставщика: {source['title']}\n  Проверено: {moscow_time(source.get('checked'))}")
                parts.append(f"{row['title']}\nЗакупка: {row['purchase']} · в прайсе: {row['public']}\n" +
                             ("\n".join(detail) if detail else "Источник не подтверждён в сохранённых данных."))
            if len(rows) > 8:
                parts.append(f"Показано 8 из {len(rows)}. Уточни модель, память или цвет.")
            await self.send(chat_id, "\n\n".join(parts))
            return

        if user_id in self.login_flows and not command.startswith("/"):
            if not self.allowed(user_id, chat_type):
                await self.explain_access(chat_id, user_id, chat_type)
                return
            await self.handle_login_input(chat_id, user_id, text)
            return

        if user_id in self.markup_flows and not command.startswith("/"):
            if not self.allowed(user_id, chat_type):
                await self.explain_access(chat_id, user_id, chat_type)
                return
            await self.handle_markup_input(chat_id, user_id, text)
            return

        commands = {"/start", "/help", "/id", "/status", "/sync", "/stop", "/resume", "/markup", "/history",
                    "/percent", "/interval", "/order", "/rejected", "/login", "/login2", "/accounts", "/cancel"}
        if command not in commands:
            return
        if command == "/id" and chat_type == "private":
            await self.send(chat_id, f"Твой Telegram ID: {user_id}")
            return
        if not self.allowed(user_id, chat_type):
            await self.explain_access(chat_id, user_id, chat_type)
            return
        value = words[1] if len(words) > 1 else ""
        try:
            if command in {"/start", "/help"}:
                text_out = ("🛠 Управление прайсом\n\n/login 1 — подключить аккаунт 1\n/login 2 — подключить аккаунт 2\n/accounts — состояние аккаунтов\n"
                            "/markup 500 — наценка\n/percent 5 — процент\n/interval 15 — интервал в минутах\n"
                            "/order iPhone 17, Samsung, Dyson — порядок блоков\n/rejected — нераспознанные строки\n"
                            "/history 2026-12-10 Samsung S26 — цены поставщиков за день\n"
                            "/id — твой Telegram ID\n/status /sync /stop /resume")
                if not self.service.ready:
                    text_out += "\n\n⚠️ " + self.service.startup_status()
                await self.send(chat_id, text_out, self.menu())
            elif command in {"/login", "/login2"}:
                requested = "2" if command == "/login2" else (value.strip() or "1")
                if requested not in {"1", "2"}:
                    raise ValueError("Используй /login 1 или /login 2")
                await self.begin_login(chat_id, user_id, int(requested))
            elif command == "/accounts":
                await self.accounts_menu(chat_id)
            elif command == "/cancel":
                if user_id in self.price_source_flows:
                    self.price_source_flows.discard(user_id)
                    await self.send(chat_id, "Поиск источника отменён", self.menu())
                elif user_id in self.markup_flows:
                    self.markup_flows.pop(user_id, None)
                    await self.send(chat_id, "Настройка наценки отменена", self.menu())
                elif user_id in self.login_flows:
                    await self._close_login(user_id)
                    await self.send(chat_id, "Вход отменён", self.menu())
                else:
                    await self.send(chat_id, "Сейчас нет активного входа", self.menu())
            elif command == "/status":
                await self.send(chat_id, self.service.status(), self.menu())
            elif command == "/history":
                await self.show_price_history(chat_id, value)
            elif command == "/sync":
                await self.request_sync(chat_id)
            elif command == "/stop":
                await self.service.pause()
                await self.send(chat_id, "Синхронизация остановлена", self.menu())
            elif command == "/resume":
                self.service.set_option("enabled", True)
                self.service.last_attempt = 0
                await self.send(chat_id, "Синхронизация включена", self.menu())
            elif command in {"/markup", "/percent"}:
                number = decimal_value(value)
                if command == "/percent" and number <= -100:
                    raise ValueError("Процент должен быть больше -100")
                option = "markup" if command == "/markup" else "markup_percent"
                proposed = {**self.service.options(), option: str(number)}
                if command == "/markup" and "markup_base_rub" in proposed:
                    proposed["markup_base_rub"] = str(number)
                for item in self.service.cached_items(include_closed=True):
                    marked_price(item, self.service.settings, proposed)
                self.service.set_option(option, str(number))
                if command == "/markup" and "markup_base_rub" in proposed:
                    self.service.set_option("markup_base_rub", str(number))
                await self.service.refresh_format()
                await self.send(chat_id, "Наценка применена", self.menu())
            elif command == "/interval":
                minutes = int(value)
                if not 1 <= minutes <= 1440:
                    raise ValueError("Интервал: от 1 до 1440 минут")
                self.service.set_option("poll_seconds", minutes * 60)
                await self.send(chat_id, f"Интервал: {minutes} мин.", self.menu())
            elif command == "/order":
                order = [b.strip() for b in value.split(",") if b.strip()]
                self.service.set_option("block_order", order)
                await self.send(chat_id, "Порядок сохранён. Для уже опубликованных сообщений применяется при пересоздании блоков.")
            elif command == "/rejected":
                lines = []
                for source in self.service.state.get("sources", {}).values():
                    lines.extend(source.get("rejected", []))
                await self.send(chat_id, "\n".join(lines)[:3500] or "Нераспознанных строк нет")
        except (ValueError, ArithmeticError) as exc:
            await self.send(chat_id, str(exc))
        except Exception:
            log.exception("Ошибка управления")
            await self.send(chat_id, "Настройка сохранена, но обновление не завершено. Проверь /status")

    async def run(self):
        queue = asyncio.Queue()
        priority_tasks = set()

        async def worker():
            while True:
                update = await queue.get()
                try:
                    if "callback_query" in update:
                        await self.handle_callback(update["callback_query"])
                    elif "message" in update:
                        await self.handle_message(update["message"])
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Ошибка обработки команды управления")
                finally:
                    queue.task_done()

        async def priority_reply(update):
            try:
                if "callback_query" in update:
                    await self.handle_callback(update["callback_query"])
                else:
                    await self.handle_message(update["message"])
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Ошибка обработки срочной команды управления")

        worker_task = asyncio.create_task(worker(), name="control-updates")
        try:
            while not self.closed and not self.service.stop_event.is_set():
                try:
                    updates = await self.api("getUpdates", offset=self.offset, timeout=25,
                                             allowed_updates=["message", "callback_query"])
                    if updates:
                        log.info("Получено обновлений управления: %d; в очереди: %d", len(updates), queue.qsize())
                    for update in updates:
                        self.offset = max(self.offset, int(update["update_id"]) + 1)
                        message = update.get("message") or {}
                        text = str(message.get("text") or "").strip()
                        command = text.split(maxsplit=1)[0].lower().split("@", 1)[0] if text else ""
                        callback = update.get("callback_query") or {}
                        if command in {"/start", "/status"} or callback.get("data") == "status":
                            log.info("Получена команда управления: %s", command or "status")
                            task = asyncio.create_task(priority_reply(update))
                            priority_tasks.add(task)
                            task.add_done_callback(priority_tasks.discard)
                        else:
                            queue.put_nowait(update)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.error("Bot API polling error: %s: %s", type(exc).__name__, exc)
                    await asyncio.sleep(3)
        finally:
            worker_task.cancel()
            for task in list(priority_tasks):
                task.cancel()
            await asyncio.gather(worker_task, *list(priority_tasks), return_exceptions=True)

    async def close(self):
        self.closed = True
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        for user_id in list(self.login_flows):
            await self._close_login(user_id)
        if self.http is not None and not self.http.closed:
            await self.http.close()
