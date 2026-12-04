"""Everything the bot says, in English and in Russian.

`texts(lang)` picks the set for a user's language, see `language.py`.
Texts are plain unless a field says HTML. Placeholders in braces are
filled with `str.format` where the text is used.
"""

from __future__ import annotations

from dataclasses import dataclass

from barabot.domains.bot.language import Lang


@dataclass(frozen=True)
class Texts:
    # The bot's menu: the button that opens the Mini App and the command list.
    menu_button: str
    commands: tuple[tuple[str, str], ...]  # (command, description)

    # service.py
    welcome: str
    hint: str
    mcp: str  # HTML; {url} is the connector link
    error: str
    lang_ask: str
    lang_set: str

    # addsub.py
    ask: str
    too_long_message: str  # {max}
    too_long_result: str
    failed: str
    proposal_title: str
    posts_from: str
    not_from: str
    about: str
    confirm_hint: str
    confirmed: str
    chats_ask: str
    chats_recent: str
    chats_label: str
    chats_more: str
    not_found: str
    unreadable: str  # {chats}
    too_many: str  # {max}
    no_chats: str
    stale: str
    cancelled: str
    save_failed: str  # {error}
    saved: str  # {id}
    open_subscriptions: str
    confirm: str
    cancel: str
    save: str

    # notifier.py; the link to the post follows on its own line
    quoted: str  # {query}, one subscription's query inside `matched`
    matched: str  # {queries}
    unmatched: str
    removed: str

    # mcp/server.py, sent once the user connects their AI assistant
    connected: str


# /lang buttons name each language in itself.
LANGUAGE_NAMES: dict[Lang, str] = {"en": "English", "ru": "Русский"}

EN = Texts(
    menu_button="Subscriptions",
    commands=(
        ("addsub", "Add a subscription"),
        ("mcp", "Manage subscriptions from your AI assistant"),
        ("lang", "Switch the language"),
    ),
    welcome=(
        "Hi! I watch Telegram chats and send you new posts that match your subscriptions.\n\n"
        "/addsub adds a subscription.\n"
        "/mcp connects your AI assistant, so you can manage subscriptions by talking to it.\n"
        "/lang switches the language.\n\n"
        "The Subscriptions button opens the ones you have."
    ),
    hint="Send /addsub to add a subscription.",
    mcp=(
        "You can manage subscriptions by talking to your AI assistant. In Claude, open Settings &gt; Connectors "
        "&gt; Add custom connector, paste this link and log in with Telegram:\n<code>{url}</code>"
    ),
    error="Something went wrong. Please try again.",
    lang_ask="Choose the language.",
    lang_set="I'll write in English now.",
    ask=(
        "What should I look for? Describe it in your own words, for example "
        '"rent a 2-room flat in Prague up to 20 000 Kč" or "buy a used road bike".'
    ),
    too_long_message="That's too long for me. Please keep it under {max} characters.",
    too_long_result="That came out too long. Please describe it more briefly.",
    failed="I couldn't process that right now. Please try again in a minute.",
    proposal_title="Here's the subscription:",
    posts_from="Posts from: ",
    not_from="Not from: ",
    about="About: ",
    confirm_hint="Confirm it, or send a message to change something.",
    confirmed="Confirmed.",
    chats_ask=(
        "Which chats should I watch? Send @usernames, t.me links or folder links, several in one message if you like."
    ),
    chats_recent=" Or tap chats from your earlier subscriptions.",
    chats_label="Chats: ",
    chats_more="Send more chats, or press Save.",
    not_found="I found no chats in that. Send @usernames or t.me links.",
    unreadable="I couldn't read {chats}.",
    too_many="A subscription takes up to {max} chats; I kept the first {max}.",
    no_chats="Add at least one chat first.",
    stale="This button is outdated.",
    cancelled="Cancelled. Send /addsub to start again.",
    save_failed="Couldn't save the subscription: {error}",
    saved="Subscription #{id} saved. Matching new posts will arrive in this chat.",
    open_subscriptions="Open subscriptions",
    confirm="Confirm",
    cancel="Cancel",
    save="Save",
    quoted='"{query}"',
    matched="Matches {queries}",
    unmatched="Edited, no longer matches",
    removed="The listing was deleted",
    connected=(
        "Barabot is connected to your assistant. Ask it to set up a subscription; "
        "matching listings will arrive in this chat."
    ),
)

# Gender-neutral wording on purpose: the bot has no gender, so no "нашёл" or "оставил".
RU = Texts(
    menu_button="Подписки",
    commands=(
        ("addsub", "Добавить подписку"),
        ("mcp", "Управлять подписками через ИИ-ассистента"),
        ("lang", "Сменить язык"),
    ),
    welcome=(
        "Привет! Я слежу за чатами в Telegram и присылаю новые посты, которые подходят под ваши подписки.\n\n"
        "/addsub добавляет подписку.\n"
        "/mcp подключает ИИ-ассистента, чтобы управлять подписками в разговоре с ним.\n"
        "/lang переключает язык.\n\n"
        "Кнопка «Подписки» открывает ваши подписки."
    ),
    hint="Чтобы добавить подписку, отправьте /addsub.",
    mcp=(
        "Подписками можно управлять в разговоре с ИИ-ассистентом. В Claude откройте Settings &gt; Connectors "
        "&gt; Add custom connector, вставьте эту ссылку и войдите через Telegram:\n<code>{url}</code>"
    ),
    error="Что-то пошло не так. Попробуйте ещё раз.",
    lang_ask="Выберите язык.",
    lang_set="Теперь я пишу по-русски.",
    ask=(
        "Что искать? Опишите своими словами, например "
        "«снять двушку в Праге до 20 000 Kč» или «купить б/у шоссейный велосипед»."
    ),
    too_long_message="Слишком длинно. Пожалуйста, уложитесь в {max} символов.",
    too_long_result="Получилось слишком длинно. Опишите, пожалуйста, короче.",
    failed="Сейчас не получилось это обработать. Попробуйте через минуту.",
    proposal_title="Вот подписка:",
    posts_from="Автор: ",
    not_from="Кроме авторов: ",
    about="О чём: ",
    confirm_hint="Подтвердите или напишите, что поменять.",
    confirmed="Подтверждено.",
    chats_ask=(
        "За какими чатами следить? Пришлите @username, ссылки t.me или ссылки на папки, "
        "можно несколько в одном сообщении."
    ),
    chats_recent=" Или выберите чаты из прошлых подписок.",
    chats_label="Чаты: ",
    chats_more="Пришлите ещё чаты или нажмите «Сохранить».",
    not_found="Чатов здесь не нашлось. Пришлите @username или ссылки t.me.",
    unreadable="Не удалось разобрать: {chats}.",
    too_many="В подписке может быть до {max} чатов, оставлены первые {max}.",
    no_chats="Сначала добавьте хотя бы один чат.",
    stale="Эта кнопка устарела.",
    cancelled="Отменено. Чтобы начать заново, отправьте /addsub.",
    save_failed="Не удалось сохранить подписку: {error}",
    saved="Подписка №{id} сохранена. Подходящие новые посты будут приходить в этот чат.",
    open_subscriptions="Открыть подписки",
    confirm="Подтвердить",
    cancel="Отмена",
    save="Сохранить",
    quoted="«{query}»",
    matched="Подходит под {queries}",
    unmatched="Изменено, больше не подходит",
    removed="Объявление удалено",
    connected=(
        "Barabot подключён к вашему ассистенту. Попросите его настроить подписку, "
        "подходящие объявления будут приходить в этот чат."
    ),
)

_TEXTS: dict[Lang, Texts] = {"en": EN, "ru": RU}


def texts(lang: Lang) -> Texts:
    return _TEXTS[lang]
