"""Release notes shared by the Telegram bot and Mini App."""

CHANGELOG = (
    {
        "version": "6.3",
        "date": "2026-12-26",
        "title": "FrostVPN 6.3 — Winter Edition",
        "items": (
            "Добавлен раздел «Что нового» в главное меню Telegram-бота.",
            "Добавлена единая история обновлений для бота и Mini App.",
            "Добавлена публичная API-точка /changelog для отображения новостей проекта.",
            "Добавлена автоматическая проверка синтаксиса Python и JavaScript в GitHub Actions.",
            "Исправлен недостижимый фрагмент кода в обработчике профиля.",
            "Исправлено назначение тестового тарифа в админ-панели: срок, лимит, расход и бонусы обновляются одним действием.",
            "Исправлена ошибка HTTP-ответа в новостях администрации и восстановлена регистрация напоминаний команде.",
            "Mini App и панель управления получили единое зимнее оформление с мерцающими гирляндами по краям.",
        ),
    },
)


def get_changelog(limit=10):
    """Return a copy of the newest release notes."""
    safe_limit = max(1, min(int(limit), 20))
    return [
        {
            "version": entry["version"],
            "date": entry["date"],
            "title": entry["title"],
            "items": list(entry["items"]),
        }
        for entry in CHANGELOG[:safe_limit]
    ]
