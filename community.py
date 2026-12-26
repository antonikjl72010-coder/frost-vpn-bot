"""Community features. Demo points have no monetary value."""
from datetime import datetime, timezone
from html import escape
import secrets
from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.constants import ParseMode
from telegram.ext import CommandHandler, CallbackQueryHandler

def register(app, db, owner_id):
    def now():
        return datetime.now(timezone.utc)
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS community_users (
          user_id INTEGER PRIMARY KEY, referrer INTEGER, points INTEGER NOT NULL DEFAULT 0,
          last_daily TEXT, joined TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS community_promos (
          code TEXT PRIMARY KEY, points INTEGER NOT NULL, remaining INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS community_redemptions (
          code TEXT NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY(code,user_id));
        CREATE TABLE IF NOT EXISTS community_task_claims (
          user_id INTEGER NOT NULL, task_key TEXT NOT NULL, points INTEGER NOT NULL,
          claimed_at TEXT NOT NULL, PRIMARY KEY(user_id, task_key));
        """)
    def admin(uid):
        if owner_id and str(uid)==str(owner_id): return True
        with db() as c:
            r=c.execute("SELECT role FROM app_admins WHERE user_id=?",(uid,)).fetchone()
        return bool(r and r["role"] in ("admin","senior_admin","deputy_owner","owner"))
    def register_user(uid, ref=None):
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT OR IGNORE INTO community_users(user_id,joined) VALUES(?,?)",(uid,now().isoformat()))
            if ref and ref!=uid:
                c.execute("""UPDATE community_users SET referrer=? WHERE user_id=? AND referrer IS NULL
                    AND NOT EXISTS(SELECT 1 FROM community_users WHERE referrer=?)""",(ref,uid,uid))
    def referral(uid, args):
        # Only a new account can be referred; never overwrite existing attribution.
        ref=None
        if args and args[0].startswith("ref_") and args[0][4:].isdigit():
            ref=int(args[0][4:])
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            exists=c.execute("SELECT 1 FROM community_users WHERE user_id=?",(uid,)).fetchone()
            if not exists:
                valid=ref and ref!=uid and c.execute("SELECT 1 FROM community_users WHERE user_id=?",(ref,)).fetchone()
                c.execute("INSERT INTO community_users(user_id,referrer,joined) VALUES(?,?,?)",(uid,ref if valid else None,now().isoformat()))
                if valid:
                    c.execute("UPDATE community_users SET points=points+10 WHERE user_id=?",(ref,))
    async def profile(update,context):
        uid=update.effective_user.id
        register_user(uid)
        me=await context.bot.get_me()
        with db() as c:
            r=c.execute("SELECT * FROM community_users WHERE user_id=?",(uid,)).fetchone()
            count=c.execute("SELECT COUNT(*) n FROM community_users WHERE referrer=?",(uid,)).fetchone()["n"]
        msg=(f"❄️ <b>ПРОФИЛЬ FROSTVPN</b>\n━━━━━━━━━━━━━━━━━━━━\n"
             f"👤 {escape(update.effective_user.first_name)}\n🆔 <code>{uid}</code>\n"
             f"⭐ Демо-баллы: <b>{r['points']}</b>\n👥 Приглашено: <b>{count}</b>\n"
             f"🔗 <code>https://t.me/{me.username}?start=ref_{uid}</code>\n\n"
             "За нового приглашённого: 10 демо-баллов. Баллы не являются деньгами.")
        keyboard=K([[B("🎁 Ежедневный бонус",callback_data="community:daily")],
                    [B("🎟 Ввести промокод",callback_data="community:promo")]])
        if update.callback_query:
            await update.callback_query.edit_message_text(msg,parse_mode=ParseMode.HTML,reply_markup=keyboard)
        else:
            await update.effective_message.reply_text(msg,parse_mode=ParseMode.HTML,reply_markup=keyboard)
    async def cb(update,context):
        q=update.callback_query
        uid=q.from_user.id
        await q.answer()
        register_user(uid)
        if q.data=="community:daily":
            day=now().date().isoformat()
            with db() as c:
                cur=c.execute("UPDATE community_users SET points=points+5,last_daily=? WHERE user_id=? AND (last_daily IS NULL OR last_daily<>?)",(day,uid,day))
                ok=cur.rowcount
                if ok:
                    c.execute(
                        "INSERT OR IGNORE INTO community_task_claims(user_id,task_key,points,claimed_at) VALUES(?,?,?,?)",
                        (uid, f"daily:{day}", 5, now().isoformat()),
                    )
            await q.message.reply_text("🎁 +5 демо-баллов!" if ok else "Сегодня бонус уже получен. Следующий — после 00:00 UTC.")
        elif q.data=="community:promo":
            await q.message.reply_text("Введи промокод командой /promo КОД")
    async def promo(update,context):
        uid=update.effective_user.id
        register_user(uid)
        if len(context.args)!=1:
            await update.effective_message.reply_text("Использование: /promo КОД")
            return
        code=context.args[0].upper()[:64]
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            r=c.execute("SELECT * FROM community_promos WHERE code=? AND remaining>0",(code,)).fetchone()
            used=c.execute("SELECT 1 FROM community_redemptions WHERE code=? AND user_id=?",(code,uid)).fetchone()
            if r and not used:
                c.execute("INSERT INTO community_redemptions VALUES(?,?)",(code,uid))
                c.execute("UPDATE community_promos SET remaining=remaining-1 WHERE code=?",(code,))
                c.execute("UPDATE community_users SET points=points+? WHERE user_id=?",(r["points"],uid))
        await update.effective_message.reply_text(f"🎉 Начислено {r['points']} демо-баллов!" if r and not used else "Код недействителен, закончился или уже использован.")
    async def makepromo(update,context):
        if not admin(update.effective_user.id): return
        try:
            code,points,limit=context.args
            code=code.upper()
            points,limit=int(points),int(limit)
            if not code.isalnum() or len(code)>32 or not 1<=points<=10000 or not 1<=limit<=10000: raise ValueError()
        except ValueError:
            await update.effective_message.reply_text("Создание: /makepromo FROST 20 100")
            return
        with db() as c:
            cur=c.execute("INSERT OR IGNORE INTO community_promos VALUES(?,?,?)",(code,points,limit))
        await update.effective_message.reply_text("✅ Промокод создан." if cur.rowcount else "Такой код уже существует.")
    async def stats(update,context):
        if not admin(update.effective_user.id): return
        with db() as c:
            users=c.execute("SELECT COUNT(*) FROM community_users").fetchone()[0]
            refs=c.execute("SELECT COUNT(*) FROM community_users WHERE referrer IS NOT NULL").fetchone()[0]
            promos=c.execute("SELECT COUNT(*) FROM community_redemptions").fetchone()[0]
        await update.effective_message.reply_text(f"📊 Сообщество\nПрофилей: {users}\nПриглашений: {refs}\nАктиваций промокодов: {promos}")
    app.add_handler(CommandHandler("community",profile))
    app.add_handler(CommandHandler("promo",promo))
    app.add_handler(CommandHandler("makepromo",makepromo))
    app.add_handler(CommandHandler("community_stats",stats))
    app.add_handler(CallbackQueryHandler(cb,pattern=r"^community:"))
    return referral, profile
