"""Telegram-бот: присылаешь таблицу или данные — получаешь расчётные листы и рассылаешь их сотрудникам."""
import asyncio
import logging
import os
import uuid

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, ReplyKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from card import COMPANY, money, render
from payroll import (CITY_NAMES, KPI_PERCENT, POINTS, RATE, ROUND_TO, ParseError, find_period,
                     make_template, parse_table, parse_text)
from staff import Staff

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

TOKEN = os.environ["BOT_TOKEN"]
ALLOWED = [int(x) for x in os.getenv("ALLOWED_USERS", "").replace(" ", "").split(",") if x and x != "0"]
RUN_MINUTES = float(os.getenv("RUN_MINUTES", "0"))   # 0 = работать бесконечно
staff = Staff(ALLOWED[0]) if ALLOWED else None

HELP = (
    "<b>Таблицей:</b> пришли файл .xlsx (Файл \u2192 Скачать \u2192 Microsoft Excel). Читаю листы \u00abЗарплата спб\u00bb и \u00abЗарплата мск\u00bb. "
    "С каждого листа беру последний период; другой — напиши в подписи к файлу, например <code>15.07-31.07</code>.\n\n"
    "<b>Вручную:</b> первая строка — период, дальше по строке на человека:\n"
    "<code>1.09 – 15.09\n"
    "Даша Вр 28 0\n"
    "Оля П 80 41700\n"
    "Оля В 10 0\n"
    "Василина В 70 42120 оф 13593</code>\n"
    "Формат: имя, точка, часы, продажи. В конце можно добавить: <code>оф 13593</code> (оф зп), <code>опц 500</code> (штраф) или <code>опц -1000</code> (премия).\n"
    "Один человек на нескольких точках — несколько строк, соберу в одну карточку.\n\n"
    "Точки: " + ", ".join(f"{c} ({v[0]})" for c, v in POINTS.items()) + "\n"
    f"Ставка при ручном вводе {RATE} ₽/ч, КПИ {KPI_PERCENT}% от продаж, к выплате округляется вверх до {ROUND_TO}.\n\n"
    "<b>Рассылка:</b> выбери получателей, нажми «Добавить текст» и ответь на запрос бота. Проверь текст и подтверди отправку или отправь без текста.\n"
    "<b>Сотрудники</b> — кнопки внизу: «👥 Сотрудники» (список, удаление) и «➕ Добавить сотрудника».\n"
    "Каждый сотрудник должен один раз написать боту /start, иначе Telegram не даст ему написать."
)


def is_admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id in ALLOWED)


B_STAFF = "👥 Сотрудники"
B_ADD = "➕ Добавить сотрудника"
B_TEMPLATE = "📄 Шаблон таблицы"
B_HELP = "❓ Как пользоваться"
MENU = ReplyKeyboardMarkup([[B_STAFF, B_ADD], [B_TEMPLATE, B_HELP]], resize_keyboard=True, is_persistent=True)
STAFF_HINT = "✅ — подключён к рассылке, ⏳ — ещё не нажал /start.\nНажми на человека, чтобы удалить его."


CONFETTI = "5046509860389126442"   # эффект сообщения 🎉 (конфетти), работает только в личке


def payslip_caption(per, note=""):
    title = f"Расчётный лист {COMPANY} за {per}"
    return f"{title}\n\n{note}" if note else title


async def send_payslip(bot, chat, file_id, per, note=""):
    """Шлёт расчётный лист с конфетти. Если эффект не прошёл, шлёт без него."""
    caption = payslip_caption(per, note)
    try:
        return await bot.send_photo(chat, file_id, caption=caption, message_effect_id=CONFETTI)
    except BadRequest as e:
        if "effect" not in str(e).lower():
            raise
        log.warning("Эффект не прошёл (%s), шлю без него", e)
        return await bot.send_photo(chat, file_id, caption=caption)


def staff_kb():
    rows = []
    for key, rec in sorted(staff.data.items(), key=lambda kv: kv[1]["n"].lower()):
        mark = "✅" if rec.get("id") else "⏳"
        rows.append([InlineKeyboardButton(f"{mark} {rec['n']} — @{rec['u']}", callback_data=f"sdel:{key}"[:64])])
    rows.append([InlineKeyboardButton("➕ Добавить", callback_data="sadd:")])
    return InlineKeyboardMarkup(rows)


def staff_text():
    return f"Сотрудники ({len(staff.data)}):\n{STAFF_HINT}" if staff.data else "Список пуст."


async def show_staff(msg):
    await msg.reply_text(staff_text(), reply_markup=staff_kb())


async def ask_add(msg, context):
    context.user_data["await_add"] = True
    await msg.reply_html("Напиши имя (как в таблице) и @username, например:\n<code>Оля @olya</code>\n"
                         "Можно сразу несколько — по одному на строку. Передумал — напиши «отмена».")


async def add_from_text(update, context, text):
    if text.lower() in ("отмена", "cancel"):
        return await update.message.reply_text("Ок, отменил.", reply_markup=MENU)
    added, bad = [], []
    for line in filter(None, (l.strip() for l in text.splitlines())):
        parts = line.replace("—", " ").replace("-", " ").split()
        if len(parts) < 2 or not parts[-1].startswith("@"):
            bad.append(line)
            continue
        name = " ".join(parts[:-1])
        staff.add(name, parts[-1])
        added.append(f"{name} — {parts[-1]}")
    if added:
        await staff.save(context.bot)
    text = ""
    if added:
        text += "Добавил:\n" + "\n".join(added) + "\nПусть каждый напишет боту /start."
    if bad:
        context.user_data["await_add"] = True
        text += ("\n\n" if text else "") + "Не понял: " + "; ".join(bad) + "\nФормат: Имя @username (или «отмена»)"
    await update.message.reply_text(text, reply_markup=MENU)


async def on_staff_button(q, context, action, key):
    await q.answer()
    if action == "sadd":
        return await ask_add(q.message, context)
    rec = staff.data.get(key)
    if action == "sdel" and rec:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Да, удалить", callback_data=f"sdelok:{key}"[:64]),
                                    InlineKeyboardButton("Назад", callback_data="sback:")]])
        return await q.message.edit_text(f"Удалить {rec['n']} (@{rec['u']}) из рассылки?", reply_markup=kb)
    if action == "sdelok" and rec:
        staff.data.pop(key, None)
        await staff.save(context.bot)
    await q.message.edit_text(staff_text(), reply_markup=staff_kb())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if is_admin(update):
        if staff.register(user.username, update.effective_chat.id):
            await staff.save(context.bot)
        await update.message.reply_html(HELP, reply_markup=MENU)
        return
    if not ALLOWED:
        await update.message.reply_text(
            f"Бот ещё не настроен. Твой Telegram ID: {user.id}\n"
            "Добавь его в секрет ALLOWED_USERS на GitHub и перезапусти бота.")
        return
    name = staff.register(user.username, update.effective_chat.id)
    if name:
        await staff.save(context.bot)
        await update.message.reply_text(f"Привет, {name}! Сюда будут приходить твои расчётные листы {COMPANY}.")
        await context.bot.send_message(ALLOWED[0], f"✅ {name} (@{user.username}) подключился к рассылке")
    else:
        log.warning("Незнакомый пользователь %s @%s", user.id, user.username)
        await update.message.reply_text(
            "Этот бот присылает расчётные листы сотрудникам. Тебя пока нет в списке — "
            "напиши администратору, чтобы он добавил твой @username, и нажми /start ещё раз.")


async def template(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await update.message.reply_document(make_template(), filename="шаблон_выписки.xlsx")


async def cmd_staff(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    await show_staff(update.message)


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    args = context.args
    if len(args) < 2 or not args[-1].startswith("@"):
        await update.message.reply_html("Формат: <code>/add Имя @username</code>")
        return
    name = " ".join(args[:-1])
    staff.add(name, args[-1])
    await staff.save(context.bot)
    await update.message.reply_text(f"Добавил: {name} — {args[-1]}. Пусть напишет боту /start.")


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    name = " ".join(context.args)
    if staff.remove(name):
        await staff.save(context.bot)
        await update.message.reply_text(f"Удалил: {name}")
    else:
        await update.message.reply_text(f"Не нашёл: {name}")


async def process(update: Update, context, period, people, errors, mismatches):
    msg = update.message
    if errors:
        await msg.reply_text("⚠️ Не смог разобрать:\n" + "\n".join(errors[:25]))
    if not people:
        if not errors:
            await msg.reply_html("Не нашёл данных.\n\n" + HELP)
        return
    if not period:
        await msg.reply_html("Укажи период, например первой строкой: <code>1.09 – 15.09</code>")
        return
    if mismatches:
        await msg.reply_text("⚠️ Не сходится с колонкой «к выплате» в таблице:\n"
                             + "\n".join(mismatches[:25]) + "\nНа карточках — мой расчёт.")

    items = []   # (name, file_id)
    cards = [(p, render(p, p.period or period)) for p in people]
    for i in range(0, len(cards), 10):
        chunk = cards[i:i + 10]
        if len(chunk) == 1:
            p, png = chunk[0]
            sent = [await msg.reply_photo(png, caption=p.name)]
        else:
            sent = await msg.reply_media_group([InputMediaPhoto(png, caption=p.name) for p, png in chunk])
        for (p, _), m in zip(chunk, sent):
            items.append((p.name, m.photo[-1].file_id, p.period or period, p.city))

    bid = uuid.uuid4().hex[:8]
    context.bot_data.setdefault("batches", {})[bid] = {"period": period, "items": items}
    total = sum(p.payout for p in people)
    await msg.reply_text(f"Готово, карточек: {len(people)} ({period})\nВсего к выплате: {money(total)}",
                         reply_markup=send_kb(bid, items))


def send_kb(bid, items):
    """Кнопки рассылки: всем, и отдельно по городам, если в выписке есть оба."""
    def btn(label, scope):
        sel = [it for it in items if scope == "all" or it[3] == scope]
        ready = sum(1 for it in sel if staff.chat_for(it[0]))
        return InlineKeyboardButton(f"{label} ({ready} из {len(sel)})", callback_data=f"ask:{bid}:{scope}")
    rows = [[btn("\U0001F4E4 Разослать всем", "all")]]
    cities = [c for c in CITY_NAMES if any(it[3] == c for it in items)]
    if len(cities) > 1:
        rows.append([btn(f"Только {CITY_NAMES[c]}", c) for c in cities])
    rows.append([InlineKeyboardButton("\U0001F464 Отправить одному", callback_data=f"one:{bid}")])
    return InlineKeyboardMarkup(rows)


def people_kb(bid, items):
    """Список людей из выписки: нажал — отправить лист только ему."""
    rows, row = [], []
    for i, it in enumerate(items):
        mark = "" if staff.chat_for(it[0]) else "⏳ "
        row.append(InlineKeyboardButton(mark + it[0], callback_data=f"p1:{bid}:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("Закрыть", callback_data=f"no:{bid}")])
    return InlineKeyboardMarkup(rows)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await start(update, context)
    text = update.message.text.strip()
    if await handle_note(update.message, context, text):
        return
    if text == B_STAFF:
        return await show_staff(update.message)
    if text == B_ADD:
        return await ask_add(update.message, context)
    if text == B_TEMPLATE:
        return await template(update, context)
    if text == B_HELP:
        return await update.message.reply_html(HELP, reply_markup=MENU)
    if context.user_data.pop("await_add", False):
        return await add_from_text(update, context, text)
    await process(update, context, *parse_text(update.message.text))


async def on_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    doc = update.message.document
    try:
        data = bytes(await (await doc.get_file()).download_as_bytearray())
        want = find_period(update.message.caption or "")
        result = parse_table(doc.file_name or "", data, want)
    except ParseError as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    except Exception:
        log.exception("Ошибка чтения файла")
        await update.message.reply_text("⚠️ Не смог прочитать файл. Проверь, что это .xlsx или .csv")
        return
    await process(update, context, *result)


def confirmation(d):
    note = d["note"]
    uid = d["id"]
    text = d["summary"]
    rows = []
    if d["ready"]:
        text += "\n\n" + ("Текст под листом:\n" + note if note else "Без дополнительного текста")
        rows.append([InlineKeyboardButton("✏️ Изменить текст" if note else "✏️ Добавить текст",
                                          callback_data=f"note:{uid}")])
        if note:
            rows[-1].append(InlineKeyboardButton("Убрать текст", callback_data=f"clear:{uid}"))
        rows.append([InlineKeyboardButton("✅ Отправить" if note else "✅ Отправить без текста",
                                          callback_data=f"go:{uid}")])
    rows.append([InlineKeyboardButton("Назад" if d["single"] else "Отмена", callback_data=f"cancel:{uid}")])
    return text, InlineKeyboardMarkup(rows)


async def handle_note(msg, context, text):
    reply = msg.reply_to_message
    if not reply or reply.from_user is None or reply.from_user.id != context.bot.id:
        return False
    if not (reply.text or "").startswith("Текст к расчётному листу"):
        return False
    drafts = context.user_data.get("drafts", {})
    d = next((v for v in drafts.values() if v["chat"] == msg.chat_id
              and v.get("prompt") == reply.message_id), None)
    if not d:
        await msg.reply_text("Этот запрос устарел. Нажми «Добавить текст» в нужной рассылке.")
        return True
    if not text or len(text.encode("utf-16-le")) // 2 > d["limit"]:
        prompt = await msg.reply_text(f"Текст к расчётному листу. Пришли от 1 до {d['limit']} знаков в ответ.",
                                      reply_markup=ForceReply())
        d["prompt"] = prompt.message_id
        return True
    preview, kb = confirmation(dict(d, note=text))
    # Убираем кнопки у предыдущей версии перед показом нового текста.
    await context.bot.edit_message_reply_markup(chat_id=d["chat"], message_id=d["message"], reply_markup=None)
    sent = await msg.reply_text(preview, reply_markup=kb)
    d.update(note=text, message=sent.message_id, prompt=None)
    return True


async def draft_action(q, context, action, uid):
    drafts = context.user_data.get("drafts", {})
    d = drafts.get(uid)
    if not d or (d["chat"], d["message"]) != (q.message.chat_id, q.message.message_id):
        return await q.answer("Подтверждение устарело. Выбери получателей заново.", show_alert=True)
    single = d["single"]
    bid = d["bid"]
    items = context.bot_data["batches"][bid]["items"]
    if action == "note":
        await q.answer()
        prompt = await q.message.reply_text(
            f"Текст к расчётному листу. Ответь на это сообщение (до {d['limit']} знаков).\n"
            + d["summary"].split("\n")[0] + "\nПеред отправкой покажу текст для проверки.",
            reply_markup=ForceReply())
        d["prompt"] = prompt.message_id
        return
    if action == "clear":
        await q.answer()
        preview, kb = confirmation(dict(d, note=""))
        await q.message.edit_text(preview, reply_markup=kb)
        d.update(note="", prompt=None)
        return
    if action == "cancel":
        await q.answer("Отменено")
        drafts.pop(uid)
        if single:
            return await q.message.edit_text("Кому отправить?", reply_markup=people_kb(bid, items))
        return await q.message.edit_reply_markup(None)

    if not d["ready"] or any(staff.chat_for(name) != chat for name, _, _, chat in d["ready"]):
        return await q.answer("Получатели изменились. Выбери их заново.", show_alert=True)
    await q.answer("Отправляю…")
    drafts.pop(uid)
    await q.message.edit_reply_markup(None)
    ok, fail = [], []
    for name, file_id, per, chat in d["ready"]:
        try:
            await send_payslip(context.bot, chat, file_id, per, d["note"])
            ok.append(name)
        except Exception as e:
            log.warning("Не отправилось %s: %s", name, e)
            fail.append(name)
        await asyncio.sleep(0.1)
    if single:
        text = f"📨 Отправлено: {ok[0]}" if ok else f"Не удалось отправить {fail[0]}"
        return await q.message.edit_text(text + "\n\nКому ещё?", reply_markup=people_kb(bid, items))
    text = f"📨 Отправлено{d['where']}: {len(ok)}"
    if fail:
        text += "\nНе удалось (возможно, заблокировали бота): " + ", ".join(fail)
    if d["missing"]:
        text += "\nНе отправлено (нет в базе): " + ", ".join(d["missing"])
    await q.message.reply_text(text)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(update):
        return await q.answer()
    action, _, bid = q.data.partition(":")
    if action.startswith("s"):
        return await on_staff_button(q, context, action, bid)
    if action in ("note", "clear", "cancel", "go"):
        return await draft_action(q, context, action, bid)
    bid, _, scope = bid.partition(":")
    batch = context.bot_data.get("batches", {}).get(bid)
    if not batch:
        return await q.answer("Бот перезапускался — пришли таблицу ещё раз", show_alert=True)
    if action == "no":
        await q.answer("Отменено")
        return await q.message.edit_reply_markup(None)
    if action == "one":
        await q.answer()
        return await q.message.reply_text("Кому отправить? (⏳ — ещё не нажал /start или нет в списке)",
                                          reply_markup=people_kb(bid, batch["items"]))
    single = action == "p1"
    if single and scope.isdigit() and int(scope) < len(batch["items"]):
        items = [batch["items"][int(scope)]]
        where = ""
    elif action == "ask" and (scope == "all" or scope in CITY_NAMES):
        items = [it for it in batch["items"] if scope == "all" or it[3] == scope]
        where = "" if scope == "all" else f" ({CITY_NAMES[scope]})"
    else:
        return await q.answer("Выбери получателей заново", show_alert=True)
    ready, missing = [], []
    for name, file_id, per, _ in items:
        chat = staff.chat_for(name)
        if chat:
            ready.append((name, file_id, per, chat))
        else:
            missing.append(name)
    if single and missing:
        return await q.answer(f"{missing[0]} ещё не нажал(а) /start или нет в списке сотрудников", show_alert=True)
    await q.answer()
    summary = (f"Отправить лист за {items[0][2]}: {items[0][0]}?" if single else
               f"Отправить расчётные листы за {batch['period']}{where}: {len(ready)} чел.?")
    if missing:
        summary += "\n\nНе получат (нет в списке сотрудников или не нажали /start):\n" + ", ".join(missing)
    uid = uuid.uuid4().hex
    limit = min((1024 - len(payslip_caption(per).encode("utf-16-le")) // 2 - 2
                 for _, _, per, _ in ready), default=0)
    d = dict(id=uid, bid=bid, single=single, summary=summary, where=where, ready=ready,
             missing=missing, note="", limit=limit, chat=q.message.chat_id)
    preview, kb = confirmation(d)
    send = q.message.edit_text if single else q.message.reply_text
    sent = await send(preview, reply_markup=kb)
    d["message"] = sent.message_id
    context.user_data.setdefault("drafts", {})[uid] = d


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    log.error("Ошибка: %s", context.error)


async def post_init(app: Application):
    if staff:
        await staff.load(app.bot)
        if not staff.loaded:
            await app.bot.send_message(ALLOWED[0], "⚠️ Не смог загрузить базу сотрудников из репозитория. "
                                       "Рассылка работает, но изменения в списке не сохранятся до перезапуска.")
    if RUN_MINUTES > 0:
        log.info("Бот остановится через %s мин (следующий запуск подхватит)", RUN_MINUTES)
        asyncio.get_running_loop().call_later(RUN_MINUTES * 60, app.stop_running)


def main():
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("template", template))
    app.add_handler(CommandHandler("staff", cmd_staff))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.Document.ALL, on_file))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    log.info("Бот запущен, админов: %d", len(ALLOWED))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
