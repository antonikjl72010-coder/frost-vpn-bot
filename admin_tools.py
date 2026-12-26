"""Admin tools for the Telegram bot."""
import asyncio
import json
import os
import secrets
from datetime import datetime, timezone, timedelta
from html import escape
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.constants import ParseMode
from telegram.ext import CommandHandler, CallbackQueryHandler, filters

def register(app, db, owner_id):
    def now(): return datetime.now(timezone.utc).isoformat()
    def admin(uid):
        if owner_id and str(uid)==str(owner_id): return True
        with db() as c:
            r=c.execute("SELECT role FROM app_admins WHERE user_id=?",(uid,)).fetchone()
        return bool(r and r["role"] in ("admin","senior_admin","deputy_owner","owner"))
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS community_admin_audit (
          id INTEGER PRIMARY KEY AUTOINCREMENT, actor INTEGER NOT NULL,
          action TEXT NOT NULL, detail TEXT NOT NULL, created TEXT NOT NULL);
        """)
    def audit(uid, action, detail):
        with db() as c:
            c.execute("INSERT INTO community_admin_audit(actor,action,detail,created) VALUES(?,?,?,?)",(uid,action,detail,now()))
    async def allowed(update):
        if admin(update.effective_user.id): return True
        await update.effective_message.reply_text("⛔ Нет доступа.")
        return False
    async def stats(update,context):
        if not await allowed(update): return
        with db() as c:
            users=c.execute("SELECT COUNT(*) FROM telegram_profiles").fetchone()[0]
            admins=c.execute("SELECT COUNT(*) FROM app_admins").fetchone()[0]
            draws=c.execute("SELECT COUNT(*) FROM giveaways WHERE status='open'").fetchone()[0]
            recent=c.execute("SELECT COUNT(*) FROM telegram_profiles WHERE updated_at>=?",((datetime.now(timezone.utc)-timedelta(days=7)).isoformat(),)).fetchone()[0]
        await update.effective_message.reply_text(f"📊 Статистика FrostVPN\n👤 Профилей: {users}\n🛡 Администраторов: {admins}\n🎁 Открытых розыгрышей: {draws}\n🕒 Профилей с обновлением за 7 дней: {recent}")
    async def search(update,context):
        if not await allowed(update): return
        if len(context.args)!=1:
            await update.effective_message.reply_text("Использование: /finduser ID или @username")
            return
        term=context.args[0].lstrip("@")
        with db() as c:
            if term.isdigit() and len(term)<=18:
                rows=c.execute("SELECT user_id,username,first_name FROM telegram_profiles WHERE user_id=? LIMIT 10",(int(term),)).fetchall()
            else:
                rows=c.execute("SELECT user_id,username,first_name FROM telegram_profiles WHERE username=? COLLATE NOCASE LIMIT 10",(term,)).fetchall()
        await update.effective_message.reply_text("\n".join(f"👤 {r['first_name'] or '—'} | @{r['username'] or '—'} | ID {r['user_id']}" for r in rows) or "Пользователь не найден.")
    async def history(update,context):
        if not await allowed(update): return
        with db() as c:
            rows=c.execute("SELECT * FROM community_admin_audit ORDER BY id DESC LIMIT 15").fetchall()
        await update.effective_message.reply_text("📜 История действий\n"+("\n".join(f"{r['created'][:19]} UTC | {r['actor']} | {r['action']} | {r['detail']}" for r in rows) or "Пусто."))
    async def broadcast(update,context):
        if not await allowed(update): return
        msg=" ".join(context.args).strip()
        if not msg or len(msg)>3500:
            await update.effective_message.reply_text("Использование: /broadcast текст новости (до 3500 символов)")
            return
        uid=update.effective_user.id
        token=secrets.token_hex(8)
        context.bot_data.setdefault("admin_broadcasts",{})[token]=(uid,msg)
        await update.effective_message.reply_text("📣 Предпросмотр рассылки:\n\n"+msg,
            reply_markup=K([[B("✅ Отправить всем",callback_data="admcast:yes:"+token),B("❌ Отмена",callback_data="admcast:no:"+token)]]))
    async def confirm(update,context):
        q=update.callback_query
        uid=q.from_user.id
        if not admin(uid):
            await q.answer("Нет доступа",show_alert=True); return
        _,action,token=q.data.split(":")
        pending=context.bot_data.setdefault("admin_broadcasts",{})
        item=pending.get(token)
        if not item or item[0]!=uid:
            await q.answer("Запрос устарел или недоступен",show_alert=True); return
        pending.pop(token)
        await q.answer()
        if action=="no":
            await q.edit_message_text("Рассылка отменена."); return
        await q.edit_message_text("📣 Рассылка запущена.")
        msg=item[1]
        with db() as c:
            ids=[r[0] for r in c.execute("SELECT user_id FROM telegram_profiles")]
            telegram_ids=[]
            for target in ids:
                c.execute(
                    "INSERT OR IGNORE INTO notification_preferences(user_id,telegram_enabled,app_enabled,updated_at) VALUES(?,1,1,?)",
                    (target,now())
                )
                pref=c.execute(
                    "SELECT telegram_enabled,app_enabled FROM notification_preferences WHERE user_id=?",
                    (target,)
                ).fetchone()
                if pref and pref["app_enabled"]:
                    c.execute(
                        "INSERT INTO notifications(user_id,category,title,message,created_at) VALUES(?,?,?,?,?)",
                        (target,"announcement","Новости FrostVPN",msg,now())
                    )
                if pref and pref["telegram_enabled"]:
                    telegram_ids.append(target)
        audit(uid,"broadcast_start",f"получателей: {len(ids)}")
        ok=failed=0
        for target in telegram_ids:
            try:
                await context.bot.send_message(chat_id=target,text="📣 Новости FrostVPN\n\n"+msg)
                ok+=1
            except Exception:
                failed+=1
            await asyncio.sleep(0.06)
        audit(uid,"broadcast_done",f"доставлено: {ok}, ошибок: {failed}")
        await context.bot.send_message(uid,f"📊 Рассылка завершена. Доставлено: {ok}, ошибок: {failed}.")

    async def news(update,context):
        if not await allowed(update): return
        chat_id = __import__("os").getenv("FROST_PUBLIC_NEWS_CHAT_ID", "").strip()
        if not chat_id:
            await update.effective_message.reply_text("⚠️ Не задан FROST_PUBLIC_NEWS_CHAT_ID в переменных окружения.")
            return
        msg = " ".join(context.args).strip()
        if not msg or len(msg)>3500:
            await update.effective_message.reply_text("Использование: /news текст новости (до 3500 символов)")
            return
        uid=update.effective_user.id
        token=secrets.token_hex(8)
        context.bot_data.setdefault("admin_channel_news",{})[token]=(uid,msg,chat_id)
        preview = "📰 Предпросмотр новости для канала:\n\n" + msg
        await update.effective_message.reply_text(
            preview,
            reply_markup=K([[B("✅ Опубликовать в канал",callback_data="admnews:yes:"+token),
                             B("❌ Отмена",callback_data="admnews:no:"+token)]])
        )
    def generate_news_with_openai(topic, api_key, model):
        """Generate a fact-conscious FrostVPN channel post with the OpenAI Responses API."""
        payload = {
            "model": model,
            "instructions": (
                "Ты редактор официального Telegram-канала FrostVPN. "
                "Создай одну готовую публикацию на русском языке по теме пользователя. "
                "Стиль: современный технологичный бренд, уверенный, дружелюбный, "
                "аккуратные эмодзи и понятная структура. Не добавляй выдуманные даты, "
                "цифры, ссылки, функции, тарифы или обещания. Не утверждай, что реальные "
                "VPN-подключения, VPN-трафик или реальные платежи работают: FrostVPN "
                "находится в демо-режиме, пока владелец проекта явно не сообщил обратное. "
                "Верни только текст публикации, без пояснений и кавычек. До 2500 символов."
            ),
            "input": topic,
            "max_output_tokens": 900,
        }
        request = Request(
            "https://api.openai.com/v1/responses",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=45) as response:
                data = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"OpenAI API вернул ошибку HTTP {error.code}: {detail}") from error
        except URLError as error:
            raise RuntimeError("Не удалось подключиться к OpenAI API.") from error

        result = data.get("output_text", "").strip()
        if not result:
            chunks = []
            for item in data.get("output", []):
                for part in item.get("content", []):
                    if part.get("type") == "output_text" and part.get("text"):
                        chunks.append(part["text"])
            result = "\n".join(chunks).strip()
        if not result:
            raise RuntimeError("OpenAI API не вернул текст публикации.")
        return result[:3500]

    async def draftnews(update,context):
        if not await allowed(update): return
        topic = " ".join(context.args).strip()
        if not topic or len(topic) > 1200:
            await update.effective_message.reply_text(
                "Использование: /draftnews тема новости\n"
                "Например: /draftnews Расскажи о новом интерфейсе FrostVPN 7.0"
            )
            return
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        if not api_key:
            await update.effective_message.reply_text(
                "⚠️ Не задан OPENAI_API_KEY в переменных окружения Bot-Hosting."
            )
            return
        model = os.getenv("FROST_OPENAI_MODEL", "gpt-4.1-mini").strip()
        status = await update.effective_message.reply_text("✍️ Готовлю черновик новости FrostVPN…")
        try:
            msg = await asyncio.to_thread(generate_news_with_openai, topic, api_key, model)
        except Exception as error:
            print(f"FrostVPN AI news draft failed: {error}")
            await status.edit_text(
                "❌ Не удалось подготовить новость. Проверь настройки OpenAI API и логи хостинга."
            )
            return

        chat_id = os.getenv("FROST_PUBLIC_NEWS_CHAT_ID", "").strip()
        if not chat_id:
            await status.edit_text("⚠️ Не задан FROST_PUBLIC_NEWS_CHAT_ID.")
            return
        uid = update.effective_user.id
        token = secrets.token_hex(8)
        context.bot_data.setdefault("admin_channel_news", {})[token] = (uid, msg, chat_id)
        preview = "📰 Черновик новости FrostVPN (создан ИИ):\n\n" + msg
        await status.edit_text(
            preview,
            reply_markup=K([[B("✅ Опубликовать в канал", callback_data="admnews:yes:"+token),
                             B("❌ Отмена", callback_data="admnews:no:"+token)]])
        )

    async def confirm_news(update,context):
        q=update.callback_query
        uid=q.from_user.id
        if not admin(uid):
            await q.answer("Нет доступа",show_alert=True); return
        _,action,token=q.data.split(":")
        pending=context.bot_data.setdefault("admin_channel_news",{})
        item=pending.get(token)
        if not item or item[0]!=uid:
            await q.answer("Запрос устарел или недоступен",show_alert=True); return
        pending.pop(token)
        await q.answer()
        if action=="no":
            await q.edit_message_text("Публикация отменена.")
            return
        _,msg,chat_id=item
        try:
            sent=await context.bot.send_message(
                chat_id=chat_id,
                text="📢 FrostVPN · Официальные новости\n\n"+msg,
                disable_web_page_preview=True,
            )
        except Exception as error:
            audit(uid,"channel_news_failed",str(error)[:300])
            await q.edit_message_text("❌ Не удалось опубликовать новость. Проверь FROST_PUBLIC_NEWS_CHAT_ID и права бота в публичном канале.")
            return
        audit(uid,"channel_news_published",f"message_id={sent.message_id}")
        await q.edit_message_text("✅ Новость опубликована в канале FrostVPN.")
    
    async def helpadmin(update,context):
        if not await allowed(update): return
        await update.effective_message.reply_text("🛡 Инструменты администратора\n/adminstats — статистика\n/finduser ID или @username — поиск\n/broadcast текст — рассылка с подтверждением\n/news текст — публикация готового текста в канал\n/draftnews тема — ИИ подготовит черновик новости с подтверждением\n/adminlog — история этих действий")
    for cmd,fn in (("admin",helpadmin),("adminstats",stats),("finduser",search),("broadcast",broadcast),("news",news),("draftnews",draftnews),("adminlog",history)):
        app.add_handler(CommandHandler(cmd,fn,filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(confirm,pattern=r"^admcast:(yes|no):[0-9a-f]+$"))
    app.add_handler(CallbackQueryHandler(confirm_news,pattern=r"^admnews:(yes|no):[0-9a-f]+$"))
