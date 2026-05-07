#!/usr/bin/env python3
"""
1С Telegram Bot - все в одном файле
"""

import asyncio
import base64
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Set

import aiohttp
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from yarl import URL
from urllib.parse import urlencode
from dotenv import load_dotenv

# ==================== CONFIG ====================
class Config:
    def __init__(self):
        # Загружаем .env из текущей папки
        load_dotenv(Path(__file__).parent / ".env")
        
        # Telegram Bot Token
        self.telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "8704702016:AAGSD5XGG3IVmPt2M8f9WptDBYny9NLLm2A")
        
        # 1C Configuration
        self.onec_base_url = os.getenv("ONEC_BASE_URL", "")
        self.onec_username = os.getenv("ONEC_USERNAME", "")
        self.onec_password = os.getenv("ONEC_PASSWORD", "")
        self.onec_stocks_url = os.getenv("ONEC_STOCKS_URL", "")
        self.onec_stocks_path = os.getenv("ONEC_STOCKS_PATH", "/stocks")
        self.onec_stocks_format = os.getenv("ONEC_STOCKS_FORMAT", "odata")
        self.onec_key_field = os.getenv("ONEC_KEY_FIELD", "Key")
        self.onec_qty_field = os.getenv("ONEC_QTY_FIELD", "Qty")
        self.onec_key_mode = os.getenv("ONEC_KEY_MODE", "price_key")
        self.onec_warehouse_field = os.getenv("ONEC_WAREHOUSE_FIELD", "Warehouse")
        self.onec_warehouse_include = os.getenv("ONEC_WAREHOUSE_INCLUDE", "")
        self.onec_warehouse_exclude = os.getenv("ONEC_WAREHOUSE_EXCLUDE", "брак")
        self.onec_verify_ssl = os.getenv("ONEC_VERIFY_SSL", "true").lower() == "true"
        self.onec_timeout_sec = int(os.getenv("ONEC_TIMEOUT_SEC", "30"))
        self.onec_odata_select = os.getenv("ONEC_ODATA_SELECT", "")
        self.onec_odata_filter = os.getenv("ONEC_ODATA_FILTER", "")
        self.onec_odata_top = int(os.getenv("ONEC_ODATA_TOP", "0"))
        self.onec_item_catalog = os.getenv("ONEC_ITEM_CATALOG", "Catalog_Номенклатура")
        self.onec_item_desc_field = os.getenv("ONEC_ITEM_DESC_FIELD", "Description")
        self.onec_warehouse_catalog = os.getenv("ONEC_WAREHOUSE_CATALOG", "Catalog_СтруктурныеЕдиницы")
        self.onec_warehouse_desc_field = os.getenv("ONEC_WAREHOUSE_DESC_FIELD", "Description")
        
        # Update interval in seconds
        self.update_interval = int(os.getenv("UPDATE_INTERVAL", "60"))
        
        # Logging
        self.log_level = os.getenv("LOG_LEVEL", "INFO")

# ==================== PRICE PARSER ====================
PRICE_LINE_RE = re.compile(r"^\s*(?P<name>.+?)\s*[—-]\s*(?P<price>\d[\d\s.,]*)\s*(?:\(.+\))?\s*$")

def normalize_spaces(s: str) -> str:
    return re.sub(r"\s{2,}", " ", s).strip()

def strip_flags(s: str) -> str:
    return normalize_spaces(re.sub(r"[\U0001F1E6-\U0001F1FF]{2}", "", s))

def norm_token(s: str) -> str:
    s = s.lower()
    s = s.replace("ё", "е")
    s = re.sub(r"[(){}\[\],]", " ", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s

def make_key(title: str) -> str:
    t = strip_flags(title)
    t = t.replace("e-sim", "esim").replace("e sim", "esim").replace("eSim", "esim")
    
    t = re.sub(r'(?<!\w)(?:1[\s\-]?)?sim\s*[/+]\s*e[\s\-]?sim(?!\w)', 'sim', t, flags=re.IGNORECASE)
    t = re.sub(r'(?<!\w)e[\s\-]?sim\s*[/+]\s*(?:1[\s\-]?)?sim(?!\w)', 'sim', t, flags=re.IGNORECASE)
    t = re.sub(r'(?<!\w)сим\s*[/+]\s*е[\s\-]?сим(?!\w)', 'sim', t, flags=re.IGNORECASE)
    t = re.sub(r'(?<!\w)е[\s\-]?сим\s*[/+]\s*сим(?!\w)', 'sim', t, flags=re.IGNORECASE)
    
    t = t.replace("—", "-")
    t = norm_token(t)
    return t

def make_keys(title: str) -> list[str]:
    exact = make_key(title)
    _SIM_PAREN_RE = re.compile(r"\(\s*(?:1\s*sim|2\s*sim|e\s*[- ]?\s*sim|esim|dual\s*sim)\s*\)", re.IGNORECASE)
    _SIM_WORD_RE = re.compile(r"\b(?:1\s*sim|2\s*sim|e\s*[- ]?\s*sim|esim|dual\s*sim|sim)\b", re.IGNORECASE)
    
    t = _SIM_PAREN_RE.sub(" ", title)
    t = _SIM_WORD_RE.sub(" ", t)
    t = normalize_spaces(t)
    nosim = make_key(t)
    if nosim and nosim != exact:
        return [exact, nosim]
    return [exact]

# ==================== 1C CLIENT ====================
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

def _looks_like_uuid(s: str) -> bool:
    return bool(s and _UUID_RE.match(s))

def _get_by_path(obj: Any, path: str) -> Any:
    cur: Any = obj
    for part in (path or "").split("."):
        part = part.strip()
        if not part:
            continue
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur

def _as_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (str, int, float, bool)):
        return str(v)
    if isinstance(v, dict):
        for k in ("Description", "Наименование", "Name", "name", "description"):
            if k in v and isinstance(v[k], (str, int, float)):
                return str(v[k])
    return str(v)

@dataclass(frozen=True)
class OneCClient:
    base_url: str
    username: str = ""
    password: str = ""
    stocks_url: str = ""
    stocks_path: str = "/stocks"
    stocks_format: str = "odata"
    key_field: str = "Key"
    qty_field: str = "Qty"
    key_mode: str = "price_key"
    warehouse_field: str = "Warehouse"
    warehouse_include: str = ""
    warehouse_exclude: str = "брак"
    verify_ssl: bool = True
    timeout_sec: int = 30
    odata_select: str = ""
    odata_filter: str = ""
    odata_top: int = 0
    item_catalog: str = "Catalog_Номенклатура"
    item_desc_field: str = "Description"
    _title_cache_max: int = 50000
    warehouse_catalog: str = "Catalog_СтруктурныеЕдиницы"
    warehouse_desc_field: str = "Description"
    _warehouse_cache_max: int = 20000

    @staticmethod
    def _odata_rows_and_next(data: Any) -> tuple[list[dict[str, Any]], str | None]:
        if not isinstance(data, dict):
            return [], None
        rows = list((data.get("value") or []))
        next_link = data.get("@odata.nextLink") or data.get("odata.nextLink") or data.get("__next")
        if next_link is not None:
            next_link = str(next_link).strip() or None
        return rows, next_link

    def _auth_header(self) -> dict[str, str]:
        if not self.username:
            return {}
        token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {token}"}

    async def _resolve_title_by_guid(self, session: aiohttp.ClientSession, guid: str) -> str:
        if not guid:
            return ""
        catalog = (self.item_catalog or "").strip()
        if not catalog:
            return ""
        base = (self.base_url or "").rstrip("/")
        url = f"{base}/{catalog}(guid'{guid}')"
        params = {"$select": (self.item_desc_field or "Description").strip()}
        url = url + "?" + urlencode(params)
        async with session.get(url) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"1c_http_{resp.status}: {body[:300]}")
            data = await resp.json()
        return _as_text(data.get(self.item_desc_field) if isinstance(data, dict) else "")

    async def _resolve_warehouse_by_guid(self, session: aiohttp.ClientSession, guid: str) -> str:
        if not guid:
            return ""
        catalog = (self.warehouse_catalog or "").strip()
        if not catalog:
            return ""
        base = (self.base_url or "").rstrip("/")
        url = f"{base}/{catalog}(guid'{guid}')"
        params = {"$select": (self.warehouse_desc_field or "Description").strip()}
        url = url + "?" + urlencode(params)
        async with session.get(url) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"1c_http_{resp.status}: {body[:300]}")
            data = await resp.json()
        return _as_text(data.get(self.warehouse_desc_field) if isinstance(data, dict) else "")

    async def fetch_stocks(self, *, with_alert_snapshot: bool = False) -> dict[str, int] | tuple[dict[str, int], dict[str, int]]:
        url = (self.stocks_url or "").strip()
        if not url:
            url = self.base_url.rstrip("/") + "/" + self.stocks_path.lstrip("/")
        headers = {"Accept": "application/json", **self._auth_header()}
        timeout = aiohttp.ClientTimeout(total=int(self.timeout_sec or 30))
        connector = aiohttp.TCPConnector(ssl=False) if not self.verify_ssl else None
        
        title_cache: dict[str, str] = getattr(self, "_title_cache", None) or {}
        object.__setattr__(self, "_title_cache", title_cache)
        wh_cache: dict[str, str] = getattr(self, "_warehouse_cache", None) or {}
        object.__setattr__(self, "_warehouse_cache", wh_cache)

        async with aiohttp.ClientSession(headers=headers, timeout=timeout, connector=connector) as session:
            data: Any
            if (self.stocks_format or "odata").lower().strip() == "odata":
                params: dict[str, str] = {}
                if (self.odata_select or "").strip():
                    params["$select"] = (self.odata_select or "").strip()
                if (self.odata_filter or "").strip():
                    params["$filter"] = (self.odata_filter or "").strip()
                if int(self.odata_top or 0) > 0:
                    params["$top"] = str(int(self.odata_top))

                next_url: str | None = str(URL(url).with_query(params)) if params else url
                all_rows: list[dict[str, Any]] = []
                for _ in range(200):
                    if not next_url:
                        break
                    async with session.get(next_url) as resp:
                        body = await resp.text()
                        if resp.status != 200:
                            raise RuntimeError(f"1c_http_{resp.status}: {body[:500]}")
                        data = await resp.json()
                    rows_page, next_link = self._odata_rows_and_next(data)
                    all_rows.extend([r for r in rows_page if isinstance(r, dict)])
                    if next_link:
                        next_url = str(URL(url).join(URL(next_link)))
                    else:
                        next_url = None
                data = {"value": all_rows}
            else:
                async with session.get(url) as resp:
                    body = await resp.text()
                    if resp.status != 200:
                        raise RuntimeError(f"1c_http_{resp.status}: {body[:500]}")
                    data = await resp.json()

            rows: list[dict[str, Any]]
            fmt = (self.stocks_format or "odata").lower().strip()
            if fmt == "odata":
                rows = list((data.get("value") or []))
            elif fmt == "json_list":
                if not isinstance(data, list):
                    raise RuntimeError("1c_format_json_list_expected_array")
                rows = data
            elif fmt == "json_obj":
                rows = list((data.get("items") or []))
            else:
                raise RuntimeError(f"1c_unknown_format: {fmt}")

            out: dict[str, int] = {}
            alert_out: dict[str, int] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_key = _get_by_path(row, self.key_field) if "." in self.key_field else row.get(self.key_field)
                raw_qty = _get_by_path(row, self.qty_field) if "." in self.qty_field else row.get(self.qty_field)
                try:
                    qty = int(raw_qty or 0)
                except Exception:
                    qty = 0

                if raw_key is None:
                    continue

                wh_val = None
                if self.warehouse_field:
                    wh_val = _get_by_path(row, self.warehouse_field) if "." in self.warehouse_field else row.get(self.warehouse_field)
                
                wh_text_raw = _as_text(wh_val).strip()
                if (self.warehouse_field.endswith("_Key") or _looks_like_uuid(wh_text_raw)) and wh_text_raw:
                    wh_title = wh_cache.get(wh_text_raw)
                    if wh_title is None:
                        try:
                            wh_title = await self._resolve_warehouse_by_guid(session, wh_text_raw)
                        except Exception:
                            wh_title = ""
                        if len(wh_cache) < int(self._warehouse_cache_max or 20000):
                            wh_cache[wh_text_raw] = wh_title
                    wh_text = (wh_title or "").strip().lower()
                else:
                    wh_text = _as_text(wh_val).strip().lower()
                
                inc = (self.warehouse_include or "").strip().lower()
                exc = (self.warehouse_exclude or "").strip().lower()
                if inc and inc not in wh_text:
                    continue
                if exc and exc in wh_text:
                    continue

                label_1c = ""
                if (self.key_mode or "price_key").lower() == "title":
                    raw_key_text = _as_text(raw_key).strip()
                    if self.key_field.endswith("_Key") and raw_key_text and len(raw_key_text) >= 32:
                        title = title_cache.get(raw_key_text)
                        if title is None:
                            try:
                                title = await self._resolve_title_by_guid(session, raw_key_text)
                            except Exception:
                                title = ""
                            if len(title_cache) < int(self._title_cache_max or 50000):
                                title_cache[raw_key_text] = title
                        label_1c = (title or "").strip()
                        keys = make_keys(title) if title else []
                    else:
                        label_1c = _as_text(raw_key).strip()
                        keys = make_keys(label_1c)
                else:
                    label_1c = _as_text(raw_key).strip()
                    keys = [label_1c]

                if not keys:
                    continue
                if label_1c:
                    alert_out[label_1c] = int(alert_out.get(label_1c, 0) or 0) + int(qty or 0)
                
                for key in keys:
                    if not key:
                        continue
                    out[key] = int(out.get(key, 0) or 0) + int(qty or 0)

            if with_alert_snapshot:
                return out, alert_out
            return out

# ==================== BOT ====================
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

class OneCTelegramBot:
    def __init__(self):
        self.config = Config()
        self.onec_client = OneCClient(
            base_url=self.config.onec_base_url,
            username=self.config.onec_username,
            password=self.config.onec_password,
            stocks_url=self.config.onec_stocks_url,
            stocks_path=self.config.onec_stocks_path,
            stocks_format=self.config.onec_stocks_format,
            key_field=self.config.onec_key_field,
            qty_field=self.config.onec_qty_field,
            key_mode=self.config.onec_key_mode,
            warehouse_field=self.config.onec_warehouse_field,
            warehouse_include=self.config.onec_warehouse_include,
            warehouse_exclude=self.config.onec_warehouse_exclude,
            verify_ssl=self.config.onec_verify_ssl,
            timeout_sec=self.config.onec_timeout_sec,
            odata_select=self.config.onec_odata_select,
            odata_filter=self.config.onec_odata_filter,
            odata_top=self.config.onec_odata_top,
            item_catalog=self.config.onec_item_catalog,
            item_desc_field=self.config.onec_item_desc_field,
            warehouse_catalog=self.config.onec_warehouse_catalog,
            warehouse_desc_field=self.config.onec_warehouse_desc_field,
        )
        self.active_users: Set[int] = set()
        self.previous_stocks: Dict[str, int] = {}

    async def start_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Команда /start"""
        user_id = update.effective_user.id
        self.active_users.add(user_id)
        
        await update.message.reply_text(
            "🤖 1С Бот готов к работе!\n\n"
            "Доступные команды:\n"
            "/stocks - Показать все остатки\n"
            "/status - Проверить подключение к 1С\n"
            "/check - Проверить изменения\n"
            "/help - Справка\n\n"
            "Бот отслеживает изменения остатков и уведомляет пользователей."
        )
        print(f"✅ Пользователь {update.effective_user.username} запустил бота")

    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Команда /help"""
        user_id = update.effective_user.id
        self.active_users.add(user_id)
        
        await update.message.reply_text(
            "📋 Справка по командам:\n\n"
            "/stocks - Показать все позиции и их количество\n"
            "/status - Проверить статус подключения к 1С\n"
            "/check - Проверить изменения с последнего раза\n"
            "/start - Начать работу с ботом\n"
            "/help - Показать эту справку\n\n"
            "Бот автоматически отслеживает активных пользователей "
            "и отправляет уведомления об изменениях остатков."
        )

    async def status_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Команда /status"""
        try:
            stocks = await self.onec_client.fetch_stocks()
            status = "✅ Подключено к 1С" if stocks else "⚠️ Подключено, но данных нет"
            
            await update.message.reply_text(
                f"🔍 Статус бота:\n\n"
                f"{status}\n"
                f"📊 Количество позиций: {len(stocks)}\n"
                f"🔄 Интервал обновления: {self.config.update_interval} сек\n"
                f"🕐 Последнее обновление: {datetime.now().strftime('%H:%M:%S')}\n"
                f"👥 Активных пользователей: {len(self.active_users)}"
            )
        except Exception as e:
            logger.error(f"Error in status command: {e}")
            await update.message.reply_text(f"❌ Ошибка подключения к 1С:\n{str(e)[:200]}")

    async def stocks_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Команда /stocks"""
        user_id = update.effective_user.id
        self.active_users.add(user_id)
        
        try:
            await update.message.reply_text("🔄 Получаю данные из 1С...")
            
            stocks = await self.onec_client.fetch_stocks()
            
            if not stocks:
                await update.message.reply_text("📭 Остатки не найдены")
                return

            sorted_items = sorted(stocks.items(), key=lambda x: x[0])
            
            # Отправляем все позиции, разбивая на сообщения по 4096 символов
            current_message = [f"📊 Остатки на {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}", f"Всего позиций: {len(stocks)}", ""]
            max_length = 4000  # Telegram лимит ~4096 символов
            
            for item, qty in sorted_items:
                line = f"• {item}: {qty} шт." if qty > 0 else f"• {item}: ❌ нет в наличии"
                
                # Проверяем не превысит ли текущее сообщение лимит
                test_message = current_message + [line]
                test_length = len('\n'.join(test_message))
                
                if test_length > max_length:
                    # Отправляем текущее сообщение и начинаем новое
                    await update.message.reply_text('\n'.join(current_message))
                    current_message = [f"📊 Остатки (продолжение):", ""]
                    current_message.append(line)
                else:
                    current_message.append(line)
            
            # Отправляем последнее сообщение
            if current_message:
                await update.message.reply_text('\n'.join(current_message))
            
            print(f"📊 Отправлены остатки: {len(stocks)} позиций пользователю {update.effective_user.username}")

        except Exception as e:
            logger.error(f"Error in stocks command: {e}")
            await update.message.reply_text(f"❌ Ошибка при получении остатков:\n{str(e)[:200]}")

    async def check_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Команда /check - проверка изменений"""
        user_id = update.effective_user.id
        self.active_users.add(user_id)
        
        try:
            await update.message.reply_text("🔄 Проверяю изменения...")
            
            current_stocks = await self.onec_client.fetch_stocks(with_alert_snapshot=True)
            
            if isinstance(current_stocks, tuple):
                stocks, alert_snapshot = current_stocks
            else:
                stocks = current_stocks
                alert_snapshot = current_stocks

            if not self.previous_stocks:
                self.previous_stocks.update({k: int(v or 0) for k, v in alert_snapshot.items()})
                await update.message.reply_text(
                    f"📊 Загружено {len(alert_snapshot)} позиций. "
                    "Теперь изменения будут отслеживаться."
                )
                return

            changes = []
            all_keys = set(self.previous_stocks.keys()) | set(alert_snapshot.keys())
            
            for key in all_keys:
                old_qty = int(self.previous_stocks.get(key, 0) or 0)
                new_qty = int(alert_snapshot.get(key, 0) or 0)
                
                if old_qty != new_qty:
                    changes.append((key, old_qty, new_qty))

            if changes:
                message_lines = [
                    f"🔄 Изменения остатков ({datetime.now().strftime('%H:%M:%S')}):",
                    ""
                ]
                
                for item, old_qty, new_qty in changes[:15]:
                    if old_qty == 0 and new_qty > 0:
                        message_lines.append(f"➕ {item}: {old_qty} → {new_qty} шт.")
                    elif new_qty == 0 and old_qty > 0:
                        message_lines.append(f"❌ {item}: {old_qty} → {new_qty} шт. (закончилось - удалите)")
                    else:
                        change = new_qty - old_qty
                        emoji = "📈" if change > 0 else "📉"
                        message_lines.append(f"{emoji} {item}: {old_qty} → {new_qty} шт. ({change:+d})")

                if len(changes) > 15:
                    message_lines.append(f"... и еще {len(changes) - 15} изменений")

                await update.message.reply_text('\n'.join(message_lines))
            else:
                await update.message.reply_text("✅ Изменений не найдено")

            self.previous_stocks.clear()
            self.previous_stocks.update({k: int(v or 0) for k, v in alert_snapshot.items()})
            
            if changes:
                logger.info(f"Stock changes detected: {len(changes)} items changed")

        except Exception as e:
            logger.error(f"Error in check command: {e}")
            await update.message.reply_text(f"❌ Ошибка при проверке изменений:\n{str(e)[:200]}")

    async def stock_monitor(self):
        """Фоновая задача для автоматической проверки остатков каждую минуту"""
        print(f"🔄 Мониторинг остатков запущен (интервал: {self.config.update_interval} сек)")
        
        while True:
            try:
                await asyncio.sleep(self.config.update_interval)
                
                if not self.active_users:
                    continue  # Не проверяем если нет активных пользователей
                
                print(f"🔍 Проверяю изменения остатков... ({datetime.now().strftime('%H:%M:%S')})")
                
                current_stocks = await self.onec_client.fetch_stocks(with_alert_snapshot=True)
                
                if isinstance(current_stocks, tuple):
                    stocks, alert_snapshot = current_stocks
                else:
                    stocks = current_stocks
                    alert_snapshot = current_stocks

                if not self.previous_stocks:
                    self.previous_stocks.update({k: int(v or 0) for k, v in alert_snapshot.items()})
                    print(f"📊 Загружено {len(alert_snapshot)} позиций для мониторинга")
                    continue

                # Ищем изменения
                changes = []
                all_keys = set(self.previous_stocks.keys()) | set(alert_snapshot.keys())
                
                for key in all_keys:
                    old_qty = int(self.previous_stocks.get(key, 0) or 0)
                    new_qty = int(alert_snapshot.get(key, 0) or 0)
                    
                    if old_qty != new_qty:
                        changes.append((key, old_qty, new_qty))

                # Отправляем уведомления всем активным пользователям только если есть изменения
                if changes:
                    message_lines = [
                        f"🔄 Изменения остатков ({datetime.now().strftime('%H:%M:%S')}):",
                        ""
                    ]
                    
                    for item, old_qty, new_qty in changes[:15]:
                        if old_qty == 0 and new_qty > 0:
                            message_lines.append(f"➕ {item}: {old_qty} → {new_qty} шт.")
                        elif new_qty == 0 and old_qty > 0:
                            message_lines.append(f"❌ {item}: {old_qty} → {new_qty} шт. (закончилось - удалите)")
                        else:
                            change = new_qty - old_qty
                            emoji = "📈" if change > 0 else "📉"
                            message_lines.append(f"{emoji} {item}: {old_qty} → {new_qty} шт. ({change:+d})")

                    if len(changes) > 15:
                        message_lines.append(f"... и еще {len(changes) - 15} изменений")

                    message = '\n'.join(message_lines)
                    await self.send_to_all_users(message)
                    print(f"📢 Отправлены уведомления об изменениях: {len(changes)} позиций")
                else:
                    print("✅ Проверка остатков: изменений нет")

                # Обновляем предыдущие значения
                self.previous_stocks.clear()
                self.previous_stocks.update({k: int(v or 0) for k, v in alert_snapshot.items()})
                
            except Exception as e:
                logger.error(f"Error in stock monitor: {e}")
                print(f"❌ Ошибка мониторинга: {e}")
                await asyncio.sleep(60)  # В случае ошибки ждем минуту

    async def send_to_all_users(self, text: str):
        """Отправить сообщение всем активным пользователям"""
        if not self.active_users:
            return
            
        # Создаем временное приложение для отправки сообщений
        application = Application.builder().token(self.config.telegram_bot_token).build()
        bot = application.bot
        
        for user_id in list(self.active_users):
            try:
                await bot.send_message(chat_id=user_id, text=text)
            except Exception as e:
                logger.error(f"Failed to send message to user {user_id}: {e}")
                self.active_users.discard(user_id)

    async def run_async(self):
        """Асинхронный запуск бота"""
        if not self.config.onec_base_url:
            print("❌ Ошибка: ONEC_BASE_URL не установлен!")
            print("Пожалуйста, настройте .env файл с параметрами 1С")
            return

        print("🤖 Запускаем 1С Telegram Bot...")
        print(f"📊 1C URL: {self.config.onec_base_url}")
        print(f"🤖 Бот: Firma Bot Updates")
        print(f"🔄 Интервал: {self.config.update_interval} сек")
        print("👥 Команды: /start, /stocks, /status, /check, /help")
        print("🔗 Бот готов к работе!")

        # Создаем приложение
        application = Application.builder().token(self.config.telegram_bot_token).build()

        # Добавляем обработчики команд
        application.add_handler(CommandHandler("start", self.start_command))
        application.add_handler(CommandHandler("help", self.help_command))
        application.add_handler(CommandHandler("status", self.status_command))
        application.add_handler(CommandHandler("stocks", self.stocks_command))
        application.add_handler(CommandHandler("check", self.check_command))

        try:
            print("✅ Бот успешно запущен!")
            await application.initialize()
            await application.start()
            await application.updater.start_polling()
            
            # Запускаем фоновую задачу мониторинга
            monitor_task = asyncio.create_task(self.stock_monitor())
            
            # Держим бот работающим
            while True:
                await asyncio.sleep(1)
                
        except KeyboardInterrupt:
            print("\n👋 Бот остановлен")
        except Exception as e:
            print(f"❌ Ошибка работы бота: {e}")
        finally:
            await application.stop()
            await application.shutdown()

    def run(self):
        """Запуск бота"""
        try:
            asyncio.run(self.run_async())
        except KeyboardInterrupt:
            print("\n👋 Бот остановлен")

if __name__ == "__main__":
    import asyncio
    import sys
    
    # Устанавливаем правильную политику event loop для Windows
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    
    bot = OneCTelegramBot()
    bot.run()
