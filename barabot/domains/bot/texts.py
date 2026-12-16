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
    chats_recent: str  # the chats message while no chat is picked but some are listed to tap
    chats_empty: str  # the same without any
    chats_label: str
    chats_more: str
    not_found: str
    unreadable: str  # {chats}
    bot_needed: str
    pick_prompt: str  # with the buttons that open Telegram's chat picker
    pick_group: str  # button
    pick_channel: str  # button
    pick_private_channel: str  # {title}
    pick_basic_group: str  # {title}
    cancel_ask: str  # before Cancel drops a draft with chats picked
    edit_cancel_ask: str  # {id}; the same while changing a subscription
    cancel_yes: str
    cancel_no: str
    # groups.py, not in answer to anything; {bot} is @username, {link} the t.me/c link, {title} the chat's
    bot_request: str  # {link}, {subs}, {bot}; one chat
    bot_request_many: str  # {chats}, {bot}; a block per chat: its link, then its subscriptions
    bot_button: str
    bot_added: str  # {title}, {subs}; to every owner once the bot is in the chat
    bot_unnamed: str  # {title}; to whoever added the bot to a chat no subscription has
    bot_not_needed: str  # {title}; to whoever added the bot to a chat the scraper account reads already
    bot_removed: str  # {title}, {subs}, {bot}
    sub_line: str  # {id}, {query}; one subscription in {subs}, which has a line for each
    too_many: str  # {max}
    no_chats: str
    stale: str
    cancelled: str
    save_failed: str  # {error}
    saved: str  # {id}
    open_subscriptions: str
    edit_title: str  # {id}, in place of proposal_title while changing a subscription
    edit_ask: str  # /editsub without a subscription
    edit_missing: str  # {id}
    edit_cancelled: str  # {id}
    updated: str  # {id}

    # removesub.py; posts_from, not_from, about, chats_label and cancel come from above
    remove_ask: str
    remove_found: str  # {search}
    remove_none: str
    remove_no_match: str  # {search}
    remove_confirm: str  # {id}, above the full subscription
    remove_warning: str
    remove_done: str  # {id}
    remove_gone: str  # {id}
    remove_kept: str  # {id}
    remove_closed: str
    delete: str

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

    # preview.py: /preview, /why and the steps a thinking draft shows while they work
    preview_ask: str
    preview_refused: str  # {error}
    preview_title: str  # {id}, {hours}
    preview_title_texts: str  # {query}, {hours}; a preview of texts that are not saved, started by the agent
    preview_chats: str
    chat_full: str  # {chat}, {since}
    chat_pulling: str  # {chat}
    chat_bot: str  # {chat}, {since}
    chat_joining: str  # {chat}
    chat_none: str  # {chat}
    preview_checked: str  # {checked}, {matched}
    preview_capped: str  # {checked}, {available}, {matched}
    preview_item: str  # {n}, {snippet}, {author_p}, {p_fits}
    preview_more: str  # {count}
    preview_failed_posts: str  # {count}
    preview_budget: str
    preview_later: str
    preview_error: str
    preview_ready: str  # {query}, {matched}, {checked}; to an MCP user whose assistant stopped waiting
    step_subscription: str
    step_collecting: str
    step_waiting: str  # {chats}
    step_checking: str  # {checked}, {total}
    step_post: str
    step_matches: str
    why_ask: str
    why_unknown: str
    why_title: str
    why_gone: str  # the listing message's version was checked on no subscription the user still has
    why_matched: str  # {id}, {author}, {author_p}, {query}, {p_fits}, {author_min}, {fits_min}
    why_author_low: str  # {id}, {author}, {author_p}, {author_min}
    why_not_fits: str  # {id}, {query}
    why_unclear: str  # {id}, {query}
    why_unsure: str  # {id}, {query}, {p_fits}, {fits_min}
    why_photos: str
    why_old_wording: str

    # agent.py: the agent's answers to plain messages, the changes it proposes and its thinking steps
    agent_failed: str  # the model could not be reached or took too long
    agent_round_cap: str  # the turn ran out of tool rounds without an answer
    agent_empty: str  # the model answered nothing
    agent_proposed: str  # the model proposed a change without a word
    agent_add_title: str
    agent_update_title: str  # {id}
    agent_was: str  # {value}; the old value under a changed field
    agent_none: str  # an author_not the change removes
    agent_confirm_hint: str  # under a proposal
    agent_cancelled: str
    agent_change_failed: str  # {error}
    agent_pick_hint: str  # with the chat picker under an agent's question about chats
    agent_answer: str  # {answer}; under a question the user answered
    step_agent_thinking: str
    step_agent_subscriptions: str
    step_agent_recent_chats: str
    step_agent_ask: str
    step_agent_preview: str  # {chats}
    step_agent_preview_saved: str  # {id}
    step_agent_get_preview: str
    step_agent_add: str
    step_agent_update: str
    step_agent_remove: str
    step_agent_tool: str  # {tool}


# /lang buttons name each language in itself.
LANGUAGE_NAMES: dict[Lang, str] = {"en": "English", "ru": "Русский"}

EN = Texts(
    menu_button="Subscriptions",
    commands=(
        ("addsub", "Describe what to look for"),
        ("removesub", "Remove a subscription"),
        ("preview", "See what a subscription would have found"),
        ("why", "Reply to a listing: why it was sent"),
        ("mcp", "Manage subscriptions from your AI assistant"),
        ("lang", "Switch the language"),
    ),
    welcome=(
        "Hi! I read Telegram chats and send you the listings you are looking for.\n\n"
        "Send /addsub and describe what you need in your own words, for example "
        '"rent a 2-room flat in Prague up to 20 000 Kč, cats allowed". You don\'t have to pick keywords: '
        "I compare every listing with your description by meaning, not by matching words.\n\n"
        "A description is saved as a subscription. While it exists, new matching listings arrive in this chat.\n\n"
        'You can also just write to me: "what am I subscribed to?", "stop sending me bikes", or reply to a '
        'listing with "why did I get this?". I\'ll do it, and ask before I change anything.\n\n'
        "/addsub adds a subscription; the description can go right after it: /addsub buy a used road bike.\n"
        "/removesub removes one; add a word from it to find it, like /removesub bike.\n"
        "/preview 3 shows what subscription #3 would have found in the last day; /preview 3 48 looks back 48 hours.\n"
        "/why, sent as a reply to a listing, tells which subscription it matched and how sure I was.\n"
        "/mcp connects your AI assistant, so you can manage subscriptions by talking to it.\n"
        "/lang switches the language.\n\n"
        "The Subscriptions button opens the ones you have."
    ),
    mcp=(
        "You can manage subscriptions by talking to your AI assistant. In Claude, open Settings &gt; Connectors "
        "&gt; Add custom connector, paste this link and log in with Telegram:\n<code>{url}</code>"
    ),
    error="Something went wrong. Please try again.",
    lang_ask="Choose the language.",
    lang_set="I'll write in English now.",
    ask=(
        "What should I look for? Describe it in your own words, the way you would tell a friend, for example "
        '"rent a 2-room flat in Prague up to 20 000 Kč, cats allowed" or "buy a used road bike".\n\n'
        "You don't need keywords: I search by meaning, not by matching words. "
        "Put the price, the area and other conditions right into the description."
    ),
    too_long_message="That's too long for me. Please keep it under {max} characters.",
    too_long_result="That came out too long. Please describe it more briefly.",
    failed="I couldn't process that right now. Please try again in a minute.",
    proposal_title="Here's what I'll look for:",
    posts_from="Posts from: ",
    not_from="Not from: ",
    about="About: ",
    confirm_hint=(
        "If that's right, press Confirm. If not, tell me in your own words what to change, "
        'like "cheaper than 500 €" or "no, I\'m the one selling".'
    ),
    confirmed="Confirmed.",
    chats_ask=(
        "Which chats should I watch? Send @usernames, t.me links or folder links, several in one message if you like."
    ),
    chats_recent="Tap a chat to pick it.",
    chats_empty="No chats picked yet.",
    chats_label="Chats: ",
    chats_more="Tap a chat to uncheck it or check it again, or send more chats. Save is under the message box.",
    not_found="I found no chats in that. Send @usernames or t.me links.",
    unreadable="I couldn't read {chats}.",
    bot_needed=("I don't read a private chat like this one yet. Once you save, I'll send a button that adds me there."),
    pick_prompt="Or pick one of your own chats with the buttons below.",
    pick_group="Pick a group",
    pick_channel="Pick a channel",
    pick_private_channel=(
        '"{title}" is a private channel, and I can read one only through an invite link. Send me its invite link.'
    ),
    pick_basic_group=(
        '"{title}" is a basic group, and I can\'t read those. '
        "Turn it into a supergroup in the group's settings, then pick it again."
    ),
    cancel_ask="Cancel? This subscription and its chats won't be saved.",
    edit_cancel_ask="Cancel? Subscription #{id} stays as it was, and these changes are lost.",
    cancel_yes="Yes, cancel",
    cancel_no="No, go on",
    bot_request=(
        "I can't get into {link} on my own, so I can't read it.\n\n"
        "Subscriptions with this chat:\n{subs}\n\n"
        "Tap the button and pick this chat to add me there. I'll read it from then on. "
        "If its members can't add bots, ask an admin to add {bot}."
    ),
    bot_request_many=(
        "I can't get into these chats on my own, so I can't read them:\n\n{chats}\n\n"
        "Tap the button and pick one of them to add me there, then tap it again for each of the others. "
        "I'll read each chat from then on. If a chat's members can't add bots, ask an admin to add {bot}."
    ),
    bot_button="Add the bot to the chat",
    bot_added='I\'m in "{title}" now and read its new messages. Subscriptions with this chat:\n{subs}',
    bot_unnamed=(
        'No subscription has "{title}", so I\'m leaving it. '
        "Add the chat to a subscription first, and I'll send a button that adds me there."
    ),
    bot_not_needed='I already read "{title}" without being in it, so I\'m leaving it.',
    bot_removed=(
        'I was removed from "{title}", so these subscriptions get nothing from it now:\n{subs}\n\n'
        "To add me back, tap the button and pick the chat, or ask an admin to add {bot}."
    ),
    sub_line="• #{id} {query}",
    too_many="A subscription takes up to {max} chats; I kept the first {max}.",
    no_chats="Add at least one chat first.",
    stale="This button is outdated.",
    cancelled="Cancelled. Send /addsub to start again.",
    save_failed="Couldn't save the subscription: {error}",
    saved="Subscription #{id} saved. New matching listings will arrive in this chat.",
    open_subscriptions="Open subscriptions",
    edit_title="Subscription #{id}:",
    edit_ask="Which subscription? Open your subscriptions and tap the pencil next to the one to change.",
    edit_missing="There's no subscription #{id}. Open your subscriptions to pick one.",
    edit_cancelled="Cancelled. Subscription #{id} stays as it was.",
    updated="Subscription #{id} updated.",
    remove_ask="Which subscription should I remove?",
    remove_found='Subscriptions with "{search}". Which one should I remove?',
    remove_none="You have no subscriptions. Send /addsub to add one.",
    remove_no_match='No subscription has "{search}". Send /removesub to see them all.',
    remove_confirm="Remove subscription #{id}?",
    remove_warning="I'll stop sending listings for it.",
    remove_done="Subscription #{id} removed.",
    remove_gone="Subscription #{id} is already gone.",
    remove_kept="Cancelled. Subscription #{id} stays.",
    remove_closed="Cancelled.",
    delete="Delete",
    confirm="Confirm",
    cancel="Cancel",
    save="Save",
    quoted='"{query}"',
    matched="Matches {queries}",
    unmatched="Edited, no longer matches",
    removed="The listing was deleted",
    connected=(
        "Barabot is connected to your assistant. Tell it in your own words what you are looking for "
        "and it will set up a subscription. Matching listings will arrive in this chat."
    ),
    preview_ask=(
        "Which subscription? Send /preview with its number, like /preview 3. "
        "Add hours to look further back: /preview 3 48."
    ),
    preview_refused="I can't preview that: {error}",
    preview_title="Preview of #{id}, last {hours} h",
    preview_title_texts='Preview of "{query}", last {hours} h',
    preview_chats="Chats:",
    chat_full="• {chat}: read, posts since {since}",
    chat_pulling="• {chat}: just joined, still reading its recent posts",
    chat_bot="• {chat}: read by the bot, posts since {since} only",
    chat_joining="• {chat}: not joined yet, no posts",
    chat_none="• {chat}: I can't read it",
    preview_checked="Checked {checked} posts, {matched} would have matched.",
    preview_capped="Checked the newest {checked} of {available} posts, {matched} would have matched.",
    preview_item="{n}. {snippet}\nauthor {author_p:.2f}, fits {p_fits:.2f}",
    preview_more="…and {count} more.",
    preview_failed_posts="{count} posts went unchecked: the model did not answer.",
    preview_budget="The spend limit was reached, so the rest went unchecked.",
    preview_later="Some chats aren't ready yet. I'll send the preview here when it's done.",
    preview_error="The preview failed. Please try again later.",
    preview_ready=(
        'The preview of "{query}" is ready: {matched} of {checked} posts would have matched. '
        "Ask your assistant to show it."
    ),
    step_subscription="Finding the subscription",
    step_collecting="Collecting recent posts",
    step_waiting="Waiting until I can read {chats}",
    step_checking="Checking {checked} of {total} posts",
    step_post="Finding the post",
    step_matches="Finding which subscription matched",
    why_ask="Reply to a listing I sent with /why, and I'll tell you which subscription it matched.",
    why_unknown="That isn't a listing I sent. Reply to one of them with /why.",
    why_title="How I checked this post:",
    why_gone="None of your subscriptions that checked this post is still there.",
    why_matched=(
        '#{id} matched: the author looks like "{author}" ({author_p:.2f}, needs {author_min:.2f}) '
        'and the post fits "{query}" ({p_fits:.2f}, needs {fits_min:.2f}).'
    ),
    why_author_low='#{id} did not match: the author doesn\'t look like "{author}" ({author_p:.2f}, needs {author_min:.2f}).',
    why_not_fits='#{id} did not match: the post doesn\'t fit "{query}".',
    why_unclear='#{id} did not match: the post doesn\'t say enough to tell whether it fits "{query}".',
    why_unsure='#{id} did not match: it fits "{query}" only {p_fits:.2f}, and needs {fits_min:.2f}.',
    why_photos=" I looked at the photos too.",
    why_old_wording=" That was an earlier wording of the subscription.",
    agent_failed="Sorry, I can't answer right now. Please try again in a minute.",
    agent_round_cap="Sorry, that took me too many steps. Try asking for one thing at a time.",
    agent_empty="Sorry, I have no answer to that. Could you put it another way?",
    agent_proposed="Here is what I'd change. Press Confirm to do it.",
    agent_add_title="Add this subscription?",
    agent_update_title="Change subscription #{id}?",
    agent_was="was: {value}",
    agent_none="none",
    agent_confirm_hint="Nothing changes until you press Confirm.",
    agent_cancelled="Cancelled. Nothing changed.",
    agent_change_failed="Couldn't do it: {error}",
    agent_pick_hint="Or pick another chat with the buttons under the message box.",
    agent_answer="Your answer: {answer}",
    step_agent_thinking="Thinking",
    step_agent_subscriptions="Reading your subscriptions",
    step_agent_recent_chats="Looking at your earlier chats",
    step_agent_ask="Preparing a question",
    step_agent_preview="Checking recent posts in {chats}",
    step_agent_preview_saved="Checking recent posts for #{id}",
    step_agent_get_preview="Looking up the preview",
    step_agent_add="Preparing a subscription",
    step_agent_update="Preparing the change",
    step_agent_remove="Preparing the removal",
    step_agent_tool="Using {tool}",
)

# Gender-neutral wording on purpose: the bot has no gender, so no "нашёл" or "оставил".
RU = Texts(
    menu_button="Подписки",
    commands=(
        ("addsub", "Описать, что искать"),
        ("removesub", "Удалить подписку"),
        ("preview", "Что подписка нашла бы за последнее время"),
        ("why", "Ответом на объявление: почему оно пришло"),
        ("mcp", "Управлять подписками через ИИ-ассистента"),
        ("lang", "Сменить язык"),
    ),
    welcome=(
        "Привет! Я читаю чаты в Telegram и присылаю объявления, которые вы ищете.\n\n"
        "Отправьте /addsub и опишите своими словами, что вам нужно, например "
        "«сниму двушку в Праге до 20 000 Kč, чтобы пускали с котом». Ключевые слова подбирать не нужно: "
        "я сравниваю каждое объявление с вашим описанием по смыслу, а не по совпадению слов.\n\n"
        "Описание сохраняется как подписка. Пока она есть, новые подходящие объявления приходят в этот чат.\n\n"
        "Можно и просто написать: «на что я подписан?», «не присылай больше велосипеды» или ответить на "
        "объявление «почему это пришло?». Я сделаю, а перед любым изменением спрошу.\n\n"
        "/addsub добавляет подписку; описание можно написать сразу: /addsub куплю б/у шоссейный велосипед.\n"
        "/removesub удаляет подписку; чтобы найти её, добавьте слово из неё, например /removesub велосипед.\n"
        "/preview 3 показывает, что подписка №3 нашла бы за последние сутки; /preview 3 48 — за 48 часов.\n"
        "/why ответом на объявление объясняет, под какую подписку оно подошло и насколько уверенно.\n"
        "/mcp подключает ИИ-ассистента, чтобы управлять подписками в разговоре с ним.\n"
        "/lang переключает язык.\n\n"
        "Кнопка «Подписки» открывает ваши подписки."
    ),
    mcp=(
        "Подписками можно управлять в разговоре с ИИ-ассистентом. В Claude откройте Settings &gt; Connectors "
        "&gt; Add custom connector, вставьте эту ссылку и войдите через Telegram:\n<code>{url}</code>"
    ),
    error="Что-то пошло не так. Попробуйте ещё раз.",
    lang_ask="Выберите язык.",
    lang_set="Теперь я пишу по-русски.",
    ask=(
        "Что искать? Опишите своими словами, как рассказали бы знакомому, например "
        "«сниму двушку в Праге до 20 000 Kč, чтобы пускали с котом» или «куплю б/у шоссейный велосипед».\n\n"
        "Ключевые слова не нужны: я ищу по смыслу, а не по совпадению слов. "
        "Цену, район и другие условия пишите прямо в описании."
    ),
    too_long_message="Слишком длинно. Пожалуйста, уложитесь в {max} символов.",
    too_long_result="Получилось слишком длинно. Опишите, пожалуйста, короче.",
    failed="Сейчас не получилось это обработать. Попробуйте через минуту.",
    proposal_title="Вот что буду искать:",
    posts_from="Кто пишет: ",
    not_from="Не подходит: ",
    about="О чём: ",
    confirm_hint=(
        "Если всё так, нажмите «Подтвердить». Если нет, напишите своими словами, что поменять, "
        "например «дешевле 500 €» или «наоборот, я продаю»."
    ),
    confirmed="Подтверждено.",
    chats_ask=(
        "За какими чатами следить? Пришлите @username, ссылки t.me или ссылки на папки, "
        "можно несколько в одном сообщении."
    ),
    chats_recent="Нажмите на чат, чтобы выбрать его.",
    chats_empty="Чаты пока не выбраны.",
    chats_label="Чаты: ",
    chats_more="Нажмите на чат, чтобы снять или вернуть галочку, или пришлите ещё чаты. «Сохранить» под полем ввода.",
    not_found="Чатов здесь не нашлось. Пришлите @username или ссылки t.me.",
    unreadable="Не удалось разобрать: {chats}.",
    bot_needed=("Такой закрытый чат я пока не читаю. После сохранения я пришлю кнопку, чтобы добавить меня туда."),
    pick_prompt="Или выберите один из своих чатов кнопками ниже.",
    pick_group="Выбрать группу",
    pick_channel="Выбрать канал",
    pick_private_channel=(
        "«{title}» — закрытый канал, а читать такие я могу только по пригласительной ссылке. "
        "Пришлите ссылку-приглашение."
    ),
    pick_basic_group=(
        "«{title}» — обычная группа, такие я читать не могу. "
        "Превратите её в супергруппу в настройках группы и выберите снова."
    ),
    cancel_ask="Отменить? Подписка и выбранные чаты не сохранятся.",
    edit_cancel_ask="Отменить? Подписка №{id} останется как была, изменения пропадут.",
    cancel_yes="Да, отменить",
    cancel_no="Нет, продолжить",
    bot_request=(
        "Сам я в {link} попасть не могу, поэтому читать этот чат не могу.\n\n"
        "Подписки с этим чатом:\n{subs}\n\n"
        "Нажмите на кнопку и выберите этот чат, чтобы добавить меня туда. С этого момента я буду его читать. "
        "Если участникам нельзя добавлять ботов, попросите администратора добавить {bot}."
    ),
    bot_request_many=(
        "Сам я в эти чаты попасть не могу, поэтому читать их не могу:\n\n{chats}\n\n"
        "Нажмите на кнопку и выберите один из них, чтобы добавить меня туда, затем повторите для остальных. "
        "С этого момента я буду читать каждый из них. Если участникам чата нельзя добавлять ботов, "
        "попросите администратора добавить {bot}."
    ),
    bot_button="Добавить бота в чат",
    bot_added="Теперь я в чате «{title}» и читаю новые сообщения. Подписки с этим чатом:\n{subs}",
    bot_unnamed=(
        "Чата «{title}» нет ни в одной подписке, поэтому я из него выхожу. "
        "Сначала добавьте чат в подписку, и я пришлю кнопку, чтобы добавить меня туда."
    ),
    bot_not_needed="Чат «{title}» я читаю и без этого, поэтому из него выхожу.",
    bot_removed=(
        "Меня удалили из чата «{title}», и эти подписки больше ничего из него не получают:\n{subs}\n\n"
        "Чтобы вернуть меня, нажмите на кнопку и выберите чат или попросите администратора добавить {bot}."
    ),
    sub_line="• №{id} {query}",
    too_many="В подписке может быть до {max} чатов, оставлены первые {max}.",
    no_chats="Сначала добавьте хотя бы один чат.",
    stale="Эта кнопка устарела.",
    cancelled="Отменено. Чтобы начать заново, отправьте /addsub.",
    save_failed="Не удалось сохранить подписку: {error}",
    saved="Подписка №{id} сохранена. Новые подходящие объявления будут приходить в этот чат.",
    open_subscriptions="Открыть подписки",
    edit_title="Подписка №{id}:",
    edit_ask="Какую подписку изменить? Откройте подписки и нажмите на карандаш рядом с нужной.",
    edit_missing="Подписки №{id} нет. Откройте подписки, чтобы выбрать.",
    edit_cancelled="Отменено. Подписка №{id} осталась как была.",
    updated="Подписка №{id} обновлена.",
    remove_ask="Какую подписку удалить?",
    remove_found="Подписки со словами «{search}». Какую удалить?",
    remove_none="Подписок нет. Чтобы добавить, отправьте /addsub.",
    remove_no_match="Подписок со словами «{search}» нет. Отправьте /removesub, чтобы увидеть все.",
    remove_confirm="Удалить подписку №{id}?",
    remove_warning="Я перестану присылать по ней объявления.",
    remove_done="Подписка №{id} удалена.",
    remove_gone="Подписки №{id} уже нет.",
    remove_kept="Отменено. Подписка №{id} остаётся.",
    remove_closed="Отменено.",
    delete="Удалить",
    confirm="Подтвердить",
    cancel="Отмена",
    save="Сохранить",
    quoted="«{query}»",
    matched="Подходит под {queries}",
    unmatched="Изменено, больше не подходит",
    removed="Объявление удалено",
    connected=(
        "Barabot подключён к вашему ассистенту. Расскажите ему своими словами, что ищете, "
        "и он настроит подписку. Подходящие объявления будут приходить в этот чат."
    ),
    preview_ask=(
        "Какую подписку? Отправьте /preview с её номером, например /preview 3. "
        "Чтобы заглянуть дальше в прошлое, добавьте часы: /preview 3 48."
    ),
    preview_refused="Не получается показать: {error}",
    preview_title="Что нашла бы подписка №{id} за {hours} ч",
    preview_title_texts="Что нашлось бы по «{query}» за {hours} ч",
    preview_chats="Чаты:",
    chat_full="• {chat}: читаю, объявления с {since}",
    chat_pulling="• {chat}: чат только что добавлен, читаю его недавние объявления",
    chat_bot="• {chat}: читает бот, объявления только с {since}",
    chat_joining="• {chat}: ещё не в чате, объявлений нет",
    chat_none="• {chat}: читать не могу",
    preview_checked="Проверено объявлений: {checked}, подошло бы: {matched}.",
    preview_capped="Проверены {checked} самых новых из {available}, подошло бы: {matched}.",
    preview_item="{n}. {snippet}\nавтор {author_p:.2f}, подходит {p_fits:.2f}",
    preview_more="…и ещё {count}.",
    preview_failed_posts="Не проверено объявлений: {count}, модель не ответила.",
    preview_budget="Лимит расходов исчерпан, остальное не проверено.",
    preview_later="Некоторые чаты ещё не готовы. Пришлю результат сюда, когда он будет готов.",
    preview_error="Не получилось. Попробуйте позже.",
    preview_ready=(
        "Проверка подписки «{query}» готова: подошло бы {matched} из {checked} объявлений. "
        "Попросите ассистента показать результат."
    ),
    step_subscription="Ищу подписку",
    step_collecting="Собираю недавние объявления",
    step_waiting="Жду, пока смогу читать {chats}",
    step_checking="Проверяю объявления: {checked} из {total}",
    step_post="Ищу объявление",
    step_matches="Ищу, под какую подписку оно подошло",
    why_ask="Ответьте командой /why на объявление от меня, и я расскажу, под какую подписку оно подошло.",
    why_unknown="Это не объявление от меня. Ответьте командой /why на одно из них.",
    why_title="Как проверялось это объявление:",
    why_gone="Подписок, которые проверяли это объявление, у вас больше нет.",
    why_matched=(
        "№{id} подошла: автор похож на «{author}» ({author_p:.2f}, нужно {author_min:.2f}), "
        "и объявление подходит под «{query}» ({p_fits:.2f}, нужно {fits_min:.2f})."
    ),
    why_author_low="№{id} не подошла: автор не похож на «{author}» ({author_p:.2f}, нужно {author_min:.2f}).",
    why_not_fits="№{id} не подошла: объявление не подходит под «{query}».",
    why_unclear="№{id} не подошла: по объявлению не понять, подходит ли оно под «{query}».",
    why_unsure="№{id} не подошла: подходит под «{query}» только на {p_fits:.2f}, нужно {fits_min:.2f}.",
    why_photos=" Фото тоже учитывались.",
    why_old_wording=" Это была прежняя формулировка подписки.",
    agent_failed="Извините, сейчас не получается ответить. Попробуйте через минуту.",
    agent_round_cap="Извините, это заняло слишком много шагов. Попробуйте просить по одному делу за раз.",
    agent_empty="Извините, тут мне нечего ответить. Можно сформулировать иначе?",
    agent_proposed="Вот предлагаемое изменение. Нажмите «Подтвердить», чтобы применить.",
    agent_add_title="Добавить такую подписку?",
    agent_update_title="Изменить подписку №{id}?",
    agent_was="было: {value}",
    agent_none="нет",
    agent_confirm_hint="Ничего не изменится, пока вы не нажмёте «Подтвердить».",
    agent_cancelled="Отменено. Ничего не изменилось.",
    agent_change_failed="Не получилось: {error}",
    agent_pick_hint="Или выберите другой чат кнопками под полем ввода.",
    agent_answer="Ваш ответ: {answer}",
    step_agent_thinking="Думаю",
    step_agent_subscriptions="Смотрю ваши подписки",
    step_agent_recent_chats="Смотрю ваши прежние чаты",
    step_agent_ask="Готовлю вопрос",
    step_agent_preview="Проверяю недавние объявления в {chats}",
    step_agent_preview_saved="Проверяю недавние объявления для подписки №{id}",
    step_agent_get_preview="Смотрю результат проверки",
    step_agent_add="Готовлю подписку",
    step_agent_update="Готовлю изменение",
    step_agent_remove="Готовлю удаление",
    step_agent_tool="Использую {tool}",
)

_TEXTS: dict[Lang, Texts] = {"en": EN, "ru": RU}


def texts(lang: Lang) -> Texts:
    return _TEXTS[lang]
