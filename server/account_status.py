"""账号登录状态的统一判断，页面和状态提醒使用同一套规则。"""

STATUS_LABELS = {"online": "登录", "offline": "未登录"}


def account_login_status(row, now: int) -> str:
    return "online" if row["logged_in"] else "offline"
