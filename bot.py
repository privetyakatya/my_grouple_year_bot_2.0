#!/usr/bin/env python3
"""
bot.py — Telegram bot "Manga Year-in-Review".

Только полный отчёт (7 карточек). Сбор данных — в два этапа:

  Шаг 1. Пользователь присылает bookmarks_ALL.json → бот проверяет,
          подтверждает, просит второй файл.
  Шаг 2. Пользователь присылает tweets_ALL.json (обязательный)
          → бот строит 7 карточек и отправляет.

Состояние хранится в памяти (FSM). /start и /cancel сбрасывают его.

Commands:
  /start  — приветствие + начать отчёт
  /help   — как собрать данные (компьютер / телефон) + .js файлы
  /cancel — отменить начатый отчёт

All user-visible texts live in texts.py — edit that file to reword them.

Long-polling, stateless on disk. Reads BOT_TOKEN from the environment
(.env is loaded automatically via python-dotenv).
"""

import asyncio
import json
import logging
import os
import tempfile
import traceback

# Load .env BEFORE reading BOT_TOKEN, so local runs pick it up automatically.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # dotenv optional; env var may still be set (Railway, export, ...)

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    FSInputFile,
    Message,
)
from aiogram.utils.media_group import MediaGroupBuilder
from aiogram.client.default import DefaultBotProperties
# ============================================================
# сама добавила!!
# ============================================================

import compute_stats
import make_cards
import texts

# ============================================================
# CONFIG
# ============================================================
BOT_TOKEN = os.getenv('BOT_TOKEN', '').strip()
if not BOT_TOKEN:
    raise RuntimeError(
        'BOT_TOKEN не задан.\n'
        '  Локально: скопируй .env.example в .env и впиши токен от @BotFather.\n'
        '  На Railway: добавь переменную BOT_TOKEN в Settings → Variables.')

HERE = os.path.dirname(os.path.abspath(__file__))
BOOKMARKS_JS = os.path.join(HERE, 'collect_bookmarks_v6.js')
TWEETS_JS = os.path.join(HERE, 'collect_tweets.js')
BOOKMARKLET_FILE = os.path.join(HERE, 'collect_bookmarks_bookmarklet.txt')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(name)s: %(message)s',
)
log = logging.getLogger('yearbot')

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
# ============================================================
# 79 строку bot = Bot(BOT_TOKEN, default=ParseMode.HTML) заменила на bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
# ============================================================

# ============================================================
# FSM STATES — two-step file collection
# ============================================================
class Report(StatesGroup):
    awaiting_bookmarks = State()  # step 1: waiting for bookmarks_ALL.json
    awaiting_tweets = State()     # step 2: waiting for tweets_ALL.json


# ============================================================
# VALIDATION
# ============================================================
REQUIRED_BOOKMARK_FIELDS = {
    'bookmark_id', 'title', 'type', 'url', 'current_chapter',
    'rating', 'genres', 'status_code', 'status_label', 'work_status', 'page',
}
TWEET_FIELDS = {'work', 'vol', 'chap', 'comment', 'date'}


class ValidationError(Exception):
    """Raised when the user's file doesn't look right."""


def _read_json_bytes(data: bytes, filename: str):
    try:
        return json.loads(data.decode('utf-8-sig'))
    except UnicodeDecodeError:
        raise ValidationError(
            f'Не удалось прочитать {filename} как UTF-8. '
            f'Пересохрани файл в кодировке UTF-8.')
    except json.JSONDecodeError as e:
        raise ValidationError(
            f'{filename} — повреждённый JSON: {e.msg} (строка {e.lineno}).')


def validate_bookmarks(obj, filename='bookmarks_ALL.json'):
    if not isinstance(obj, dict):
        raise ValidationError(
            f'{filename}: верхний уровень должен быть объектом '
            f'({{username, avatar, total, items}}).')
    items = obj.get('items')
    if not isinstance(items, list):
        raise ValidationError(
            f'{filename}: нет поля "items" (список закладок).')
    if not items:
        raise ValidationError(f'{filename}: файл пуст (items = []).')
    bad = 0
    for it in items:
        if not isinstance(it, dict) or not REQUIRED_BOOKMARK_FIELDS.issubset(it.keys()):
            bad += 1
    if bad == len(items):
        raise ValidationError(
            f'{filename}: ни одна закладка не содержит нужных полей '
            f'({", ".join(sorted(REQUIRED_BOOKMARK_FIELDS))}).')
    if bad:
        log.warning('%s: %d/%d items missing fields (continuing)',
                    filename, bad, len(items))
    return obj


def validate_tweets(obj, filename='tweets_ALL.json'):
    """Accept either {"tweets":[...]} or a bare list. Return the list."""
    if isinstance(obj, dict):
        tweets = obj.get('tweets')
    else:
        tweets = obj
    if not isinstance(tweets, list):
        raise ValidationError(
            f'{filename}: ожидался список твитов (или объект с полем "tweets").')
    bad = 0
    for t in tweets:
        if not isinstance(t, dict) or not TWEET_FIELDS.issubset(t.keys()):
            bad += 1
    if bad == len(tweets):
        raise ValidationError(
            f'{filename}: ни один твит не содержит нужных полей '
            f'({", ".join(sorted(TWEET_FIELDS))}).')
    if bad:
        log.warning('%s: %d/%d tweets missing fields (continuing)',
                    filename, bad, len(tweets))
    return tweets


def looks_like_bookmarks(filename: str) -> bool:
    return 'bookmark' in filename.lower()


def looks_like_tweets(filename: str) -> bool:
    return 'tweet' in filename.lower() or 'twitt' in filename.lower()


# ============================================================
# CARD PIPELINE
# ============================================================
async def run_pipeline(bookmarks_obj, tweets_list):
    """Run compute_stats + generate_cards in a worker thread."""
    loop = asyncio.get_running_loop()

    def _work():
        tmpdir = tempfile.mkdtemp(prefix='yearbot_')
        stats = compute_stats.compute_stats(
            bookmarks_obj, tweets_list, profile_data=None,
            avatar_dir=tmpdir)
        cards_dir = os.path.join(tmpdir, 'cards')
        paths = make_cards.generate_cards(stats, cards_dir)
        return stats, paths, tmpdir

    return await loop.run_in_executor(None, _work)


# ============================================================
# SEND HELPERS
# ============================================================
async def send_cards(message: Message, paths):
    """Send up to 7 cards. Try a media group; fall back to one-by-one."""
    builder = MediaGroupBuilder(caption=texts.CARDS_CAPTION)
    for p in paths:
        builder.add_photo(media=FSInputFile(p))
    try:
        await message.answer_media_group(media_group=builder.build())
        return
    except Exception as e:
        log.warning('media group failed (%s); sending one-by-one', e)
    for i, p in enumerate(paths):
        try:
            caption = texts.CARDS_CAPTION if i == 0 else None
            await message.answer_photo(photo=FSInputFile(p), caption=caption)
        except Exception as e:
            log.error('failed to send card %s: %s', p, e)
            await message.answer(texts.CARD_SEND_FAILED.format(n=i + 1, err=e))


async def send_collector_scripts(message: Message):
    """Send the .js collector scripts + the bookmarklet file as documents."""
    files = [
        (BOOKMARKS_JS, 'collect_bookmarks_v6.js',
         '📚 Скрипт для сбора закладок (компьютер)'),
        (TWEETS_JS, 'collect_tweets.js',
         '💬 Скрипт для сбора комментариев (компьютер)'),
        (BOOKMARKLET_FILE, 'collect_bookmarks_bookmarklet.txt',
         '📱 Букмарклет для телефона'),
    ]
    for path, name, desc in files:
        if os.path.exists(path):
            try:
                await message.answer_document(
                    document=FSInputFile(path),
                    caption=f'{desc}\n<code>{name}</code>')
            except Exception as e:
                log.error('could not send %s: %s', name, e)
        else:
            log.warning('collector file missing: %s', path)


async def _download_document(doc) -> bytes:
    file_info = await bot.get_file(doc.file_id)
    data = await bot.download_file(file_info.file_path)
    return data.read()


def _bookmarks_count(obj) -> int:
    try:
        return len(obj.get('items', []))
    except Exception:
        return 0


def _tweets_count(lst) -> int:
    return len(lst) if isinstance(lst, list) else 0


# ============================================================
# HANDLERS — commands
# ============================================================
@dp.message(Command('start'))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Report.awaiting_bookmarks)
    await message.answer(texts.WELCOME)
    await message.answer(texts.ASK_BOOKMARKS)


@dp.message(Command('cancel'))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(texts.CANCELLED)


@dp.message(Command('help'))
async def cmd_help(message: Message):
    text = (texts.HELP_INTRO + '\n'
            + texts.HELP_DESKTOP_BOOKMARKS + '\n'
            + texts.HELP_DESKTOP_TWEETS + '\n'
            + texts.HELP_PHONE + '\n'
            + texts.HELP_END)
    await message.answer(text, disable_web_page_preview=True)
    await send_collector_scripts(message)


# ============================================================
# STEP 1 — awaiting bookmarks_ALL.json
# ============================================================
@dp.message(StateFilter(Report.awaiting_bookmarks), F.document)
async def step1_bookmarks(message: Message, state: FSMContext):
    doc = message.document
    fname = doc.file_name or ''
    if not looks_like_bookmarks(fname.lower()):
        await message.answer(
            texts.WRONG_FILE_NOT_BOOKMARKS.format(name=fname))
        return

    try:
        raw = await _download_document(doc)
    except Exception as e:
        await message.answer(
            texts.FILE_DOWNLOAD_FAILED.format(name=fname, err=e))
        return

    try:
        obj = _read_json_bytes(raw, fname)
        bookmarks_obj = validate_bookmarks(obj, fname)
    except ValidationError as e:
        await message.answer(f'❌ {e}')
        return

    # Store bookmarks in FSM, move to step 2
    await state.update_data(bookmarks_obj=bookmarks_obj,
                            bookmarks_name=fname)
    await state.set_state(Report.awaiting_tweets)

    await message.answer(
        texts.BOOKMARKS_RECEIVED.format(count=_bookmarks_count(bookmarks_obj)))


# ============================================================
# STEP 2 — awaiting tweets_ALL.json (both files required)
# ============================================================
@dp.message(StateFilter(Report.awaiting_tweets), F.document)
async def step2_tweets(message: Message, state: FSMContext):
    doc = message.document
    fname = doc.file_name or ''
    if not looks_like_tweets(fname.lower()):
        await message.answer(
            texts.WRONG_FILE_AWAITING_TWEETS.format(name=fname))
        return

    try:
        raw = await _download_document(doc)
    except Exception as e:
        await message.answer(
            texts.FILE_DOWNLOAD_FAILED.format(name=fname, err=e))
        return

    try:
        obj = _read_json_bytes(raw, fname)
        tweets_list = validate_tweets(obj, fname)
    except ValidationError as e:
        await message.answer(f'❌ {e}')
        return

    await message.answer(texts.TWEETS_RECEIVED.format(count=_tweets_count(tweets_list)))
    data = await state.get_data()
    # remove the inline keyboard from the previous step-2 prompt if still there
    await _build_and_send(message, data.get('bookmarks_obj'), tweets_list)
    await state.clear()


# ============================================================
# Build & send the cards
# ============================================================
async def _build_and_send(message: Message, bookmarks_obj, tweets_list):
    """Run the pipeline and reply with cards (or an error)."""
    progress = await message.answer(texts.PROGRESS)
    try:
        stats, paths, tmpdir = await run_pipeline(bookmarks_obj, tweets_list)
    except ValidationError as e:
        await progress.edit_text(f'❌ {e}')
        return
    except Exception as e:
        log.error('pipeline failed: %s\n%s', e, traceback.format_exc())
        await progress.edit_text(texts.PIPELINE_ERROR.format(err=e))
        return

    period = stats.get('period', {})
    meta = stats.get('meta', {})
    tw_in_period = meta.get('tweets_in_period', 0)
    summary = texts.DONE.format(
        bm=meta.get('bookmarks_total', 0),
        tw=tw_in_period,
        label=period.get('label', 'Итоги года'),
        range=period.get('range', ''))
    try:
        await progress.edit_text(summary)
    except Exception:
        pass

    await send_cards(message, paths)
    try:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)
    except Exception:
        pass


# ============================================================
# Fallback — documents sent outside the flow
# ============================================================
@dp.message(F.document)
async def document_outside_flow(message: Message, state: FSMContext):
    """A document arrived but the user is not in a step.
    Be friendly: if it's bookmarks, treat as step 1."""
    await state.clear()
    await state.set_state(Report.awaiting_bookmarks)
    await step1_bookmarks(message, state)


# ============================================================
# Fallback — any text that's not a command
# ============================================================
@dp.message(F.text)
async def text_fallback(message: Message, state: FSMContext):
    current = await state.get_state()
    if current == Report.awaiting_bookmarks.state:
        await message.answer(texts.ASK_BOOKMARKS)
    elif current == Report.awaiting_tweets.state:
        await message.answer(texts.WRONG_FILE_AWAITING_TWEETS.format(name=''))
    else:
        await message.answer(texts.DID_NOT_UNDERSTAND)


# ============================================================
# MAIN
# ============================================================
async def main():
    log.info('starting bot (long-polling)')
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info('bot stopped')
