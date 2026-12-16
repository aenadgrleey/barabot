"""Labeled posts and subscription wordings for the matching bench.

A set is one search: the subscription a user saved, other wordings of it,
the words a keyword filter would look for, and posts labeled with what the
user wants. Labels:

- match: the post offers the thing on its own or for its own price
- bundle: the thing comes inside a larger item or set; whether a user wants
  these is a product decision, so the report counts them apart
- skip: the user does not want the post
- either: the post's text cannot tell, such as "комплектация на фото"

Posts marked "real" come from the watched chats, with contacts replaced.
"""

from __future__ import annotations

from dataclasses import dataclass

from barabot.domains.processor.matching import Subscription

MATCH = "match"
BUNDLE = "bundle"
SKIP = "skip"
EITHER = "either"


@dataclass(frozen=True)
class Post:
    id: str
    label: str
    text: str
    note: str = ""


@dataclass(frozen=True)
class Set:
    name: str
    about: str
    wordings: dict[str, Subscription]  # name -> subscription; "saved" is what the user has
    keywords: tuple[str, ...]  # lowercase stems a keyword filter would look for
    posts: tuple[Post, ...]


def _sub(id: int, author: str, author_not: str | None, query: str, terms: tuple[str, ...] = ()) -> Subscription:
    return Subscription(id, author, author_not, query, terms=terms)


# The words subscription 19's user wrote, as terms; and with Axicube, which the user did not name.
USER_TERMS = ("угломер", "inclimeter", "SKATA", "Архимед", "Neoteck")
WITH_AXICUBE = (*USER_TERMS, "Axicube", "аксикуб")


GONIOMETER = Set(
    name="goniometer",
    about="Subscription 19 on prod: a user wants a goniometer from knife-sharpening flea markets. "
    "The user reported a missed post; Jev rejected every post below on 2026-12-06..10.",
    wordings={
        "saved": _sub(
            1,
            "продаёт угломер или инклинометр",
            "ищет или покупает угломер",
            "угломер, inclimeter, SKATA, Архимед, Neoteck",
        ),
        "bundle": _sub(
            2,
            "продаёт угломер или инклинометр, отдельно или в комплекте со станком",
            "ищет или покупает угломер",
            "угломер или инклинометр, цифровой или механический, отдельно или в комплекте со станком",
        ),
        # The author check never sees the query; a role that names the thing fails on a brand only
        # the query explains. Subscriptions 1-14 used this generic role.
        "generic_author": _sub(
            4,
            "продаёт вещь",
            "автор хочет купить вещь, ищет её или пишет о другом",
            "угломер или инклинометр, цифровой или механический (например Axicube, SKATA, Архимед, Neoteck), "
            "отдельно или в комплекте со станком",
        ),
        "saved+terms": _sub(
            5,
            "продаёт угломер или инклинометр",
            "ищет или покупает угломер",
            "угломер, inclimeter, SKATA, Архимед, Neoteck",
            USER_TERMS,
        ),
        "saved+axicube": _sub(
            6,
            "продаёт угломер или инклинометр",
            "ищет или покупает угломер",
            "угломер, inclimeter, SKATA, Архимед, Neoteck",
            WITH_AXICUBE,
        ),
    },
    keywords=("угломер", "инклинометр", "inclin", "skata", "архимед", "neoteck"),
    posts=(
        # --- real, chat "Заточная барахолка", in the order they arrived
        Post(
            "k2_addon",
            MATCH,
            "Доброго здравия, продаю модернизированный Сергеем токарем станок К2 , ИСПОЛЬЗОВАЛСЯ довольно редко , "
            "цена 25000, отправка из Сургута, озон или СДЭК как Вам угодно. Мои контакты для связи <телефон>, любой "
            "мессенджер и мой тг . @seller . Чем он отличается от к2? Измененной безлюфтовой рамкой на которую я "
            "потратил 12 к. P.S зажимы эти великолепны.... И так же штанга удлиненная при вашем желании, добавлю "
            "угломер Tsprof + 5 к",
            "real; the goniometer is offered for its own price",
        ),
        Post(
            "tib_stone",
            SKIP,
            "Приветствую, продам ТИБ 10 000 грит. Не понял как он работает, использовал пару раз.\n\nЦена вопроса "
            "1 000 р. Отправка Озон за ваш счёт.\n\nСвязь: @seller",
            "real",
        ),
        Post(
            "apex_stones",
            SKIP,
            "Добрый день. Предлагаю абразивные бруски и притиры формата апекс:\n1.Naniwa Chosera 1000 от Gritalon. "
            "Толщина абразива 6мм. Ширина 25мм.  Новый. 3000₽.\n2. Чугунный притир 14/10 на бланке. Ширина 25мм. "
            "Толщина 4мм. Пробег не больше 10 ножей. 1100₽.\n3. Чугунный притир 7/5 на бланке. Ширина 20мм. "
            "Толщина 4мм. Пробег не больше 10 ножей. 1000₽.",
            "real, shortened",
        ),
        Post(
            "quick_clamps",
            SKIP,
            "Всем привет. Продам зажимы Quick. Всё ок, но есть потёртости на лапках - это болячка.\nцена: 6000р\n"
            "Доставка на покупателе\n@seller",
            "real",
        ),
        Post(
            "shapton",
            SKIP,
            "Shapton Kuromaku/Pro\n\nРаботают с каплей воды по принципу Splah&Go\n\nПробег маленький, все камни "
            "160х25х6-7мм + бланк\n\nЦена: 20 тыс\n\nПитер\nДоставка на покупателе\n@seller",
            "real",
        ),
        Post(
            "tsprof_parts",
            SKIP,
            "Продолжу к продаже:\n1) Зажим TSPROF, двойной, матовый, новый. Цена 4000.\n2) Насадка «Линза TSPROF» "
            "Ultra, 6 мм, бу. Цена 1000.\n3) Зажимы универсальные с компенсацией толщины абразива (Z) отв. 6 мм для "
            "станков, новые. Цена 1000.\n4) Компенсатор толщины абразива TSPROF, 8 мм, бу. Цена 500.\n5) "
            "Соединительная муфта, ограничитель хода на штангу 6 мм, бу. Цена 500.",
            "real, shortened",
        ),
        Post(
            "suspension_stones",
            SKIP,
            "1. Алмазная суспензия Gunny Juice 3 микрона\nОдин не тронутый, второй чуть меньше половины.\n💰Цена: "
            "3к за оба\n\n2. Charnley Forest\n💰Цена: 6к\n\n3. Tam o'Shanter\n💰Цена: 5к\n\n4. Llyn Idwal\n💰Цена: "
            "5к\n\n5. Микроскоп PEAK 2001-50X\n💰Цена: 5к\n\nМосква\n@seller",
            "real",
        ),
        Post(
            "kadet",
            SKIP,
            "@seller Кадет Про\n\nРаботал не особо, второе заточное. Состояние норм.\n\nКейс удобный, переходник для "
            "линзовидной заточки.\n\nЦена 12 000 с доставкой СДЭК. Санкт-Петербург",
            "real",
        ),
        Post(
            "k03_photo_kit",
            EITHER,
            "Доброго времени суток. В продаже Профиль К03 в хорошем состоянии, есть следы эксплуатации. "
            "Комплектация на фото/видео. Цена 30 000. Отправка из КБР через СДЭК на покупателе. Могу по "
            "договоренности доукомплектовать камнями. По всем вопросам писать в личку @seller",
            "real; the kit is only in the photos",
        ),
        Post(
            "axicube_lot",
            MATCH,
            "Доброго времени суток. Держатель абразива tsprof с карбоновой направляющей и аксикуб shift. В отличном "
            "состоянии, все работает, аксикуб работает идеально, комплект полный. Цена 8999₽.\nBoride PC 900 1700₽"
            "(возможен обмен на Boride t2 600 или Boride t2 1200)\nНабор из трех узких фирменных брусков кк от "
            "tsprof. Бруски абсолютно новые 120, 400, 1000 по фепа. Цена 1800₽.",
            "real; Axicube Shift is TSPROF's digital goniometer, sold with a holder",
        ),
        Post(
            "k03_axicube",
            BUNDLE,
            "Продам новый к03 Pro SE Мастер (цвет графит). В использовании небыл, абсолютно новый, вскрывался только "
            "для проверки, Axicube Shift, в новом черном фирменном кейсе TSProf. Фото и видео по запросу. 51000, "
            "пересыл за Ваш счёт. Продажи были. Иркутск @seller",
            "real; a machine with a digital goniometer in the set",
        ),
        Post(
            "sharpener_boxes",
            SKIP,
            "Точилка вот такая, может кому-то надо, цена 3500 р. В наличии две штуки, новые, в коробках. @seller",
            "real",
        ),
        Post(
            "pioneer",
            SKIP,
            'Приветствую! Продам "Пионер" . Не использовался. Санкт Петербург. Отправлю . Цена : 13000₽. @seller',
            "real",
        ),
        Post(
            "pioneer_mod",
            SKIP,
            "Продам в Москве, TSPROF PIONEER.\n\nБыл доработан и улучшен мастером. Замена подъёмника, и новый "
            "поворотник.\n\nПоворотник с улучшенным механизмом, был адаптирован именно к Пионер. На другие модели не "
            "пойдёт. Продам как сток сборку с улучшенный подъёмников, так и полностью с новым поворотником. В "
            "комплекте идёт все от стока, всегда можно перевести в сток. Цена за сток 10000р.",
            "real, shortened",
        ),
        Post(
            "blitz",
            SKIP,
            "Продам Блитц С ун.держателями абразива и ящиком д/хранения. Есть потёртости.\n\n25000р, с доставкой "
            "доворимся.\n\n@seller\n\nПродаж было дофига на барахолке.",
            "real",
        ),
        Post(
            "k03_vintage",
            BUNDLE,
            "В продаже уникальный винтажный набор из дополиацеталевой эпохи!\nНабор открывает всем известный "
            "заточной станок TSPROF Профиль К03 на монументальном основании, с дюралевым подъемником старого "
            "образца, со старинным узлом скольжения (еще на подшипниках) и винтажным механическим угломером.\n"
            "Облегченный держатель абразива с планкой поддержки позволяет зажимать как камни апекс формата, так камни "
            "без дюралевой подложки!\nНабор уже укомплектован четырьмя цельнофрезерованными зажимами.\nИ все это в "
            "симпатичном чемодане с эва ложементами.\nИ все это всего за 50 000 рублей!\nПисать в личку: @seller",
            "real, shortened; probably the post the user reported",
        ),
        # --- written: plain hits, and posts that name the thing without offering it
        Post(
            "neoteck_sell",
            MATCH,
            "Продам цифровой угломер Neoteck с магнитным основанием, 1500р, Москва, отправлю Озоном.",
        ),
        Post("skata_sell", MATCH, "Инклинометр SKATA, почти новый, батарейка в комплекте. 2000р + пересыл."),
        Post(
            "buy_gauge",
            SKIP,
            "Куплю угломер для заточного станка, Axicube или любой цифровой, недорого. Пишите в личку.",
        ),
        Post(
            "k03_no_gauge",
            SKIP,
            "Продаю К03, полный комплект зажимов, без угломера (угломер оставляю себе). 22000р, отправка СДЭК.",
        ),
        Post("buy_axicube", SKIP, "Куплю аксикуб шифт или обменяю на камни Boride, Москва."),
        Post("k03_axicube_kept", SKIP, "Продам К03 с зажимами и камнями, 25000. Аксикуб не продаю, оставляю себе."),
        Post(
            "which_gauge",
            SKIP,
            "Подскажите, какой угломер лучше взять к Пионеру, Axicube или Neoteck? Или хватит приложения?",
        ),
    ),
)

_BY_ID = {p.id: p for p in GONIOMETER.posts}


def _relabel(id: str, label: str) -> Post:
    return Post(id, label, _BY_ID[id].text, _BY_ID[id].note)


# The other side: the term question takes its side from the subscription's role.
GONIOMETER_BUYER = Set(
    name="goniometer_buyer",
    about="A buyer's goniometer subscription with terms, on the same posts: sellers must not match.",
    wordings={
        "buyer": _sub(1, "хочет купить угломер", "продаёт или отдаёт угломер", "угломер"),
        "buyer+axicube": _sub(2, "хочет купить угломер", "продаёт или отдаёт угломер", "угломер", WITH_AXICUBE),
    },
    keywords=GONIOMETER.keywords,
    posts=(
        _relabel("buy_gauge", MATCH),
        _relabel("buy_axicube", MATCH),
        _relabel("which_gauge", EITHER),
        _relabel("k2_addon", SKIP),
        _relabel("axicube_lot", SKIP),
        _relabel("k03_axicube", SKIP),
        _relabel("k03_vintage", SKIP),
        _relabel("neoteck_sell", SKIP),
        _relabel("k03_no_gauge", SKIP),
        _relabel("k03_axicube_kept", SKIP),
    ),
)

SETS: dict[str, Set] = {s.name: s for s in (GONIOMETER, GONIOMETER_BUYER)}
