import asyncio
import html
import logging
import os
import random
import sqlite3
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
import aiohttp

TOKEN = os.getenv('BOT_TOKEN', '9090194410:AAEGGJE4H3KxhTSHDGEgZebGqNGaM5Z4Xso')
OWNER_ID = int(os.getenv('OWNER_ID', '8915989373'))
AI_KEY = os.getenv('GROQ_API_KEY', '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')
AI_MODEL = 'openai/gpt-oss-120b'
DB_PATH = os.getenv('BOT_DB', 'ksusha.db')

router = Router()
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript('''
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT,
    chat_id INTEGER,
    msg_id INTEGER,
    content TEXT,
    media_type TEXT,
    file_id TEXT
);
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    msg_id INTEGER,
    content TEXT,
    media_type TEXT,
    file_id TEXT
);
CREATE TABLE IF NOT EXISTS progress (
    user_id INTEGER PRIMARY KEY,
    question_id INTEGER,
    status TEXT,
    answer_chat INTEGER,
    answer_msg INTEGER
);
''')

for table in ('items', 'questions'):
    cols = [r['name'] for r in db.execute(f'PRAGMA table_info({table})').fetchall()]
    if 'content' not in cols:
        db.execute(f'ALTER TABLE {table} ADD COLUMN content TEXT')
    if 'media_type' not in cols:
        db.execute(f'ALTER TABLE {table} ADD COLUMN media_type TEXT')
    if 'file_id' not in cols:
        db.execute(f'ALTER TABLE {table} ADD COLUMN file_id TEXT')
db.commit()

def setting(key, default=''):
    row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row['value'] if row else default

def set_setting(key, value):
    db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, str(value)))
    db.commit()

async def safe_answer(c: CallbackQuery, text: str | None = None, show_alert: bool = False):
    try:
        await c.answer(text, show_alert=show_alert)
    except Exception:
        pass

def extract_media(m: Message):
    html_cap = m.html_text if (m.text or m.caption) else None
    if m.photo:
        return 'photo', m.photo[-1].file_id, html_cap
    if m.video:
        return 'video', m.video.file_id, html_cap
    if m.animation:
        return 'animation', m.animation.file_id, html_cap
    if m.sticker:
        return 'sticker', m.sticker.file_id, None
    if m.video_note:
        return 'video_note', m.video_note.file_id, None
    if m.voice:
        return 'voice', m.voice.file_id, html_cap
    if m.audio:
        return 'audio', m.audio.file_id, html_cap
    if m.document:
        return 'document', m.document.file_id, html_cap
    return None, None, html_cap

def add_item(kind, message: Message, custom_trigger=None):
    media_type, file_id, html_content = extract_media(message)
    if custom_trigger is not None:
        html_content = custom_trigger
    db.execute(
        'INSERT INTO items(kind, chat_id, msg_id, content, media_type, file_id) VALUES (?,?,?,?,?,?)',
        (kind, message.chat.id, message.message_id, html_content, media_type, file_id)
    )
    db.commit()

def count_items(kind):
    row = db.execute('SELECT COUNT(*) as cnt FROM items WHERE kind=?', (kind,)).fetchone()
    return row['cnt'] if row else 0

moment_history = {}
seen_media_groups = set()

def random_item(kind, user_id=None):
    if kind != 'moment':
        return db.execute(
            'SELECT * FROM items WHERE kind=? ORDER BY RANDOM() LIMIT 1',
            (kind,)
        ).fetchone()

    rows = db.execute(
        'SELECT * FROM items WHERE kind=?',
        (kind,)
    ).fetchall()

    if not rows:
        return None

    key = (kind, user_id)
    used = moment_history.setdefault(key, set())

    available = [r for r in rows if r['id'] not in used]

    if not available:
        used.clear()
        available = list(rows)

    row = random.choice(available)
    used.add(row['id'])
    return row

def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=c) for t, c in row] for row in rows])

MAIN = [[('📅 Даты', 'dates')], [('📸 Рандомные моменты', 'moments')], [('💌 Рандомный текст', 'facts')], [('❤️ Текст от егорки', 'egor')], [('📝 Пройти тест', 'quiz')]]
ADMIN = [[('Приветствие', 'a:start'), ('Дата общения', 'a:date_chat')], [('Дата отношений', 'a:date_love')], [('Добавить моментик', 'a:moment'), ('Добавить текст Егорки', 'a:egor')], [('Добавить вопрос', 'a:question')], [('Ответ: правильно', 'a:correct'), ('Ответ: неправильно', 'a:wrong')], [('Кастомный ответ', 'a:custom')], [('Очистить моменты', 'a:clear_moment'), ('Очистить тексты', 'a:clear_egor')], [('Очистить вопросы', 'a:clear_questions')]]
PROMPTS = {
    'start': 'Отправь новое приветствие: текст, фото, видео, GIF, стикер или кружочек. Премиум-эмодзи поддерживаются везде.',
    'date_chat': 'Отправь сообщение с датой начала общения (можно с премиум-эмодзи и фото).',
    'date_love': 'Отправь сообщение с датой начала отношений (можно с премиум-эмодзи и фото).',
    'moment': 'Выдели в галерее пачку фото/видео (по 10 штук подряд) и отправь сюда. Когда закончишь — нажми /done',
    'egor': 'Отправь свой текст, фото или видео для раздела «Текст от егорки» (с премиум-эмодзи).',
    'question': 'Отправь вопрос для теста (текст, фото или видео с премиум-эмодзи).',
    'correct': 'Отправь сообщение, которое получит Ксюша при правильном ответе.',
    'wrong': 'Отправь сообщение, которое получит Ксюша при неправильном ответе.',
    'custom': 'Отправь одним сообщением команду и ответ через |. Например:\n.ятебялюблю | Я тебя тоже очень люблю! ❤️'
}
MEDIA = ('photo', 'video', 'animation', 'sticker', 'video_note', 'document', 'audio', 'voice')

def is_media(m):
    return any(getattr(m, k, None) for k in MEDIA)

async def send_rich(bot: Bot, chat: int, media_type: str | None, file_id: str | None, html_content: str | None, markup=None, fallback_chat=None, fallback_msg=None):
    if media_type and file_id:
        senders = {
            'photo': bot.send_photo,
            'video': bot.send_video,
            'animation': bot.send_animation,
            'voice': bot.send_voice,
            'audio': bot.send_audio,
            'document': bot.send_document,
        }
        if media_type in senders:
            return await senders[media_type](
                chat,
                file_id,
                caption=html_content,
                parse_mode=ParseMode.HTML,
                reply_markup=markup
            )
        if media_type == 'sticker':
            return await bot.send_sticker(chat, file_id, reply_markup=markup)
        if media_type == 'video_note':
            return await bot.send_video_note(chat, file_id, reply_markup=markup)

    if html_content:
        return await bot.send_message(
            chat,
            html_content,
            parse_mode=ParseMode.HTML,
            reply_markup=markup
        )

    if fallback_chat and fallback_msg:
        try:
            return await bot.copy_message(chat, fallback_chat, fallback_msg, reply_markup=markup)
        except Exception:
            if markup:
                res = await bot.copy_message(chat, fallback_chat, fallback_msg)
                await bot.send_message(chat, 'Выбери действие:', reply_markup=markup)
                return res
            raise

async def saved_or_text(bot: Bot, chat: int, key: str, fallback: str, markup=None):
    m_type = setting(key + '_mtype')
    f_id = setting(key + '_fid')
    h_text = setting(key + '_html')

    if m_type or h_text:
        return await send_rich(bot, chat, m_type or None, f_id or None, h_text or None, markup=markup)

    value = setting(key)
    if value:
        a, b = map(int, value.split(':'))
        return await send_rich(bot, chat, None, None, None, markup=markup, fallback_chat=a, fallback_msg=b)

    return await bot.send_message(chat, fallback, reply_markup=markup, parse_mode=ParseMode.HTML)

async def show(message, text, rows):
    markup = kb(rows)
    try:
        await message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except Exception:
        await message.answer(text, reply_markup=markup, parse_mode=ParseMode.HTML)

async def menu(message):
    await saved_or_text(message.bot, message.chat.id, 'start', 'Привкд мая любимая ксюшечк', kb(MAIN))

class AdminInput(StatesGroup):
    waiting = State()

@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await menu(m)

@router.message(Command('id'))
async def my_id(m: Message):
    await m.answer(f'Твой Telegram ID: {m.from_user.id}')

@router.message(Command('cancel'))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    if m.from_user.id == OWNER_ID:
        await m.answer('Отменено.', reply_markup=kb(ADMIN))

@router.message(Command('admin'))
async def admin(m: Message, state: FSMContext):
    if m.from_user.id != OWNER_ID:
        return
    await state.clear()
    await m.answer('❤️ Админ-панель\nВыбери, что хочешь изменить.', reply_markup=kb(ADMIN))

@router.callback_query(F.data.startswith('a:'))
async def admin_action(c: CallbackQuery, state: FSMContext):
    if c.from_user.id != OWNER_ID:
        return await safe_answer(c, 'Нет доступа', show_alert=True)
    action = c.data.split(':', 1)[1]
    if action.startswith('clear_'):
        kind = action[6:]
        if kind == 'questions':
            db.execute('DELETE FROM questions')
            db.execute('DELETE FROM progress')
        elif kind in ('moment', 'egor'):
            db.execute('DELETE FROM items WHERE kind=?', (kind,))
        db.commit()
        await c.message.answer('Список очищен.', reply_markup=kb(ADMIN))
    elif action in PROMPTS:
        await state.set_state(AdminInput.waiting)
        await state.update_data(action=action)
        await c.message.answer(PROMPTS[action] + '\n\n/cancel — отмена')
    await safe_answer(c)

@router.message(AdminInput.waiting)
async def save_admin(m: Message, state: FSMContext):
    if m.from_user.id != OWNER_ID:
        return
    action = (await state.get_data()).get('action')
    text = m.text or m.caption or ''

    if action == 'custom':
        if '|' not in text:
            return await m.answer('Нужен формат: команда | ответ')
        trigger = text.split('|', 1)[0].strip()
        full_html = m.html_text or ''
        reply_html = full_html.split('|', 1)[1].strip() if '|' in full_html else ''
        if not trigger or not reply_html:
            return await m.answer('Команда и ответ не должны быть пустыми.')
        db.execute("DELETE FROM items WHERE kind='custom' AND content=?", (trigger.lower(),))
        add_item('custom', m, custom_trigger=trigger.lower())
        rowid = db.execute('SELECT last_insert_rowid()').fetchone()[0]
        set_setting('custom_' + str(rowid), reply_html)

    elif action == 'moment':
        if text == '/done':
            await state.clear()
            total = count_items('moment')
            return await m.answer(
                f'Готово! Всего в базе моментиков: {total} ❤️',
                reply_markup=kb(ADMIN)
            )

        if not is_media(m):
            return await m.answer('Отправь фото/видео пачкой из галереи или нажми /done')

        add_item(action, m)

        if m.media_group_id:
            if m.media_group_id not in seen_media_groups:
                seen_media_groups.add(m.media_group_id)
                if len(seen_media_groups) > 200:
                    seen_media_groups.clear()
                await asyncio.sleep(1.2)
                total = count_items('moment')
                await m.answer(
                    f'Пачка сохранена! 📸 Всего в базе: {total}\n'
                    'Кидай ещё или нажми /done'
                )
        else:
            total = count_items('moment')
            await m.answer(
                f'Моментик сохранён! 📸 Всего в базе: {total}\n'
                'Можешь выделить сразу несколько фото в галерее или нажать /done'
            )
        return

    elif action == 'egor':
        if not (text or is_media(m)):
            return await m.answer('Отправь текст или медиа.')
        add_item(action, m)

    elif action == 'question':
        if not (text or is_media(m)):
            return await m.answer('Отправь вопрос текстом или медиа.')
        media_type, file_id, html_content = extract_media(m)
        db.execute(
            'INSERT INTO questions(chat_id, msg_id, content, media_type, file_id) VALUES (?,?,?,?,?)',
            (m.chat.id, m.message_id, html_content, media_type, file_id)
        )
        db.commit()

    else:
        if not (text or is_media(m)):
            return await m.answer('Отправь текст или медиа.')
        media_type, file_id, html_content = extract_media(m)
        set_setting(action, f'{m.chat.id}:{m.message_id}')
        set_setting(action + '_mtype', media_type or '')
        set_setting(action + '_fid', file_id or '')
        set_setting(action + '_html', html_content or '')

    await state.clear()
    await m.answer('Сохранено! ❤️', reply_markup=kb(ADMIN))

@router.callback_query(F.data.in_({'home', 'dates', 'moments', 'facts', 'egor'}))
async def navigation(c: CallbackQuery):
    action = c.data
    if action == 'home':
        await c.message.answer('Главное меню:', reply_markup=kb(MAIN))
    elif action == 'dates':
        await show(c.message, '📅 Выбери дату:', [[('Дата начала общения', 'date_chat')], [('Дата начала отношений', 'date_love')], [('⬅️ Назад', 'home')]])
    else:
        labels = {
            'moments': ('📸 Рандомные моменты', '📸 Получить моментик', 'get_moment'),
            'facts': ('💌 Рандомный текст', '💌 Получить текст', 'get_fact'),
            'egor': ('❤️ Текст от егорки', '❤️ Получить текст', 'get_egor')
        }
        title, label, cmd = labels[action]
        await show(c.message, title, [[(label, cmd)], [('⬅️ Назад', 'home')]])
    await safe_answer(c)

@router.callback_query(F.data.in_({'date_chat', 'date_love'}))
async def dates(c: CallbackQuery):
    await saved_or_text(c.bot, c.from_user.id, c.data, 'Дата пока не добавлена.', kb([[('⬅️ К датам', 'dates')]]))
    await safe_answer(c)

@router.callback_query(F.data.in_({'get_moment', 'get_egor'}))
async def random_content(c: CallbackQuery):
    is_moment = c.data == 'get_moment'
    kind = 'moment' if is_moment else 'egor'
    if is_moment:
        nav_markup = kb([[('📸 Ещё моментик', 'get_moment')], [('⬅️ Назад', 'home')]])
    else:
        nav_markup = kb([[('⬅️ Назад', 'home')]])

    row = random_item(kind, c.from_user.id)
    if row:
        await send_rich(
            c.bot,
            c.from_user.id,
            row['media_type'],
            row['file_id'],
            row['content'],
            markup=nav_markup,
            fallback_chat=row['chat_id'],
            fallback_msg=row['msg_id']
        )
    else:
        await c.message.answer('Пока ничего не добавлено ❤️', reply_markup=kb([[('⬅️ Назад', 'home')]]))
    await safe_answer(c)

FALLBACK = [
    'Ксюшенька, я каждый день ловлю себя на мысли, как мне повезло встретить именно тебя. Рядом с тобой даже самый обычный день становится особенным и спокойным, а любые проблемы кажутся мелочью. Спасибо тебе за твою нежность, искренность и за то, что ты просто есть в моей жизни. ❤️',
    'Знаешь, Ксюша, мне безумно нравится в тебе абсолютно всё — от того, как ты смеёшься, до того, как тепло и бережно ты относишься ко мне. С тобой хочется делиться каждой новостью, строить планы и просто молчать рядом, зная, что мы понимаем друг друга без слов. Ты для меня самый родной и близкий человек. ✨',
    'Ксюша, ты удивительная девушка, которая умеет делать меня счастливым одним своим присутствием. Когда я думаю о тебе, внутри сразу становится очень тепло и спокойно, потому что я точно знаю, ради кого хочется становиться лучше. Очень сильно тебя люблю и ценю каждую минуту, проведённую вместе. 💕'
]

FACT_TOPICS = [
    'про то, как сильно меняется моё настроение в лучшую сторону, стоит мне только увидеть сообщение от неё',
    'про её голос, интонации и то, как приятно просто слушать её рассказы о чём угодно',
    'про ощущение полного уюта, спокойствия и доверия, которое появляется только рядом с ней',
    'про её глаза, взгляд и то, как в них можно утонуть с первой секунды',
    'про то, как сильно я скучаю по ней, даже если мы виделись или созванивались совсем недавно',
    'про её характер, доброту, искренность и умение поддержать в любой момент',
    'про её смех и милые привычки, которые я замечаю и обожаю больше всего на свете',
    'про то, как хочется строить с ней общие планы, мечтать и проживать вместе самые яркие моменты',
    'про благодарность судьбе за то, что мы встретились и стали друг для друга такими родными',
    'про её красоту — не только внешнюю, но и внутреннюю, от которой невозможно оторваться',
    'про то, как она вдохновляет меня становиться лучше, сильнее и внимательнее каждый день',
    'про маленькие детали в её поведении, которые делают её абсолютно неповторимой и самой любимой',
    'про то, как мне хочется оберегать её, радовать без повода и видеть её счастливой каждый день',
    'про наши тёплые воспоминания и моменты вдвоём, которые я перекручиваю в голове с улыбкой',
    'про то, что она для меня не просто любимая девушка, а лучший друг и самый близкий человек'
]

async def generate_fact():
    if not AI_KEY:
        return random.choice(FALLBACK)
    groq_url = 'https://' + 'api.' + 'groq.com' + '/openai/v1/chat/completions'
    topic = random.choice(FACT_TOPICS)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as session:
            async with session.post(
                groq_url,
                headers={'Authorization': 'Bearer ' + AI_KEY},
                json={
                    'model': AI_MODEL,
                    'messages': [
                        {
                            'role': 'system',
                            'content': (
                                'Ты пишешь искренние, глубокие и романтичные сообщения любимой девушке по имени Ксюша (можно называть Ксюша, Ксюшенька, родная, солнышко) от лица её парня (от первого лица: я, мне). '
                                'Объём текста: строго 3–5 связных, красивых предложений, не короче! '
                                'Пиши живым, тёплым, естественным разговорным языком без пафоса и стихов. '
                                'СТРОГО ЗАПРЕЩЕНО использовать заезженные шаблоны вроде «твоя улыбка словно утренний свет», «наполняет сердце теплом и радостью», «нежный луч солнца». '
                                'Без заголовков, кавычек и лишних пояснений — сразу сам текст, в конце можно добавить 1–2 подходящих эмодзи.'
                            )
                        },
                        {
                            'role': 'user',
                            'content': f'Напиши новое оригинальное признание для Ксюши {topic}.'
                        }
                    ],
                    'temperature': 1.0,
                    'presence_penalty': 0.7,
                    'frequency_penalty': 0.7
                }
            ) as response:
                response.raise_for_status()
                data = await response.json()
                return data['choices'][0]['message']['content'].strip()
    except Exception:
        logging.exception('AI unavailable')
        return random.choice(FALLBACK)

@router.callback_query(F.data == 'get_fact')
async def facts(c: CallbackQuery):
    await safe_answer(c)
    nav_markup = kb([[('💌 Ещё факт', 'get_fact')], [('⬅️ Назад', 'home')]])
    await c.message.answer(await generate_fact(), reply_markup=nav_markup)

async def send_question(bot, user_id, qid):
    row = db.execute('SELECT * FROM questions WHERE id=?', (qid,)).fetchone()
    if not row:
        db.execute("INSERT OR REPLACE INTO progress(user_id,status) VALUES (?,?)", (user_id, 'done'))
        db.commit()
        await bot.send_message(user_id, 'Ты прошла тест! ❤️', reply_markup=kb([[('⬅️ В меню', 'home')]]))
        return
    db.execute('INSERT OR REPLACE INTO progress(user_id,question_id,status) VALUES (?,?,?)', (user_id, qid, 'answer'))
    db.commit()
    await send_rich(
        bot,
        user_id,
        row['media_type'],
        row['file_id'],
        row['content'],
        fallback_chat=row['chat_id'],
        fallback_msg=row['msg_id']
    )
    await bot.send_message(user_id, 'Напиши свой ответ одним сообщением.')

@router.callback_query(F.data == 'quiz')
async def quiz(c: CallbackQuery):
    row = db.execute('SELECT id FROM questions ORDER BY id LIMIT 1').fetchone()
    if not row:
        await safe_answer(c, 'Тест пока не готов ❤️', show_alert=True)
        return
    await safe_answer(c)
    await send_question(c.bot, c.from_user.id, row['id'])

@router.callback_query(F.data.startswith('grade:'))
async def grade(c: CallbackQuery):
    if c.from_user.id != OWNER_ID:
        return await safe_answer(c, 'Нет доступа', show_alert=True)
    _, uid, qid, decision = c.data.split(':')
    uid, qid = int(uid), int(qid)
    row = db.execute('SELECT * FROM progress WHERE user_id=?', (uid,)).fetchone()
    if not row or row['question_id'] != qid or row['status'] != 'review':
        return await safe_answer(c, 'Этот ответ уже обработан.', show_alert=True)
    correct = decision == 'yes'
    if not correct:
        db.execute("UPDATE progress SET status='answer' WHERE user_id=?", (uid,))
        db.commit()
    try:
        await saved_or_text(c.bot, uid, 'correct' if correct else 'wrong', 'Правильно! ❤️' if correct else 'Попробуй ещё раз, солнышко ❤️')
        if correct:
            nxt = db.execute('SELECT id FROM questions WHERE id>? ORDER BY id LIMIT 1', (qid,)).fetchone()
            await send_question(c.bot, uid, nxt['id'] if nxt else -1)
    except Exception:
        logging.exception('Could not send grade')
        await safe_answer(c, 'Не удалось отправить ответ пользователю.', show_alert=True)
        return
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await safe_answer(c, 'Ответ отправлен!')

@router.message()
async def messages(m: Message):
    uid = m.from_user.id
    progress = db.execute('SELECT * FROM progress WHERE user_id=?', (uid,)).fetchone()
    if progress and progress['status'] == 'answer':
        qid = progress['question_id']
        if not (m.text or is_media(m)):
            return await m.answer('Отправь ответ текстом или медиа.')
        db.execute("UPDATE progress SET status='review',answer_chat=?,answer_msg=? WHERE user_id=?", (m.chat.id, m.message_id, uid))
        db.commit()
        try:
            await m.bot.send_message(OWNER_ID, f'Новый ответ от {html.escape(m.from_user.full_name)} (ID: {uid}), вопрос #{qid}:')
            await m.bot.copy_message(OWNER_ID, m.chat.id, m.message_id)
            await m.bot.send_message(OWNER_ID, 'Ответ верный?', reply_markup=kb([[('Правильно', f'grade:{uid}:{qid}:yes'), ('Неправильно', f'grade:{uid}:{qid}:no')]]))
            await m.answer('Ответ отправлен Егорке, жди проверки ❤️')
        except Exception:
            logging.exception('Owner notification failed')
            await m.answer('Не удалось доставить ответ владельцу.')
        return
    if progress and progress['status'] == 'review':
        return await m.answer('Егорка ещё проверяет твой ответ ❤️')
    if m.text:
        row = db.execute("SELECT id FROM items WHERE kind='custom' AND content=?", (m.text.strip().lower(),)).fetchone()
        if row:
            return await m.answer(setting('custom_' + str(row['id'])), parse_mode=ParseMode.HTML)
    await m.answer('Я не знаю такой команды ❤️', reply_markup=kb(MAIN))

async def main():
    if not TOKEN or TOKEN == 'ВСТАВЬ_ТОКЕН_СЮДА':
        print('Укажи BOT_TOKEN в начале файла или в переменных окружения.')
        return
    if not OWNER_ID:
        print('OWNER_ID не задан. Отправь боту /id, затем укажи свой ID и перезапусти.')

    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    while True:
        try:
            await dp.start_polling(bot)
        except Exception:
            logging.exception('Polling crashed, restarting in 5s...')
            await asyncio.sleep(5)

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
