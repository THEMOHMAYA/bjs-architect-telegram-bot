import os
import sys
import io
import re
import html
import time
import threading
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
import config
from ai_engine import ai_engine
import database

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')

bot = telebot.TeleBot(config.TELEGRAM_BOT_TOKEN, threaded=True)

CHANNEL_USERNAME = "@frozentools"
CHANNEL_URL = "https://t.me/frozentools"
OWNER_HANDLE = "@moh_maya_official"
ADMIN_IDS = {5311223486}
env_admins = os.getenv("ADMIN_IDS", "")
for _aid in env_admins.split(","):
    _aid = _aid.strip()
    if _aid.lstrip("-").isdigit():
        ADMIN_IDS.add(int(_aid))

# Interactive admin flow states: {admin_user_id: {"action": str, ...}}
ADMIN_STATES = {}

# Buffer for multi-part split messages (>4096 chars pasted in Telegram)
PROMPT_BUFFER = {}
PROMPT_BUFFER_LOCK = threading.Lock()


# ---------- HELPERS & AUTH ----------

def is_admin_user(user_id: int, username: str = None) -> bool:
    if user_id in ADMIN_IDS:
        return True
    uname = (username or "").lstrip("@").lower()
    if uname and uname == OWNER_HANDLE.lstrip("@").lower():
        return True
    db_user = database.get_user_by_identifier(str(user_id))
    if db_user and (db_user.get("username") or "").lstrip("@").lower() == OWNER_HANDLE.lstrip("@").lower():
        return True
    return False


def format_limit(limit_val: int) -> str:
    return "Unlimited ♾️" if limit_val < 0 else str(limit_val)


def get_platform_label(mode: str) -> str:
    return "⚡ TelebotCreator (TPY - Python)" if mode == "tbc" else "🌐 Bots.Business (BJS - JavaScript)"


def classify_request_type(prompt: str) -> str:
    """
    Distinguish between 'fix' (debugging existing code/errors) and 'gen' (creating new bots/features).
    """
    low = prompt.lower()

    strong_fix_signals = [
        "traceback", "syntaxerror", "typeerror", "referenceerror", "attributeerror",
        "keyerror", "nameerror", "indentationerror", "json parsing error",
        "unexpected token", "cannot read propert", "is not defined", "bad request:",
        "error code:", "invalid json:", "fix this code", "fix my code", "fix code",
        "fix krdo", "fix kardo", "solve kardo", "solve krdo",
        "solve this error", "error aa raha", "error aaya", "ye error", "code fix",
        "broken code", "not working", "kaam nhi", "kam nahi", "nhi chal", "nahi chal"
    ]
    if any(sig in low for sig in strong_fix_signals):
        return "fix"

    # Check if the user pasted code + mentions fixing/error without asking to build a brand-new bot
    has_code_markers = bool(
        re.search(r'(```|Api\.|Bot\.|User\.|Libs\.|bot\.replyText|def\s+\w+|function\s*\(|const\s+\w+\s*=|let\s+\w+\s*=|import\s+\w+)', prompt)
    )
    has_creation_intent = any(w in low for w in [
        "create a ", "create ", "bana kar do", "banao", "make a ", "make me",
        "build a ", "generate a ", "new bot", "mujhe ek"
    ])
    has_fix_words = any(w in low for w in ["error", "fix", "bug", "debug", "solve", "issue"])

    if has_code_markers and has_fix_words and not has_creation_intent:
        return "fix"
    if has_fix_words and not has_creation_intent:
        return "fix"
    return "gen"


def get_welcome_text(user_id: int) -> str:
    current_mode = database.get_user_platform(user_id)
    mode_label = get_platform_label(current_mode)
    return (
        "<b>🤖 Multi-Platform Bot Architect & Code Fixer!</b>\n\n"
        f"🎯 <b>Active Platform Mode:</b> <code>{mode_label}</code>\n\n"
        "<b>✨ Mode Switch Commands:</b>\n"
        "• <b>/bb</b> — Switch to <b>Bots.Business (BJS - JavaScript)</b>\n"
        "• <b>/tbc</b> — Switch to <b>TelebotCreator (TPY - Python)</b>\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<b>🛠️ What you can do:</b>\n"
        "• 🚀 <b>Generate New Bots:</b> Send any prompt (even multi-line or .txt/.js/.py files) to get complete command breakdown & working code.\n"
        "• 🔧 <b>Fix Errors / Debug:</b> Paste any broken code with error — get 100% fixed code in a 1-click copybox!\n"
        "• 🔄 <b>Upgrade Bots:</b> Request feature additions anytime.\n\n"
        "Select an option below or send your prompt/code! 👇"
    )


def get_join_channel_markup():
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("📢 Join Channel @frozentools", url=CHANNEL_URL))
    markup.row(InlineKeyboardButton("✅ Check Membership", callback_data="check_membership"))
    return markup


def get_start_markup(user_id: int, username: str = None):
    current_mode = database.get_user_platform(user_id)
    markup = InlineKeyboardMarkup()

    if current_mode == "bb":
        markup.row(InlineKeyboardButton("⚡ Switch to TelebotCreator (/tbc)", callback_data="set_mode_tbc"))
    else:
        markup.row(InlineKeyboardButton("🌐 Switch to Bots.Business (/bb)", callback_data="set_mode_bb"))

    markup.row(
        InlineKeyboardButton("🛠️ How to Fix Code", callback_data="prompt_debug_help"),
        InlineKeyboardButton("💎 My Plan & Limits", callback_data="view_plan")
    )
    markup.row(InlineKeyboardButton("🔄 Reset History", callback_data="reset_history"))

    if is_admin_user(user_id, username):
        markup.row(InlineKeyboardButton("🛡️ Admin Control Panel", callback_data="admin_home"))

    return markup


def is_user_channel_member(user_id: int) -> bool:
    try:
        member = bot.get_chat_member(CHANNEL_USERNAME, user_id)
        return member.status in ['creator', 'administrator', 'member', 'restricted']
    except Exception as e:
        err_msg = str(e).lower()
        if "member list is inaccessible" in err_msg or "chat not found" in err_msg:
            print(f"[!] Channel check warning: {e}. Bot needs admin permissions in {CHANNEL_USERNAME}.")
            return True
        return False


def require_access(chat_id: int, user_id: int, username: str = None) -> bool:
    """Checks ban status, maintenance mode (non-admins), and channel membership."""
    is_adm = is_admin_user(user_id, username)

    banned, reason = database.is_user_banned(user_id)
    if banned and not is_adm:
        ban_msg = (
            "<b>🚫 Access Denied — You Are Banned!</b>\n\n"
            f"<b>Reason:</b> <i>{html.escape(reason)}</i>\n\n"
            f"If you think this is a mistake, contact Owner: {OWNER_HANDLE}"
        )
        try:
            bot.send_message(chat_id, ban_msg, parse_mode="HTML")
        except Exception:
            pass
        return False

    if not is_adm:
        limits = database.get_limits_config()
        if limits["maintenance_mode"]:
            try:
                bot.send_message(
                    chat_id,
                    "🛠️ <b>Bot Under Maintenance!</b>\n\nWe are currently upgrading the system. Please try again shortly.",
                    parse_mode="HTML"
                )
            except Exception:
                pass
            return False

    if not is_user_channel_member(user_id):
        join_msg = (
            "<b>🔒 Channel Membership Required!</b>\n\n"
            "To use this bot, you must join our official channel:\n"
            f"👉 <b>{CHANNEL_USERNAME}</b>\n\n"
            "<i>If you leave the channel at any point, access will be blocked immediately.</i>\n\n"
            "Click the button below to join, then press <b>Check Membership</b>."
        )
        try:
            bot.send_message(chat_id, join_msg, reply_markup=get_join_channel_markup(), parse_mode="HTML")
        except Exception:
            bot.send_message(chat_id, join_msg, reply_markup=get_join_channel_markup())
        return False

    return True


def is_pasted_multiline_prompt(message) -> bool:
    """Prevent multi-line pasted code/prompts starting with '/start' etc. from being swallowed as bare commands."""
    txt = (message.text or "").strip()
    return "\n" in txt


# ---------- USER COMMANDS ----------

@bot.message_handler(commands=['start'])
def handle_start(message):
    if is_pasted_multiline_prompt(message):
        handle_user_message(message)
        return

    user_id = message.from_user.id
    username = message.from_user.username
    first_name = message.from_user.first_name
    database.get_or_create_user(user_id, username, first_name)

    if not require_access(message.chat.id, user_id, username):
        return

    text = get_welcome_text(user_id)
    markup = get_start_markup(user_id, username)
    try:
        bot.reply_to(message, text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        bot.reply_to(message, text, reply_markup=markup)


@bot.message_handler(commands=['bb'])
def handle_set_bb(message):
    if is_pasted_multiline_prompt(message):
        handle_user_message(message)
        return

    user_id = message.from_user.id
    username = message.from_user.username
    database.get_or_create_user(user_id, username, message.from_user.first_name)
    if not require_access(message.chat.id, user_id, username):
        return

    database.set_user_platform(user_id, 'bb')
    ai_engine.reset_session(user_id)
    reply = (
        "🌐 <b>Platform Mode set to: Bots.Business (BJS)</b>\n\n"
        "• All future bot generations will be strictly in <b>Bots.Business (BJS - JavaScript)</b>.\n"
        "• All error fixes will use BJS APIs (<code>Api.sendMessage</code>, <code>need_reply</code>, <code>User.setProperty</code>).\n"
        "• AI will make ZERO platform confusion mistakes!\n\n"
        "<i>Send your prompt or broken code now!</i>"
    )
    bot.reply_to(message, reply, reply_markup=get_start_markup(user_id, username), parse_mode="HTML")


@bot.message_handler(commands=['tbc'])
def handle_set_tbc(message):
    if is_pasted_multiline_prompt(message):
        handle_user_message(message)
        return

    user_id = message.from_user.id
    username = message.from_user.username
    database.get_or_create_user(user_id, username, message.from_user.first_name)
    if not require_access(message.chat.id, user_id, username):
        return

    database.set_user_platform(user_id, 'tbc')
    ai_engine.reset_session(user_id)
    reply = (
        "⚡ <b>Platform Mode set to: TelebotCreator (TPY)</b>\n\n"
        "• All future bot generations will be strictly in <b>TelebotCreator (TPY - Python)</b>.\n"
        "• All error fixes will use TelebotCreator APIs (<code>bot.replyText()</code>, <code>Bot.handleNextCommand()</code>, <code>User.saveData()</code>).\n"
        "• AI will make ZERO platform confusion mistakes!\n\n"
        "<i>Send your prompt or broken code now!</i>"
    )
    bot.reply_to(message, reply, reply_markup=get_start_markup(user_id, username), parse_mode="HTML")


@bot.message_handler(commands=['plan', 'myplan'])
def handle_plan(message):
    if is_pasted_multiline_prompt(message):
        handle_user_message(message)
        return

    user_id = message.from_user.id
    username = message.from_user.username
    database.get_or_create_user(user_id, username, message.from_user.first_name)
    if not require_access(message.chat.id, user_id, username):
        return
    show_plan_details(message.chat.id, user_id, username)


def show_plan_details(chat_id: int, user_id: int, username: str = None):
    user = database.get_or_create_user(user_id, username)
    is_adm = is_admin_user(user_id, username or user.get("username"))
    is_premium = bool(user["is_premium"]) or is_adm
    limits = database.get_limits_config()

    gen_used = user.get("daily_generations") or 0
    fix_used = user.get("daily_fixes") or 0

    if is_adm:
        gen_limit = -1
        fix_limit = -1
        plan_title = "👑 <b>ADMIN (UNLIMITED)</b>"
    elif is_premium:
        gen_limit = limits["prem_gen"]
        fix_limit = limits["prem_fix"]
        plan_title = "💎 <b>PREMIUM PLAN</b>"
    else:
        gen_limit = limits["free_gen"]
        fix_limit = limits["free_fix"]
        plan_title = "🆓 <b>FREE PLAN</b>"

    gen_rem = "Unlimited ♾️" if gen_limit < 0 else str(max(0, gen_limit - gen_used))
    fix_rem = "Unlimited ♾️" if fix_limit < 0 else str(max(0, fix_limit - fix_used))

    current_mode = get_platform_label(user.get("platform_mode", "bb"))
    exp_info = ""
    if not is_adm and is_premium and user["premium_expires_at"]:
        exp_info = f"\n• <b>Valid Until:</b> <code>{user['premium_expires_at'][:10]}</code>"

    text = (
        f"📊 <b>Account Status & Usage:</b>\n\n"
        f"• <b>Current Tier:</b> {plan_title}\n"
        f"• <b>Active Platform:</b> <code>{current_mode}</code>\n"
        f"• <b>New Bot / Code Gens:</b> <code>{gen_used} / {format_limit(gen_limit)}</code> (Left: <b>{gen_rem}</b>)\n"
        f"• <b>Code Fixes / Debugs:</b> <code>{fix_used} / {format_limit(fix_limit)}</code> (Left: <b>{fix_rem}</b>)"
        f"{exp_info}\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "💎 <b>Premium Plan Benefits:</b>\n"
        f"• <b>{format_limit(limits['prem_gen'])} New Code Generations</b> per day\n"
        f"• <b>{format_limit(limits['prem_fix'])} Code Fixes & Debugging</b> per day\n"
        "• Dedicated Bots.Business (BJS) & TelebotCreator (TPY) support\n"
        "• Priority AI response speed\n"
        "• <b>Price:</b> ₹29 for 7 Days\n\n"
        f"👉 <b>To purchase Premium:</b> Contact Owner: {OWNER_HANDLE}"
    )
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("💬 Contact Owner to Buy", url=f"https://t.me/{OWNER_HANDLE.lstrip('@')}"))
    bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")


@bot.message_handler(commands=['reset'])
def handle_reset(message):
    if is_pasted_multiline_prompt(message):
        handle_user_message(message)
        return
    ai_engine.reset_session(message.from_user.id)
    bot.reply_to(message, "🔄 <b>Conversation history reset!</b> You can now start fresh.", parse_mode="HTML")


@bot.message_handler(commands=['help'])
def handle_help(message):
    if is_pasted_multiline_prompt(message):
        handle_user_message(message)
        return

    limits = database.get_limits_config()
    help_msg = (
        "<b>📖 How to Use:</b>\n\n"
        "1. <b>Select Platform Mode:</b>\n"
        "   • <b>/bb</b> — for Bots.Business (BJS - JavaScript)\n"
        "   • <b>/tbc</b> — for TelebotCreator (TPY - Python)\n\n"
        "2. <b>Generate New Bots:</b> Send your idea (multi-line prompts or .txt/.js/.py files supported!):\n"
        "   • <i>'Create a referral reward bot with withdraw and balance'</i>\n\n"
        "3. <b>Fix Errors / Debug Code:</b>\n"
        "   • Paste your code and error message:\n"
        "     <i>'Here is my code and error: [Code + Error] - please fix it'</i>\n\n"
        "4. <b>Daily Quotas:</b>\n"
        f"   • Free: <b>{format_limit(limits['free_gen'])}</b> New Bots + <b>{format_limit(limits['free_fix'])}</b> Code Fixes/day\n"
        f"   • Premium: <b>{format_limit(limits['prem_gen'])}</b> New Bots + <b>{format_limit(limits['prem_fix'])}</b> Code Fixes/day\n\n"
        "5. <b>Check Plan:</b> /plan  |  <b>Reset History:</b> /reset"
    )
    try:
        bot.reply_to(message, help_msg, parse_mode="HTML")
    except Exception:
        bot.reply_to(message, help_msg)


# ---------- ADMIN PANEL & COMMANDS ----------

def get_admin_dashboard_text_and_markup():
    st = database.get_stats()
    limits = database.get_limits_config()
    maint_str = "🔴 ON (Admins Only)" if limits["maintenance_mode"] else "🟢 OFF (Public)"
    active_provider = database.get_setting("ai_provider", config.AI_PROVIDER).upper()

    text = (
        "🛡️ <b>ADMIN CONTROL PANEL</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "📊 <b>Live Statistics:</b>\n"
        f"• 👥 Total Users: <b>{st['total_users']}</b> (Active Today: <b>{st['active_today']}</b>)\n"
        f"• 💎 Active Premium Users: <b>{st['premium_users']}</b>\n"
        f"• 🚫 Banned Users: <b>{st['banned_users']}</b>\n"
        f"• ⚡ Today's Usage: <b>{st['gens_today']}</b> Gens | <b>{st['fixes_today']}</b> Fixes\n"
        f"• 🌐 Platform Split: BJS <b>{st['bb_users']}</b> | TBC <b>{st['tbc_users']}</b>\n\n"
        "⚙️ <b>Current Daily Limits:</b>\n"
        f"• 🆓 Free: <b>{format_limit(limits['free_gen'])}</b> New Code | <b>{format_limit(limits['free_fix'])}</b> Fixes\n"
        f"• 💎 Premium: <b>{format_limit(limits['prem_gen'])}</b> New Code | <b>{format_limit(limits['prem_fix'])}</b> Fixes\n"
        "• 👑 Admin Plan: <b>Unlimited ♾️</b>\n\n"
        f"🛠️ <b>Maintenance Mode:</b> {maint_str}\n"
        f"🧠 <b>Primary AI Engine:</b> <code>{active_provider}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<i>Choose an action below to manage the bot:</i>"
    )

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("💎 Premium Users", callback_data="admin_prem_list:0"),
        InlineKeyboardButton("➕ Add Premium", callback_data="admin_act:add_prem")
    )
    markup.row(
        InlineKeyboardButton("➖ Remove Premium", callback_data="admin_act:rem_prem"),
        InlineKeyboardButton("🔍 Manage User", callback_data="admin_act:lookup")
    )
    markup.row(
        InlineKeyboardButton("🚫 Ban User", callback_data="admin_act:ban"),
        InlineKeyboardButton("✅ Unban User", callback_data="admin_act:unban")
    )
    markup.row(
        InlineKeyboardButton("📋 Banned List", callback_data="admin_ban_list:0"),
        InlineKeyboardButton("👥 All Users", callback_data="admin_users:0")
    )
    markup.row(
        InlineKeyboardButton("⚙️ Edit Limits", callback_data="admin_limits"),
        InlineKeyboardButton("📢 Broadcast", callback_data="admin_act:broadcast")
    )
    maint_btn = "🟢 Maintenance: OFF" if not limits["maintenance_mode"] else "🔴 Maintenance: ON"
    ai_btn = f"🧠 AI: {active_provider}"
    markup.row(
        InlineKeyboardButton(maint_btn, callback_data="admin_toggle_maint"),
        InlineKeyboardButton(ai_btn, callback_data="admin_toggle_ai")
    )
    markup.row(InlineKeyboardButton("🔄 Refresh Panel", callback_data="admin_home"))
    return text, markup


def get_limits_menu_text_and_markup():
    limits = database.get_limits_config()
    text = (
        "⚙️ <b>DAILY QUOTA & LIMIT SETTINGS</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Customize daily code generation and code fix limits:\n\n"
        f"• 🆓 <b>Free — New Code Gen:</b> <code>{format_limit(limits['free_gen'])}</code>\n"
        f"• 💎 <b>Premium — New Code Gen:</b> <code>{format_limit(limits['prem_gen'])}</code>\n"
        f"• 🆓 <b>Free — Code Fixing:</b> <code>{format_limit(limits['free_fix'])}</code>\n"
        f"• 💎 <b>Premium — Code Fixing:</b> <code>{format_limit(limits['prem_fix'])}</code>\n\n"
        "<i>Tip: Enter <code>-1</code> for Unlimited!</i>"
    )
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton(f"✏️ Free Gen ({format_limit(limits['free_gen'])})", callback_data="setlim:free_gen_limit"),
        InlineKeyboardButton(f"✏️ Prem Gen ({format_limit(limits['prem_gen'])})", callback_data="setlim:prem_gen_limit")
    )
    markup.row(
        InlineKeyboardButton(f"✏️ Free Fix ({format_limit(limits['free_fix'])})", callback_data="setlim:free_fix_limit"),
        InlineKeyboardButton(f"✏️ Prem Fix ({format_limit(limits['prem_fix'])})", callback_data="setlim:prem_fix_limit")
    )
    markup.row(InlineKeyboardButton("🔄 Reset Defaults (3 / 15 / 20 / ∞)", callback_data="admin_reset_limits"))
    markup.row(InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_home"))
    return text, markup


def build_user_card(user: dict):
    uid = user["user_id"]
    uname = f"@{user['username']}" if user.get("username") else "No Username"
    fname = html.escape(user.get("first_name") or "User")
    is_adm = is_admin_user(uid, user.get("username"))
    is_prem = bool(user.get("is_premium"))
    is_ban = bool(user.get("is_banned"))

    status_badge = "👑 ADMIN (UNLIMITED)" if is_adm else ("💎 PREMIUM" if is_prem else "🆓 FREE")
    if is_ban:
        status_badge += " | 🚫 BANNED"

    exp = user["premium_expires_at"][:10] if user.get("premium_expires_at") else "N/A"
    gen_u = user.get("daily_generations") or 0
    fix_u = user.get("daily_fixes") or 0
    mode = get_platform_label(user.get("platform_mode", "bb"))
    ban_line = f"\n• <b>Ban Reason:</b> <i>{html.escape(user.get('ban_reason') or '')}</i>" if is_ban else ""

    text = (
        "👤 <b>USER INSPECTOR</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Name:</b> {fname}\n"
        f"• <b>Username:</b> {uname}\n"
        f"• <b>User ID:</b> <code>{uid}</code>\n"
        f"• <b>Status:</b> {status_badge}\n"
        f"• <b>Premium Expiry:</b> <code>{exp}</code>\n"
        f"• <b>Today's Usage:</b> <code>{gen_u}</code> Gens | <code>{fix_u}</code> Fixes\n"
        f"• <b>Platform Mode:</b> <code>{mode}</code>"
        f"{ban_line}"
    )

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("💎 +7d Premium", callback_data=f"uact:prem7:{uid}"),
        InlineKeyboardButton("💎 +30d Premium", callback_data=f"uact:prem30:{uid}")
    )
    markup.row(
        InlineKeyboardButton("❌ Remove Prem", callback_data=f"uact:remprem:{uid}"),
        InlineKeyboardButton("🔄 Reset Today Quota", callback_data=f"uact:resetq:{uid}")
    )
    if is_ban:
        markup.row(InlineKeyboardButton("✅ Unban User", callback_data=f"uact:unban:{uid}"))
    else:
        markup.row(InlineKeyboardButton("🚫 Ban User", callback_data=f"uact:ban:{uid}"))
    markup.row(InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_home"))
    return text, markup


def admin_cancel_markup():
    m = InlineKeyboardMarkup()
    m.row(InlineKeyboardButton("❌ Cancel", callback_data="admin_cancel"))
    return m


def safe_edit_or_send(chat_id: int, message_id: int, text: str, markup=None):
    try:
        bot.edit_message_text(text, chat_id, message_id, reply_markup=markup, parse_mode="HTML")
    except Exception:
        bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")


@bot.message_handler(commands=['admin'])
def handle_admin_panel(message):
    if is_pasted_multiline_prompt(message):
        handle_user_message(message)
        return

    user_id = message.from_user.id
    username = message.from_user.username
    if not is_admin_user(user_id, username):
        return

    ADMIN_STATES.pop(user_id, None)
    text, markup = get_admin_dashboard_text_and_markup()
    bot.reply_to(message, text, reply_markup=markup, parse_mode="HTML")


@bot.message_handler(commands=['addpremium'])
def handle_add_premium(message):
    if not is_admin_user(message.from_user.id, message.from_user.username):
        return

    parts = message.text.split()
    if len(parts) < 2:
        bot.reply_to(message, "Usage: <code>/addpremium &lt;user_id or @username&gt; [days]</code>", parse_mode="HTML")
        return

    try:
        target_user = database.get_user_by_identifier(parts[1])
        target_uid = target_user["user_id"] if target_user else int(parts[1])
        days = int(parts[2]) if len(parts) > 2 else 7
        exp = database.add_premium(target_uid, days)
        limits = database.get_limits_config()
        bot.reply_to(
            message,
            f"✅ Premium granted to <code>{target_uid}</code> for <b>{days}</b> days!\nExpires: <code>{exp[:10]}</code>",
            parse_mode="HTML"
        )
        try:
            bot.send_message(
                target_uid,
                f"🎉 <b>Congratulations!</b> Your account has been upgraded to <b>Premium</b> for {days} days!\n"
                f"• New Code Generations: <b>{format_limit(limits['prem_gen'])}/day</b>\n"
                f"• Code Fixes: <b>{format_limit(limits['prem_fix'])}/day</b>",
                parse_mode="HTML"
            )
        except Exception:
            pass
    except Exception as e:
        bot.reply_to(message, f"⚠️ Error: {e}")


@bot.message_handler(commands=['removepremium'])
def handle_remove_premium(message):
    if not is_admin_user(message.from_user.id, message.from_user.username):
        return

    parts = message.text.split()
    if len(parts) < 2:
        bot.reply_to(message, "Usage: <code>/removepremium &lt;user_id or @username&gt;</code>", parse_mode="HTML")
        return

    try:
        target_user = database.get_user_by_identifier(parts[1])
        target_uid = target_user["user_id"] if target_user else int(parts[1])
        database.remove_premium(target_uid)
        bot.reply_to(message, f"✅ Premium removed for user <code>{target_uid}</code>.", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"⚠️ Error: {e}")


@bot.message_handler(commands=['ban'])
def handle_ban_cmd(message):
    if not is_admin_user(message.from_user.id, message.from_user.username):
        return

    parts = message.text.split(maxsplit=2)
    if len(parts) < 2:
        bot.reply_to(message, "Usage: <code>/ban &lt;user_id or @username&gt; [reason]</code>", parse_mode="HTML")
        return

    try:
        target_user = database.get_user_by_identifier(parts[1])
        target_uid = target_user["user_id"] if target_user else int(parts[1])
        if is_admin_user(target_uid, target_user.get("username") if target_user else None):
            bot.reply_to(message, "❌ Cannot ban an Admin!")
            return
        reason = parts[2] if len(parts) > 2 else "Violated bot rules"
        database.ban_user(target_uid, reason)
        bot.reply_to(message, f"🚫 User <code>{target_uid}</code> has been <b>banned</b>.\nReason: <i>{html.escape(reason)}</i>", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"⚠️ Error: {e}")


@bot.message_handler(commands=['unban'])
def handle_unban_cmd(message):
    if not is_admin_user(message.from_user.id, message.from_user.username):
        return

    parts = message.text.split()
    if len(parts) < 2:
        bot.reply_to(message, "Usage: <code>/unban &lt;user_id or @username&gt;</code>", parse_mode="HTML")
        return

    try:
        target_user = database.get_user_by_identifier(parts[1])
        target_uid = target_user["user_id"] if target_user else int(parts[1])
        database.unban_user(target_uid)
        bot.reply_to(message, f"✅ User <code>{target_uid}</code> has been <b>unbanned</b>.", parse_mode="HTML")
        try:
            bot.send_message(target_uid, "✅ <b>Good news!</b> Your account has been unbanned. You can use the bot again.", parse_mode="HTML")
        except Exception:
            pass
    except Exception as e:
        bot.reply_to(message, f"⚠️ Error: {e}")


@bot.message_handler(commands=['userinfo'])
def handle_userinfo_cmd(message):
    if not is_admin_user(message.from_user.id, message.from_user.username):
        return

    parts = message.text.split()
    if len(parts) < 2:
        bot.reply_to(message, "Usage: <code>/userinfo &lt;user_id or @username&gt;</code>", parse_mode="HTML")
        return

    u = database.get_user_by_identifier(parts[1])
    if not u:
        bot.reply_to(message, "❌ User not found in database.")
        return

    text, markup = build_user_card(u)
    bot.reply_to(message, text, reply_markup=markup, parse_mode="HTML")


@bot.message_handler(commands=['broadcast'])
def handle_broadcast_cmd(message):
    user_id = message.from_user.id
    if not is_admin_user(user_id, message.from_user.username):
        return

    ADMIN_STATES[user_id] = {"action": "broadcast"}
    bot.reply_to(
        message,
        "📢 <b>BROADCAST MODE</b>\n\nSend the message (text, photo, video, or file) you want to broadcast to all users.",
        reply_markup=admin_cancel_markup(),
        parse_mode="HTML"
    )


@bot.message_handler(commands=['stats'])
def handle_stats(message):
    if not is_admin_user(message.from_user.id, message.from_user.username):
        return

    st = database.get_stats()
    bot.reply_to(
        message,
        f"📊 <b>Bot Stats:</b>\n"
        f"• Total Users: <b>{st['total_users']}</b>\n"
        f"• Active Today: <b>{st['active_today']}</b>\n"
        f"• Premium Users: <b>{st['premium_users']}</b>\n"
        f"• Banned Users: <b>{st['banned_users']}</b>\n"
        f"• Today's Gens: <b>{st['gens_today']}</b> | Fixes: <b>{st['fixes_today']}</b>",
        parse_mode="HTML"
    )


# ---------- BROADCAST RUNNER ----------

def run_broadcast(admin_chat_id: int, from_chat_id: int, message_id: int):
    users = database.get_all_users(include_banned=False)
    total = len(users)
    sent = 0
    failed = 0

    for u in users:
        uid = u["user_id"]
        try:
            bot.copy_message(uid, from_chat_id, message_id)
            sent += 1
        except Exception:
            failed += 1
        time.sleep(0.05)

    report = (
        "📢 <b>Broadcast Complete!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        f"• 👥 Total Targeted: <b>{total}</b>\n"
        f"• ✅ Delivered: <b>{sent}</b>\n"
        f"• ❌ Failed / Blocked: <b>{failed}</b>"
    )
    try:
        bot.send_message(admin_chat_id, report, parse_mode="HTML")
    except Exception:
        pass


# ---------- CALLBACKS ----------

@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    user_id = call.from_user.id
    username = call.from_user.username
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    data = call.data or ""

    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    if data == "check_membership":
        if is_user_channel_member(user_id):
            bot.send_message(chat_id, "✅ <b>Channel verified!</b> You can now use the bot.", parse_mode="HTML")
            bot.send_message(chat_id, get_welcome_text(user_id), reply_markup=get_start_markup(user_id, username), parse_mode="HTML")
        else:
            bot.send_message(chat_id, f"❌ You have not joined {CHANNEL_USERNAME} yet! Please join first.", reply_markup=get_join_channel_markup(), parse_mode="HTML")
        return

    # --- ADMIN CALLBACKS ---
    if data.startswith("admin_") or data.startswith("setlim:") or data.startswith("uact:"):
        if not is_admin_user(user_id, username):
            bot.send_message(chat_id, "⛔ Admin access only.")
            return

        if data == "admin_home":
            ADMIN_STATES.pop(user_id, None)
            text, markup = get_admin_dashboard_text_and_markup()
            safe_edit_or_send(chat_id, msg_id, text, markup)
            return

        if data == "admin_cancel":
            ADMIN_STATES.pop(user_id, None)
            text, markup = get_admin_dashboard_text_and_markup()
            safe_edit_or_send(chat_id, msg_id, text, markup)
            return

        if data == "admin_toggle_maint":
            cur = database.get_setting("maintenance_mode", "0")
            database.set_setting("maintenance_mode", "0" if cur == "1" else "1")
            text, markup = get_admin_dashboard_text_and_markup()
            safe_edit_or_send(chat_id, msg_id, text, markup)
            return

        if data == "admin_toggle_ai":
            cur = database.get_setting("ai_provider", config.AI_PROVIDER).lower()
            nxt = "gemini" if cur == "exa" else "exa"
            database.set_setting("ai_provider", nxt)
            text, markup = get_admin_dashboard_text_and_markup()
            safe_edit_or_send(chat_id, msg_id, text, markup)
            return

        if data == "admin_limits":
            ADMIN_STATES.pop(user_id, None)
            text, markup = get_limits_menu_text_and_markup()
            safe_edit_or_send(chat_id, msg_id, text, markup)
            return

        if data == "admin_reset_limits":
            database.set_setting("free_gen_limit", "3")
            database.set_setting("prem_gen_limit", "15")
            database.set_setting("free_fix_limit", "20")
            database.set_setting("prem_fix_limit", "-1")
            text, markup = get_limits_menu_text_and_markup()
            safe_edit_or_send(chat_id, msg_id, text, markup)
            return

        if data.startswith("setlim:"):
            key = data.split(":", 1)[1]
            labels = {
                "free_gen_limit": "🆓 Free Daily New Code Limit",
                "prem_gen_limit": "💎 Premium Daily New Code Limit",
                "free_fix_limit": "🆓 Free Daily Code Fix Limit",
                "prem_fix_limit": "💎 Premium Daily Code Fix Limit"
            }
            ADMIN_STATES[user_id] = {"action": "set_limit", "key": key, "label": labels.get(key, key)}
            safe_edit_or_send(
                chat_id, msg_id,
                f"✏️ <b>Set {labels.get(key, key)}</b>\n\nSend the new daily number (or send <code>-1</code> for Unlimited ♾️):",
                admin_cancel_markup()
            )
            return

        if data.startswith("admin_prem_list:"):
            page = int(data.split(":")[1])
            prem_users = database.get_premium_users()
            per_page = 10
            total = len(prem_users)
            slice_users = prem_users[page * per_page:(page + 1) * per_page]

            if total == 0:
                txt = "💎 <b>ACTIVE PREMIUM USERS (0)</b>\n\n<i>No active premium users found.</i>"
            else:
                lines = [f"💎 <b>ACTIVE PREMIUM USERS ({total})</b> — Page {page + 1}\n━━━━━━━━━━━━━━━━━━━━━"]
                for idx, u in enumerate(slice_users, start=page * per_page + 1):
                    uname = f"@{u['username']}" if u.get("username") else "No Username"
                    fname = html.escape(u.get("first_name") or "User")
                    exp = u["premium_expires_at"][:10] if u.get("premium_expires_at") else "Lifetime"
                    g_u = u.get("daily_generations") or 0
                    f_u = u.get("daily_fixes") or 0
                    lines.append(
                        f"{idx}. <b>{fname}</b> ({uname})\n"
                        f"   🆔 ID: <code>{u['user_id']}</code> | Exp: <code>{exp}</code>\n"
                        f"   📊 Today: {g_u} Gens, {f_u} Fixes"
                    )
                txt = "\n\n".join(lines)

            m = InlineKeyboardMarkup()
            nav = []
            if page > 0:
                nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"admin_prem_list:{page - 1}"))
            if (page + 1) * per_page < total:
                nav.append(InlineKeyboardButton("➡️ Next", callback_data=f"admin_prem_list:{page + 1}"))
            if nav:
                m.row(*nav)
            m.row(
                InlineKeyboardButton("➕ Add Premium", callback_data="admin_act:add_prem"),
                InlineKeyboardButton("➖ Remove Prem", callback_data="admin_act:rem_prem")
            )
            m.row(InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_home"))
            safe_edit_or_send(chat_id, msg_id, txt, m)
            return

        if data.startswith("admin_ban_list:"):
            page = int(data.split(":")[1])
            banned_users = database.get_banned_users()
            per_page = 10
            total = len(banned_users)
            slice_users = banned_users[page * per_page:(page + 1) * per_page]

            if total == 0:
                txt = "📋 <b>BANNED USERS (0)</b>\n\n<i>No banned users currently.</i>"
            else:
                lines = [f"📋 <b>BANNED USERS ({total})</b> — Page {page + 1}\n━━━━━━━━━━━━━━━━━━━━━"]
                for idx, u in enumerate(slice_users, start=page * per_page + 1):
                    uname = f"@{u['username']}" if u.get("username") else "No Username"
                    reason = html.escape(u.get("ban_reason") or "Violated rules")
                    lines.append(
                        f"{idx}. {uname} | ID: <code>{u['user_id']}</code>\n"
                        f"   Reason: <i>{reason}</i>"
                    )
                txt = "\n\n".join(lines)

            m = InlineKeyboardMarkup()
            nav = []
            if page > 0:
                nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"admin_ban_list:{page - 1}"))
            if (page + 1) * per_page < total:
                nav.append(InlineKeyboardButton("➡️ Next", callback_data=f"admin_ban_list:{page + 1}"))
            if nav:
                m.row(*nav)
            m.row(
                InlineKeyboardButton("🚫 Ban User", callback_data="admin_act:ban"),
                InlineKeyboardButton("✅ Unban User", callback_data="admin_act:unban")
            )
            m.row(InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_home"))
            safe_edit_or_send(chat_id, msg_id, txt, m)
            return

        if data.startswith("admin_users:"):
            page = int(data.split(":")[1])
            per_page = 10
            all_u = database.get_all_users(limit=per_page, offset=page * per_page)
            total = database.get_stats()["total_users"]

            lines = [f"👥 <b>ALL USERS ({total})</b> — Page {page + 1}\n━━━━━━━━━━━━━━━━━━━━━"]
            for idx, u in enumerate(all_u, start=page * per_page + 1):
                uname = f"@{u['username']}" if u.get("username") else "No Username"
                badge = "🚫" if u.get("is_banned") else ("💎" if u.get("is_premium") else "🆓")
                g_u = u.get("daily_generations") or 0
                f_u = u.get("daily_fixes") or 0
                lines.append(f"{idx}. {badge} <code>{u['user_id']}</code> | {uname} (G:{g_u} F:{f_u})")

            m = InlineKeyboardMarkup()
            nav = []
            if page > 0:
                nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"admin_users:{page - 1}"))
            if (page + 1) * per_page < total:
                nav.append(InlineKeyboardButton("➡️ Next", callback_data=f"admin_users:{page + 1}"))
            if nav:
                m.row(*nav)
            m.row(InlineKeyboardButton("🔍 Manage Specific User", callback_data="admin_act:lookup"))
            m.row(InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_home"))
            safe_edit_or_send(chat_id, msg_id, "\n".join(lines), m)
            return

        if data.startswith("admin_act:"):
            act = data.split(":", 1)[1]
            prompts_map = {
                "add_prem": "➕ <b>GRANT PREMIUM</b>\n\nSend: <code>&lt;user_id or @username&gt; [days]</code>\n<i>Example:</i> <code>123456789 7</code> or <code>@username 30</code>",
                "rem_prem": "➖ <b>REMOVE PREMIUM</b>\n\nSend the <code>user_id</code> or <code>@username</code> to remove Premium:",
                "ban": "🚫 <b>BAN USER</b>\n\nSend: <code>&lt;user_id or @username&gt; [reason]</code>\n<i>Example:</i> <code>123456789 Spamming</code>",
                "unban": "✅ <b>UNBAN USER</b>\n\nSend the <code>user_id</code> or <code>@username</code> to unban:",
                "lookup": "🔍 <b>MANAGE USER</b>\n\nSend any <code>user_id</code> or <code>@username</code> to inspect and manage their account:",
                "broadcast": "📢 <b>BROADCAST MESSAGE</b>\n\nSend the message (text, photo, video, or file) you want to broadcast to all non-banned users:"
            }
            ADMIN_STATES[user_id] = {"action": act}
            safe_edit_or_send(chat_id, msg_id, prompts_map[act], admin_cancel_markup())
            return

        if data == "admin_bc_confirm":
            st_data = ADMIN_STATES.pop(user_id, None)
            if not st_data or st_data.get("action") != "broadcast_confirm":
                bot.send_message(chat_id, "⚠️ Broadcast session expired. Please try again.")
                return
            from_cid = st_data["from_chat_id"]
            bc_mid = st_data["message_id"]
            safe_edit_or_send(chat_id, msg_id, "🚀 <b>Broadcasting in progress...</b>\nYou will receive a report once finished.")
            threading.Thread(target=run_broadcast, args=(chat_id, from_cid, bc_mid), daemon=True).start()
            return

        if data.startswith("uact:"):
            _, act, uid_str = data.split(":")
            target_uid = int(uid_str)
            if act == "prem7":
                database.add_premium(target_uid, 7)
            elif act == "prem30":
                database.add_premium(target_uid, 30)
            elif act == "remprem":
                database.remove_premium(target_uid)
            elif act == "resetq":
                database.reset_user_daily_quota(target_uid)
            elif act == "ban":
                if is_admin_user(target_uid):
                    bot.send_message(chat_id, "❌ Cannot ban an Admin!")
                    return
                database.ban_user(target_uid, "Banned by Admin")
            elif act == "unban":
                database.unban_user(target_uid)

            u = database.get_or_create_user(target_uid)
            txt, m = build_user_card(u)
            safe_edit_or_send(chat_id, msg_id, txt, m)
            return

    # --- STANDARD USER CALLBACKS ---
    if not require_access(chat_id, user_id, username):
        return

    if data == "set_mode_bb":
        database.set_user_platform(user_id, 'bb')
        ai_engine.reset_session(user_id)
        bot.send_message(chat_id, "🌐 <b>Platform Mode set to: Bots.Business (BJS)</b>\n\nAll requests will now generate strict Bots.Business code.", reply_markup=get_start_markup(user_id, username), parse_mode="HTML")
        return

    if data == "set_mode_tbc":
        database.set_user_platform(user_id, 'tbc')
        ai_engine.reset_session(user_id)
        bot.send_message(chat_id, "⚡ <b>Platform Mode set to: TelebotCreator (TPY)</b>\n\nAll requests will now generate strict TelebotCreator Python code.", reply_markup=get_start_markup(user_id, username), parse_mode="HTML")
        return

    if data == "reset_history":
        ai_engine.reset_session(user_id)
        bot.send_message(chat_id, "🔄 <b>Conversation history reset!</b> Send your new bot prompt or code to fix.", parse_mode="HTML")
        return

    if data == "view_plan":
        show_plan_details(chat_id, user_id, username)
        return

    if data == "prompt_debug_help":
        mode = database.get_user_platform(user_id)
        mode_str = "Bots.Business BJS" if mode == "bb" else "TelebotCreator TPY"
        bot.send_message(
            chat_id,
            f"🛠️ <b>How to Fix {mode_str} Code Errors:</b>\n\n"
            "Simply paste your code and explain the error (multi-line prompts or .txt/.js/.py files also work!):\n\n"
            "<i>\"Here is my code and error: [paste code] / Error: [paste error message] - please fix this error.\"</i>\n\n"
            "The bot will analyze the bug and return the fixed code in a 1-click copybox!",
            parse_mode="HTML"
        )
        return


# ---------- ADMIN INTERACTIVE INPUT HANDLER ----------

def handle_admin_state_input(message) -> bool:
    """Returns True if message was consumed by an active admin interactive workflow."""
    user_id = message.from_user.id
    if user_id not in ADMIN_STATES or not is_admin_user(user_id, message.from_user.username):
        return False

    state = ADMIN_STATES[user_id]
    act = state.get("action")
    chat_id = message.chat.id

    if act == "broadcast":
        total_targets = len(database.get_all_users(include_banned=False))
        ADMIN_STATES[user_id] = {
            "action": "broadcast_confirm",
            "from_chat_id": chat_id,
            "message_id": message.message_id
        }
        m = InlineKeyboardMarkup()
        m.row(
            InlineKeyboardButton(f"✅ Confirm & Send ({total_targets} users)", callback_data="admin_bc_confirm"),
            InlineKeyboardButton("❌ Cancel", callback_data="admin_cancel")
        )
        bot.reply_to(
            message,
            f"📢 <b>Ready to Broadcast!</b>\n\nYour message above will be sent to <b>{total_targets}</b> active (non-banned) users.\nClick Confirm to start:",
            reply_markup=m,
            parse_mode="HTML"
        )
        return True

    text = (message.text or "").strip()
    if not text:
        bot.reply_to(message, "⚠️ Please send valid text input or click Cancel.", reply_markup=admin_cancel_markup())
        return True

    if act == "set_limit":
        try:
            val = int(text)
            if val < -1:
                raise ValueError("Value must be -1 (Unlimited) or >= 0")
            key = state["key"]
            database.set_setting(key, str(val))
            ADMIN_STATES.pop(user_id, None)
            menu_txt, menu_mk = get_limits_menu_text_and_markup()
            bot.reply_to(
                message,
                f"✅ Updated <b>{state['label']}</b> to <code>{format_limit(val)}</code>!\n\n" + menu_txt,
                reply_markup=menu_mk,
                parse_mode="HTML"
            )
        except Exception:
            bot.reply_to(message, "⚠️ Invalid number! Send an integer (e.g. <code>5</code>, <code>20</code>, or <code>-1</code> for Unlimited):", reply_markup=admin_cancel_markup(), parse_mode="HTML")
        return True

    parts = text.split()
    ident = parts[0]
    target_user = database.get_user_by_identifier(ident)

    if act == "lookup":
        if not target_user:
            if ident.lstrip("-").isdigit():
                target_user = database.get_or_create_user(int(ident))
            else:
                bot.reply_to(message, "❌ User not found in DB. Try numeric User ID:", reply_markup=admin_cancel_markup())
                return True
        ADMIN_STATES.pop(user_id, None)
        card_txt, card_mk = build_user_card(target_user)
        bot.reply_to(message, card_txt, reply_markup=card_mk, parse_mode="HTML")
        return True

    try:
        target_uid = target_user["user_id"] if target_user else int(ident)
    except ValueError:
        bot.reply_to(message, "❌ User not found by username. Please send their numeric Telegram <code>user_id</code>:", reply_markup=admin_cancel_markup(), parse_mode="HTML")
        return True

    if act == "add_prem":
        days = 7
        if len(parts) > 1 and parts[1].isdigit():
            days = int(parts[1])
        exp = database.add_premium(target_uid, days)
        ADMIN_STATES.pop(user_id, None)
        limits = database.get_limits_config()
        bot.reply_to(
            message,
            f"✅ Premium granted to <code>{target_uid}</code> for <b>{days}</b> days (till <code>{exp[:10]}</code>)!",
            reply_markup=InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_home")),
            parse_mode="HTML"
        )
        try:
            bot.send_message(
                target_uid,
                f"🎉 <b>Congratulations!</b> Your account has been upgraded to <b>Premium</b> for {days} days!\n"
                f"• New Code Generations: <b>{format_limit(limits['prem_gen'])}/day</b>\n"
                f"• Code Fixes: <b>{format_limit(limits['prem_fix'])}/day</b>",
                parse_mode="HTML"
            )
        except Exception:
            pass
        return True

    if act == "rem_prem":
        database.remove_premium(target_uid)
        ADMIN_STATES.pop(user_id, None)
        bot.reply_to(
            message,
            f"✅ Premium removed from <code>{target_uid}</code>.",
            reply_markup=InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_home")),
            parse_mode="HTML"
        )
        return True

    if act == "ban":
        if is_admin_user(target_uid, target_user.get("username") if target_user else None):
            bot.reply_to(message, "❌ Cannot ban an Admin!", reply_markup=admin_cancel_markup())
            return True
        reason = text.split(maxsplit=1)[1] if len(parts) > 1 else "Violated bot rules"
        database.ban_user(target_uid, reason)
        ADMIN_STATES.pop(user_id, None)
        bot.reply_to(
            message,
            f"🚫 User <code>{target_uid}</code> has been <b>banned</b>.\nReason: <i>{html.escape(reason)}</i>",
            reply_markup=InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_home")),
            parse_mode="HTML"
        )
        return True

    if act == "unban":
        database.unban_user(target_uid)
        ADMIN_STATES.pop(user_id, None)
        bot.reply_to(
            message,
            f"✅ User <code>{target_uid}</code> has been <b>unbanned</b>.",
            reply_markup=InlineKeyboardMarkup().row(InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="admin_home")),
            parse_mode="HTML"
        )
        try:
            bot.send_message(target_uid, "✅ <b>Good news!</b> Your account has been unbanned.", parse_mode="HTML")
        except Exception:
            pass
        return True

    return False


# ---------- MESSAGE & FILE INPUT HANDLERS ----------

def flush_prompt_buffer(user_id: int):
    with PROMPT_BUFFER_LOCK:
        entry = PROMPT_BUFFER.pop(user_id, None)
    if not entry:
        return
    combined_prompt = "\n".join(entry["chunks"]).strip()
    if combined_prompt:
        process_prompt(entry["chat_id"], user_id, combined_prompt, entry["username"])


@bot.message_handler(content_types=['document'])
def handle_document_message(message):
    user_id = message.from_user.id
    username = message.from_user.username
    chat_id = message.chat.id

    database.get_or_create_user(user_id, username, message.from_user.first_name)

    if handle_admin_state_input(message):
        return

    if not require_access(chat_id, user_id, username):
        return

    doc = message.document
    if not doc:
        return

    fname = (doc.file_name or "").lower()
    allowed_exts = ('.txt', '.js', '.py', '.md', '.json', '.log', '.ts', '.html', '.bjs')
    if not fname.endswith(allowed_exts) and not (doc.mime_type or "").startswith("text/"):
        bot.reply_to(message, "⚠️ Please send code/prompt as text or a <code>.txt / .js / .py / .md</code> file.", parse_mode="HTML")
        return

    if (doc.file_size or 0) > 100 * 1024:
        bot.reply_to(message, "⚠️ File is too large (max 100 KB). Please send only the relevant code or prompt.")
        return

    try:
        file_info = bot.get_file(doc.file_id)
        downloaded = bot.download_file(file_info.file_path)
        try:
            file_text = downloaded.decode('utf-8')
        except UnicodeDecodeError:
            file_text = downloaded.decode('latin-1', errors='replace')
    except Exception as e:
        bot.reply_to(message, f"⚠️ Could not read file: {e}")
        return

    caption = (message.caption or "").strip()
    combined = f"{caption}\n\n{file_text}".strip() if caption else file_text.strip()
    if not combined:
        bot.reply_to(message, "⚠️ The uploaded file appears to be empty.")
        return

    process_prompt(chat_id, user_id, combined, username)


@bot.message_handler(content_types=['text', 'photo', 'video', 'animation', 'voice', 'audio'])
def handle_user_message(message):
    user_id = message.from_user.id
    username = message.from_user.username
    chat_id = message.chat.id

    database.get_or_create_user(user_id, username, message.from_user.first_name)

    if handle_admin_state_input(message):
        return

    if not require_access(chat_id, user_id, username):
        return

    raw_text = (message.text or message.caption or "").strip()
    if not raw_text:
        if message.content_type == 'photo':
            bot.reply_to(message, "⚠️ Please include your error text or code as text/caption along with your message.")
        return

    # Buffer long split messages (>3500 chars) for 1.2s so Telegram split chunks merge cleanly into 1 prompt
    with PROMPT_BUFFER_LOCK:
        in_buffer = user_id in PROMPT_BUFFER
        if len(raw_text) >= 3500 or in_buffer:
            if not in_buffer:
                PROMPT_BUFFER[user_id] = {
                    "chunks": [raw_text],
                    "chat_id": chat_id,
                    "username": username,
                    "timer": None
                }
            else:
                if PROMPT_BUFFER[user_id]["timer"]:
                    PROMPT_BUFFER[user_id]["timer"].cancel()
                PROMPT_BUFFER[user_id]["chunks"].append(raw_text)

            timer = threading.Timer(1.2, flush_prompt_buffer, args=(user_id,))
            PROMPT_BUFFER[user_id]["timer"] = timer
            timer.start()
            return

    process_prompt(chat_id, user_id, raw_text, username)


# ---------- FORMATTING & SAFE SENDING ----------

def md_to_telegram_html(text: str) -> str:
    code_blocks = []
    def save_code_block(match):
        lang = match.group(1) or ''
        code = match.group(2)
        code_blocks.append((lang, code))
        return f"___CODE_BLOCK_{len(code_blocks)-1}___"

    # Auto-close dangling triple backtick if response ended inside code block
    if text.count("```") % 2 != 0:
        text = text + "\n```"

    text = re.sub(r'```([a-zA-Z0-9_\-+]*)\n?(.*?)```', save_code_block, text, flags=re.DOTALL)

    inline_codes = []
    def save_inline_code(match):
        code = match.group(1)
        inline_codes.append(code)
        return f"___INLINE_CODE_{len(inline_codes)-1}___"

    text = re.sub(r'`([^`\n]+)`', save_inline_code, text)

    text = html.escape(text)

    # Headers
    text = re.sub(r'^(?:#{1,6})\s+(.+)$', r'<b>\1</b>', text, flags=re.MULTILINE)
    # Bold
    text = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', text)
    # Bullets
    text = re.sub(r'^\s*[-*]\s+', '• ', text, flags=re.MULTILINE)

    # Restore inline code
    for i, code in enumerate(inline_codes):
        text = text.replace(f"___INLINE_CODE_{i}___", f"<code>{html.escape(code)}</code>")

    # Restore code blocks
    for i, (lang, code) in enumerate(code_blocks):
        lang_attr = f' class="language-{html.escape(lang)}"' if lang else ''
        text = text.replace(f"___CODE_BLOCK_{i}___", f"<pre><code{lang_attr}>{html.escape(code.strip())}</code></pre>")

    return text


def split_plain_chunks(text: str, max_len: int = 3800) -> list[str]:
    chunks = []
    curr = ""
    for line in text.splitlines(keepends=True):
        if len(line) > max_len:
            if curr:
                chunks.append(curr)
                curr = ""
            for i in range(0, len(line), max_len):
                chunks.append(line[i:i + max_len])
        elif len(curr) + len(line) > max_len:
            chunks.append(curr)
            curr = line
        else:
            curr += line
    if curr:
        chunks.append(curr)
    return chunks


def send_long_message(chat_id, text, user_id, platform_mode):
    credit_footer = f"\n\ndeveloper : {OWNER_HANDLE}"
    if OWNER_HANDLE not in text:
        text = text.rstrip() + credit_footer

    platform_label = "TelebotCreator (TPY)" if platform_mode == "tbc" else "Bots.Business (BJS)"
    file_caption = (
        f"📄 Complete {platform_label} Code Generated!\n\n"
        "Code kaafi extensive tha, isliye poori file (.md format) attach kar di gayi hai jisme saari commands, code aur details hain.\n\n"
        f"developer : {OWNER_HANDLE}"
    )

    html_text = md_to_telegram_html(text)

    if len(html_text) <= 3900:
        try:
            bot.send_message(chat_id, html_text, parse_mode="HTML", disable_web_page_preview=True)
            return
        except Exception as e:
            print(f"[!] HTML send failed: {e}, falling back to plain text", flush=True)
            for chunk in split_plain_chunks(text, 3800):
                bot.send_message(chat_id, chunk)
            return

    # Try splitting cleanly by command sections if total HTML <= 8500 and every single part <= 3900
    if len(html_text) <= 8500:
        raw_parts = re.split(r'(?=<b>(?:📌\s*)?Command:)', html_text, flags=re.IGNORECASE)
        if len(raw_parts) <= 1:
            raw_parts = html_text.split("\n\n---\n\n")

        parts = []
        curr = ""
        oversized_part = False
        for p in raw_parts:
            if len(p) > 3900:
                oversized_part = True
                break
            if len(curr) + len(p) + 2 > 3800:
                if curr:
                    parts.append(curr)
                curr = p
            else:
                curr = curr + "\n\n" + p if curr else p
        if curr:
            parts.append(curr)

        if not oversized_part and parts:
            all_sent = True
            for part in parts:
                try:
                    bot.send_message(chat_id, part, parse_mode="HTML", disable_web_page_preview=True)
                except Exception as e:
                    print(f"[!] Part HTML send failed: {e}", flush=True)
                    all_sent = False
                    break
            if all_sent:
                return

    # Send as .md document for long or single-block oversized responses
    filename = "telebotcreator_tpy_code.md" if platform_mode == "tbc" else "bots_business_code.md"
    raw_bytes = text.encode('utf-8')
    file_bytes = io.BytesIO(raw_bytes)
    file_bytes.name = filename
    try:
        bot.send_document(chat_id, file_bytes, caption=file_caption)
    except Exception as e:
        print(f"[!] Document send error: {e}", flush=True)
        file_bytes = io.BytesIO(raw_bytes)
        file_bytes.name = filename
        bot.send_document(chat_id, file_bytes)


# ---------- CORE AI PROMPT PROCESSOR ----------

def process_prompt(chat_id, user_id, prompt, username=None):
    print(f"[*] [User {user_id}] Received prompt (len={len(prompt)}): {prompt[:80]!r}...", flush=True)
    is_adm = is_admin_user(user_id, username)
    req_type = classify_request_type(prompt)

    allowed, used, limit, is_premium = database.check_daily_limit(user_id, request_type=req_type, is_admin=is_adm)
    if not allowed:
        limits = database.get_limits_config()
        type_label = "Code Fix / Debug" if req_type == "fix" else "New Bot / Code Generation"
        limit_msg = (
            f"⚠️ <b>Daily {type_label} Limit Reached!</b>\n\n"
            f"You have used <b>{used} / {limit}</b> {type_label.lower()}s for today.\n\n"
            "💎 <b>Upgrade to Premium:</b>\n"
            f"• <b>{format_limit(limits['prem_gen'])} New Code Generations</b> per day\n"
            f"• <b>{format_limit(limits['prem_fix'])} Code Fixes & Debugging</b> per day\n"
            "• Both Bots.Business (BJS) & TelebotCreator (TPY) support\n"
            "• Priority AI response speed\n"
            "• <b>Price:</b> ₹29 for 7 Days\n\n"
            f"👉 <b>To purchase Premium, contact Owner:</b> {OWNER_HANDLE}"
        )
        markup = InlineKeyboardMarkup()
        markup.row(InlineKeyboardButton("💬 Buy Premium (₹29 / 7 Days)", url=f"https://t.me/{OWNER_HANDLE.lstrip('@')}"))
        bot.send_message(chat_id, limit_msg, reply_markup=markup, parse_mode="HTML")
        return

    platform_mode = database.get_user_platform(user_id)
    if req_type == "fix":
        mode_label = "TelebotCreator TPY" if platform_mode == "tbc" else "Bots.Business BJS"
        status_header = f"🛠️ <b>Analyzing & Fixing {mode_label} Code...</b>"
    elif platform_mode == "tbc":
        status_header = "⚡ <b>Designing TelebotCreator (TPY) Code...</b>"
    else:
        status_header = "🌐 <b>Designing Bots.Business (BJS) Code...</b>"

    status_msg = None
    try:
        status_msg = bot.send_message(
            chat_id,
            f"{status_header}\n<i>Processing syntax, commands, and logic. Please wait 10-15 seconds...</i>",
            parse_mode="HTML"
        )
    except Exception:
        pass

    try:
        bot.send_chat_action(chat_id, 'typing')
        active_provider = database.get_setting("ai_provider", config.AI_PROVIDER)
        response = ai_engine.generate_response(user_id, prompt, platform_mode=platform_mode, provider_override=active_provider)

        database.increment_daily_count(user_id, request_type=req_type)

        if status_msg:
            try:
                bot.delete_message(chat_id, status_msg.message_id)
            except Exception:
                pass

        send_long_message(chat_id, response, user_id, platform_mode)

        user_info = database.get_or_create_user(user_id, username)
        limits = database.get_limits_config()
        if is_adm:
            gen_rem_str = "Unlimited ♾️"
            fix_rem_str = "Unlimited ♾️"
        else:
            g_lim = limits["prem_gen"] if is_premium else limits["free_gen"]
            f_lim = limits["prem_fix"] if is_premium else limits["free_fix"]
            g_used = user_info.get("daily_generations") or 0
            f_used = user_info.get("daily_fixes") or 0
            gen_rem_str = "Unlimited ♾️" if g_lim < 0 else f"{max(0, g_lim - g_used)}/{g_lim}"
            fix_rem_str = "Unlimited ♾️" if f_lim < 0 else f"{max(0, f_lim - f_used)}/{f_lim}"

        quota_text = (
            f"💡 <i>Remaining Today — New Code: <b>{gen_rem_str}</b> | "
            f"Code Fixes: <b>{fix_rem_str}</b> | Mode: {get_platform_label(platform_mode)}</i>"
        )
        try:
            bot.send_message(chat_id, quota_text, parse_mode="HTML")
        except Exception:
            pass

    except Exception as e:
        print(f"[!] Error in process_prompt: {e}", flush=True)
        if status_msg:
            try:
                bot.delete_message(chat_id, status_msg.message_id)
            except Exception:
                pass
        try:
            err_preview = str(e)[:800]
            bot.send_message(chat_id, f"⚠️ Error: {err_preview}")
        except Exception:
            pass


# ---------- BACKGROUND EXPIRY NOTIFICATION THREAD ----------

def expiry_checker_loop():
    while True:
        try:
            expiring_users = database.get_expiring_premium_users()
            for u in expiring_users:
                uid = u["user_id"]
                exp_date = u["premium_expires_at"][:10]
                warning_text = (
                    "⚠️ <b>Premium Expiration Notice!</b>\n\n"
                    f"Your Premium subscription will expire on <b>{exp_date}</b> (within 2 days).\n\n"
                    f"To renew your plan for another 7 days (₹29), please contact owner: {OWNER_HANDLE}"
                )
                try:
                    bot.send_message(uid, warning_text, parse_mode="HTML")
                    database.mark_expiry_warned(uid)
                except Exception as e:
                    print(f"[!] Could not send expiry warning to {uid}: {e}")
        except Exception as e:
            print(f"[!] Expiry checker loop error: {e}")
        time.sleep(3600)


t = threading.Thread(target=expiry_checker_loop, daemon=True)
t.start()

if __name__ == '__main__':
    print("[*] Multi-Platform BJS & TPY Bot Architect is running...")
    print(f"[*] Token: {config.TELEGRAM_BOT_TOKEN[:10]}...")
    bot.infinity_polling(skip_pending=True)
