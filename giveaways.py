"""Free, demo-only giveaways for the Telegram bot."""
import secrets
import os
from html import escape
from telegram.constants import ParseMode
from datetime import datetime, timezone
from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.ext import CommandHandler, CallbackQueryHandler

PRIZES = ["7 дней подписки", "14 дней подписки", "30 дней подписки", "90 дней подписки", "Mini", "Start", "Basic", "Plus", "Pro", "Pro+", "Ultra", "Ultra+", "Max"]
def register(app, db, owner_id):
    def now():
        return datetime.now(timezone.utc).isoformat()
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS giveaways (
          id INTEGER PRIMARY KEY AUTOINCREMENT, creator INTEGER NOT NULL,
          prize TEXT NOT NULL, winners_count INTEGER NOT NULL,
          status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS giveaway_entries (
          giveaway_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          winner INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(giveaway_id,user_id));
        """)
    def admin(uid):
        if str(uid) == str(owner_id) and owner_id:
            return True
        with db() as c:
            r = c.execute("SELECT role FROM app_admins WHERE user_id=?", (uid,)).fetchone()
        return bool(r and r["role"] in ("admin","senior_admin","deputy_owner","owner"))
    def kb(rows):
        return K([[B(t, callback_data=d) for t,d in row] for row in rows])
    async def show(q, text, rows):
        await q.edit_message_text(text, reply_markup=kb(rows))
    async def menu(update, context):
        uid = update.effective_user.id
        rows = [[("🎟 Открытые розыгрыши","give:list")]]
        if admin(uid):
            rows.append([("➕ Создать розыгрыш","give:new")])
            rows.append([("📋 Управление","give:manage")])
        await update.effective_message.reply_text("🎁 Розыгрыши FrostVPN\nУчастие бесплатное. Призы пока демонстрационные.", reply_markup=kb(rows))
    async def cb(update, context):
        q = update.callback_query
        uid = q.from_user.id
        parts = q.data.split(":")
        action = parts[1]
        privileged = action in ("new","prize","count","manage","finish")
        if privileged and not admin(uid):
            await q.answer("Нет доступа", show_alert=True)
            return
        await q.answer()
        back = [[("⬅️ Назад","give:home")]]
        if action == "home":
            rows = [[("🎟 Открытые розыгрыши","give:list")]]
            if admin(uid):
                rows += [[("➕ Создать","give:new")],[("📋 Управление","give:manage")]]
            await show(q,"🎁 Розыгрыши FrostVPN",rows)
        elif action == "new":
            rows = [[(p,"give:prize:"+str(i))] for i,p in enumerate(PRIZES)]
            await show(q,"🎁 Выбери награду:",rows+back)
        elif action == "prize" and len(parts)==3 and parts[2].isdigit() and int(parts[2]) < len(PRIZES):
            i = int(parts[2])
            rows = [[(str(n),"give:count:"+str(i)+":"+str(n)) for n in (1,2,3,5,10)]]
            await show(q,"Награда: "+PRIZES[i]+"\nСколько победителей? Выбор сразу публикует розыгрыш.",rows+back)
        elif action == "count" and len(parts)==4 and parts[2].isdigit() and parts[3].isdigit():
            i,n = int(parts[2]),int(parts[3])
            if i>=len(PRIZES) or n not in (1,2,3,5,10): return
            with db() as c:
                cur=c.execute("INSERT INTO giveaways(creator,prize,winners_count,created_at) VALUES(?,?,?,?)",(uid,PRIZES[i],n,now()))
                gid=cur.lastrowid
            channel = os.getenv("FROST_GIVEAWAY_CHANNEL_ID", "").strip()
            if not channel:
                await show(q, f"⚠️ Розыгрыш #{gid} создан, но канал не настроен: FROST_GIVEAWAY_CHANNEL_ID.", back)
                return
            try:
                me = await context.bot.get_me()
                url = f"https://t.me/{me.username}?start=give_{gid}"
                await context.bot.send_message(
                    chat_id=channel,
                    text=("❄️ <b>FROSTVPN</b> • 🎁 <b>РОЗЫГРЫШ</b>\n"
                          "━━━━━━━━━━━━━━━━━━━━\n\n"
                          f"🏆 <b>Приз:</b> {escape(PRIZES[i])}\n"
                          f"👥 <b>Победителей:</b> {n}\n"
                          f"🎟 <b>Номер:</b> #{gid}\n\n"
                          "✨ Участие бесплатное!\n"
                          "Нажми кнопку ниже, чтобы участвовать.\n\n"
                          "🧪 <i>Призы демонстрационные.</i>\n"
                          "━━━━━━━━━━━━━━━━━━━━\n💙 <b>FrostVPN</b>"),
                    parse_mode=ParseMode.HTML,
                    reply_markup=K([[B("🎉 Участвовать", url=url)]])
                )
                await show(q, f"✅ Розыгрыш #{gid} опубликован в канале!", back)
            except Exception:
                await show(q, f"⚠️ Розыгрыш #{gid} создан, но публикация не удалась. Проверь ID канала и права бота.", back)
        elif action in ("list","manage"):
            with db() as c:
                rows=c.execute("SELECT * FROM giveaways WHERE status='open' ORDER BY id DESC LIMIT 40").fetchall()
            buttons=[[(f"#{r['id']} · {r['prize']}","give:detail:"+str(r["id"]))] for r in rows]
            await show(q,"🎟 Открытые розыгрыши" if rows else "Открытых розыгрышей нет.",buttons+back)
        elif action in ("detail","join","finish") and len(parts)==3 and parts[2].isdigit():
            gid=int(parts[2])
            with db() as c:
                c.execute("BEGIN IMMEDIATE")
                r=c.execute("SELECT * FROM giveaways WHERE id=?",(gid,)).fetchone()
                if not r:
                    await show(q,"Розыгрыш не найден.",back)
                    return
                if action=="join" and r["status"]=="open":
                    c.execute("INSERT OR IGNORE INTO giveaway_entries(giveaway_id,user_id) VALUES(?,?)",(gid,uid))
                if action=="finish" and r["status"]=="open":
                    ids=[x["user_id"] for x in c.execute("SELECT user_id FROM giveaway_entries WHERE giveaway_id=?",(gid,))]
                    if ids:
                        for winner in secrets.SystemRandom().sample(ids,min(len(ids),r["winners_count"])):
                            c.execute("UPDATE giveaway_entries SET winner=1 WHERE giveaway_id=? AND user_id=?",(gid,winner))
                    c.execute("UPDATE giveaways SET status='finished' WHERE id=?",(gid,))
                r=c.execute("SELECT * FROM giveaways WHERE id=?",(gid,)).fetchone()
                entries=c.execute("SELECT user_id,winner FROM giveaway_entries WHERE giveaway_id=?",(gid,)).fetchall()
            msg=f"🎁 Розыгрыш #{gid}\nПриз: {r['prize']}\nМест: {r['winners_count']}\nУчастников: {len(entries)}\n"
            buttons=[]
            if r["status"]=="open":
                if not any(x["user_id"]==uid for x in entries):
                    buttons.append([("🎟 Участвовать","give:join:"+str(gid))])
                else: msg+="Ты участвуешь.\n"
                if admin(uid):
                    buttons.append([("🏁 Завершить и выбрать победителей","give:finish:"+str(gid))])
            else:
                winners=[str(x["user_id"]) for x in entries if x["winner"]]
                msg+="Завершён.\nПобедители (ID): "+(", ".join(winners) or "нет")
                msg+="\nПризы демонстрационные, автоматически не выдаются."
            await show(q,msg,buttons+back)
    async def start_giveaway(update, context):
        gid = int(context.args[0][5:])
        with db() as c:
            r = c.execute("SELECT * FROM giveaways WHERE id=?", (gid,)).fetchone()
        if not r or r["status"] != "open":
            await update.effective_message.reply_text("Розыгрыш не найден или уже завершён.")
            return
        await update.effective_message.reply_text(
            f"🎁 Розыгрыш #{gid}\n🏆 Приз: {r['prize']}\n👥 Победителей: {r['winners_count']}",
            reply_markup=kb([[("🎟 Участвовать","give:join:"+str(gid))]]))
    from telegram.ext import filters
    app.add_handler(CommandHandler("start", start_giveaway,
        filters=filters.Regex(r"^/start(?:@\w+)? give_\d+$")))
    app.add_handler(CommandHandler("giveaway",menu))
    app.add_handler(CallbackQueryHandler(cb,pattern=r"^give:"))
