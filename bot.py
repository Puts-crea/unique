import asyncio
import html
import json
import os
import random
import re
import time
import tempfile
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import quote

import aiohttp

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    FSInputFile,
    User,
)

from PIL import Image, ImageOps


# =========================================================
# НАЛАШТУВАННЯ
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")

TELEGRAM_API_URL = os.getenv(
    "TELEGRAM_API_URL",
    "https://api.telegram.org",
).rstrip("/")

FILE_SERVER_URL = os.getenv(
    "FILE_SERVER_URL",
    "http://telegram-bot-api.railway.internal:8090",
).rstrip("/")

MAX_FILE_MB = 100
TMP_DIR = tempfile.gettempdir()


# =========================================================
# ALLOWED USERS / ADMINS
# =========================================================

def load_id_set(env_name: str) -> set[int]:
    raw = os.getenv(env_name, "").strip()

    if not raw:
        return set()

    result = set()

    # Розділювачі: новий рядок, кома або крапка з комою.
    for item in raw.replace(";", "\n").replace(",", "\n").splitlines():
        item = item.strip()

        if not item:
            continue

        # Формат: "ID" або "ID:нік" (наприклад 123456789:@vasya).
        id_part = item.split(":", 1)[0].strip()

        try:
            result.add(int(id_part))
        except ValueError:
            print(f"WARNING: invalid {env_name} value: {item}")

    return result


ALLOWED_USERS = load_id_set("ALLOWED_USERS")
ADMIN_USERS = load_id_set("ADMIN_USERS")


def is_allowed(user_id: int) -> bool:
    # Порожній ALLOWED_USERS = доступ відкритий усім.
    if not ALLOWED_USERS:
        return True

    return user_id in ALLOWED_USERS


def load_slot_skins() -> list[str]:
    """Зчитує актуальний каталог зі SLOT_SKINS при кожному відкритті."""
    raw = os.getenv("SLOT_SKINS", "").strip()

    if not raw:
        return []

    # Основний формат — JSON-масив. Також підтримуємо
    # назви через кому або з нового рядка.
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, list):
        values = parsed
    else:
        values = raw.replace(";", "\n").replace(",", "\n").splitlines()

    result = []
    seen = set()

    for value in values:
        if not isinstance(value, str):
            continue

        name = value.strip()
        if name and name not in seen:
            result.append(name)
            seen.add(name)

    return result


REPORT_BUTTON_TEXT = "📤 Крео, що конвертить"


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    """Постійне меню з кнопками каталогу та інформації."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎰 Скіни слотів")],
            [KeyboardButton(text=REPORT_BUTTON_TEXT)],
            [KeyboardButton(text="ℹ️ Інформація")],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


# =========================================================
# TELEGRAM
# =========================================================

if TELEGRAM_API_URL != "https://api.telegram.org":

    telegram_api = TelegramAPIServer.from_base(
        TELEGRAM_API_URL
    )

    session = AiohttpSession(
        api=telegram_api,
        timeout=600,
    )

    bot = Bot(
        token=BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML
        ),
    )

else:

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML
        ),
    )


dp = Dispatcher()


# =========================================================
# ЧЕРГИ
# =========================================================

# Для кожного користувача своя черга.
# Один користувач може накидати скільки завгодно файлів.
# Вони будуть оброблятися строго по черзі.
user_queues: dict[int, deque] = {}

# Окремі пачки ВІДЕО.
# Налаштування вибираються один раз і застосовуються до всієї пачки.
video_batches: dict[int, dict] = {}

# Користувачі, в яких зараз реально працює FFmpeg/Pillow.
processing_users: set[int] = set()


def get_video_batch(user_id: int, chat_id: int | None = None) -> dict:
    batch = video_batches.get(user_id)

    if batch is None:
        batch = {
            "files": [],
            "mode": None,
            "extend_seconds": None,
            "state": "choosing_mode",
            "settings_message_sent": False,
            "settings_message_id": None,
            "chat_id": chat_id,
            "total_received": 0,
            "processed": 0,
            "failed": 0,
        }
        video_batches[user_id] = batch

    if chat_id is not None:
        batch["chat_id"] = chat_id

    return batch


def get_user_queue(user_id: int) -> deque:
    if user_id not in user_queues:
        user_queues[user_id] = deque()

    return user_queues[user_id]


def queue_position(user_id: int, item_id: str) -> int | None:
    queue = get_user_queue(user_id)

    for index, item in enumerate(queue, start=1):
        if item["id"] == item_id:
            return index

    return None


def queue_count(user_id: int) -> int:
    return len(get_user_queue(user_id))


# =========================================================
# ДОПОМІЖНІ ФУНКЦІЇ
# =========================================================

def remove_file(path: str | None):
    if not path:
        return

    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def get_extension(
    filename: str | None,
    default: str,
) -> str:

    if not filename:
        return default

    suffix = (
        Path(filename)
        .suffix
        .lower()
        .replace(".", "")
    )

    return suffix or default


async def access_denied(message: Message):
    await message.answer(
        "⛔ <b>Доступ до бота обмежений.</b>\n\n"
        "Надішли адміністратору свій Telegram ID:\n"
        f"<code>{message.from_user.id}</code>"
    )


# =========================================================
# DOWNLOAD ЧЕРЕЗ LOCAL TELEGRAM BOT API
# =========================================================

async def download_telegram_file(
    file_obj,
    destination: str,
):

    telegram_file = await bot.get_file(
        file_obj.file_id
    )

    file_path = telegram_file.file_path

    if not file_path:
        raise RuntimeError(
            "Telegram не повернув file_path."
        )

    print(f"Telegram file_path: {file_path}")

    if os.path.isabs(file_path):

        root = "/var/lib/telegram-bot-api/"

        if not file_path.startswith(root):
            raise RuntimeError(
                "Отримано невідомий абсолютний шлях: "
                f"{file_path}"
            )

        relative_path = file_path[len(root):]

        safe_path = quote(
            relative_path,
            safe="/",
        )

        download_url = (
            f"{FILE_SERVER_URL}/{safe_path}"
        )

        print(
            f"Downloading through file server: "
            f"{download_url}"
        )

        timeout = aiohttp.ClientTimeout(
            total=900,
            connect=60,
        )

        async with aiohttp.ClientSession(
            timeout=timeout
        ) as client:

            async with client.get(
                download_url
            ) as response:

                if response.status != 200:

                    text = await response.text()

                    raise RuntimeError(
                        "File server error: "
                        f"HTTP {response.status}: "
                        f"{text[:300]}"
                    )

                with open(
                    destination,
                    "wb",
                ) as output:

                    async for chunk in (
                        response.content.iter_chunked(
                            1024 * 1024
                        )
                    ):
                        output.write(chunk)

        return

    await bot.download_file(
        file_path,
        destination=destination,
    )


# =========================================================
# FFMPEG
# =========================================================

async def run_ffmpeg(
    args: list[str]
) -> tuple[bool, str]:

    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        _stdout, stderr = await proc.communicate()

        if proc.returncode != 0:
            text = stderr.decode(
                errors="ignore"
            )

            return False, text[-2500:]

        return True, "ok"

    except FileNotFoundError:
        return False, "FFmpeg не встановлено."

    except Exception as e:
        return False, str(e)


async def get_video_duration(video_path: str) -> float:
    """
    Повертає тривалість відео в секундах через ffprobe.
    Потрібно, щоб blur + countdown починалися рівно
    після завершення оригінального відео.
    """

    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            video_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        stdout, _stderr = await proc.communicate()

        if proc.returncode != 0:
            return 0.0

        value = stdout.decode(errors="ignore").strip()

        duration = float(value)

        if duration > 0:
            return duration

    except Exception:
        pass

    return 0.0


# =========================================================
# IMAGE METADATA
# =========================================================

def image_metadata_mode(
    input_path: str,
    output_path: str,
) -> tuple[bool, str]:

    try:
        with Image.open(input_path) as source:

            img = ImageOps.exif_transpose(
                source
            )

            has_alpha = (
                img.mode in ("RGBA", "LA")
                or "transparency" in img.info
            )

            if has_alpha:
                img = img.convert("RGBA")

                img.save(
                    output_path,
                    format="PNG",
                    optimize=True,
                )

            else:
                img = img.convert("RGB")

                img.save(
                    output_path,
                    format="JPEG",
                    quality=96,
                    optimize=True,
                    progressive=True,
                )

        return True, "ok"

    except Exception as e:
        return False, str(e)


# =========================================================
# IMAGE PIXELS
# =========================================================

def image_pixel_mode(
    input_path: str,
    output_path: str,
) -> tuple[bool, str]:

    try:
        with Image.open(input_path) as source:

            img = ImageOps.exif_transpose(
                source
            )

            has_alpha = (
                img.mode in ("RGBA", "LA")
                or "transparency" in img.info
            )

            if has_alpha:
                img = img.convert("RGBA")
            else:
                img = img.convert("RGB")

            pixels = img.load()

            width, height = img.size
            total_pixels = width * height

            changes = max(
                500,
                min(
                    25000,
                    total_pixels // 400,
                ),
            )

            for _ in range(changes):

                x = random.randrange(width)
                y = random.randrange(height)

                pixel = pixels[x, y]

                if img.mode == "RGBA":

                    r, g, b, a = pixel
                    rgb = [r, g, b]
                    channel = random.randrange(3)

                    rgb[channel] = max(
                        0,
                        min(
                            255,
                            rgb[channel]
                            + random.choice((-1, 1)),
                        ),
                    )

                    pixels[x, y] = (
                        rgb[0],
                        rgb[1],
                        rgb[2],
                        a,
                    )

                else:

                    r, g, b = pixel
                    rgb = [r, g, b]
                    channel = random.randrange(3)

                    rgb[channel] = max(
                        0,
                        min(
                            255,
                            rgb[channel]
                            + random.choice((-1, 1)),
                        ),
                    )

                    pixels[x, y] = tuple(rgb)

            if has_alpha:

                img.save(
                    output_path,
                    format="PNG",
                    optimize=True,
                )

            else:

                img.save(
                    output_path,
                    format="JPEG",
                    quality=96,
                    optimize=True,
                    progressive=True,
                )

        return True, "ok"

    except Exception as e:
        return False, str(e)


# =========================================================
# INLINE KEYBOARDS
# =========================================================

def video_mode_keyboard(item_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⚡ Швидкий режим",
                    callback_data=f"vm|{item_id}|metadata",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎞 Легка зміна відео",
                    callback_data=f"vm|{item_id}|noise",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🖼 Метадані + прев’ю",
                    callback_data=f"vm|{item_id}|preview",
                )
            ],
        ]
    )


def extension_keyboard(item_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Без подовження",
                    callback_data=f"ve|{item_id}|0",
                )
            ],
            [
                InlineKeyboardButton(
                    text="+30 секунд",
                    callback_data=f"ve|{item_id}|30",
                ),
                InlineKeyboardButton(
                    text="+60 секунд",
                    callback_data=f"ve|{item_id}|60",
                ),
            ],
        ]
    )


def batch_video_mode_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⚡ Швидкий режим",
                    callback_data="batch_vm|metadata",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎞 Легка зміна відео",
                    callback_data="batch_vm|noise",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🖼 Метадані + прев’ю",
                    callback_data="batch_vm|preview",
                )
            ],
        ]
    )


def batch_extension_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Без подовження",
                    callback_data="batch_ve|0",
                )
            ],
            [
                InlineKeyboardButton(
                    text="+30 секунд",
                    callback_data="batch_ve|30",
                ),
                InlineKeyboardButton(
                    text="+60 секунд",
                    callback_data="batch_ve|60",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Обрати свій",
                    callback_data="batch_vc|custom",
                )
            ],
        ]
    )


def image_mode_keyboard(item_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📝 Очистити метадані",
                    callback_data=f"im|{item_id}|metadata",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🖼 Змінити пікселі",
                    callback_data=f"im|{item_id}|pixels",
                )
            ],
        ]
    )


# =========================================================
# РОБОТА З ЧЕРГОЮ
# =========================================================

def active_item(user_id: int):
    queue = get_user_queue(user_id)
    return queue[0] if queue else None


def item_is_active(user_id: int, item_id: str) -> bool:
    item = active_item(user_id)
    return bool(item and item["id"] == item_id)


async def show_next_item(user_id: int):
    """Показує кнопки для першого файлу в черзі."""

    if user_id in processing_users:
        return

    queue = get_user_queue(user_id)

    if not queue:
        return

    item = queue[0]

    # Якщо вже чекаємо вибір користувача — повторно не спамимо.
    if item.get("status") not in {"waiting", "ready"}:
        return

    item["status"] = "choosing_mode"

    total = len(queue)

    if item["type"] == "video":
        await bot.send_message(
            chat_id=item["chat_id"],
            text=(
                "🎬 <b>Наступне відео готове до обробки.</b>\n\n"
                f"📦 Файлів у черзі: <b>{total}</b>\n"
                "Обери спосіб унікалізації:"
            ),
            reply_markup=video_mode_keyboard(item["id"]),
        )

    else:
        await bot.send_message(
            chat_id=item["chat_id"],
            text=(
                "🖼 <b>Наступне зображення готове до обробки.</b>\n\n"
                f"📦 Файлів у черзі: <b>{total}</b>\n"
                "Обери спосіб обробки:"
            ),
            reply_markup=image_mode_keyboard(item["id"]),
        )


async def finish_current_item(
    user_id: int,
    remove_input: bool = True,
):
    queue = get_user_queue(user_id)

    if not queue:
        processing_users.discard(user_id)
        return

    item = queue.popleft()

    if remove_input:
        remove_file(item.get("path"))

    processing_users.discard(user_id)

    if not queue:
        user_queues.pop(user_id, None)
        return

    # Наступний файл запускаємо автоматично.
    await show_next_item(user_id)


# =========================================================
# VIDEO PROCESSING BUILDERS
# =========================================================

def common_reencode_filter(extra_filters: list[str]) -> str:
    filters = list(extra_filters)

    # На всякий випадок робимо парні розміри для H.264/yuv420p.
    filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")

    return ",".join(filters)


async def process_video_file(
    input_path: str,
    output_path: str,
    mode: str,
    extend_seconds: int,
) -> tuple[bool, str]:

    unique = uuid.uuid4().hex

    # -----------------------------------------------------
    # ШВИДКИЙ РЕЖИМ БЕЗ ПОДОВЖЕННЯ
    # Тут можна залишити stream copy.
    # -----------------------------------------------------
    if mode == "metadata" and extend_seconds == 0:

        args = [
            "-i",
            input_path,

            "-map",
            "0:v:0",

            "-map",
            "0:a?",

            "-c",
            "copy",

            "-metadata",
            f"title=Unique_{unique}",

            "-metadata",
            f"comment=ID_{unique}",

            "-metadata",
            f"description=Processed_{unique}",

            "-movflags",
            "+faststart",

            output_path,
        ]

        return await run_ffmpeg(args)

    # -----------------------------------------------------
    # ВСІ ІНШІ ВАРІАНТИ ПОТРЕБУЮТЬ ВІДЕО-ФІЛЬТРА
    # -----------------------------------------------------
    filters: list[str] = []

    if mode == "noise":
        filters.append("noise=alls=2:allf=t+u")

    elif mode == "preview":
        # Додаємо рівно 1 копію першого кадру перед відео.
        # Розмивається лише цей новий перший кадр.
        filters.extend([
            "tpad=start=1:start_mode=clone",
            (
                "boxblur="
                "luma_radius='min(100,min(w,h)/2-1)':"
                "luma_power=1:"
                "chroma_radius='min(100,min(cw,ch)/2-1)':"
                "chroma_power=1:"
                "enable='eq(n,0)'"
            ),
            "gblur=sigma=100:enable='eq(n,0)'",
        ])

    elif mode != "metadata":
        return False, "Невідомий режим відео."

    if extend_seconds > 0:

        original_duration = await get_video_duration(
            input_path
        )

        if original_duration <= 0:
            return False, (
                "Не вдалося визначити тривалість відео "
                "для countdown."
            )

        # Невеликий запас проти похибки контейнера/PTS.
        countdown_start = max(
            0.0,
            original_duration - 0.05
        )

        # Останній кадр заморожуємо на +30/+60 секунд.
        filters.append(
            f"tpad=stop_mode=clone:stop_duration={extend_seconds}"
        )

        # Стискаємо лише доданий хвіст: оскільки кадр заморожений,
        # а countdown змінюється раз на секунду, залишаємо приблизно
        # 1 кадр/сек у хвості. Оригінальна частина не змінює FPS.
        # У preview перед оригіналом додається один кадр, а не секунда.
        # Малий зсув не дає відкинути останній кадр оригіналу.
        tail_start = original_duration + (
            0.001 if mode == "preview" else 0.0
        )
        filters.append(
            "select="
            f"'if(lt(t,{tail_start:.3f}),1,"
            f"if(lt(prev_selected_t,{tail_start:.3f}),1,"
            "gt(t-prev_selected_t,0.95)))'"
        )

        # Розмиваємо ТІЛЬКИ додану частину.
        filters.append(
            (
                "boxblur="
                "luma_radius='min(100,min(w,h)/2-1)':"
                "luma_power=1:"
                "chroma_radius='min(100,min(cw,ch)/2-1)':"
                "chroma_power=1:"
                f"enable='gte(t,{countdown_start:.3f})'"
            )
        )

        filters.append(
            (
                "gblur=sigma=100:"
                f"enable='gte(t,{countdown_start:.3f})'"
            )
        )

        # Чорна напівпрозора підкладка по центру.
        # Розмір залежить від висоти кадру, тому працює
        # і для вертикальних, і для горизонтальних відео.
        filters.append(
            (
                "drawbox="
                "x=iw/2-(ih*0.19):"
                "y=ih/2-(ih*0.07):"
                "w=ih*0.38:"
                "h=ih*0.14:"
                "color=black@0.82:"
                "t=fill:"
                f"enable='gte(t,{countdown_start:.3f})'"
            )
        )

        # Countdown у секундах:
        # +30 -> 30, 29, 28 ... 00
        # +60 -> 60, 59, 58 ... 00
        countdown_expr = (
            "%{eif\\:"
            f"max(0\\,{extend_seconds}-floor(t-{countdown_start:.3f}))"
            "\\:d\\:2}"
        )

        filters.append(
            (
                "drawtext="
                f"text='{countdown_expr}':"
                "fontcolor=white:"
                "fontsize=h*0.075:"
                "x=(w-text_w)/2:"
                "y=(h-text_h)/2:"
                "shadowcolor=black@0.40:"
                "shadowx=2:"
                "shadowy=2:"
                f"enable='gte(t,{countdown_start:.3f})'"
            )
        )

    vf = common_reencode_filter(filters)

    args = [
        "-i",
        input_path,

        "-map",
        "0:v:0",

        "-map",
        "0:a?",

        "-vf",
        vf,

        "-c:v",
        "libx264",

        "-preset",
        "veryfast",

        "-crf",
        "23" if mode == "noise" else "18",

        "-pix_fmt",
        "yuv420p",
    ]

    # Для подовженого відео зберігаємо змінну частоту кадрів:
    # це не дає FFmpeg дублювати кадри в доданому хвості.
    if extend_seconds > 0:
        args.extend([
            "-fps_mode",
            "vfr",
        ])

    # Зберігаємо поведінку старих режимів:
    # noise перекодовував аудіо в AAC;
    # metadata/preview копіюють аудіо як є.
    if mode == "noise":
        args.extend([
            "-c:a",
            "aac",
            "-b:a",
            "192k",
        ])
    else:
        args.extend([
            "-c:a",
            "copy",
        ])

    args.extend([
        "-metadata",
        f"title=Unique_{unique}",

        "-metadata",
        (
            f"comment=Preview_{unique}"
            if mode == "preview"
            else f"comment=ID_{unique}"
        ),

        "-metadata",
        f"description=Processed_{unique}",

        "-movflags",
        "+faststart",

        output_path,
    ])

    return await run_ffmpeg(args)


# =========================================================
# /ID
# ПРАЦЮЄ ДЛЯ ВСІХ
# =========================================================

@dp.message(Command("id"))
async def cmd_id(message: Message):

    await message.answer(
        f"🆔 <b>Твій Telegram ID:</b>\n"
        f"<code>{message.from_user.id}</code>"
    )


# =========================================================
# /BROADCAST
# ТІЛЬКИ ДЛЯ АДМІНІВ
# =========================================================

BROADCAST_CAPTION_LIMIT = 1024


def extract_broadcast_media(msg: Message) -> tuple[str | None, str | None]:
    """Повертає (тип, file_id) для фото/відео/гіфки/документа."""

    if msg.photo:
        return "photo", msg.photo[-1].file_id

    if msg.video:
        return "video", msg.video.file_id

    # animation перевіряємо ДО document: у гіфок заповнені обидва поля.
    if msg.animation:
        return "animation", msg.animation.file_id

    if msg.document:
        return "document", msg.document.file_id

    return None, None


async def send_broadcast_item(
    chat_id: int,
    kind: str | None,
    file_id: str | None,
    text: str,
    parse_mode: str | None = None,
):
    """Надсилає одному користувачу текст або медіа з підписом.

    Медіа відправляється за file_id — без повторного завантаження,
    тому розсилка швидка навіть для великих відео.
    """

    caption = text or None

    if kind == "photo":
        await bot.send_photo(
            chat_id=chat_id,
            photo=file_id,
            caption=caption,
            parse_mode=parse_mode,
        )

    elif kind == "video":
        await bot.send_video(
            chat_id=chat_id,
            video=file_id,
            caption=caption,
            parse_mode=parse_mode,
            supports_streaming=True,
        )

    elif kind == "animation":
        await bot.send_animation(
            chat_id=chat_id,
            animation=file_id,
            caption=caption,
            parse_mode=parse_mode,
        )

    elif kind == "document":
        await bot.send_document(
            chat_id=chat_id,
            document=file_id,
            caption=caption,
            parse_mode=parse_mode,
        )

    else:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
        )


# Працює у двох варіантах:
# 1) текст:       /broadcast Бот оновлено ✅
# 2) фото/відео:  надсилаєш фото або відео з підписом /broadcast текст
#    (підпис може бути й порожнім: просто /broadcast)
# 3) відповідь:   reply на вже надіслане фото/відео командою /broadcast [текст]
@dp.message(Command("broadcast"))
@dp.message(F.caption.regexp(r"^/broadcast(@\w+)?(\s|$)"))
async def cmd_broadcast(message: Message):

    uid = message.from_user.id

    if uid not in ADMIN_USERS:
        return

    if not ALLOWED_USERS:
        await message.answer(
            "❌ ALLOWED_USERS порожній.\n"
            "Немає кому робити розсилку."
        )
        return

    # Для текстового повідомлення — message.text, для медіа — caption.
    full_text = message.text or message.caption or ""
    parts = full_text.split(maxsplit=1)

    broadcast_text = (
        parts[1].strip()
        if len(parts) > 1
        else ""
    )

    # 1) Медіа прикріплене до самого повідомлення з командою.
    kind, file_id = extract_broadcast_media(message)

    # 2) Команда надіслана reply на повідомлення з медіа.
    if not kind and message.reply_to_message:

        reply = message.reply_to_message

        kind, file_id = extract_broadcast_media(reply)

        # Якщо текст не вказано — беремо підпис із того повідомлення.
        if kind and not broadcast_text:
            broadcast_text = (reply.caption or "").strip()

    if not kind and not broadcast_text:
        await message.answer(
            "Напиши текст після команди або додай фото/відео.\n\n"
            "Наприклад:\n"
            "<code>/broadcast Бот оновлено ✅</code>\n\n"
            "Фото або відео: надішли його з підписом "
            "<code>/broadcast текст</code>, "
            "або відповідай командою <code>/broadcast</code> "
            "на вже надіслане фото/відео."
        )
        return

    if kind and len(broadcast_text) > BROADCAST_CAPTION_LIMIT:
        await message.answer(
            "❌ Підпис до фото/відео задовгий.\n\n"
            f"Довжина: {len(broadcast_text)}\n"
            f"Максимум: {BROADCAST_CAPTION_LIMIT} символів."
        )
        return

    success = 0
    failed = 0

    status = await message.answer(
        f"📤 Починаю розсилку для "
        f"{len(ALLOWED_USERS)} користувачів..."
    )

    for user_id in ALLOWED_USERS:

        try:
            try:
                await send_broadcast_item(
                    user_id,
                    kind,
                    file_id,
                    broadcast_text,
                )

            except TelegramRetryAfter as e:
                # Telegram просить трохи зачекати — чекаємо
                # і пробуємо ще раз цього ж користувача.
                await asyncio.sleep(e.retry_after + 1)

                await send_broadcast_item(
                    user_id,
                    kind,
                    file_id,
                    broadcast_text,
                )

            success += 1

        except Exception as e:
            failed += 1
            print(
                f"Broadcast error for {user_id}: {e}"
            )

        await asyncio.sleep(0.05)

    await status.edit_text(
        "✅ <b>Розсилка завершена</b>\n\n"
        f"Успішно: <b>{success}</b>\n"
        f"Помилок: <b>{failed}</b>"
    )


# =========================================================
# /START
# =========================================================

@dp.message(CommandStart())
async def cmd_start(message: Message):

    if not is_allowed(
        message.from_user.id
    ):
        await access_denied(message)
        return

    await message.answer(
        "👋 <b>Унікалізатор готовий</b>\n\n"
        "Надсилай відео або фото.\n"
        "Можеш накидати одразу кілька відео — "
        "вони утворять одну пачку. "
        "Режим і подовження вибираються один раз "
        "для всієї пачки. 👇",
        reply_markup=main_menu_keyboard(),
    )


# =========================================================
# ГОЛОВНЕ МЕНЮ: КАТАЛОГ СКІНІВ / ІНФОРМАЦІЯ
# =========================================================

@dp.message(F.text == "🎰 Скіни слотів")
async def show_slot_skins(message: Message):
    if not is_allowed(message.from_user.id):
        await access_denied(message)
        return

    # Env зчитується щоразу при натисканні кнопки.
    # Після Railway Redeploy байер побачить оновлений список
    # без перезапуску Telegram на своєму пристрої.
    skins = load_slot_skins()

    if skins:
        skin_list = "\n".join(
            f"• {html.escape(name)}"
            for name in skins
        )
        text = (
            "🎰 <b>Готові скіни слотів</b>\n\n"
            "Список доступних скінів для створення креативів:\n\n"
            f"{skin_list}\n\n"
            "<i>Каталог оновлюється. Перевіряй його перед замовленням.</i>"
        )
    else:
        text = (
            "🎰 <b>Готові скіни слотів</b>\n\n"
            "Зараз каталог порожній. Заглянь трохи пізніше."
        )

    await message.answer(
        text,
        reply_markup=main_menu_keyboard(),
    )


@dp.message(F.text == "ℹ️ Інформація")
async def show_information(message: Message):
    if not is_allowed(message.from_user.id):
        await access_denied(message)
        return

    await message.answer(
        "ℹ️ <b>Інформація про бота</b>\n\n"
        "🎬 Відео — до 100 МБ\n"
        "🖼 JPG / PNG / WEBP\n\n"
        "Можна надсилати кілька відео підряд — "
        "вони обробляться однією пачкою з однаковими налаштуваннями.",
        reply_markup=main_menu_keyboard(),
    )


# =========================================================
# ЗВІТ БАЄРА: КРЕО, ЯКЕ КОНВЕРТИТЬ
# =========================================================
# Кнопка в меню -> байєр надсилає ОДНЕ крео (відео/фото) ->
# витрати ($) -> кількість депозитів -> коментар.
# Кожен із трьох останніх кроків можна пропустити.
# Результат приходить усім із ADMIN_USERS.

REPORT_TTL_SECONDS = 600

REPORT_TEXT_STAGES = ("spend", "deposits", "comment")

# Стан кожного байєра:
# {"stage": "file" | "spend" | "deposits" | "comment", "ts": ..., ...}
report_states: dict[int, dict] = {}


def get_report_state(user_id: int) -> dict | None:
    state = report_states.get(user_id)

    if not state:
        return None

    # Якщо байєр забув закінчити — через 10 хвилин стан скидається,
    # щоб його наступне відео не було сприйняте як звіт.
    if time.time() - state["ts"] > REPORT_TTL_SECONDS:
        report_states.pop(user_id, None)
        return None

    return state


def report_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✖️ Скасувати",
                    callback_data="rep|cancel",
                )
            ],
        ]
    )


def report_skip_keyboard(stage: str) -> InlineKeyboardMarkup:
    # У callback_data зашитий крок, щоб натискання «Пропустити»
    # на старому повідомленні не пропустило інший крок.
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⏭ Пропустити",
                    callback_data=f"rep|skip|{stage}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="✖️ Скасувати",
                    callback_data="rep|cancel",
                )
            ],
        ]
    )


REPORT_STAGE_PROMPTS = {
    "spend": (
        "✅ <b>Крео отримано.</b>\n\n"
        "💰 Скільки витрачено на це крео? "
        "Напиши суму в $, наприклад: <code>320</code>\n"
        "Або натисни «Пропустити»."
    ),
    "deposits": (
        "💳 Скільки депозитів (FTD) принесло крео? "
        "Напиши число, наприклад: <code>41</code>\n"
        "Або натисни «Пропустити»."
    ),
    "comment": (
        "💬 <b>Коментар</b> — останній пункт.\n"
        "Напиши будь-що від себе, що вважаєш за потрібне "
        "додати до крео.\n"
        "Або натисни «Пропустити»."
    ),
}


async def ask_report_stage(user_id: int, stage: str):
    """Переводить байєра на наступний крок і надсилає підказку."""

    state = report_states.get(user_id)

    if not state:
        return

    state["stage"] = stage
    state["ts"] = time.time()

    await bot.send_message(
        chat_id=user_id,
        text=REPORT_STAGE_PROMPTS[stage],
        reply_markup=report_skip_keyboard(stage),
    )


def parse_report_spend(text: str) -> float | None:
    """'320', '$320', '320$', '1 200', '320,5' -> число або None."""

    cleaned = (
        (text or "")
        .replace("$", "")
        .replace(" ", "")
        .replace(",", ".")
        .strip()
    )

    if not re.fullmatch(r"\d{1,7}(?:\.\d{1,2})?", cleaned):
        return None

    return float(cleaned)


def parse_report_deposits(text: str) -> int | None:
    """'41', '41 деп' -> число або None."""

    match = re.fullmatch(
        r"\s*(\d{1,6})\s*(?:деп\w*|dep\w*|ftd)?\s*",
        text or "",
        flags=re.IGNORECASE,
    )

    return int(match.group(1)) if match else None


def format_money(value: float) -> str:
    if value == int(value):
        return f"${int(value)}"

    return "$" + f"{value:.2f}".rstrip("0").rstrip(".")


def build_report_metrics_line(state: dict) -> str:
    """'💰 $320 · 41 FTD · $7.8/деп' (з тих частин, що є)."""

    spend = state.get("spend")
    deposits = state.get("deposits")

    parts = []

    if spend is not None:
        parts.append(format_money(spend))

    if deposits is not None:
        parts.append(f"{deposits} FTD")

    if spend is not None and deposits:
        per_dep = spend / deposits
        digits = 2 if per_dep < 1 else 1
        parts.append(f"${per_dep:.{digits}f}/деп")

    return "💰 " + " · ".join(parts) if parts else ""


async def finish_report(user: User, comment: str) -> bool:
    """Надсилає звіт адмінам і дякує байєру."""

    state = report_states.pop(user.id, None)

    if not state or state.get("stage") not in REPORT_TEXT_STAGES:
        return False

    name = (
        f"@{user.username}"
        if user.username
        else user.full_name
    )

    lines = [
        "✅ <b>Крео, що конвертить</b>",
        "",
        f"👤 {html.escape(name)} (<code>{user.id}</code>)",
    ]

    if state.get("file_name"):
        lines.append(
            f"📎 <code>{html.escape(state['file_name'])}</code>"
        )

    metrics_line = build_report_metrics_line(state)

    if metrics_line:
        lines.append(metrics_line)

    if comment:
        lines.append(f"💬 {html.escape(comment)}")

    caption = "\n".join(lines)

    delivered = 0

    for admin_id in ADMIN_USERS:
        try:
            await send_broadcast_item(
                admin_id,
                state["kind"],
                state["file_id"],
                caption,
                parse_mode=ParseMode.HTML,
            )
            delivered += 1

        except Exception as e:
            print(
                f"Report delivery error for {admin_id}: {e}"
            )

        await asyncio.sleep(0.05)

    if delivered:
        await bot.send_message(
            chat_id=user.id,
            text=(
                "✅ <b>Дякую!</b> Звіт надіслано.\n\n"
                "Щоб додати ще одне крео, натисни кнопку знову."
            ),
            reply_markup=main_menu_keyboard(),
        )
    else:
        await bot.send_message(
            chat_id=user.id,
            text=(
                "❌ Не вдалося надіслати звіт. "
                "Спробуй ще раз трохи пізніше."
            ),
            reply_markup=main_menu_keyboard(),
        )

    return bool(delivered)


@dp.message(F.text == REPORT_BUTTON_TEXT)
async def report_start(message: Message):

    uid = message.from_user.id

    if not is_allowed(uid):
        await access_denied(message)
        return

    if not ADMIN_USERS:
        await message.answer(
            "❌ Зараз не можна надіслати звіт: "
            "не налаштований отримувач."
        )
        return

    report_states[uid] = {
        "stage": "file",
        "ts": time.time(),
    }

    await message.answer(
        "📤 <b>Крео, що конвертить</b>\n\n"
        "Надішли <b>одне</b> крео — відео або фото.\n\n"
        "Далі бот спитає:\n"
        "💰 скільки витрачено\n"
        "💳 скільки депозитів\n"
        "💬 коментар — пиши будь-що від себе, "
        "що вважаєш за потрібне\n\n"
        "Кожен крок можна пропустити.\n\n"
        "💡 Бажано заливати відео з оригінальною назвою — "
        "в ній зашито гео.",
        reply_markup=report_cancel_keyboard(),
    )


async def waiting_report_file(message: Message) -> bool:
    if not message.from_user:
        return False

    state = get_report_state(message.from_user.id)

    return bool(state and state["stage"] == "file")


async def waiting_report_text(message: Message) -> bool:
    if not message.from_user:
        return False

    state = get_report_state(message.from_user.id)

    return bool(
        state and state["stage"] in REPORT_TEXT_STAGES
    )


# Реєструється ДО on_media, тому під час звіту файл
# не потрапляє в унікалізацію.
@dp.message(
    F.video | F.photo | F.document | F.animation,
    waiting_report_file,
)
async def report_got_file(message: Message):

    uid = message.from_user.id

    if not is_allowed(uid):
        await access_denied(message)
        return

    file_name = None

    if message.document:

        mime = (message.document.mime_type or "").lower()

        if not (
            mime.startswith("video/")
            or mime.startswith("image/")
        ):
            await message.answer(
                "❌ Підтримуються тільки відео та зображення.",
                reply_markup=report_cancel_keyboard(),
            )
            return

        file_name = message.document.file_name

    elif message.video:
        file_name = message.video.file_name

    elif message.animation:
        file_name = message.animation.file_name

    kind, file_id = extract_broadcast_media(message)

    if not kind:
        return

    state = report_states[uid]

    state.update(
        kind=kind,
        file_id=file_id,
        file_name=file_name,
        spend=None,
        deposits=None,
    )

    await ask_report_stage(uid, "spend")


@dp.message(F.text, waiting_report_text)
async def report_got_text(message: Message):

    uid = message.from_user.id

    state = get_report_state(uid)

    if not state:
        return

    stage = state["stage"]
    text = (message.text or "").strip()

    if stage == "spend":

        value = parse_report_spend(text)

        if value is None:
            await message.answer(
                "❌ Напиши суму числом, наприклад: "
                "<code>320</code> або <code>320.5</code>",
                reply_markup=report_skip_keyboard("spend"),
            )
            return

        state["spend"] = value
        await ask_report_stage(uid, "deposits")

    elif stage == "deposits":

        value = parse_report_deposits(text)

        if value is None:
            await message.answer(
                "❌ Напиши кількість депозитів цілим числом, "
                "наприклад: <code>41</code>",
                reply_markup=report_skip_keyboard("deposits"),
            )
            return

        state["deposits"] = value
        await ask_report_stage(uid, "comment")

    else:

        await finish_report(message.from_user, text[:500])


@dp.callback_query(F.data.startswith("rep|skip|"))
async def report_skip(callback: CallbackQuery):

    uid = callback.from_user.id

    stage = callback.data.split("|", 2)[2]

    state = get_report_state(uid)

    if not state or state["stage"] != stage:
        await callback.answer(
            "Ця дія вже неактуальна.",
            show_alert=True,
        )
        return

    await callback.answer()

    try:
        await callback.message.edit_reply_markup(
            reply_markup=None
        )
    except Exception:
        pass

    if stage == "spend":
        await ask_report_stage(uid, "deposits")

    elif stage == "deposits":
        await ask_report_stage(uid, "comment")

    else:
        await finish_report(callback.from_user, "")


@dp.callback_query(F.data == "rep|cancel")
async def report_cancel(callback: CallbackQuery):

    if not report_states.pop(callback.from_user.id, None):
        await callback.answer(
            "Ця дія вже неактуальна.",
            show_alert=True,
        )
        return

    await callback.answer()

    try:
        await callback.message.edit_text(
            "✖️ Звіт скасовано."
        )
    except Exception:
        pass


# =========================================================
# VIDEO BATCH: СВОЄ ПОДОВЖЕННЯ (ВВІД СЕКУНД ВРУЧНУ)
# =========================================================

CUSTOM_EXTEND_MIN = 1
CUSTOM_EXTEND_MAX = 600

CUSTOM_EXTEND_MODE_NAMES = {
    "metadata": "⚡ Швидкий режим",
    "noise": "🎞 Легка зміна відео",
    "preview": "🖼 Метадані + прев’ю",
}


def custom_extend_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="↩️ Назад",
                    callback_data="batch_vc|back",
                )
            ],
        ]
    )


def custom_extend_prompt_text(batch: dict) -> str:
    return (
        "✏️ <b>Своє подовження</b>\n\n"
        f"📦 Відео в пачці: <b>{batch['total_received']}</b>\n"
        f"Режим: <b>{CUSTOM_EXTEND_MODE_NAMES[batch['mode']]}</b>\n\n"
        "Напиши кількість секунд повідомленням, "
        f"від {CUSTOM_EXTEND_MIN} до {CUSTOM_EXTEND_MAX}.\n"
        "Наприклад: <code>54</code>\n\n"
        "Подовження й countdown буде таким самим, як у +30/+60, "
        "але на твій час. Застосується <b>до всієї пачки</b>."
    )


@dp.callback_query(F.data == "batch_vc|custom")
async def ask_custom_extension(
    callback: CallbackQuery
):

    uid = callback.from_user.id

    if not is_allowed(uid):
        await callback.answer(
            "Доступ обмежений.",
            show_alert=True,
        )
        return

    batch = video_batches.get(uid)

    if not batch:
        await callback.answer(
            "Пачка вже завершена або не знайдена.",
            show_alert=True,
        )
        return

    if batch.get("state") != "choosing_extension":
        await callback.answer(
            "Подовження вже вибрано.",
            show_alert=True,
        )
        return

    batch["state"] = "awaiting_custom_seconds"

    await callback.answer()

    await callback.message.edit_text(
        custom_extend_prompt_text(batch),
        reply_markup=custom_extend_back_keyboard(),
    )


@dp.callback_query(F.data == "batch_vc|back")
async def custom_extension_back(
    callback: CallbackQuery
):

    uid = callback.from_user.id

    if not is_allowed(uid):
        await callback.answer(
            "Доступ обмежений.",
            show_alert=True,
        )
        return

    batch = video_batches.get(uid)

    if (
        not batch
        or batch.get("state") != "awaiting_custom_seconds"
    ):
        await callback.answer(
            "Ця дія вже недоступна.",
            show_alert=True,
        )
        return

    batch["state"] = "choosing_extension"

    await callback.answer()

    await callback.message.edit_text(
        f"✅ Для всієї пачки обрано:\n"
        f"<b>{CUSTOM_EXTEND_MODE_NAMES[batch['mode']]}</b>\n\n"
        "Тепер обери подовження.\n"
        "Це налаштування також застосовується "
        "<b>до всієї пачки</b>.\n\n"
        "При подовженні останній кадр "
        "сильно розмивається, поверх по центру йде "
        "countdown на чорній підкладці, а доданий "
        "відрізок залишається у тиші.",
        reply_markup=batch_extension_keyboard(),
    )


async def waiting_custom_seconds(message: Message) -> bool:
    """Фільтр: користувач зараз має написати свої секунди."""

    if not message.from_user:
        return False

    batch = video_batches.get(message.from_user.id)

    return bool(
        batch
        and batch.get("state") == "awaiting_custom_seconds"
    )


@dp.message(F.text, waiting_custom_seconds)
async def on_custom_seconds(message: Message):

    uid = message.from_user.id

    if not is_allowed(uid):
        await access_denied(message)
        return

    batch = video_batches.get(uid)

    if (
        not batch
        or batch.get("state") != "awaiting_custom_seconds"
    ):
        return

    # Приймаємо "54", "54с", "54 сек", "54s".
    match = re.fullmatch(
        r"\s*(\d{1,4})\s*(?:с|сек|s|sec)?\.?\s*",
        message.text or "",
        flags=re.IGNORECASE,
    )

    seconds = int(match.group(1)) if match else None

    if (
        seconds is None
        or not (CUSTOM_EXTEND_MIN <= seconds <= CUSTOM_EXTEND_MAX)
    ):
        await message.answer(
            "❌ Напиши число секунд від "
            f"{CUSTOM_EXTEND_MIN} до {CUSTOM_EXTEND_MAX}.\n"
            "Наприклад: <code>54</code>",
            reply_markup=custom_extend_back_keyboard(),
        )
        return

    batch["extend_seconds"] = seconds
    batch["state"] = "processing"

    processing_users.add(uid)

    try:
        await message.delete()
    except Exception:
        pass

    text = (
        "⏳ <b>Починаю обробку пачки</b>\n\n"
        f"Режим: <b>{CUSTOM_EXTEND_MODE_NAMES[batch['mode']]}</b>\n"
        f"Подовження: <b>+{seconds} сек</b>\n"
        f"📦 Відео: <b>{batch['total_received']}</b>\n\n"
        "Файли будуть оброблятися по черзі."
    )

    try:
        await bot.edit_message_text(
            chat_id=batch["chat_id"],
            message_id=batch["settings_message_id"],
            text=text,
        )
    except Exception:
        await message.answer(text)

    asyncio.create_task(
        process_video_batch(uid)
    )


# =========================================================
# ПРИЙОМ MEDIA
# =========================================================

@dp.message(
    F.video |
    F.photo |
    F.document
)
async def on_media(message: Message):

    if not is_allowed(
        message.from_user.id
    ):
        await access_denied(message)
        return

    uid = message.from_user.id

    file_obj = None
    media_type = None
    original_name = None
    extension = None

    if message.video:

        file_obj = message.video
        media_type = "video"

        original_name = (
            message.video.file_name
            or "video.mp4"
        )

        extension = get_extension(
            original_name,
            "mp4",
        )

    elif message.photo:

        file_obj = message.photo[-1]
        media_type = "image"
        original_name = "image.jpg"
        extension = "jpg"

    elif message.document:

        file_obj = message.document

        mime = (
            message.document.mime_type
            or ""
        ).lower()

        original_name = (
            message.document.file_name
            or "file"
        )

        extension = get_extension(
            original_name,
            "",
        )

        if mime.startswith("video/"):

            media_type = "video"
            extension = extension or "mp4"

        elif mime.startswith("image/"):

            media_type = "image"
            extension = extension or "jpg"

        elif extension in {
            "mp4",
            "mov",
            "m4v",
            "webm",
            "avi",
            "mkv",
        }:
            media_type = "video"

        elif extension in {
            "jpg",
            "jpeg",
            "png",
            "webp",
        }:
            media_type = "image"

        else:
            await message.answer(
                "❌ Підтримуються тільки "
                "відео та зображення."
            )
            return

    if not file_obj:
        return

    if file_obj.file_size:

        max_bytes = (
            MAX_FILE_MB
            * 1024
            * 1024
        )

        if file_obj.file_size > max_bytes:

            size_mb = (
                file_obj.file_size
                / 1024
                / 1024
            )

            await message.answer(
                "❌ Файл завеликий.\n\n"
                f"Розмір: {size_mb:.1f} МБ\n"
                f"Максимум: {MAX_FILE_MB} МБ."
            )
            return

    item_id = uuid.uuid4().hex[:12]

    local_path = os.path.join(
        TMP_DIR,
        f"input_{uid}_{item_id}.{extension}"
    )

    status = await message.answer(
        "⏳ Завантажую файл..."
    )

    try:
        await download_telegram_file(
            file_obj,
            local_path,
        )

    except Exception as e:

        remove_file(local_path)

        await status.edit_text(
            "❌ <b>Помилка завантаження</b>\n\n"
            f"<code>{str(e)}</code>"
        )
        return

    if not os.path.exists(local_path):

        await status.edit_text(
            "❌ Файл не був завантажений."
        )
        return

    downloaded_bytes = os.path.getsize(local_path)
    max_bytes = MAX_FILE_MB * 1024 * 1024

    # Перевіряємо фактичний розмір після завантаження,
    # навіть якщо Telegram не передав file_size.
    if downloaded_bytes > max_bytes:
        downloaded_size = downloaded_bytes / 1024 / 1024
        remove_file(local_path)
        await status.edit_text(
            "❌ Файл завеликий.\n\n"
            f"Розмір: {downloaded_size:.1f} МБ\n"
            f"Максимум: {MAX_FILE_MB} МБ."
        )
        return

    downloaded_size = downloaded_bytes / 1024 / 1024

    print(
        f"Downloaded: "
        f"{downloaded_size:.2f} MB"
    )

    # =====================================================
    # VIDEO -> ОДНА ПАЧКА, ОДНІ НАЛАШТУВАННЯ
    # =====================================================

    if media_type == "video":

        batch = get_video_batch(
            uid,
            message.chat.id,
        )

        item = {
            "id": item_id,
            "path": local_path,
            "type": "video",
            "original_name": original_name,
            "chat_id": message.chat.id,
            "message_id": message.message_id,
        }

        batch["files"].append(item)

        # Щоб порядок відповідав порядку повідомлень у Telegram,
        # а не швидкості завантаження файлів.
        batch["files"].sort(
            key=lambda x: x.get("message_id", 0)
        )

        batch["total_received"] += 1

        count = len(batch["files"])

        # Перший файл у новій пачці створює ЄДИНЕ повідомлення
        # з налаштуваннями для всієї пачки.
        if (
            batch["state"] == "choosing_mode"
            and not batch["settings_message_sent"]
        ):

            batch["settings_message_sent"] = True
            batch["settings_message_id"] = status.message_id

            await status.edit_text(
                "✅ <b>Відео додано в пачку.</b>\n\n"
                f"📦 Зараз у пачці: <b>{count}</b>\n\n"
                "Обери спосіб унікалізації.\n"
                "Ці налаштування застосуються "
                "<b>до всієї пачки</b>:",
                reply_markup=batch_video_mode_keyboard(),
            )

        else:

            # Нове тимчасове повідомлення "⏳ Завантажую файл..."
            # видаляємо, а єдине batch-повідомлення просто оновлюємо.
            try:
                await status.delete()
            except Exception:
                pass

            state = batch["state"]

            if state == "choosing_mode":

                batch_text = (
                    "✅ <b>Відео додано в пачку.</b>\n\n"
                    f"📦 Зараз у пачці: <b>{batch['total_received']}</b>\n\n"
                    "Обери спосіб унікалізації.\n"
                    "Ці налаштування застосуються "
                    "<b>до всієї пачки</b>:"
                )

                keyboard = batch_video_mode_keyboard()

            elif state == "choosing_extension":

                mode_names = {
                    "metadata": "⚡ Швидкий режим",
                    "noise": "🎞 Легка зміна відео",
                    "preview": "🖼 Метадані + прев’ю",
                }

                batch_text = (
                    "✅ <b>Відео додано в пачку.</b>\n\n"
                    f"📦 Зараз у пачці: <b>{batch['total_received']}</b>\n"
                    f"Режим: <b>{mode_names[batch['mode']]}</b>\n\n"
                    "Обери подовження для "
                    "<b>всієї пачки</b>:"
                )

                keyboard = batch_extension_keyboard()

            elif state == "awaiting_custom_seconds":

                batch_text = (
                    "✅ <b>Відео додано в пачку.</b>\n\n"
                    + custom_extend_prompt_text(batch)
                )

                keyboard = custom_extend_back_keyboard()

            else:

                extend_seconds = batch.get("extend_seconds") or 0

                extend_text = (
                    "без подовження"
                    if extend_seconds == 0
                    else f"+{extend_seconds} сек"
                )

                batch_text = (
                    "⚙️ <b>Пачка обробляється...</b>\n\n"
                    f"📚 Всього прийнято: <b>{batch['total_received']}</b>\n"
                    f"✅ Готово: <b>{batch['processed']}</b>\n"
                    f"⏱ Подовження: <b>{extend_text}</b>\n\n"
                    "Нове відео додано в цю ж пачку "
                    "з тими самими налаштуваннями."
                )

                keyboard = None

            try:
                await bot.edit_message_text(
                    chat_id=batch["chat_id"],
                    message_id=batch["settings_message_id"],
                    text=batch_text,
                    reply_markup=keyboard,
                )
            except Exception as e:
                print(
                    f"Batch status update error: {e}"
                )

        return

    # =====================================================
    # IMAGE -> СТАРА ІНДИВІДУАЛЬНА ЧЕРГА
    # =====================================================

    queue = get_user_queue(uid)

    item = {
        "id": item_id,
        "path": local_path,
        "type": media_type,
        "original_name": original_name,
        "chat_id": message.chat.id,
        "status": "waiting",
        "mode": None,
        "extend_seconds": 0,
    }

    queue.append(item)

    position = len(queue)

    if position == 1 and uid not in processing_users:
        await status.edit_text(
            "✅ <b>Файл додано.</b>\n\n"
            f"Розмір: {downloaded_size:.1f} МБ\n"
            "Зараз покажу налаштування обробки."
        )

        await show_next_item(uid)

    else:
        await status.edit_text(
            "✅ <b>Додано в чергу.</b>\n\n"
            f"📦 Позиція: <b>{position}</b>\n"
            f"📚 Всього в черзі: <b>{len(queue)}</b>"
        )


# =========================================================
# VIDEO BATCH: ВИБІР РЕЖИМУ ДЛЯ ВСІЄЇ ПАЧКИ
# =========================================================

@dp.callback_query(F.data.startswith("batch_vm|"))
async def choose_batch_video_mode(
    callback: CallbackQuery
):

    uid = callback.from_user.id

    if not is_allowed(uid):
        await callback.answer(
            "Доступ обмежений.",
            show_alert=True,
        )
        return

    batch = video_batches.get(uid)

    if not batch:
        await callback.answer(
            "Пачка вже завершена або не знайдена.",
            show_alert=True,
        )
        return

    if batch.get("state") != "choosing_mode":
        await callback.answer(
            "Режим для цієї пачки вже вибрано.",
            show_alert=True,
        )
        return

    try:
        _, mode = callback.data.split("|", 1)
    except ValueError:
        await callback.answer(
            "Некоректна кнопка.",
            show_alert=True,
        )
        return

    if mode not in {"metadata", "noise", "preview"}:
        await callback.answer(
            "Невідомий режим.",
            show_alert=True,
        )
        return

    batch["mode"] = mode
    batch["state"] = "choosing_extension"

    mode_names = {
        "metadata": "⚡ Швидкий режим",
        "noise": "🎞 Легка зміна відео",
        "preview": "🖼 Метадані + прев’ю",
    }

    await callback.answer()

    await callback.message.edit_text(
        f"✅ Для всієї пачки обрано:\n"
        f"<b>{mode_names[mode]}</b>\n\n"
        "Тепер обери подовження.\n"
        "Це налаштування також застосовується "
        "<b>до всієї пачки</b>.\n\n"
        "При +30/+60 сек останній кадр "
        "сильно розмивається, поверх по центру йде "
        "countdown на чорній підкладці, а доданий "
        "відрізок залишається у тиші.",
        reply_markup=batch_extension_keyboard(),
    )


# =========================================================
# VIDEO BATCH: +0 / +30 / +60 ДЛЯ ВСІЄЇ ПАЧКИ
# =========================================================

@dp.callback_query(F.data.startswith("batch_ve|"))
async def choose_batch_extension(
    callback: CallbackQuery
):

    uid = callback.from_user.id

    if not is_allowed(uid):
        await callback.answer(
            "Доступ обмежений.",
            show_alert=True,
        )
        return

    batch = video_batches.get(uid)

    if not batch:
        await callback.answer(
            "Пачка вже завершена або не знайдена.",
            show_alert=True,
        )
        return

    if batch.get("state") != "choosing_extension":
        await callback.answer(
            "Подовження вже вибрано.",
            show_alert=True,
        )
        return

    try:
        _, seconds_raw = callback.data.split("|", 1)
        extend_seconds = int(seconds_raw)
    except (ValueError, TypeError):
        await callback.answer(
            "Некоректна кнопка.",
            show_alert=True,
        )
        return

    if extend_seconds not in {0, 30, 60}:
        await callback.answer(
            "Некоректна тривалість.",
            show_alert=True,
        )
        return

    batch["extend_seconds"] = extend_seconds
    batch["state"] = "processing"

    processing_users.add(uid)

    extend_text = (
        "без подовження"
        if extend_seconds == 0
        else f"+{extend_seconds} сек"
    )

    mode_names = {
        "metadata": "⚡ Швидкий режим",
        "noise": "🎞 Легка зміна відео",
        "preview": "🖼 Метадані + прев’ю",
    }

    await callback.answer()

    await callback.message.edit_text(
        "⏳ <b>Починаю обробку пачки</b>\n\n"
        f"Режим: <b>{mode_names[batch['mode']]}</b>\n"
        f"Подовження: <b>{extend_text}</b>\n"
        f"📦 Відео: <b>{batch['total_received']}</b>\n\n"
        "Файли будуть оброблятися по черзі."
    )

    # Не блокуємо обробку нових повідомлень.
    asyncio.create_task(
        process_video_batch(uid)
    )


async def process_video_batch(
    uid: int,
):
    batch = video_batches.get(uid)

    if not batch:
        processing_users.discard(uid)
        return

    chat_id = batch["chat_id"]
    status_message_id = batch.get("settings_message_id")

    try:

        while True:

            batch = video_batches.get(uid)

            if not batch:
                break

            files = batch["files"]

            if not files:
                break

            # Порядок = порядок повідомлень у Telegram.
            files.sort(
                key=lambda x: x.get("message_id", 0)
            )

            item = files.pop(0)

            local_path = item["path"]
            mode = batch["mode"]
            extend_seconds = batch["extend_seconds"]

            current_number = (
                batch["processed"]
                + batch["failed"]
                + 1
            )

            total_now = batch["total_received"]

            if status_message_id:
                try:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_message_id,
                        text=(
                            "⚙️ <b>Обробляю пачку...</b>\n\n"
                            f"Зараз: <b>{current_number}/{total_now}</b>\n"
                            f"Залишилось у черзі: <b>{len(files)}</b>"
                        ),
                    )
                except Exception:
                    pass

            out_path = os.path.join(
                TMP_DIR,
                f"output_{uid}_{uuid.uuid4().hex}.mp4"
            )

            try:

                ok, error = await process_video_file(
                    input_path=local_path,
                    output_path=out_path,
                    mode=mode,
                    extend_seconds=extend_seconds,
                )

                if not ok:
                    batch["failed"] += 1

                    await bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"❌ <b>Помилка у файлі "
                            f"{current_number}</b>\n\n"
                            f"<code>{error}</code>\n\n"
                            "Переходжу до наступного відео."
                        ),
                    )

                    continue

                if not os.path.exists(out_path):
                    batch["failed"] += 1

                    await bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"❌ Файл {current_number}: "
                            "FFmpeg не створив результат.\n"
                            "Переходжу до наступного."
                        ),
                    )

                    continue

                output_file = FSInputFile(
                    out_path,
                    filename=(
                        f"unique_"
                        f"{uuid.uuid4().hex[:8]}.mp4"
                    ),
                )

                await bot.send_video(
                    chat_id=chat_id,
                    video=output_file,
                    caption=(
                        f"✅ <b>Готово "
                        f"{current_number}/{batch['total_received']}</b>"
                    ),
                    supports_streaming=True,
                )

                batch["processed"] += 1

            except Exception as e:

                batch["failed"] += 1

                await bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"❌ <b>Помилка у файлі "
                        f"{current_number}</b>\n\n"
                        f"<code>{str(e)}</code>\n\n"
                        "Переходжу до наступного."
                    ),
                )

            finally:

                remove_file(out_path)
                remove_file(local_path)

        batch = video_batches.get(uid)

        if batch:

            processed = batch["processed"]
            failed = batch["failed"]
            total = batch["total_received"]

            if status_message_id:
                try:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_message_id,
                        text=(
                            "✅ <b>Пачку завершено</b>\n\n"
                            f"Всього: <b>{total}</b>\n"
                            f"Готово: <b>{processed}</b>\n"
                            f"Помилок: <b>{failed}</b>"
                        ),
                    )
                except Exception:
                    pass

            video_batches.pop(uid, None)

    finally:

        processing_users.discard(uid)


# =========================================================
# IMAGE PROCESSING
# =========================================================

@dp.callback_query(F.data.startswith("im|"))
async def process_image(
    callback: CallbackQuery
):

    uid = callback.from_user.id

    if not is_allowed(uid):
        await callback.answer(
            "Доступ обмежений.",
            show_alert=True,
        )
        return

    try:
        _, item_id, mode = callback.data.split("|", 2)
    except ValueError:
        await callback.answer("Некоректна кнопка.", show_alert=True)
        return

    if mode not in {"metadata", "pixels"}:
        await callback.answer("Невідомий режим.", show_alert=True)
        return

    if not item_is_active(uid, item_id):
        await callback.answer(
            "Цей файл уже не активний.",
            show_alert=True,
        )
        return

    if uid in processing_users:
        await callback.answer(
            "Файл уже обробляється.",
            show_alert=True,
        )
        return

    item = active_item(uid)

    if item["type"] != "image":
        await callback.answer("Це не зображення.", show_alert=True)
        return

    item["status"] = "processing"
    processing_users.add(uid)

    await callback.answer()

    local_path = item["path"]
    out_path = None

    try:
        with Image.open(local_path) as img:

            has_alpha = (
                img.mode in ("RGBA", "LA")
                or "transparency" in img.info
            )

        output_extension = (
            "png"
            if has_alpha
            else "jpg"
        )

        out_path = os.path.join(
            TMP_DIR,
            f"image_{uid}_{uuid.uuid4().hex}.{output_extension}"
        )

        await callback.message.edit_text(
            "🖼 Обробляю зображення..."
        )

        if mode == "metadata":

            ok, error = await asyncio.to_thread(
                image_metadata_mode,
                local_path,
                out_path,
            )

        else:

            ok, error = await asyncio.to_thread(
                image_pixel_mode,
                local_path,
                out_path,
            )

        if not ok:

            await callback.message.edit_text(
                "❌ Помилка:\n\n"
                f"<code>{error}</code>"
            )
            return

        output_file = FSInputFile(
            out_path,
            filename=(
                f"unique_"
                f"{uuid.uuid4().hex[:8]}"
                f".{output_extension}"
            ),
        )

        await callback.message.answer_document(
            document=output_file,
            caption="✅ <b>Готово!</b>",
        )

        await callback.message.delete()

    except Exception as e:

        await callback.message.edit_text(
            "❌ <b>Помилка</b>\n\n"
            f"<code>{str(e)}</code>"
        )

    finally:

        if out_path:
            remove_file(out_path)

        await finish_current_item(uid)


# =========================================================
# OTHER
# =========================================================

@dp.message()
async def unsupported(
    message: Message
):

    if not is_allowed(
        message.from_user.id
    ):
        await access_denied(message)
        return

    await message.answer(
        "Надішли мені відео або фото.\n\n"
        "🎬 Відео — до 100 МБ\n"
        "🖼 JPG / PNG / WEBP\n\n"
        "Можна надсилати кілька відео підряд — "
        "вони обробляться однією пачкою "
        "з однаковими налаштуваннями."
    )


# =========================================================
# START
# =========================================================

async def main():

    if not BOT_TOKEN:
        raise SystemExit(
            "BOT_TOKEN не встановлений."
        )

    print(
        "===================================="
    )
    print("MEDIA UNIQUE BOT")
    print(
        "===================================="
    )
    print(
        f"Max file: {MAX_FILE_MB} MB"
    )
    print(
        f"Allowed users: "
        f"{len(ALLOWED_USERS) if ALLOWED_USERS else 'ALL'}"
    )
    print(
        f"Admin users: "
        f"{len(ADMIN_USERS)}"
    )
    print(
        f"Telegram API: {TELEGRAM_API_URL}"
    )
    print(
        f"File server: {FILE_SERVER_URL}"
    )
    print(
        "===================================="
    )

    try:

        await dp.start_polling(
            bot,
            allowed_updates=(
                dp.resolve_used_update_types()
            ),
        )

    finally:

        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
