import asyncio
import logging
import sys
import time
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler

import gspread
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

# ================= НАЛАШТУВАННЯ =================
# УВАГА: Обов'язково вставте НОВИЙ токен після перевипуску у @BotFather!
BOT_TOKEN = "9225446157:AAG6vrkp4N7FtSr2mXm9z6A2nke3D4GfoEU"
SPREADSHEET_NAME = "Облік пального"
SPREADSHEET_URL = "https://docs.google.com/spreadsheets/d/1z4-M7roeQpbRX249lgY05uO1ojGmlRWDxjQGC1QgAxg/edit?usp=sharing"
CREDENTIALS_FILE = "credentials.json"

# Керування фото (поки False; коли знадобиться — змініть на True)
REQUIRE_PHOTO = False

# ID керівників (завжди мають доступ і бачать кнопку "📊 Звіт керівника")
ADMIN_IDS = [587497423, 1553767441]

# Контроль доступу:
# - Якщо ALLOWED_USERS порожній [], пускаємо всіх (крім BLOCKED_USERS).
# - BLOCKED_USERS має пріоритет над ALLOWED_USERS (але не блокує ADMIN_IDS).
ALLOWED_USERS = []
BLOCKED_USERS = []
# ================================================

log_file_handler = TimedRotatingFileHandler(
    "bot.log",
    when="midnight",
    interval=1,
    backupCount=30,
    encoding="utf-8",
)
log_file_handler.suffix = "%Y-%m-%d"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        log_file_handler,
    ],
)
logger = logging.getLogger("FuelBot")

# Таблиця заміни схожих літер (кирилиця -> латиниця) для пошуку за номером
HOMOGLYPHS = str.maketrans({
    "а": "a", "в": "b", "с": "c", "е": "e", "н": "h",
    "і": "i", "к": "k", "м": "m", "о": "o", "р": "p",
    "т": "t", "х": "x", "у": "y",
})


def normalize_search(text: str) -> str:
    return (
        str(text or "")
        .lower()
        .replace(" ", "")
        .replace("-", "")
        .replace("—", "")
        .replace("_", "")
        .translate(HOMOGLYPHS)
    )


def parse_num(val) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val or "").replace(" ", "").replace("\xa0", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def is_user_allowed(user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    if user_id in BLOCKED_USERS:
        return False
    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        return False
    return True


def is_active_flag(val) -> bool:
    return str(val or "").strip().lower() in ("так", "yes", "true", "1", "+", "✓")


# ================= ПІДКЛЮЧЕННЯ ДО GOOGLE SHEETS =================
try:
    logger.info(f"🔑 Читання ключів із '{CREDENTIALS_FILE}'...")
    gc = gspread.service_account(filename=CREDENTIALS_FILE)

    logger.info(f"📊 Відкриття Google Таблиці '{SPREADSHEET_NAME}'...")
    sh = gc.open_by_url(SPREADSHEET_URL)

    ws_ref = sh.worksheet("Довідник")
    ws_log = sh.worksheet("Журнал")
    ws_drv = sh.worksheet("Водії")
    logger.info("✅ Підключено до листів: Довідник, Журнал, Водії!")
except Exception as e:
    logger.exception(f"❌ КРИТИЧНА ПОМИЛКА підключення до Google Таблиць: {e}")
    sys.exit(1)

# Кеш довідника та водіїв (5 хв)
cache_ref = {"records": [], "last_update": 0}
cache_drv = {"map": {}, "last_update": 0}


def get_equipment_list(force_update: bool = False) -> list[dict]:
    now = time.time()
    if force_update or (now - cache_ref["last_update"] > 300):
        logger.info("🔄 Завантаження списку техніки з 'Довідник'...")
        all_rows = ws_ref.get_all_records()
        # Зберігаємо реальний номер рядка в Google Таблиці для швидкого оновлення по ID
        for idx, r in enumerate(all_rows, start=2):
            r["_row"] = idx
        cache_ref["records"] = all_rows
        cache_ref["last_update"] = now
        logger.info(f"✅ Завантажено {len(all_rows)} одиниць техніки.")
    return cache_ref["records"]


def get_active_equipment(eq_category: str = None, unit: str = None) -> list[dict]:
    records = [r for r in get_equipment_list() if is_active_flag(r.get("Активний", "Так"))]
    if eq_category == "Авто / Мото":
        records = [r for r in records if str(r.get("Тип", "")).strip() in ("Авто", "Мото")]
    elif eq_category:
        records = [r for r in records if str(r.get("Тип", "")).strip() == eq_category]
    if unit:
        records = [r for r in records if str(r.get("Підрозділ", "")).strip() == unit]
    return records


def get_drivers_map(force_update: bool = False) -> dict[int, str]:
    now = time.time()
    if force_update or (now - cache_drv["last_update"] > 300):
        logger.info("🔄 Завантаження списку водіїв з 'Водії'...")
        drv_map = {}
        for r in ws_drv.get_all_records():
            try:
                uid = int(str(r.get("Telegram ID", "")).strip())
                name = str(r.get("ПІБ / Позивний", "")).strip()
                if uid and name:
                    drv_map[uid] = name
            except ValueError:
                continue
        cache_drv["map"] = drv_map
        cache_drv["last_update"] = now
    return cache_drv["map"]


def register_driver(user_id: int, full_name_input: str, username: str | None):
    now_str = datetime.now().strftime("%d.%m.%Y %H:%M")
    uname = f"@{username}" if username else ""
    ws_drv.append_row([user_id, full_name_input, uname, now_str], value_input_option="USER_ENTERED")
    cache_drv["map"][user_id] = full_name_input
    logger.info(f"👤 Зареєстровано нового водія: {full_name_input} (ID: {user_id})")


# ================= РОУТЕР ТА MIDDLEWARE =================
router = Router()


class AccessAndLoggingMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: Message, data: dict):
        if isinstance(event, Message) and event.from_user:
            user = event.from_user
            username = f"@{user.username}" if user.username else "без ніку"
            content = event.text if event.text else ("[Фото]" if event.photo else "[Інше]")
            logger.info(f"📩 {user.full_name} ({username}, ID: {user.id}) -> '{content}'")

            if not is_user_allowed(user.id):
                logger.warning(f"⛔ Заблоковано доступ для ID: {user.id}")
                await event.answer(
                    f"⛔ Доступ заборонено. Ваш ID: `{user.id}`", parse_mode="Markdown"
                )
                return
        return await handler(event, data)


router.message.middleware(AccessAndLoggingMiddleware())


# ================= FSM СТАНИ =================
class RefuelState(StatesGroup):
    registering_driver = State()
    choosing_unit = State()
    searching_item = State()
    choosing_item = State()
    entering_meter = State()
    entering_liters = State()
    entering_purpose = State()
    uploading_photo = State()
    confirming = State()


# ================= КЛАВІАТУРИ =================
def main_menu_kb(user_id: int):
    keyboard = [
        [KeyboardButton(text="🚗 Авто / Мото"), KeyboardButton(text="⚡ Генератор")],
        [KeyboardButton(text="🔥 Обігрівач"), KeyboardButton(text="🔄 Оновити базу")],
    ]
    if user_id in ADMIN_IDS:
        keyboard.append([KeyboardButton(text="📊 Звіт керівника")])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)


def nav_kb(back: bool = True):
    row = []
    if back:
        row.append(KeyboardButton(text="⬅️ Назад"))
    row.append(KeyboardButton(text="❌ Скасувати"))
    return ReplyKeyboardMarkup(keyboard=[row], resize_keyboard=True)


def confirm_kb(is_vehicle: bool):
    rows = [
        [KeyboardButton(text="✅ Підтвердити та зберегти")],
        [KeyboardButton(text="✏️ Змінити літри"), KeyboardButton(text="✏️ Змінити техніку")],
    ]
    if is_vehicle:
        rows.append([
            KeyboardButton(text="✏️ Змінити пробіг"),
            KeyboardButton(text="✏️ Змінити мету"),
        ])
    rows.append([KeyboardButton(text="❌ Скасувати")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def admin_menu_kb():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📅 Звіт за сьогодні"), KeyboardButton(text="📆 Звіт за 7 днів")],
            [KeyboardButton(text="🕒 Останні 5 записів"), KeyboardButton(text="🔗 Відкрити таблицю")],
            [KeyboardButton(text="⬅️ Назад у меню")],
        ],
        resize_keyboard=True,
    )


def needs_meter_and_purpose(item_type: str) -> bool:
    return str(item_type).strip() in ("Авто", "Мото")


def build_preview_text(data: dict) -> str:
    lines = [
        "📋 **Перевірте дані перед відправкою:**\n",
        f"• Підрозділ: **{data['unit']}**",
        f"• Техніка: **{data['simple_name']}** (`{data['eq_id']}`)",
        f"• Пальне: **{data['fuel']}** | Облік: _{data['accounting']}_",
        f"• Заправлено: **{data['liters']:g} л**",
    ]
    if needs_meter_and_purpose(data["eq_type"]):
        diff = round(data["current_meter"] - data["last_meter"], 1)
        cons = round((data["liters"] / diff) * 100, 2) if diff > 0 else 0
        lines.append(f"• Пробіг: **{data['current_meter']:g} км** (пройдено {diff:g} км, ~{cons:g} л/100км)")
        lines.append(f"• Маршрут / мета: {data['purpose']}")
    if REQUIRE_PHOTO:
        lines.append(f"• Фото: {'додано' if data.get('photo_id', 'Без фото') != 'Без фото' else 'немає'}")
    lines.append("\nЯкщо все вірно — натисніть **«✅ Підтвердити та зберегти»**.")
    return "\n".join(lines)


# ================= БАЗОВІ КОМАНДИ =================
@router.message(F.text.in_(["❌ Скасувати", "⬅️ Назад у меню"]))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Головне меню. Оберіть дію:",
        reply_markup=main_menu_kb(message.from_user.id),
    )


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    drivers = get_drivers_map()
    if user_id not in drivers:
        await state.set_state(RefuelState.registering_driver)
        await message.answer(
            "Вітаю! Це ваш перший запуск.\n"
            "Будь ласка, введіть ваше **ПІБ або позивний** (так вас буде видно у звітах):",
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    await message.answer(
        f"Вітаю, **{drivers[user_id]}**! Оберіть тип техніки:",
        parse_mode="Markdown",
        reply_markup=main_menu_kb(user_id),
    )


@router.message(RefuelState.registering_driver)
async def handle_driver_registration(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if len(name) < 2:
        await message.answer("Введіть коректне ПІБ або позивний (мінімум 2 символи).")
        return
    try:
        register_driver(message.from_user.id, name, message.from_user.username)
    except Exception as e:
        logger.error(f"❌ Помилка запису водія: {e}")
        await message.answer("Не вдалося зберегти ім'я в таблицю. Спробуйте ще раз.")
        return

    await state.clear()
    await message.answer(
        f"✅ Дякую, **{name}**! Ви зареєстровані.\nОберіть тип техніки:",
        parse_mode="Markdown",
        reply_markup=main_menu_kb(message.from_user.id),
    )


@router.message(F.text == "🔄 Оновити базу")
async def update_cache(message: Message):
    get_equipment_list(force_update=True)
    get_drivers_map(force_update=True)
    await message.answer(
        "✅ Базу техніки та водіїв оновлено з Google Таблиці!",
        reply_markup=main_menu_kb(message.from_user.id),
    )


# ================= РОЗДІЛ КЕРІВНИКА =================
def build_period_report(days: int) -> str:
    now = datetime.now()
    cutoff = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)

    records = ws_log.get_all_records()
    by_fuel = {"ДП": 0.0, "Бензин": 0.0}
    by_type = {}
    by_acc = {}
    total_cnt = 0

    for r in records:
        try:
            dt = datetime.strptime(str(r.get("Дата", "")), "%d.%m.%Y %H:%M")
            if dt < cutoff:
                continue
        except Exception:
            continue

        liters = parse_num(r.get("Літри", 0))
        fuel = str(r.get("Пальне", "")).strip()
        eq_type = str(r.get("Тип", "Інше")).strip()
        acc = str(r.get("Облік", "Інше")).strip()

        by_fuel[fuel] = by_fuel.get(fuel, 0.0) + liters
        by_type[eq_type] = by_type.get(eq_type, 0.0) + liters
        by_acc[acc] = by_acc.get(acc, 0.0) + liters
        total_cnt += 1

    title = "сьогодні" if days == 1 else f"останні {days} днів"
    total_l = sum(by_fuel.values())

    lines = [
        f"📊 **Зведення витрат за {title}** ({total_cnt} запр.)\n",
        "⛽ **За пальним:**",
        f"  • ДП: **{by_fuel.get('ДП', 0):.1f} л**",
        f"  • Бензин: **{by_fuel.get('Бензин', 0):.1f} л**",
        "\n**За типом техніки:**",
    ]
    for k, v in sorted(by_type.items()):
        lines.append(f"  • {k}: {v:.1f} л")
    if by_acc:
        lines.append("\n**За обліком:**")
        for k, v in sorted(by_acc.items()):
            lines.append(f"  • {k}: {v:.1f} л")
    lines.append(f"\n──────────────────\n**РАЗОМ: {total_l:.1f} л**")
    return "\n".join(lines)


@router.message(F.text == "📊 Звіт керівника")
async def open_admin_panel(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    await state.clear()
    await message.answer("Панель керівника. Оберіть дію:", reply_markup=admin_menu_kb())


@router.message(F.text == "📅 Звіт за сьогодні")
async def report_today(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    await message.answer("⏳ Рахую дані за сьогодні...")
    await message.answer(build_period_report(1), parse_mode="Markdown", reply_markup=admin_menu_kb())


@router.message(F.text == "📆 Звіт за 7 днів")
async def report_week(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    await message.answer("⏳ Рахую дані за 7 днів...")
    await message.answer(build_period_report(7), parse_mode="Markdown", reply_markup=admin_menu_kb())


@router.message(F.text == "🕒 Останні 5 записів")
async def report_last_records(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    await message.answer("⏳ Завантажую останні записи...")
    recs = ws_log.get_all_records()[-5:]
    lines = ["🕒 **Останні 5 заправок:**\n"]
    if not recs:
        lines.append("— записів ще немає")
    for r in reversed(recs):
        liters = f"{parse_num(r.get('Літри')):g}"
        sname = r.get("Просте ім'я (на момент заправки)", "")
        lines.append(
            f"• `{r.get('Дата')}` | **{sname}** "
            f"— {liters} л ({r.get('Пальне')}) — _{r.get('Водій')}_"
        )
    await message.answer("\n".join(lines), parse_mode="Markdown", reply_markup=admin_menu_kb())


@router.message(F.text == "🔗 Відкрити таблицю")
async def send_sheet_link(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="📑 Перейти в Google Таблицю", url=SPREADSHEET_URL)]]
    )
    await message.answer("Повна база обліку доступна за посиланням:", reply_markup=kb)


# ================= ОСНОВНИЙ СЦЕНАРІЙ ВОДІЯ =================
@router.message(F.text.in_(["🚗 Авто / Мото", "⚡ Генератор", "🔥 Обігрівач"]))
async def choose_category(message: Message, state: FSMContext):
    drivers = get_drivers_map()
    if message.from_user.id not in drivers:
        await state.set_state(RefuelState.registering_driver)
        await message.answer(
            "Спочатку введіть ваше **ПІБ або позивний** для звітів:",
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    if "Авто" in message.text:
        category = "Авто / Мото"
    elif "Генератор" in message.text:
        category = "Генератор"
    else:
        category = "Обігрівач"

    items = get_active_equipment(eq_category=category)
    units = sorted({str(r.get("Підрозділ", "")).strip() for r in items if r.get("Підрозділ")})
    if not units:
        await message.answer(f"Активної техніки в категорії «{category}» не знайдено.")
        return

    await state.update_data(category=category, editing_from_confirm=False)
    buttons = [[KeyboardButton(text=u)] for u in units]
    buttons.append([KeyboardButton(text="❌ Скасувати")])
    await state.set_state(RefuelState.choosing_unit)
    await message.answer(
        "Оберіть підрозділ:",
        reply_markup=ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True),
    )


async def prompt_search_item(message: Message, state: FSMContext):
    await state.set_state(RefuelState.searching_item)
    await message.answer(
        "Введіть **частину номера, назви або простого імені** для пошуку\n"
        "(або натисніть кнопку, щоб показати весь список):",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text="Показати всі")],
                [KeyboardButton(text="⬅️ Назад"), KeyboardButton(text="❌ Скасувати")],
            ],
            resize_keyboard=True,
        ),
    )


@router.message(RefuelState.choosing_unit)
async def choose_unit(message: Message, state: FSMContext):
    unit = (message.text or "").strip()
    data = await state.get_data()
    items = get_active_equipment(eq_category=data["category"], unit=unit)
    if not items:
        await message.answer("Будь ласка, оберіть підрозділ із кнопок нижче.")
        return
    await state.update_data(unit=unit)
    await prompt_search_item(message, state)


@router.message(RefuelState.searching_item)
async def search_item(message: Message, state: FSMContext):
    query_raw = (message.text or "").strip()
    data = await state.get_data()

    if query_raw == "⬅️ Назад":
        items = get_active_equipment(eq_category=data["category"])
        units = sorted({str(r.get("Підрозділ", "")).strip() for r in items if r.get("Підрозділ")})
        buttons = [[KeyboardButton(text=u)] for u in units]
        buttons.append([KeyboardButton(text="❌ Скасувати")])
        await state.set_state(RefuelState.choosing_unit)
        await message.answer("Оберіть підрозділ:", reply_markup=ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True))
        return

    pool = get_active_equipment(eq_category=data["category"], unit=data["unit"])
    if query_raw == "Показати всі":
        matched = pool
    else:
        q = normalize_search(query_raw)
        matched = []
        for r in pool:
            haystack = " ".join([
                normalize_search(r.get("Просте ім'я", "")),
                normalize_search(r.get("Повна назва", "")),
                normalize_search(r.get("Номер / S/N", "")),
                normalize_search(r.get("ID", "")),
            ])
            if q and q in haystack:
                matched.append(r)

    if not matched:
        await message.answer("Нічого не знайдено. Спробуйте інші символи або натисніть «Показати всі».")
        return

    buttons = [[KeyboardButton(text=str(r.get("Просте ім'я", "")))] for r in matched[:40]]
    buttons.append([KeyboardButton(text="⬅️ Назад"), KeyboardButton(text="❌ Скасувати")])
    await state.set_state(RefuelState.choosing_item)
    msg = f"Знайдено: {len(matched)}. Оберіть потрібну техніку:"
    if len(matched) > 40:
        msg += "\n(Показано перші 40 — уточніть пошук для меншого списку)"
    await message.answer(msg, reply_markup=ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True))


@router.message(RefuelState.choosing_item)
async def choose_item(message: Message, state: FSMContext):
    selected = (message.text or "").strip()
    data = await state.get_data()

    if selected == "⬅️ Назад":
        await prompt_search_item(message, state)
        return

    pool = get_active_equipment(eq_category=data["category"], unit=data["unit"])
    item = next((r for r in pool if str(r.get("Просте ім'я", "")).strip() == selected), None)
    if not item:
        await message.answer("Будь ласка, оберіть варіант із кнопок нижче.")
        return

    eq_type = str(item.get("Тип", "")).strip()
    last_meter = parse_num(item.get("Останній показник", 0))
    await state.update_data(
        eq_id=str(item.get("ID", "")).strip(),
        eq_type=eq_type,
        accounting=str(item.get("Облік", "")).strip(),
        simple_name=selected,
        fuel=str(item.get("Пальне", "")).strip(),
        last_meter=last_meter,
        ref_row=item.get("_row"),
    )

    if needs_meter_and_purpose(eq_type):
        await state.set_state(RefuelState.entering_meter)
        await message.answer(
            f"Обрано: **{selected}** ({item.get('Пальне')})\n"
            f"Попередній пробіг у базі: `{last_meter:g}` км\n\n"
            f"Введіть **поточний пробіг (км)** (тільки цифри):",
            parse_mode="Markdown",
            reply_markup=nav_kb(back=True),
        )
    else:
        await state.update_data(current_meter="", purpose="")
        await state.set_state(RefuelState.entering_liters)
        await message.answer(
            f"Обрано: **{selected}** ({item.get('Пальне')})\n\n"
            f"Скільки літрів заправлено? (наприклад: `20` або `12.5`):",
            parse_mode="Markdown",
            reply_markup=nav_kb(back=True),
        )


@router.message(RefuelState.entering_meter)
async def enter_meter(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    data = await state.get_data()

    if text == "⬅️ Назад":
        if data.get("editing_from_confirm"):
            await show_confirmation(message, state)
        else:
            await prompt_search_item(message, state)
        return

    try:
        current_meter = float(text.replace(",", ".").replace(" ", ""))
    except ValueError:
        await message.answer("Помилка! Введіть число без літер (наприклад: `154320`).", parse_mode="Markdown")
        return

    if current_meter < data["last_meter"]:
        await message.answer(
            f"⚠️ Введений пробіг (`{current_meter:g}`) менший за попередній (`{data['last_meter']:g}`)!\n"
            f"Перевірте цифри та введіть правильне значення:",
            parse_mode="Markdown",
        )
        return

    await state.update_data(current_meter=current_meter)
    if data.get("editing_from_confirm"):
        await show_confirmation(message, state)
        return

    await state.set_state(RefuelState.entering_liters)
    await message.answer(
        "Скільки літрів заправлено? (наприклад: `20` або `45.5`):",
        parse_mode="Markdown",
        reply_markup=nav_kb(back=True),
    )


@router.message(RefuelState.entering_liters)
async def enter_liters(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    data = await state.get_data()

    if text == "⬅️ Назад":
        if data.get("editing_from_confirm"):
            await show_confirmation(message, state)
        elif needs_meter_and_purpose(data["eq_type"]):
            await state.set_state(RefuelState.entering_meter)
            await message.answer("Введіть **поточний пробіг (км)**:", parse_mode="Markdown", reply_markup=nav_kb(True))
        else:
            await prompt_search_item(message, state)
        return

    try:
        liters = float(text.replace(",", ".").replace(" ", ""))
        if liters <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Введіть коректну кількість літрів (число більше нуля).")
        return

    await state.update_data(liters=liters)
    if data.get("editing_from_confirm"):
        await show_confirmation(message, state)
        return

    if needs_meter_and_purpose(data["eq_type"]):
        await state.set_state(RefuelState.entering_purpose)
        await message.answer(
            "Вкажіть **маршрут та мету поїздки** (одним повідомленням):",
            parse_mode="Markdown",
            reply_markup=nav_kb(back=True),
        )
    else:
        await state.update_data(photo_id="Без фото")
        if REQUIRE_PHOTO:
            await state.set_state(RefuelState.uploading_photo)
            await message.answer("📸 Надішліть фото чека/колонки:", reply_markup=nav_kb(True))
        else:
            await show_confirmation(message, state)


@router.message(RefuelState.entering_purpose)
async def enter_purpose(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    data = await state.get_data()

    if text == "⬅️ Назад":
        if data.get("editing_from_confirm"):
            await show_confirmation(message, state)
        else:
            await state.set_state(RefuelState.entering_liters)
            await message.answer("Скільки літрів заправлено?", reply_markup=nav_kb(True))
        return

    await state.update_data(purpose=text, photo_id="Без фото")
    if data.get("editing_from_confirm"):
        await show_confirmation(message, state)
        return

    if REQUIRE_PHOTO:
        await state.set_state(RefuelState.uploading_photo)
        await message.answer("📸 Надішліть фото чека або панелі приладів:", reply_markup=nav_kb(True))
    else:
        await show_confirmation(message, state)


@router.message(RefuelState.uploading_photo, F.photo)
async def handle_photo(message: Message, state: FSMContext):
    photo_file_id = message.photo[-1].file_id
    await state.update_data(photo_id=f"Фото ID: {photo_file_id}")
    await show_confirmation(message, state)


@router.message(RefuelState.uploading_photo)
async def handle_no_photo(message: Message, state: FSMContext):
    if (message.text or "").strip() == "⬅️ Назад":
        data = await state.get_data()
        if needs_meter_and_purpose(data["eq_type"]):
            await state.set_state(RefuelState.entering_purpose)
            await message.answer("Вкажіть **маршрут та мету поїздки**:", parse_mode="Markdown", reply_markup=nav_kb(True))
        else:
            await state.set_state(RefuelState.entering_liters)
            await message.answer("Скільки літрів заправлено?", reply_markup=nav_kb(True))
        return
    await message.answer("Будь ласка, надішліть саме фотографію.")


async def show_confirmation(message: Message, state: FSMContext):
    await state.update_data(editing_from_confirm=False)
    data = await state.get_data()
    await state.set_state(RefuelState.confirming)
    await message.answer(
        build_preview_text(data),
        parse_mode="Markdown",
        reply_markup=confirm_kb(needs_meter_and_purpose(data["eq_type"])),
    )


@router.message(RefuelState.confirming)
async def handle_confirmation(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    data = await state.get_data()

    if text == "✅ Підтвердити та зберегти":
        await save_to_google_sheets(message, state)
    elif text == "✏️ Змінити літри":
        await state.update_data(editing_from_confirm=True)
        await state.set_state(RefuelState.entering_liters)
        await message.answer(
            f"Поточне значення: **{data['liters']:g} л**\nВведіть нову кількість літрів:",
            parse_mode="Markdown",
            reply_markup=nav_kb(back=True),
        )
    elif text == "✏️ Змінити пробіг" and needs_meter_and_purpose(data["eq_type"]):
        await state.update_data(editing_from_confirm=True)
        await state.set_state(RefuelState.entering_meter)
        await message.answer(
            f"Поточне значення: **{data['current_meter']:g} км**\nВведіть новий пробіг:",
            parse_mode="Markdown",
            reply_markup=nav_kb(back=True),
        )
    elif text == "✏️ Змінити мету" and needs_meter_and_purpose(data["eq_type"]):
        await state.update_data(editing_from_confirm=True)
        await state.set_state(RefuelState.entering_purpose)
        await message.answer(
            f"Поточне значення: _{data['purpose']}_\nВведіть новий маршрут і мету:",
            parse_mode="Markdown",
            reply_markup=nav_kb(back=True),
        )
    elif text == "✏️ Змінити техніку":
        await state.update_data(editing_from_confirm=False)
        await prompt_search_item(message, state)
    else:
        await message.answer("Скористайтеся кнопками нижче для підтвердження або редагування.")


async def save_to_google_sheets(message: Message, state: FSMContext):
    await message.answer("⏳ Зберігаю дані в таблицю...", reply_markup=ReplyKeyboardRemove())
    data = await state.get_data()

    now_str = datetime.now().strftime("%d.%m.%Y %H:%M")
    user_id = message.from_user.id
    drivers = get_drivers_map()
    driver_name = drivers.get(user_id, message.from_user.full_name)

    liters = data["liters"]
    if needs_meter_and_purpose(data["eq_type"]):
        current_meter = data["current_meter"]
        diff = round(current_meter - data["last_meter"], 1)
        cons = round((liters / diff) * 100, 2) if diff > 0 else 0
        purpose = data["purpose"]
        stat_text = f"Пробіг: **{current_meter:g} км** (пройдено {diff:g} км, ~{cons:g} л/100км)"
    else:
        current_meter = ""
        diff = ""
        cons = ""
        purpose = ""
        stat_text = ""

    row = [
        now_str,
        user_id,
        driver_name,
        data["unit"],
        data["eq_id"],
        data["eq_type"],
        data["accounting"],
        data["simple_name"],  # Зліпок простого імені на момент заправки
        data["fuel"],
        liters,
        current_meter,
        diff,
        cons,
        purpose,
        data.get("photo_id", "Без фото"),
    ]

    try:
        ws_log.append_row(row, value_input_option="USER_ENTERED")
        logger.info(f"✅ Збережено запис: {data['eq_id']} ({data['simple_name']}), {liters} л")
    except Exception as e:
        logger.error(f"❌ ПОМИЛКА запису в 'Журнал': {e}")
        await message.answer("⚠️ Помилка запису в таблицю. Спробуйте ще раз або зверніться до адміністратора.")
        await state.clear()
        return

    # Оновлення останнього пробігу в Довіднику строго за ID (або за збереженим рядком)
    if needs_meter_and_purpose(data["eq_type"]):
        try:
            ref_row = data.get("ref_row")
            if ref_row:
                cell_id = ws_ref.cell(ref_row, 1).value
                if str(cell_id).strip() != data["eq_id"]:
                    found = ws_ref.find(data["eq_id"], in_column=1)
                    ref_row = found.row if found else None
            else:
                found = ws_ref.find(data["eq_id"], in_column=1)
                ref_row = found.row if found else None

            if ref_row:
                # Колонка I = 9 ("Останній показник")
                ws_ref.update_cell(ref_row, 9, data["current_meter"])
                get_equipment_list(force_update=True)
                logger.info(f"🔄 Оновлено пробіг для {data['eq_id']} -> {data['current_meter']}")
        except Exception as e:
            logger.error(f"⚠️ Не вдалося оновити пробіг для {data['eq_id']}: {e}")

    await state.clear()
    summary = (
        f"✅ **Запис успішно додано!**\n\n"
        f"Техніка: **{data['simple_name']}**\n"
        f"Заправлено: **{liters:g} л** ({data['fuel']})"
    )
    if stat_text:
        summary += f"\n{stat_text}"
    await message.answer(summary, parse_mode="Markdown", reply_markup=main_menu_kb(user_id))


async def main():
    logger.info("🤖 Запуск FuelBot v2...")
    bot = Bot(token=BOT_TOKEN)
    me = await bot.get_me()
    logger.info(f"🟢 Бот запущено: {me.full_name} (@{me.username})")

    get_equipment_list(force_update=True)
    get_drivers_map(force_update=True)

    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("🛑 Роботу бота зупинено.")
