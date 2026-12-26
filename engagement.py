"""User engagement: verified demo tasks, levels, and points history."""
from datetime import datetime, timezone
from flask import jsonify, request

LEVELS = [
    {"name": "Новичок", "min": 0},
    {"name": "Ледяной стажёр", "min": 25},
    {"name": "Исследователь", "min": 75},
    {"name": "Эксперт Frost", "min": 150},
    {"name": "Легенда Frost", "min": 300},
]

def calculate_streak(claim_dates, today):
    """Count consecutive UTC daily claims, allowing today's claim to be pending."""
    from datetime import date, timedelta
    days = set()
    for value in claim_dates:
        try:
            days.add(date.fromisoformat(str(value)))
        except (TypeError, ValueError):
            continue
    cursor = date.fromisoformat(today)
    if cursor not in days:
        cursor -= timedelta(days=1)
    streak = 0
    while cursor in days:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def register(api, db_connection, verify_telegram_init_data):
    with db_connection() as connection:
        connection.executescript("""
        CREATE TABLE IF NOT EXISTS community_points_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            points_delta INTEGER NOT NULL, title TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_community_ledger_user
            ON community_points_ledger(user_id, id DESC);
        CREATE TABLE IF NOT EXISTS community_task_claims (
            user_id INTEGER NOT NULL, task_key TEXT NOT NULL, points INTEGER NOT NULL,
            claimed_at TEXT NOT NULL, PRIMARY KEY(user_id, task_key)
        );
        CREATE TRIGGER IF NOT EXISTS community_points_update_ledger
        AFTER UPDATE OF points ON community_users
        WHEN NEW.points <> OLD.points
        BEGIN
            INSERT INTO community_points_ledger(user_id, points_delta, title, created_at)
            VALUES (NEW.user_id, NEW.points - OLD.points,
                CASE WHEN NEW.points > OLD.points THEN 'Начисление демо-баллов'
                     ELSE 'Изменение демо-баллов' END,
                strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'));
        END;
        """)
    tasks = [
        {"key":"daily","title":"Ежедневный бонус","description":"+5 баллов за вход сегодня","reward":5},
        {"key":"invite_one","title":"Первый друг","description":"Пригласи одного друга в FrostVPN","reward":20},
        {"key":"invite_five","title":"Своя команда","description":"Пригласи пять друзей","reward":50},
        {"key":"promo","title":"Охотник за бонусами","description":"Активируй хотя бы один промокод","reward":15},
        {"key":"demo_order","title":"Знакомство с тарифами","description":"Создай первый демонстрационный заказ","reward":10},
        {"key":"streak_seven","title":"Неделя во льду","description":"Собери серию ежедневных бонусов 7 дней подряд","reward":40},
    ]

    @api.route("/webapp/community", methods=["POST", "OPTIONS"])
    def webapp_community():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        user = verify_telegram_init_data(body.get("initData", ""))
        if user is None:
            return jsonify({"error":"invalid_or_expired_init_data"}), 401
        user_id = int(user["id"])
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        today = now.date().isoformat()
        action = str(body.get("action", "list")).strip().lower()

        with db_connection() as connection:
            if action == "claim":
                connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT OR IGNORE INTO community_users(user_id, joined) VALUES(?, ?)",
                (user_id, now_text),
            )
            if action == "claim":
                task_key = str(body.get("task", "")).strip()
                task = next((item for item in tasks if item["key"] == task_key), None)
                if task is None:
                    return jsonify({"error":"unknown_task"}), 400
                claim_key = f"daily:{today}" if task_key == "daily" else task_key
                if connection.execute(
                    "SELECT 1 FROM community_task_claims WHERE user_id=? AND task_key=?",
                    (user_id, claim_key),
                ).fetchone():
                    return jsonify({"error":"already_claimed"}), 409
                profile = connection.execute(
                    "SELECT points,last_daily FROM community_users WHERE user_id=?", (user_id,)
                ).fetchone()
                referrals = connection.execute(
                    "SELECT COUNT(*) FROM community_users WHERE referrer=?", (user_id,)
                ).fetchone()[0]
                promo_count = connection.execute(
                    "SELECT COUNT(*) FROM promo_redemptions WHERE user_id=?", (user_id,)
                ).fetchone()[0]
                order_count = connection.execute(
                    "SELECT COUNT(*) FROM test_payments WHERE user_id=?", (user_id,)
                ).fetchone()[0]
                claim_dates = [row["day"] for row in connection.execute(
                    """SELECT substr(task_key, 7) AS day FROM community_task_claims
                       WHERE user_id=? AND task_key LIKE 'daily:%' ORDER BY day DESC""",
                    (user_id,),
                ).fetchall()]
                streak_days = calculate_streak(claim_dates, today)
                eligible = {
                    "daily": profile["last_daily"] != today,
                    "invite_one": referrals >= 1,
                    "invite_five": referrals >= 5,
                    "promo": promo_count >= 1,
                    "demo_order": order_count >= 1,
                    "streak_seven": streak_days >= 7,
                }[task_key]
                if not eligible:
                    return jsonify({"error":"task_not_completed"}), 409
                if task_key == "daily":
                    connection.execute(
                        "UPDATE community_users SET points=points+?,last_daily=? WHERE user_id=?",
                        (task["reward"], today, user_id),
                    )
                else:
                    connection.execute(
                        "UPDATE community_users SET points=points+? WHERE user_id=?",
                        (task["reward"], user_id),
                    )
                connection.execute(
                    "INSERT INTO community_task_claims(user_id,task_key,points,claimed_at) VALUES(?,?,?,?)",
                    (user_id, claim_key, task["reward"], now_text),
                )
                return jsonify({"ok":True,"task":task_key,"points_added":task["reward"],
                                "points":int(profile["points"])+task["reward"]}), 200

            profile = connection.execute(
                "SELECT points,last_daily FROM community_users WHERE user_id=?", (user_id,)
            ).fetchone()
            referrals = connection.execute(
                "SELECT COUNT(*) FROM community_users WHERE referrer=?", (user_id,)
            ).fetchone()[0]
            promo_count = connection.execute(
                "SELECT COUNT(*) FROM promo_redemptions WHERE user_id=?", (user_id,)
            ).fetchone()[0]
            order_count = connection.execute(
                "SELECT COUNT(*) FROM test_payments WHERE user_id=?", (user_id,)
            ).fetchone()[0]
            claim_dates = [row["day"] for row in connection.execute(
                """SELECT substr(task_key, 7) AS day FROM community_task_claims
                   WHERE user_id=? AND task_key LIKE 'daily:%' ORDER BY day DESC""",
                (user_id,),
            ).fetchall()]
            streak_days = calculate_streak(claim_dates, today)
            claimed_rows = connection.execute(
                "SELECT task_key FROM community_task_claims WHERE user_id=?", (user_id,)
            ).fetchall()
            daily_claim_count = connection.execute(
                "SELECT COUNT(*) FROM community_task_claims WHERE user_id=? AND task_key LIKE 'daily:%'",
                (user_id,),
            ).fetchone()[0]
            ledger = connection.execute(
                "SELECT points_delta,title,created_at FROM community_points_ledger WHERE user_id=? ORDER BY id DESC LIMIT 30",
                (user_id,),
            ).fetchall()
            payments = connection.execute(
                "SELECT plan_title,amount_rub,status,created_at FROM test_payments WHERE user_id=? ORDER BY id DESC LIMIT 30",
                (user_id,),
            ).fetchall()

        points = int(profile["points"])
        level_index = max(i for i, level in enumerate(LEVELS) if points >= level["min"])
        current_level = LEVELS[level_index]
        next_level = LEVELS[level_index+1] if level_index+1 < len(LEVELS) else None
        progress = 100 if next_level is None else min(100, round(
            (points-current_level["min"])/(next_level["min"]-current_level["min"])*100))
        claimed = {row["task_key"] for row in claimed_rows}
        achievements = [
            {"key":"first_step","icon":"❄️","title":"Первый лёд",
             "description":"Набери первые 5 демо-баллов","unlocked":points >= 5},
            {"key":"daily_three","icon":"📅","title":"Ритм зимы",
             "description":"Забери ежедневный бонус 3 раза","unlocked":daily_claim_count >= 3},
            {"key":"team_one","icon":"👥","title":"Командный игрок",
             "description":"Пригласи первого участника","unlocked":referrals >= 1},
            {"key":"team_five","icon":"🤝","title":"Своя команда",
             "description":"Пригласи 5 участников","unlocked":referrals >= 5},
            {"key":"promo_explorer","icon":"🎟️","title":"Исследователь бонусов",
             "description":"Активируй демонстрационный промокод","unlocked":promo_count >= 1},
            {"key":"frost_legend","icon":"🏆","title":"Легенда Frost",
             "description":"Достигни 300 демо-баллов","unlocked":points >= 300},
            {"key":"streak_seven","icon":"🔥","title":"Семь дней подряд",
             "description":"Получи ежедневный бонус 7 дней подряд","unlocked":streak_days >= 7},
            {"key":"team_ten","icon":"🚀","title":"Капитан сообщества",
             "description":"Пригласи 10 участников","unlocked":referrals >= 10},
        ]
        task_state = []
        for task in tasks:
            claim_key = f'daily:{today}' if task["key"] == "daily" else task["key"]
            if task["key"] == "daily":
                eligible = profile["last_daily"] != today
            elif task["key"] == "invite_one":
                eligible = referrals >= 1
            elif task["key"] == "invite_five":
                eligible = referrals >= 5
            elif task["key"] == "promo":
                eligible = promo_count >= 1
            elif task["key"] == "streak_seven":
                eligible = streak_days >= 7
            else:
                eligible = order_count >= 1
            already_received = claim_key in claimed or (task["key"] == "daily" and profile["last_daily"] == today)
            task_state.append({**task,"completed":bool(eligible or already_received),
                "claimed":bool(already_received),"claimable":bool(eligible and not already_received)})
        history = [
            {"type":"points","title":row["title"],"detail":f'{row["points_delta"]:+d} демо-баллов',
             "created_at":row["created_at"]} for row in ledger
        ]
        history.extend({"type":"demo_order","title":"Демонстрационный заказ",
            "detail":f'{row["plan_title"]} · {row["amount_rub"]} ₽ · {row["status"]} · деньги не списаны',
            "created_at":row["created_at"]} for row in payments)
        history.sort(key=lambda item:item["created_at"] or "", reverse=True)
        return jsonify({"points":points,"referrals":int(referrals),"level":current_level["name"],
            "level_min":current_level["min"],"next_level":next_level,"progress":progress,
            "tasks":task_state,"achievements":achievements,
            "streak_days":streak_days,
            "achievement_count":sum(1 for item in achievements if item["unlocked"]),
            "history":history[:40],"demo_only":True}), 200
