"""Free, demo-only giveaways for the Telegram bot."""
import asyncio
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from html import escape
from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.constants import ParseMode
from telegram.ext import CommandHandler, CallbackQueryHandler, filters

PRIZES = ["7 дней подписки", "14 дней подписки", "30 дней подписки", "90 дней подписки", "Mini", "Start", "Basic", "Plus", "Pro", "Pro+", "Ultra", "Ultra+", "Max"]
DURATIONS = {"1 час": 1, "1 день": 24, "3 дня": 72, "7 дней": 168}
log = logging.getLogger(__name__)

THEMES = {"frost": "❄️ FROSTVPN • РОЗЫГРЫШ", "gold": "🏆 FROSTVPN • ПРИЗОВОЙ РОЗЫГРЫШ", "night": "🌙 FROSTVPN • РОЗЫГРЫШ"}

def announcement(r):
    heading = THEMES.get(r["theme"], THEMES["frost"])
    end = datetime.fromisoformat(r["ends_at"]).strftime("%d.%m.%Y %H:%M UTC")
    extra = escape(r["custom_text"] or "")
    return (f"<b>{heading}</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
            f"🏆 <b>Приз:</b> {escape(r['prize'])}\n👥 <b>Победителей:</b> {r['winners_count']}\n"
            f"🎟 <b>Номер:</b> #{r['id']}\n⏳ <b>До:</b> {end}\n"
            + (f"\n{extra}\n" if extra else "")
            + "\n✨ Участие бесплатное!\n🧪 <i>Призы демонстрационные.</i>\n━━━━━━━━━━━━━━━━━━━━")

def register(app, db, owner_id):
    def now():
        return datetime.now(timezone.utc)
    def channel():
        return os.getenv("FROST_GIVEAWAY_CHANNEL_ID", "").strip()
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
        cols = {r["name"] for r in c.execute("PRAGMA table_info(giveaways)")}
        for name, typ in (("ends_at","TEXT"),("result_pending","INTEGER NOT NULL DEFAULT 0"),("channel_id","TEXT"),("announce_pending","INTEGER NOT NULL DEFAULT 0"),("theme","TEXT NOT NULL DEFAULT 'frost'"),("custom_text","TEXT NOT NULL DEFAULT ''")):
            if name not in cols:
                c.execute(f"ALTER TABLE giveaways ADD COLUMN {name} {typ}")
    def admin(uid):
        if owner_id and str(uid) == str(owner_id):
            return True
        with db() as c:
            r = c.execute("SELECT role FROM app_admins WHERE user_id=?", (uid,)).fetchone()
            return bool(r and r["role"] in ("admin","senior_admin","deputy_owner","owner"))
    def kb(rows):
        return K([[B(t, callback_data=d) for t,d in row] for row in rows])
    back = [[("⬅️ Назад","give:home")]]
    async def show(q, msg, rows):
        await q.edit_message_text(msg, reply_markup=kb(rows))
    def deadline(r):
        if not r["ends_at"]:
            return "Без таймера"
        return datetime.fromisoformat(r["ends_at"]).strftime("%d.%m.%Y %H:%M UTC")
    def finish(gid, cancel=False):
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            r = c.execute("SELECT * FROM giveaways WHERE id=?", (gid,)).fetchone()
            if not r or r["status"] != "open":
                return False
            if not cancel:
                ids = [x["user_id"] for x in c.execute("SELECT user_id FROM giveaway_entries WHERE giveaway_id=?", (gid,))]
                for uid in secrets.SystemRandom().sample(ids, min(len(ids), r["winners_count"])):
                    c.execute("UPDATE giveaway_entries SET winner=1 WHERE giveaway_id=? AND user_id=?", (gid,uid))
            c.execute("UPDATE giveaways SET status=?, result_pending=1 WHERE id=?", ("cancelled" if cancel else "finished",gid))
        return True
    async def publish_results(bot):
        with db() as c:
            pending = c.execute("SELECT * FROM giveaways WHERE result_pending=1").fetchall()
        for r in pending:
            dest = r["channel_id"] or channel()
            if not dest:
                continue
            with db() as c:
                entries = c.execute("SELECT user_id,winner FROM giveaway_entries WHERE giveaway_id=?", (r["id"],)).fetchall()
            winners = [f'<a href="tg://user?id={int(x["user_id"])}">Победитель {i+1}</a>' for i,x in enumerate(x for x in entries if x["winner"])]
            heading = "❌ РОЗЫГРЫШ ОТМЕНЁН" if r["status"] == "cancelled" else "🏆 ИТОГИ РОЗЫГРЫША"
            msg = (f"❄️ <b>FROSTVPN</b> • <b>{heading}</b>\n"
                   f"━━━━━━━━━━━━━━━━━━━━\n\n🎁 <b>Приз:</b> {escape(r['prize'])}\n"
                   f"🎟 <b>Номер:</b> #{r['id']}\n👥 <b>Участников:</b> {len(entries)}\n")
            if r["status"] == "finished":
                msg += "\n🏅 <b>Победители:</b>\n" + ("\n".join(winners) or "Нет участников") + "\n"
            msg += "\n🧪 <i>Призы демонстрационные.</i>\n━━━━━━━━━━━━━━━━━━━━"
            try:
                await bot.send_message(chat_id=dest, text=msg, parse_mode=ParseMode.HTML)
                with db() as c:
                    c.execute("UPDATE giveaways SET result_pending=0 WHERE id=?", (r["id"],))
            except Exception:
                log.exception("Could not publish giveaway %s results; will retry", r["id"])
    async def publish_new(bot):
        with db() as c:
            rows = c.execute("SELECT * FROM giveaways WHERE announce_pending=1 AND status='open'").fetchall()
        for r in rows:
            try:
                me = await bot.get_me()
                url = f"https://t.me/{me.username}?start=give_{r['id']}"
                end = datetime.fromisoformat(r["ends_at"]).strftime("%d.%m.%Y %H:%M UTC")
                await bot.send_message(chat_id=r["channel_id"], parse_mode=ParseMode.HTML,
                    text=announcement(r),
                    reply_markup=K([[B("🎉 Участвовать", url=url)]]))
                with db() as c:
                    c.execute("UPDATE giveaways SET announce_pending=0 WHERE id=?", (r["id"],))
            except Exception:
                log.exception("Could not announce giveaway %s; will retry", r["id"])
    async def tick(bot):
        await publish_new(bot)
        with db() as c:
            due = c.execute("SELECT id FROM giveaways WHERE status='open' AND ends_at IS NOT NULL AND ends_at<=?", (now().isoformat(),)).fetchall()
        for r in due:
            finish(r["id"])
        await publish_results(bot)
    async def worker():
        while True:
            try:
                await tick(app.bot)
            except Exception:
                log.exception("Giveaway timer failed")
            await asyncio.sleep(30)
    previous_init = app.post_init
    previous_stop = app.post_stop
    task = None
    async def startup(application):
        nonlocal task
        if previous_init:
            await previous_init(application)
        task = asyncio.create_task(worker())
    async def shutdown(application):
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if previous_stop:
            await previous_stop(application)
    app.post_init = startup
    app.post_stop = shutdown
    async def menu(update, context):
        rows = [[("🎟 Открытые розыгрыши","give:list")]]
        if admin(update.effective_user.id):
            rows += [[("➕ Создать","give:new")],[("📋 Управление","give:manage")]]
        await update.effective_message.reply_text("🎁 Розыгрыши FrostVPN\nУчастие бесплатное. Призы демонстрационные.", reply_markup=kb(rows))
    async def cb(update, context):
        q = update.callback_query
        uid = q.from_user.id
        p = q.data.split(":")
        action = p[1]
        privileged = ("new","prize","count","duration","manage","finish","cancel","confirm","repeat")
        if action in privileged and not admin(uid):
            await q.answer("Нет доступа", show_alert=True)
            return
        await q.answer()
        if action == "home":
            rows = [[("🎟 Открытые розыгрыши","give:list")]]
            if admin(uid):
                rows += [[("➕ Создать","give:new")],[("📋 Управление","give:manage")]]
            await show(q,"🎁 Розыгрыши FrostVPN",rows)
        elif action == "new":
            await show(q,"🎁 Выбери награду:",[[(v,"give:prize:"+str(i))] for i,v in enumerate(PRIZES)]+back)
        elif action == "prize" and len(p)==3 and p[2].isdigit() and int(p[2])<len(PRIZES):
            i=int(p[2])
            await show(q,"Награда: "+PRIZES[i]+"\nСколько победителей?",[[(str(n),f"give:count:{i}:{n}") for n in (1,2,3,5,10)]]+back)
        elif action == "count" and len(p)==4 and p[2].isdigit() and p[3].isdigit():
            i,n=int(p[2]),int(p[3])
            if i>=len(PRIZES) or n not in (1,2,3,5,10): return
            await show(q,"⏳ Выбери длительность. После выбора розыгрыш опубликуется.",[[(v,f"give:duration:{i}:{n}:{h}")] for v,h in DURATIONS.items()]+back)
        elif action == "duration" and len(p)==5 and all(x.isdigit() for x in p[2:]):
            i,n,h=map(int,p[2:])
            if i>=len(PRIZES) or n not in (1,2,3,5,10) or h not in DURATIONS.values(): return
            await create(q,context,uid,PRIZES[i],n,h)
        elif action in ("list","manage"):
            with db() as c:
                rows=c.execute("SELECT * FROM giveaways " + ("" if action=="manage" else "WHERE status='open' ") + "ORDER BY id DESC LIMIT 40").fetchall()
            await show(q,"📋 Розыгрыши" if rows else "Розыгрышей нет.",[[(f"#{r['id']} · {r['prize']} · {r['status']}","give:detail:"+str(r["id"]))] for r in rows]+back)
        elif action in ("detail","join","participants","finish","cancel","confirm","repeat") and len(p)==3 and p[2].isdigit():
            gid=int(p[2])
            with db() as c:
                r=c.execute("SELECT * FROM giveaways WHERE id=?",(gid,)).fetchone()
            if not r:
                await show(q,"Розыгрыш не найден.",back)
                return
            if action=="repeat":
                await create(q,context,uid,r["prize"],r["winners_count"],24)
                return
            if action=="cancel":
                await show(q,"Отменить розыгрыш? Участники не получат приз.",[[("❌ Да, отменить",f"give:confirm:{gid}")]]+back)
                return
            if action in ("finish","confirm"):
                finish(gid,action=="confirm")
                await publish_results(context.bot)
            with db() as c:
                c.execute("BEGIN IMMEDIATE")
                r=c.execute("SELECT * FROM giveaways WHERE id=?",(gid,)).fetchone()
                if action=="join" and r["status"]=="open" and (not r["ends_at"] or datetime.fromisoformat(r["ends_at"])>now()):
                    c.execute("INSERT OR IGNORE INTO giveaway_entries(giveaway_id,user_id) VALUES(?,?)",(gid,uid))
                entries=c.execute("SELECT user_id,winner FROM giveaway_entries WHERE giveaway_id=?",(gid,)).fetchall()
            msg=f"🎁 Розыгрыш #{gid}\n🏆 Приз: {r['prize']}\n👥 Мест: {r['winners_count']}\n🎟 Участников: {len(entries)}\n⏳ До: {deadline(r)}\n"
            buttons=[]
            if r["status"]=="open":
                if any(x["user_id"]==uid for x in entries):
                    msg+="✅ Ты участвуешь.\n"
                else:
                    buttons.append([("🎟 Участвовать",f"give:join:{gid}")])
                buttons.append([("👥 Участники",f"give:participants:{gid}")])
                if admin(uid):
                    buttons += [[("🏁 Завершить",f"give:finish:{gid}")],[("❌ Отменить",f"give:cancel:{gid}")]]
            else:
                msg+="❌ Отменён.\n" if r["status"]=="cancelled" else "🏁 Завершён.\n"
                winners=[str(x["user_id"]) for x in entries if x["winner"]]
                if winners: msg+="Победители (ID): "+", ".join(winners)+"\n"
                if admin(uid): buttons.append([("🔁 Повторить",f"give:repeat:{gid}")])
            if action=="participants":
                msg+="\nКоличество участников: "+str(len(entries))
            await show(q,msg,buttons+back)
    async def create(q,context,uid,prize,n,h):
        dest=channel()
        if not dest:
            await show(q,"⚠️ Сначала настрой FROST_GIVEAWAY_CHANNEL_ID.",back)
            return
        end=(now()+timedelta(hours=h)).isoformat()
        with db() as c:
            cur=c.execute("INSERT INTO giveaways(creator,prize,winners_count,created_at,ends_at,channel_id,status) VALUES(?,?,?,?,?,?,?)",(uid,prize,n,now().isoformat(),end,dest,"open"))
            gid=cur.lastrowid
        try:
            me=await context.bot.get_me()
            url=f"https://t.me/{me.username}?start=give_{gid}"
            await context.bot.send_message(chat_id=dest,parse_mode=ParseMode.HTML,
                text=(f"❄️ <b>FROSTVPN</b> • 🎁 <b>РОЗЫГРЫШ</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
                      f"🏆 <b>Приз:</b> {escape(prize)}\n👥 <b>Победителей:</b> {n}\n"
                      f"🎟 <b>Номер:</b> #{gid}\n⏳ <b>До:</b> {datetime.fromisoformat(end).strftime('%d.%m.%Y %H:%M UTC')}\n\n"
                      "✨ Участие бесплатное!\n🧪 <i>Призы демонстрационные.</i>\n━━━━━━━━━━━━━━━━━━━━"),
                reply_markup=K([[B("🎉 Участвовать",url=url)]]))
        except Exception:
            log.exception("Giveaway publication failed")
            with db() as c:
                c.execute("UPDATE giveaways SET status='cancelled' WHERE id=?",(gid,))
            await show(q,f"⚠️ Не удалось опубликовать #{gid}. Проверь канал и права бота.",back)
            return
        await show(q,f"✅ Розыгрыш #{gid} опубликован!",back)
    async def start_giveaway(update,context):
        gid=int(context.args[0][5:])
        with db() as c:
            r=c.execute("SELECT * FROM giveaways WHERE id=?",(gid,)).fetchone()
        if not r or r["status"]!="open" or (r["ends_at"] and datetime.fromisoformat(r["ends_at"])<=now()):
            await update.effective_message.reply_text("Розыгрыш не найден или уже завершён.")
            return
        await update.effective_message.reply_text(f"🎁 Розыгрыш #{gid}\n🏆 Приз: {r['prize']}\n⏳ До: {deadline(r)}",
            reply_markup=kb([[("🎟 Участвовать",f"give:join:{gid}")],[("👥 Участники",f"give:participants:{gid}")]]))
    app.add_handler(CommandHandler("start",start_giveaway,filters=filters.Regex(r"^/start(?:@\w+)? give_\d+$")))
    app.add_handler(CommandHandler("giveaway",menu))
    app.add_handler(CallbackQueryHandler(cb,pattern=r"^give:"))
