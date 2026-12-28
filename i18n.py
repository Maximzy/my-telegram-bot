"""Buyer-facing language support for the Mini App and Telegram bot.

Ukrainian is the default. Language is stored per user so switching in the
Mini App updates bot messages immediately, and the reverse is also true.
Channel posts stay Ukrainian and are not translated here.
"""
from __future__ import annotations

import logging
import re
import threading

from i18n_content import localize_payload, localize_text

SUPPORTED_LANGS = ("uk", "ru", "en")
DEFAULT_LANG = "uk"
LANG_STORAGE_KEY = "nezuko_lang"

_ctx = {}
_schema_ready = False
_schema_lock = threading.Lock()
_lang_cache = {}
_lang_cache_lock = threading.Lock()


LEGACY_DEFAULT_POLICY_UK = (
    "📄 *ПОЛІТИКА МАГАЗИНУ UC*\n\n"
    "Наш магазин надає послуги з поповнення UC для гравців PUBG Mobile. "
    "Оформлюючи замовлення, клієнт погоджується з правилами роботи магазину.\n\n"
    "*1. Оформлення замовлення*\n"
    "Клієнт самостійно обирає потрібний пакет UC та вказує свій ігровий ID. "
    "Перед оплатою необхідно уважно перевірити правильність введених даних.\n\n"
    "*2. Оплата*\n"
    "Замовлення передається в обробку тільки після підтвердження оплати. "
    "Якщо оплата не була здійснена або не підтверджена, замовлення не виконується.\n\n"
    "*3. Виконання замовлення*\n"
    "Після оплати UC нараховуються на вказаний клієнтом ігровий ID. "
    "Час виконання може залежати від навантаження та доступності сервісу.\n\n"
    "*4. Відповідальність клієнта*\n"
    "Магазин не несе відповідальності за помилки у введеному ігровому ID. "
    "Якщо клієнт вказав неправильний ID, повернення коштів або повторне нарахування не гарантується.\n\n"
    "*5. Повернення коштів*\n"
    "Повернення коштів можливе лише у випадку, якщо замовлення ще не було виконано. "
    "Після успішного нарахування UC повернення коштів не здійснюється.\n\n"
    "*6. Підтримка*\n"
    "Якщо виникли питання або проблеми із замовленням, клієнт може звернутися до підтримки. "
    "Ми намагаємося допомогти кожному клієнту якнайшвидше.\n"
    "Підтримка: @Manager_Nezuko\n\n"
    "*7. Зміна правил*\n"
    "Магазин залишає за собою право змінювати ці правила. "
    "Актуальна політика діє на момент оформлення замовлення.\n\n"
    "*8. Флуд у особисті повідомлення*\n"
    "Якщо клієнт після оформлення замовлення починає надсилати повідомлення на кшталт «Де мої UC?» — "
    "магазин має право відмовити в обслуговуванні. Писати нагадування допустимо лише якщо з моменту "
    "замовлення пройшло більше 10 хвилин.\n\n"
    "_Оформлюючи замовлення, клієнт підтверджує, що ознайомився з цією політикою та погоджується з її умовами._"
)

POLICY_TEXTS = {
    "uk": (
        "📄 *ПОЛІТИКА МАГАЗИНУ NEZUKO UC SHOP*\n\n"
        "Наш магазин надає послуги з поповнення UC, Royal Pass та Prime для гравців PUBG Mobile, а також оформлення Telegram Stars і Telegram Premium. Оформлюючи замовлення, клієнт погоджується з правилами роботи магазину.\n\n"
        "*1. Оформлення замовлення*\n"
        "Клієнт самостійно обирає потрібний товар та вказує свій ігровий ID (для PUBG Mobile) або @username (для товарів Telegram). Перед оплатою необхідно уважно перевірити правильність введених даних.\n\n"
        "*2. Оплата*\n"
        "Замовлення передається в обробку тільки після підтвердження оплати. Якщо оплата не була здійснена або не підтверджена, замовлення не виконується.\n\n"
        "*3. Виконання замовлення*\n"
        "Після оплати товар нараховується на вказаний клієнтом ігровий ID або @username у Telegram. Час виконання може залежати від навантаження та доступності сервісу.\n\n"
        "*4. Відповідальність клієнта*\n"
        "Магазин не несе відповідальності за помилки у введеному ігровому ID або @username. Якщо клієнт вказав неправильні дані, повернення коштів або повторне нарахування не гарантується.\n\n"
        "*5. Повернення коштів*\n"
        "Повернення коштів можливе лише у випадку, якщо замовлення ще не було виконано. Після успішного виконання замовлення повернення коштів не здійснюється.\n\n"
        "*6. Підтримка*\n"
        "Якщо виникли питання або проблеми із замовленням, клієнт може звернутися до підтримки. Ми намагаємося допомогти кожному клієнту якнайшвидше.\n"
        "Підтримка: @Manager_Nezuko\n\n"
        "*7. Зміна правил*\n"
        "Магазин залишає за собою право змінювати ці правила. Актуальна політика діє на момент оформлення замовлення.\n\n"
        "*8. Флуд в особисті повідомлення*\n"
        "Якщо клієнт після оформлення замовлення починає надсилати повідомлення на кшталт «Де мої UC?» або «Де замовлення?» — магазин має право відмовити в обслуговуванні. Писати нагадування допустимо лише якщо з моменту замовлення минуло понад 10 хвилин.\n\n"
        "_Оформлюючи замовлення, клієнт підтверджує, що ознайомився з цією політикою та погоджується з її умовами._"
    ),
    "ru": (
        "📄 *ПОЛИТИКА МАГАЗИНА NEZUKO UC SHOP*\n\n"
        "Наш магазин предоставляет услуги пополнения UC, Royal Pass и Prime для игроков PUBG Mobile, а также оформление Telegram Stars и Telegram Premium. Оформляя заказ, клиент соглашается с правилами работы магазина.\n\n"
        "*1. Оформление заказа*\n"
        "Клиент самостоятельно выбирает нужный товар и указывает свой игровой ID (для PUBG Mobile) или @username (для товаров Telegram). Перед оплатой необходимо внимательно проверить правильность введённых данных.\n\n"
        "*2. Оплата*\n"
        "Заказ передаётся в обработку только после подтверждения оплаты. Если оплата не была совершена или не подтверждена, заказ не выполняется.\n\n"
        "*3. Выполнение заказа*\n"
        "После оплаты товар начисляется на указанный клиентом игровой ID или @username в Telegram. Время выполнения может зависеть от нагрузки и доступности сервиса.\n\n"
        "*4. Ответственность клиента*\n"
        "Магазин не несёт ответственности за ошибки во введённом игровом ID или @username. Если клиент указал неверные данные, возврат средств или повторное начисление не гарантируется.\n\n"
        "*5. Возврат средств*\n"
        "Возврат средств возможен только в том случае, если заказ ещё не был выполнен. После успешного выполнения заказа возврат средств не производится.\n\n"
        "*6. Поддержка*\n"
        "Если возникли вопросы или проблемы с заказом, клиент может обратиться в поддержку. Мы стараемся помочь каждому клиенту как можно быстрее.\n"
        "Поддержка: @Manager_Nezuko\n\n"
        "*7. Изменение правил*\n"
        "Магазин оставляет за собой право изменять эти правила. Актуальная политика действует на момент оформления заказа.\n\n"
        "*8. Флуд в личные сообщения*\n"
        "Если клиент после оформления заказа начинает присылать сообщения вроде «Где мои UC?» или «Где заказ?» — магазин имеет право отказать в обслуживании. Писать напоминание допустимо только если с момента заказа прошло более 10 минут.\n\n"
        "_Оформляя заказ, клиент подтверждает, что ознакомился с этой политикой и соглашается с её условиями._"
    ),
    "en": (
        "📄 *NEZUKO UC SHOP POLICY*\n\n"
        "Our shop provides UC, Royal Pass, and Prime top-ups for PUBG Mobile players, as well as Telegram Stars and Telegram Premium. By placing an order, the customer agrees to the shop rules.\n\n"
        "*1. Placing an order*\n"
        "The customer chooses the product and enters their game ID (for PUBG Mobile) or @username (for Telegram products). Before paying, please check that the entered details are correct.\n\n"
        "*2. Payment*\n"
        "An order is processed only after payment is confirmed. If payment was not made or not confirmed, the order is not fulfilled.\n\n"
        "*3. Order fulfillment*\n"
        "After payment, the product is credited to the game ID or Telegram @username provided by the customer. Fulfillment time may depend on workload and service availability.\n\n"
        "*4. Customer responsibility*\n"
        "The shop is not responsible for mistakes in the entered game ID or @username. If the customer entered incorrect details, a refund or a second credit is not guaranteed.\n\n"
        "*5. Refunds*\n"
        "A refund is possible only if the order has not yet been fulfilled. After the order has been fulfilled successfully, refunds are not issued.\n\n"
        "*6. Support*\n"
        "If you have questions or problems with an order, contact support. We try to help every customer as quickly as possible.\n"
        "Support: @Manager_Nezuko\n\n"
        "*7. Changes to the rules*\n"
        "The shop reserves the right to change these rules. The current policy applies at the moment the order is placed.\n\n"
        "*8. Flooding private messages*\n"
        "If a customer starts sending messages such as “Where is my UC?” or “Where is my order?” right after placing an order, the shop may refuse service. A reminder is allowed only if more than 10 minutes have passed since the order was placed.\n\n"
        "_By placing an order, the customer confirms that they have read this policy and agree to its terms._"
    ),
}


BOT = {
    "uk": {
        "btn_shop": "🛍 Магазин",
        "btn_top": "🏆 Топ донатерів",
        "btn_achs": "🏅 Досягнення",
        "btn_promo": "🎁 Промокод",
        "btn_referral": "👥 Реферал",
        "btn_stars": "⭐ Бали за зірки",
        "btn_calc": "🧮 UC Калькулятор",
        "btn_orders": "📋 Мої замовлення",
        "btn_policy": "📄 Політика",
        "btn_donate": "💖 Підтримати бота",
        "btn_support": "🆘 Підтримка",
        "btn_admin": "⚙️ Адмін",
        "btn_miniapp": "🌸 Відкрити Mini App",
        "btn_lang": "🌐 Мова",
        "btn_buy_uc": "💸 Купити UC",
        "btn_prime": "👑 Prime",
        "btn_prime_plus": "👑 Prime Plus",
        "btn_rise": "⭐️ Набори Підйом",
        "btn_rp": "👑 Royal Pass",
        "btn_bonus_pass": "🎁 Бонус Пасс",
        "btn_back": "🔙 Назад",
        "start_hello": (
            "🌸 Nezuko UC Shop\n\n"
            "Вітаю!\n"
            "Тут можна швидко та зручно придбати:\n"
            "• UC та Prime для PUBG Mobile\n"
            "• Telegram Premium\n"
            "• Зірки (Stars)\n\n"
            "Telegram-послуги (Premium і зірки) доступні тільки в Mini App.\n\n"
            "Обери зручний спосіб:\n"
            "• Відкрити Mini App\n"
            "• Або скористатися кнопками нижче"
        ),
        "start_choose": "⬇️ Або обери дію:",
        "miniapp_open": "🌸 Натисни кнопку нижче щоб відкрити Mini App:",
        "miniapp_unavailable": "❌ Mini App тимчасово недоступний.",
        "shop_choose_cat": "🛍 Оберіть категорію:",
        "shop_choose_cat_mark": "🛍 Оберіть категорію:\n· · · K · · ·",
        "main_menu": "Головне меню",
        "choose_pack": "Оберіть пакет:",
        "support_title": "🎫 *Підтримка 24/7*\n\nОберіть категорію тікету або напишіть напряму менеджеру:",
        "support_q": "💬 Питання/Спілкування",
        "support_bug": "🐛 Баг",
        "support_order": "📦 Проблема з замовленням",
        "support_pay": "💳 Питання по оплаті",
        "support_manager": "💬 Написати @Manager_Nezuko",
        "no_reviews": "🌟 Відгуків ще немає.",
        "reviews_title": "🌟 ОСТАННІ ВІДГУКИ:\n\n",
        "no_orders": "📭 У вас ще немає замовлень.",
        "no_orders_mark": "📭 У вас ще немає замовлень.\n· · · U · · ·",
        "last_order": "📦 Останній заказ:\n🆔 {id}\n🎁 {pack}\n📌 Статус: {status}",
        "recent_orders": "📋 Останні замовлення:\n\n",
        "help_text": (
            "ℹ️ Як користуватися ботом:\n\n"
            "1. «🛍 Магазин» → обери категорію\n"
            "2. Оберіть пакет UC\n"
            "3. Введіть ігровий ID\n"
            "4. Напишіть «ОК» та оплатіть\n"
            "5. Після оплати натисніть «✅ Я оплатив»\n\n"
            "Підтримка 24/7: /support\n"
            "Політика: /policy\n"
            "Статус: /status\n"
            "Профіль: /profile\n"
            "Досягнення: /achievements\n"
            "Мова: /language\n"
            "Сертифікати: /gift\n"
            "Активувати код: /redeem NZK-XXXX-XXXX\n\n"
            "· · E · · · · · · · · ·"
        ),
        "no_bonuses": "🎁 Активних бонусів немає.\n🪙 Бали: {pts}",
        "active_bonuses": "🎁 АКТИВНІ БОНУСИ:\n\n",
        "ref_discount": "✅ Реферальна знижка 1% × {n}\n",
        "points_line": "\n🪙 Бали: {pts}",
        "calc_intro": "🧮 *UC Калькулятор*\n\nВведіть вашу суму в гривнях, і я покажу яка комбінація паків дасть максимум UC.\n\n💬 Наприклад: `500`",
        "calc_need_number": "❌ Введіть число, наприклад: `500`",
        "calc_range": "❌ Введіть суму від 1 до 500 000 грн.",
        "profile_title": "👤 ПРОФІЛЬ\n\n",
        "profile_body": (
            "🆔 ID: {uid}\n"
            "📅 З нами з: {since}\n\n"
            "{vip}"
            "💰 Витрачено: {spent} грн\n"
            "💎 Донатовано UC: {uc} UC\n"
            "📦 Замовлень: {orders}\n\n"
            "🪙 Бали: {pts}\n"
            "🏅 Досягнень: {achs}/{total}\n"
            "🌐 Мова: {lang_name}"
        ),
        "vip_line": "{name} до {until}\nЗнижка {disc}% · бонус балів {pts}%\n\n",
        "achs_title": "🏅 МОЇ ДОСЯГНЕННЯ ({earned}/{total}):\n\n",
        "lang_prompt": "🌐 Оберіть мову інтерфейсу Mini App і бота:",
        "lang_saved": "✅ Мову змінено: {lang_name}",
        "lang_uk": "Українська",
        "lang_ru": "Русский",
        "lang_en": "English",
        "promo_prompt": "🎁 Введіть промокод:",
        "stars_intro": "⭐ *Купити бали за Telegram Stars*\n\nОбери пакет — зірки спишуться з твого балансу Telegram, а бали зарахуються одразу після оплати.\n\n",
        "top_empty": "🏆 Поки немає даних.\n· O ·",
        "top_title": "🏆 ТОП-10 ДОНАТЕРІВ:\n\n",
        "donate_intro": "💖 *Підтримати бота*\n\nОбери суму підтримки (гривнями або зірками Telegram):",
        "donate_custom": "✍️ Своя сума",
        "review_saved": "✅ Відгук збережено.",
        "unknown_cmd": "Не розумію команду. Скористайтесь меню нижче або введіть /start.",
        "need_answer": "⬆️ Будь ласка, введіть відповідь на попереднє запитання або натисніть /start щоб почати заново.",
        "status_pending": "очікує виконання",
        "status_done": "виконано",
        "status_canceled": "відхилено",
        "order_done": "✅ {pack} нараховано! Дякуємо 🌸",
        "fragment_stars_delivered": "✅ {stars} ⭐ Telegram Stars уже на вашому акаунті! Дякуємо 🌸",
        "fragment_premium_delivered": "✅ Telegram Premium на {months} міс. уже активовано на вашому акаунті! Дякуємо 🌸",
        "order_done_mix": "✅ Мікс UC нараховано! 🎉\n💎 {pack}\nУсі UC вже у грі. Дякуємо! 🌸",
        "order_canceled": "❌ Замовлення ({pack}) відхилено. Зверніться в підтримку.",
        "share_clan": "📣 Поділитися з кланом",
        "abandoned_cart": (
            "🛒 Ти залишив паки в кошику Nezuko.\n\n"
            "Вони ще чекають — можна оформити замовлення за хвилину, коли буде зручно 🌸"
        ),
        "review_reminder": (
            "🌸 Замовлення #{order_id} виконано!\n\n"
            "Будь ласка, оціни сервіс зірками і залиш короткий коментар — це дуже допомагає магазину."
        ),
        "review_dismiss": "🔕 Не нагадувати",
        "review_dismissed": "🔕 Добре, більше не нагадуватимемо про відгук за це замовлення.",
        "prime_renew": "Твій Prime закінчується через 2 дні — продовжити в 1 клік?",
        "prime_renew_btn": "👑 Продовжити Prime",
        "vip_renew": "Твій {name} закінчується через 2–3 дні.\nПродовж доступ в 1 клік і збережи знижки та пріоритетну видачу 🌸",
        "vip_renew_btn": "👑 Продовжити VIP",
        "premium_renew": "Твій Telegram Premium на {months} міс. закінчується через 2–3 дні.\nПродовжити підписку в 1 клік у магазині Nezuko 🌸",
        "premium_renew_btn": "💎 Продовжити Premium",
        "dormant": (
            "Привіт! Давно не бачились у Nezuko UC Shop 🌸\n\n"
            "Якщо знову потрібні UC, Prime чи Telegram Premium — магазин відкритий, видача як завжди швидка.\n"
            "Можеш повторити останнє замовлення в один клік."
        ),
        "repeat_last": "🔁 Повторити останнє замовлення",
        "open_shop": "🌸 Відкрити магазин",
        "open_shop_uc": "🌸 Відкрити магазин UC",
        "delay_notice": (
            "⏳ Твоє замовлення #{order_id} вже прийнято! Адмін зараз трохи зайнятий або може спати, "
            "тому видача займе трохи більше часу. Не хвилюйся — усе обов'язково виконаємо найближчим часом 🌸"
        ),
        "price_drop": "📉 Ціна на {pack} знизилась: було {old} грн → стало {new} грн! Встигни забрати в Mini App.",
        "new_rp": (
            "👑 Новий Royal Pass уже в PUBG Mobile!\n\n"
            "Ти просив нагадати — сезон уже стартував. UC можна швидко купити в Mini App Nezuko 🌸"
        ),
        "ticket_chosen": "✍️ Ви обрали: *{category}*\n\nНапишіть ваше повідомлення (до 1000 символів):",
        "write_review": "✍️ Напишіть ваш відгук:",
        "paid_wheel_rejected": "❌ Ваш запит на платне колесо відхилено. Зверніться в підтримку.",
        "refund_btn": "💸 Повернути гроші",
        "shop_btn_uc": "🌸 Відкрити магазин UC",
        "choose_prime": "Оберіть Prime:",
        "choose_prime_plus": "Оберіть Prime Plus:",
        "choose_rp": "Оберіть Royal Pass:",
        "choose_bonus_pass": "Оберіть Бонус Пасс:",
        "rise_intro": (
            "⭐️ *Набори Підйом*\n\n"
            "⚠️ Кожний набір купується лише *1 раз*!\n"
            "Перед покупкою перевірте чи він у вас куплений.\n"
            "Після — пишіть нам чи можна його купити 💸\n\n"
            "Оберіть набір:"
        ),
        "enter_game_id": "🎮 Введіть ваш ігровий ID:",
        "enter_game_id_uc": "🎮 Введіть ваш ігровий ID для нарахування {uc} UC:",
        "enter_nick": "🪪 Введіть ваш нік в PUBG Mobile (для перевірки ID):",
        "confirm_ok": "📝 {pack}\n🎮 ID: {pid}\n🪪 Нік: {nick}\nНапишіть 'ОК' для підтвердження.",
        "pay_card": "💳 Карта: `{card}`\n{price}",
        "amount_line": "💵 Сума: *{amount} грн*",
        "discount_note": " _(знижка {pct}%, було {was} грн)_",
        "i_paid": "✅ Я оплатив",
        "bonus_unavailable": "❌ Цей бонус недоступний.",
        "free_uc_accepted": "✅ Заявку прийнято! {uc} UC буде нараховано.",
        "ref_screen": (
            "👥 РЕФЕРАЛЬНА СИСТЕМА\n\n"
            "🔗 Ваше посилання:\n{link}\n\n"
            "👤 Запрошено людей: {invited}\n"
            "💰 Баланс: {balance} грн\n"
            "📈 Зароблено всього: {earned} грн\n\n"
            "{rules}\n"
            "Просте запрошення або /start винагороду не нараховує.\n"
            "· · · Z · · ·"
        ),
        "ref_rules": (
            "Запроси друга за своїм посиланням. З перших {max_orders} "
            "оплачених замовлень друга ти отримуєш {margin_pct}% від маржі в гривнях "
            "(до {max_uah} грн з одного друга). "
            "Вивід на картку від {min_withdraw} грн."
        ),
        "ref_withdraw": "💸 Вивести на карту",
        "ticket_short": "❌ Повідомлення занадто коротке.",
        "ticket_long": "❌ Повідомлення занадто довге (макс 1000 символів).",
        "ticket_too_many": "❌ Забагато відкритих тікетів. Зачекайте відповіді адміна.",
        "ticket_created": "✅ Тікет *#{tid}* створено!\n\nАдмін відповість найближчим часом. Ви отримаєте сповіщення тут 🌸",
        "ticket_reply_user": "🎫 Відповідь по тікету *#{tid}* [{category}]:\n\n{reply}",
        "share_notice": "📣 Поділись магазином із кланом — друг отримає зручний лінк, а ти підтримаєш шоп 🌸",
        "share_text": "Закупляю UC в Nezuko UC Shop — швидко і зручно 🌸\nЗаходь за моїм посиланням: {link}",
        "promo_used": "❌ Вже використано.",
        "promo_missing": "❌ Промокод не знайдено.",
        "promo_exhausted": "❌ Промокод вичерпано.",
        "promo_ok": "✅ Промокод активовано!\n🎁 Бонус: {bonus}",
        "donate_bad_amount": "❌ Вкажіть коректну суму від 5 до 50000 грн.",
        "donate_card": "💳 Карткою (UAH)",
        "donate_stars": "⭐ Telegram Stars ({stars}⭐)",
        "donate_pick": "💖 Підтримка на *{amount} грн*\n\nОбери спосіб оплати:",
        "review_saved_plain": "✅ Відгук збережено.",
        "review_discount_granted": "🎁 Дякуємо за відгук! Вам нараховано знижку -1% на наступне замовлення.",
        "order_missing": "Замовлення не знайдено.",
        "order_already": "Це замовлення вже оброблено.",
        "donate_missing": "Донат не знайдено.",
        "pay_banned": "⛔ Ваш акаунт заблоковано за багаторазові невдалі спроби оплати.",
        "stars_paid": "✅ Оплата успішна!\n\n🪙 На ваш рахунок нараховано *{points} балів*.\n\nДякуємо за підтримку! 🌸",
        "stars_paid_fallback": "✅ Оплата отримана! Бали буде нараховано найближчим часом.",
        "gift_menu": "🎁 Подарункові сертифікати\n\nОберіть номінал. Після оплати ви отримаєте код NZK-XXXX-XXXX. Сертифікат діє 1 рік. Баланс можна витратити лише в магазині.",
        "gift_buy_amount": "🎁 {amount} грн · {stars}⭐",
        "gift_pick_pay": "🎁 Сертифікат на {amount} грн\n\nОберіть спосіб оплати:",
        "gift_pay_card": "💳 Карткою (UAH)",
        "gift_pay_stars": "⭐ Telegram Stars ({stars}⭐)",
        "gift_pay_crypto_gram": "💎 GRAM (TON)",
        "gift_pay_crypto_usdt": "💎 USDT (TON)",
        "gift_card_pay": "💳 Оплата сертифіката\n\nСума: {amount} грн\nКартка: {card}\nЗамовлення: {order_id}\n\nПісля переказу натисніть «Я оплатив».",
        "gift_crypto_pay": "💎 Оплата сертифіката криптою\n\nСума: {amount} {currency}\nГаманець: {wallet}\nMemo: {memo}\nЗамовлення: {order_id}\n\nНадсилайте лише в мережі TON.",
        "gift_stars_sent": "⭐ Інвойс на {stars} Stars надіслано. Оплатіть у повідомленні вище.",
        "gift_stars_fail": "❌ Не вдалося створити інвойс: {error}",
        "gift_i_paid": "✅ Я оплатив",
        "gift_bad_amount": "Оберіть сертифікат на 100, 200 або 500 грн",
        "gift_issued": "🎁 Ваш сертифікат на {amount} грн:\n<code>{code}</code>\n\nАктивуйте командою /redeem {code} або в Mini App → Сертифікати. Діє 1 рік.",
        "gift_paid_pending": "✅ Оплату отримано. Код сертифіката з'явиться найближчим часом.",
        "gift_redeem_usage": "Введіть код: /redeem NZK-XXXX-XXXX",
        "gift_redeem_ok": "✅ Сертифікат активовано. +{amount} грн на подарунковий баланс.\nБаланс: {balance} грн. Його можна витратити лише в магазині.",
        "gift_redeem_fail": "Не вдалося активувати сертифікат.",
        "banned_user": "🚫 Вас заблоковано в боті UC Shop · Nezuko.\n📝 Причина: {reason}\n\nДля оскарження зверніться до підтримки.",
        "unbanned_user": "✅ Вас розблоковано в боті UC Shop · Nezuko. Ласкаво просимо знову! 🌸",
        "calc_too_small": "❌ Бюджет {budget} грн замалий. Мінімальний пак — {min_price} грн.",
        "calc_title": "🧮 *UC Калькулятор*\n💰 Бюджет: {budget} грн\n\n📦 Найкраща комбінація:",
        "calc_total": "\n✅ Всього: *{uc} UC* за {spent} грн",
        "calc_left": "💵 Залишок: {left} грн",
        "calc_ratio": "⚡ Ефективність: {ratio} UC/грн",
        "withdraw_fail": "Не вдалося створити заявку на вивід",
        "refund_fail": "Не вдалося створити запит на повернення",
        "review_start_fail": "Не вдалося почати відгук",
        "review_save_fail": "Не вдалося зберегти відгук",
    },
    "ru": {
        "btn_shop": "🛍 Магазин",
        "btn_top": "🏆 Топ донатеров",
        "btn_achs": "🏅 Достижения",
        "btn_promo": "🎁 Промокод",
        "btn_referral": "👥 Реферал",
        "btn_stars": "⭐ Баллы за звёзды",
        "btn_calc": "🧮 UC Калькулятор",
        "btn_orders": "📋 Мои заказы",
        "btn_policy": "📄 Политика",
        "btn_donate": "💖 Поддержать бота",
        "btn_support": "🆘 Поддержка",
        "btn_admin": "⚙️ Админ",
        "btn_miniapp": "🌸 Открыть Mini App",
        "btn_lang": "🌐 Язык",
        "btn_buy_uc": "💸 Купить UC",
        "btn_prime": "👑 Prime",
        "btn_prime_plus": "👑 Prime Plus",
        "btn_rise": "⭐️ Наборы Подъём",
        "btn_rp": "👑 Royal Pass",
        "btn_bonus_pass": "🎁 Бонус Пасс",
        "btn_back": "🔙 Назад",
        "start_hello": (
            "🌸 Nezuko UC Shop\n\n"
            "Привет!\n"
            "Здесь можно быстро и удобно купить:\n"
            "• UC и Prime для PUBG Mobile\n"
            "• Telegram Premium\n"
            "• Звёзды (Stars)\n\n"
            "Telegram-услуги (Premium и звёзды) доступны только в Mini App.\n\n"
            "Выбери удобный способ:\n"
            "• Открыть Mini App\n"
            "• Или воспользоваться кнопками ниже"
        ),
        "start_choose": "⬇️ Или выбери действие:",
        "miniapp_open": "🌸 Нажми кнопку ниже, чтобы открыть Mini App:",
        "miniapp_unavailable": "❌ Mini App временно недоступен.",
        "shop_choose_cat": "🛍 Выберите категорию:",
        "shop_choose_cat_mark": "🛍 Выберите категорию:\n· · · K · · ·",
        "main_menu": "Главное меню",
        "choose_pack": "Выберите пакет:",
        "support_title": "🎫 *Поддержка 24/7*\n\nВыберите категорию тикета или напишите напрямую менеджеру:",
        "support_q": "💬 Вопрос/Общение",
        "support_bug": "🐛 Баг",
        "support_order": "📦 Проблема с заказом",
        "support_pay": "💳 Вопрос по оплате",
        "support_manager": "💬 Написать @Manager_Nezuko",
        "no_reviews": "🌟 Отзывов пока нет.",
        "reviews_title": "🌟 ПОСЛЕДНИЕ ОТЗЫВЫ:\n\n",
        "no_orders": "📭 У вас ещё нет заказов.",
        "no_orders_mark": "📭 У вас ещё нет заказов.\n· · · U · · ·",
        "last_order": "📦 Последний заказ:\n🆔 {id}\n🎁 {pack}\n📌 Статус: {status}",
        "recent_orders": "📋 Последние заказы:\n\n",
        "help_text": (
            "ℹ️ Как пользоваться ботом:\n\n"
            "1. «🛍 Магазин» → выбери категорию\n"
            "2. Выберите пакет UC\n"
            "3. Введите игровой ID\n"
            "4. Напишите «ОК» и оплатите\n"
            "5. После оплаты нажмите «✅ Я оплатил»\n\n"
            "Поддержка 24/7: /support\n"
            "Политика: /policy\n"
            "Статус: /status\n"
            "Профиль: /profile\n"
            "Достижения: /achievements\n"
            "Язык: /language\n"
            "Сертификаты: /gift\n"
            "Активировать код: /redeem NZK-XXXX-XXXX\n\n"
            "· · E · · · · · · · · ·"
        ),
        "no_bonuses": "🎁 Активных бонусов нет.\n🪙 Баллы: {pts}",
        "active_bonuses": "🎁 АКТИВНЫЕ БОНУСЫ:\n\n",
        "ref_discount": "✅ Реферальная скидка 1% × {n}\n",
        "points_line": "\n🪙 Баллы: {pts}",
        "calc_intro": "🧮 *UC Калькулятор*\n\nВведите сумму в гривнах, и я покажу, какая комбинация паков даст максимум UC.\n\n💬 Например: `500`",
        "calc_need_number": "❌ Введите число, например: `500`",
        "calc_range": "❌ Введите сумму от 1 до 500 000 грн.",
        "profile_title": "👤 ПРОФИЛЬ\n\n",
        "profile_body": (
            "🆔 ID: {uid}\n"
            "📅 С нами с: {since}\n\n"
            "{vip}"
            "💰 Потрачено: {spent} грн\n"
            "💎 Донат UC: {uc} UC\n"
            "📦 Заказов: {orders}\n\n"
            "🪙 Баллы: {pts}\n"
            "🏅 Достижений: {achs}/{total}\n"
            "🌐 Язык: {lang_name}"
        ),
        "vip_line": "{name} до {until}\nСкидка {disc}% · бонус баллов {pts}%\n\n",
        "achs_title": "🏅 МОИ ДОСТИЖЕНИЯ ({earned}/{total}):\n\n",
        "lang_prompt": "🌐 Выберите язык интерфейса Mini App и бота:",
        "lang_saved": "✅ Язык изменён: {lang_name}",
        "lang_uk": "Українська",
        "lang_ru": "Русский",
        "lang_en": "English",
        "promo_prompt": "🎁 Введите промокод:",
        "stars_intro": "⭐ *Купить баллы за Telegram Stars*\n\nВыбери пакет — звёзды спишутся с баланса Telegram, а баллы зачислятся сразу после оплаты.\n\n",
        "top_empty": "🏆 Пока нет данных.\n· O ·",
        "top_title": "🏆 ТОП-10 ДОНАТЕРОВ:\n\n",
        "donate_intro": "💖 *Поддержать бота*\n\nВыбери сумму поддержки (гривнами или звёздами Telegram):",
        "donate_custom": "✍️ Своя сумма",
        "review_saved": "✅ Отзыв сохранён.",
        "unknown_cmd": "Не понимаю команду. Воспользуйтесь меню ниже или введите /start.",
        "need_answer": "⬆️ Пожалуйста, введите ответ на предыдущий вопрос или нажмите /start, чтобы начать заново.",
        "status_pending": "ожидает выполнения",
        "status_done": "выполнен",
        "status_canceled": "отклонён",
        "order_done": "✅ {pack} начислено! Спасибо 🌸",
        "fragment_stars_delivered": "✅ {stars} ⭐ Telegram Stars уже на вашем аккаунте! Спасибо 🌸",
        "fragment_premium_delivered": "✅ Telegram Premium на {months} мес. уже активирован на вашем аккаунте! Спасибо 🌸",
        "order_done_mix": "✅ Микс UC начислен! 🎉\n💎 {pack}\nВсе UC уже в игре. Спасибо! 🌸",
        "order_canceled": "❌ Заказ ({pack}) отклонён. Обратитесь в поддержку.",
        "share_clan": "📣 Поделиться с кланом",
        "abandoned_cart": (
            "🛒 Ты оставил паки в корзине Nezuko.\n\n"
            "Они ещё ждут — заказ можно оформить за минуту, когда будет удобно 🌸"
        ),
        "review_reminder": (
            "🌸 Заказ #{order_id} выполнен!\n\n"
            "Пожалуйста, оцени сервис звёздами и оставь короткий комментарий — это очень помогает магазину."
        ),
        "review_dismiss": "🔕 Не напоминать",
        "review_dismissed": "🔕 Хорошо, больше не будем напоминать об отзыве по этому заказу.",
        "prime_renew": "Твой Prime заканчивается через 2 дня — продлить в 1 клик?",
        "prime_renew_btn": "👑 Продлить Prime",
        "vip_renew": "Твой {name} заканчивается через 2–3 дня.\nПродли доступ в 1 клик и сохрани скидки и приоритетную выдачу 🌸",
        "vip_renew_btn": "👑 Продлить VIP",
        "premium_renew": "Твой Telegram Premium на {months} мес. заканчивается через 2–3 дня.\nПродлить подписку в 1 клик в магазине Nezuko 🌸",
        "premium_renew_btn": "💎 Продлить Premium",
        "dormant": (
            "Привет! Давно не виделись в Nezuko UC Shop 🌸\n\n"
            "Если снова нужны UC, Prime или Telegram Premium — магазин открыт, выдача как всегда быстрая.\n"
            "Можешь повторить последний заказ в один клик."
        ),
        "repeat_last": "🔁 Повторить последний заказ",
        "open_shop": "🌸 Открыть магазин",
        "open_shop_uc": "🌸 Открыть магазин UC",
        "delay_notice": (
            "⏳ Твой заказ #{order_id} уже принят! Админ сейчас немного занят или может спать, "
            "поэтому выдача займёт чуть больше времени. Не волнуйся — всё обязательно выполним в ближайшее время 🌸"
        ),
        "price_drop": "📉 Цена на {pack} снизилась: было {old} грн → стало {new} грн! Успей забрать в Mini App.",
        "new_rp": (
            "👑 Новый Royal Pass уже в PUBG Mobile!\n\n"
            "Ты просил напомнить — сезон уже стартовал. UC можно быстро купить в Mini App Nezuko 🌸"
        ),
        "ticket_chosen": "✍️ Вы выбрали: *{category}*\n\nНапишите ваше сообщение (до 1000 символов):",
        "write_review": "✍️ Напишите ваш отзыв:",
        "paid_wheel_rejected": "❌ Ваш запрос на платное колесо отклонён. Обратитесь в поддержку.",
        "refund_btn": "💸 Вернуть деньги",
        "shop_btn_uc": "🌸 Открыть магазин UC",
        "choose_prime": "Выберите Prime:",
        "choose_prime_plus": "Выберите Prime Plus:",
        "choose_rp": "Выберите Royal Pass:",
        "choose_bonus_pass": "Выберите Бонус Пасс:",
        "rise_intro": (
            "⭐️ *Наборы Подъём*\n\n"
            "⚠️ Каждый набор покупается только *1 раз*!\n"
            "Перед покупкой проверьте, куплен ли он у вас.\n"
            "После — напишите нам, можно ли его купить 💸\n\n"
            "Выберите набор:"
        ),
        "enter_game_id": "🎮 Введите ваш игровой ID:",
        "enter_game_id_uc": "🎮 Введите ваш игровой ID для начисления {uc} UC:",
        "enter_nick": "🪪 Введите ваш ник в PUBG Mobile (для проверки ID):",
        "confirm_ok": "📝 {pack}\n🎮 ID: {pid}\n🪪 Ник: {nick}\nНапишите 'ОК' для подтверждения.",
        "pay_card": "💳 Карта: `{card}`\n{price}",
        "amount_line": "💵 Сумма: *{amount} грн*",
        "discount_note": " _(скидка {pct}%, было {was} грн)_",
        "i_paid": "✅ Я оплатил",
        "bonus_unavailable": "❌ Этот бонус недоступен.",
        "free_uc_accepted": "✅ Заявка принята! {uc} UC будет начислено.",
        "ref_screen": (
            "👥 РЕФЕРАЛЬНАЯ СИСТЕМА\n\n"
            "🔗 Ваша ссылка:\n{link}\n\n"
            "👤 Приглашено людей: {invited}\n"
            "💰 Баланс: {balance} грн\n"
            "📈 Заработано всего: {earned} грн\n\n"
            "{rules}\n"
            "Простое приглашение или /start вознаграждение не начисляет.\n"
            "· · · Z · · ·"
        ),
        "ref_rules": (
            "Пригласи друга по своей ссылке. С первых {max_orders} "
            "оплаченных заказов друга ты получаешь {margin_pct}% от маржи в гривнах "
            "(до {max_uah} грн с одного друга). "
            "Вывод на карту от {min_withdraw} грн."
        ),
        "ref_withdraw": "💸 Вывести на карту",
        "ticket_short": "❌ Сообщение слишком короткое.",
        "ticket_long": "❌ Сообщение слишком длинное (макс. 1000 символов).",
        "ticket_too_many": "❌ Слишком много открытых тикетов. Дождитесь ответа админа.",
        "ticket_created": "✅ Тикет *#{tid}* создан!\n\nАдмин ответит в ближайшее время. Вы получите уведомление здесь 🌸",
        "ticket_reply_user": "🎫 Ответ по тикету *#{tid}* [{category}]:\n\n{reply}",
        "share_notice": "📣 Поделись магазином с кланом — друг получит удобную ссылку, а ты поддержишь шоп 🌸",
        "share_text": "Покупаю UC в Nezuko UC Shop — быстро и удобно 🌸\nЗаходи по моей ссылке: {link}",
        "promo_used": "❌ Уже использовано.",
        "promo_missing": "❌ Промокод не найден.",
        "promo_exhausted": "❌ Промокод исчерпан.",
        "promo_ok": "✅ Промокод активирован!\n🎁 Бонус: {bonus}",
        "donate_bad_amount": "❌ Укажите корректную сумму от 5 до 50000 грн.",
        "donate_card": "💳 Картой (UAH)",
        "donate_stars": "⭐ Telegram Stars ({stars}⭐)",
        "donate_pick": "💖 Поддержка на *{amount} грн*\n\nВыбери способ оплаты:",
        "review_saved_plain": "✅ Отзыв сохранён.",
        "review_discount_granted": "🎁 Спасибо за отзыв! Вам начислена скидка -1% на следующий заказ.",
        "order_missing": "Заказ не найден.",
        "order_already": "Этот заказ уже обработан.",
        "donate_missing": "Донат не найден.",
        "pay_banned": "⛔ Ваш аккаунт заблокирован за многократные неудачные попытки оплаты.",
        "stars_paid": "✅ Оплата успешна!\n\n🪙 На ваш счёт начислено *{points} баллов*.\n\nСпасибо за поддержку! 🌸",
        "stars_paid_fallback": "✅ Оплата получена! Баллы будут начислены в ближайшее время.",
        "gift_menu": "🎁 Подарочные сертификаты\n\nВыберите номинал. После оплаты вы получите код NZK-XXXX-XXXX. Сертификат действует 1 год. Баланс можно потратить только в магазине.",
        "gift_buy_amount": "🎁 {amount} грн · {stars}⭐",
        "gift_pick_pay": "🎁 Сертификат на {amount} грн\n\nВыберите способ оплаты:",
        "gift_pay_card": "💳 Картой (UAH)",
        "gift_pay_stars": "⭐ Telegram Stars ({stars}⭐)",
        "gift_pay_crypto_gram": "💎 GRAM (TON)",
        "gift_pay_crypto_usdt": "💎 USDT (TON)",
        "gift_card_pay": "💳 Оплата сертификата\n\nСумма: {amount} грн\nКарта: {card}\nЗаказ: {order_id}\n\nПосле перевода нажмите «Я оплатил».",
        "gift_crypto_pay": "💎 Оплата сертификата криптой\n\nСумма: {amount} {currency}\nКошелёк: {wallet}\nMemo: {memo}\nЗаказ: {order_id}\n\nОтправляйте только в сети TON.",
        "gift_stars_sent": "⭐ Инвойс на {stars} Stars отправлен. Оплатите в сообщении выше.",
        "gift_stars_fail": "❌ Не удалось создать инвойс: {error}",
        "gift_i_paid": "✅ Я оплатил",
        "gift_bad_amount": "Выберите сертификат на 100, 200 или 500 грн",
        "gift_issued": "🎁 Ваш сертификат на {amount} грн:\n<code>{code}</code>\n\nАктивируйте командой /redeem {code} или в Mini App → Сертификаты. Действует 1 год.",
        "gift_paid_pending": "✅ Оплата получена. Код сертификата появится в ближайшее время.",
        "gift_redeem_usage": "Введите код: /redeem NZK-XXXX-XXXX",
        "gift_redeem_ok": "✅ Сертификат активирован. +{amount} грн на подарочный баланс.\nБаланс: {balance} грн. Его можно потратить только в магазине.",
        "gift_redeem_fail": "Не удалось активировать сертификат.",
        "banned_user": "🚫 Вас заблокировали в боте UC Shop · Nezuko.\n📝 Причина: {reason}\n\nДля обжалования обратитесь в поддержку.",
        "unbanned_user": "✅ Вас разблокировали в боте UC Shop · Nezuko. Добро пожаловать снова! 🌸",
        "calc_too_small": "❌ Бюджет {budget} грн слишком мал. Минимальный пак — {min_price} грн.",
        "calc_title": "🧮 *UC Калькулятор*\n💰 Бюджет: {budget} грн\n\n📦 Лучшая комбинация:",
        "calc_total": "\n✅ Всего: *{uc} UC* за {spent} грн",
        "calc_left": "💵 Остаток: {left} грн",
        "calc_ratio": "⚡ Эффективность: {ratio} UC/грн",
        "withdraw_fail": "Не удалось создать заявку на вывод",
        "refund_fail": "Не удалось создать запрос на возврат",
        "review_start_fail": "Не удалось начать отзыв",
        "review_save_fail": "Не удалось сохранить отзыв",
    },
    "en": {
        "btn_shop": "🛍 Shop",
        "btn_top": "🏆 Top donors",
        "btn_achs": "🏅 Achievements",
        "btn_promo": "🎁 Promo code",
        "btn_referral": "👥 Referral",
        "btn_stars": "⭐ Points for Stars",
        "btn_calc": "🧮 UC Calculator",
        "btn_orders": "📋 My orders",
        "btn_policy": "📄 Policy",
        "btn_donate": "💖 Support the bot",
        "btn_support": "🆘 Support",
        "btn_admin": "⚙️ Admin",
        "btn_miniapp": "🌸 Open Mini App",
        "btn_lang": "🌐 Language",
        "btn_buy_uc": "💸 Buy UC",
        "btn_prime": "👑 Prime",
        "btn_prime_plus": "👑 Prime Plus",
        "btn_rise": "⭐️ Rise packs",
        "btn_rp": "👑 Royal Pass",
        "btn_bonus_pass": "🎁 Bonus Pass",
        "btn_back": "🔙 Back",
        "start_hello": (
            "🌸 Nezuko UC Shop\n\n"
            "Welcome!\n"
            "Here you can quickly and easily buy:\n"
            "• UC and Prime for PUBG Mobile\n"
            "• Telegram Premium\n"
            "• Stars\n\n"
            "Telegram services (Premium and Stars) are available only in the Mini App.\n\n"
            "Choose a convenient option:\n"
            "• Open the Mini App\n"
            "• Or use the buttons below"
        ),
        "start_choose": "⬇️ Or choose an action:",
        "miniapp_open": "🌸 Tap the button below to open the Mini App:",
        "miniapp_unavailable": "❌ The Mini App is temporarily unavailable.",
        "shop_choose_cat": "🛍 Choose a category:",
        "shop_choose_cat_mark": "🛍 Choose a category:\n· · · K · · ·",
        "main_menu": "Main menu",
        "choose_pack": "Choose a pack:",
        "support_title": "🎫 *Support 24/7*\n\nChoose a ticket category or message the manager directly:",
        "support_q": "💬 Question/Chat",
        "support_bug": "🐛 Bug",
        "support_order": "📦 Order problem",
        "support_pay": "💳 Payment question",
        "support_manager": "💬 Message @Manager_Nezuko",
        "no_reviews": "🌟 There are no reviews yet.",
        "reviews_title": "🌟 LATEST REVIEWS:\n\n",
        "no_orders": "📭 You have no orders yet.",
        "no_orders_mark": "📭 You have no orders yet.\n· · · U · · ·",
        "last_order": "📦 Latest order:\n🆔 {id}\n🎁 {pack}\n📌 Status: {status}",
        "recent_orders": "📋 Recent orders:\n\n",
        "help_text": (
            "ℹ️ How to use the bot:\n\n"
            "1. “🛍 Shop” → choose a category\n"
            "2. Choose a UC pack\n"
            "3. Enter your game ID\n"
            "4. Type “OK” and pay\n"
            "5. After paying, tap “✅ I paid”\n\n"
            "Support 24/7: /support\n"
            "Policy: /policy\n"
            "Status: /status\n"
            "Profile: /profile\n"
            "Achievements: /achievements\n"
            "Language: /language\n"
            "Certificates: /gift\n"
            "Redeem a code: /redeem NZK-XXXX-XXXX\n\n"
            "· · E · · · · · · · · ·"
        ),
        "no_bonuses": "🎁 You have no active bonuses.\n🪙 Points: {pts}",
        "active_bonuses": "🎁 ACTIVE BONUSES:\n\n",
        "ref_discount": "✅ Referral discount 1% × {n}\n",
        "points_line": "\n🪙 Points: {pts}",
        "calc_intro": "🧮 *UC Calculator*\n\nEnter your amount in hryvnias, and I will show which pack combination gives the most UC.\n\n💬 Example: `500`",
        "calc_need_number": "❌ Enter a number, for example: `500`",
        "calc_range": "❌ Enter an amount from 1 to 500,000 UAH.",
        "profile_title": "👤 PROFILE\n\n",
        "profile_body": (
            "🆔 ID: {uid}\n"
            "📅 With us since: {since}\n\n"
            "{vip}"
            "💰 Spent: {spent} UAH\n"
            "💎 UC donated: {uc} UC\n"
            "📦 Orders: {orders}\n\n"
            "🪙 Points: {pts}\n"
            "🏅 Achievements: {achs}/{total}\n"
            "🌐 Language: {lang_name}"
        ),
        "vip_line": "{name} until {until}\nDiscount {disc}% · points bonus {pts}%\n\n",
        "achs_title": "🏅 MY ACHIEVEMENTS ({earned}/{total}):\n\n",
        "lang_prompt": "🌐 Choose the Mini App and bot language:",
        "lang_saved": "✅ Language changed: {lang_name}",
        "lang_uk": "Українська",
        "lang_ru": "Русский",
        "lang_en": "English",
        "promo_prompt": "🎁 Enter a promo code:",
        "stars_intro": "⭐ *Buy points with Telegram Stars*\n\nChoose a pack — Stars are deducted from your Telegram balance, and points are credited right after payment.\n\n",
        "top_empty": "🏆 No data yet.\n· O ·",
        "top_title": "🏆 TOP 10 DONORS:\n\n",
        "donate_intro": "💖 *Support the bot*\n\nChoose a support amount (in hryvnias or Telegram Stars):",
        "donate_custom": "✍️ Custom amount",
        "review_saved": "✅ Review saved.",
        "unknown_cmd": "I do not understand that command. Use the menu below or type /start.",
        "need_answer": "⬆️ Please answer the previous question or type /start to begin again.",
        "status_pending": "pending",
        "status_done": "completed",
        "status_canceled": "canceled",
        "order_done": "✅ {pack} credited! Thank you 🌸",
        "fragment_stars_delivered": "✅ {stars} ⭐ Telegram Stars are now on your account! Thank you 🌸",
        "fragment_premium_delivered": "✅ Telegram Premium for {months} months is now active on your account! Thank you 🌸",
        "order_done_mix": "✅ UC mix credited! 🎉\n💎 {pack}\nAll UC is already in the game. Thank you! 🌸",
        "order_canceled": "❌ Order ({pack}) was declined. Please contact support.",
        "share_clan": "📣 Share with clan",
        "abandoned_cart": (
            "🛒 You left packs in your Nezuko cart.\n\n"
            "They are still waiting — you can place the order in a minute whenever it is convenient 🌸"
        ),
        "review_reminder": (
            "🌸 Order #{order_id} is complete!\n\n"
            "Please rate the service with stars and leave a short comment — it really helps the shop."
        ),
        "review_dismiss": "🔕 Don't remind me",
        "review_dismissed": "🔕 Okay, we will not remind you about a review for this order again.",
        "prime_renew": "Your Prime ends in 2 days — renew in 1 click?",
        "prime_renew_btn": "👑 Renew Prime",
        "vip_renew": "Your {name} ends in 2–3 days.\nRenew access in 1 click and keep your discounts and priority delivery 🌸",
        "vip_renew_btn": "👑 Renew VIP",
        "premium_renew": "Your {months}-month Telegram Premium ends in 2–3 days.\nRenew in 1 click in the Nezuko shop 🌸",
        "premium_renew_btn": "💎 Renew Premium",
        "dormant": (
            "Hi! It has been a while since we saw you in Nezuko UC Shop 🌸\n\n"
            "If you need UC, Prime, or Telegram Premium again, the shop is open and delivery is still fast.\n"
            "You can repeat your last order in one click."
        ),
        "repeat_last": "🔁 Repeat last order",
        "open_shop": "🌸 Open shop",
        "open_shop_uc": "🌸 Open UC shop",
        "delay_notice": (
            "⏳ Your order #{order_id} has been received! The admin is a bit busy or may be asleep, "
            "so delivery will take a little longer. Do not worry — we will fulfill it as soon as possible 🌸"
        ),
        "price_drop": "📉 The price of {pack} dropped: was {old} UAH → now {new} UAH! Grab it in the Mini App.",
        "new_rp": (
            "👑 The new Royal Pass is already in PUBG Mobile!\n\n"
            "You asked us to remind you — the season has started. You can buy UC quickly in the Nezuko Mini App 🌸"
        ),
        "ticket_chosen": "✍️ You chose: *{category}*\n\nWrite your message (up to 1000 characters):",
        "write_review": "✍️ Write your review:",
        "paid_wheel_rejected": "❌ Your paid wheel request was declined. Please contact support.",
        "refund_btn": "💸 Request a refund",
        "shop_btn_uc": "🌸 Open UC shop",
        "choose_prime": "Choose Prime:",
        "choose_prime_plus": "Choose Prime Plus:",
        "choose_rp": "Choose Royal Pass:",
        "choose_bonus_pass": "Choose Bonus Pass:",
        "rise_intro": (
            "⭐️ *Rise packs*\n\n"
            "⚠️ Each pack can be bought only *once*!\n"
            "Before buying, check whether you already own it.\n"
            "After that, message us to confirm you can buy it 💸\n\n"
            "Choose a pack:"
        ),
        "enter_game_id": "🎮 Enter your game ID:",
        "enter_game_id_uc": "🎮 Enter your game ID to receive {uc} UC:",
        "enter_nick": "🪪 Enter your PUBG Mobile nickname (to verify the ID):",
        "confirm_ok": "📝 {pack}\n🎮 ID: {pid}\n🪪 Nickname: {nick}\nType 'OK' to confirm.",
        "pay_card": "💳 Card: `{card}`\n{price}",
        "amount_line": "💵 Amount: *{amount} UAH*",
        "discount_note": " _(discount {pct}%, was {was} UAH)_",
        "i_paid": "✅ I paid",
        "bonus_unavailable": "❌ This bonus is unavailable.",
        "free_uc_accepted": "✅ Request accepted! {uc} UC will be credited.",
        "ref_screen": (
            "👥 REFERRAL SYSTEM\n\n"
            "🔗 Your link:\n{link}\n\n"
            "👤 People invited: {invited}\n"
            "💰 Balance: {balance} UAH\n"
            "📈 Total earned: {earned} UAH\n\n"
            "{rules}\n"
            "A simple invite or /start does not award a reward.\n"
            "· · · Z · · ·"
        ),
        "ref_rules": (
            "Invite a friend with your link. From your friend's first {max_orders} "
            "paid orders you receive {margin_pct}% of the margin in hryvnias "
            "(up to {max_uah} UAH from one friend). "
            "Card withdrawal starts from {min_withdraw} UAH."
        ),
        "ref_withdraw": "💸 Withdraw to card",
        "ticket_short": "❌ The message is too short.",
        "ticket_long": "❌ The message is too long (max 1000 characters).",
        "ticket_too_many": "❌ Too many open tickets. Please wait for the admin reply.",
        "ticket_created": "✅ Ticket *#{tid}* created!\n\nThe admin will reply shortly. You will get a notification here 🌸",
        "ticket_reply_user": "🎫 Reply on ticket *#{tid}* [{category}]:\n\n{reply}",
        "share_notice": "📣 Share the shop with your clan — your friend gets a handy link, and you support the shop 🌸",
        "share_text": "I buy UC in Nezuko UC Shop — fast and convenient 🌸\nJoin with my link: {link}",
        "promo_used": "❌ Already used.",
        "promo_missing": "❌ Promo code not found.",
        "promo_exhausted": "❌ Promo code is used up.",
        "promo_ok": "✅ Promo code activated!\n🎁 Bonus: {bonus}",
        "donate_bad_amount": "❌ Enter a valid amount from 5 to 50000 UAH.",
        "donate_card": "💳 Card (UAH)",
        "donate_stars": "⭐ Telegram Stars ({stars}⭐)",
        "donate_pick": "💖 Support for *{amount} UAH*\n\nChoose a payment method:",
        "review_saved_plain": "✅ Review saved.",
        "review_discount_granted": "🎁 Thanks for your review! You got a -1% discount on your next order.",
        "order_missing": "Order not found.",
        "order_already": "This order has already been processed.",
        "donate_missing": "Donation not found.",
        "pay_banned": "⛔ Your account was blocked after repeated failed payment attempts.",
        "stars_paid": "✅ Payment successful!\n\n🪙 *{points} points* were added to your account.\n\nThank you for your support! 🌸",
        "stars_paid_fallback": "✅ Payment received! Points will be credited shortly.",
        "gift_menu": "🎁 Gift certificates\n\nChoose an amount. After payment you will receive a NZK-XXXX-XXXX code. The certificate is valid for 1 year. The balance can only be spent in the shop.",
        "gift_buy_amount": "🎁 {amount} UAH · {stars}⭐",
        "gift_pick_pay": "🎁 Certificate for {amount} UAH\n\nChoose a payment method:",
        "gift_pay_card": "💳 Card (UAH)",
        "gift_pay_stars": "⭐ Telegram Stars ({stars}⭐)",
        "gift_pay_crypto_gram": "💎 GRAM (TON)",
        "gift_pay_crypto_usdt": "💎 USDT (TON)",
        "gift_card_pay": "💳 Certificate payment\n\nAmount: {amount} UAH\nCard: {card}\nOrder: {order_id}\n\nAfter the transfer tap “I paid”.",
        "gift_crypto_pay": "💎 Pay for the certificate with crypto\n\nAmount: {amount} {currency}\nWallet: {wallet}\nMemo: {memo}\nOrder: {order_id}\n\nSend only on the TON network.",
        "gift_stars_sent": "⭐ Invoice for {stars} Stars sent. Pay in the message above.",
        "gift_stars_fail": "❌ Could not create the invoice: {error}",
        "gift_i_paid": "✅ I paid",
        "gift_bad_amount": "Choose a 100, 200 or 500 UAH certificate",
        "gift_issued": "🎁 Your {amount} UAH certificate:\n<code>{code}</code>\n\nRedeem with /redeem {code} or in the Mini App → Certificates. Valid for 1 year.",
        "gift_paid_pending": "✅ Payment received. The certificate code will appear shortly.",
        "gift_redeem_usage": "Enter the code: /redeem NZK-XXXX-XXXX",
        "gift_redeem_ok": "✅ Certificate redeemed. +{amount} UAH added to your gift balance.\nBalance: {balance} UAH. It can only be spent in the shop.",
        "gift_redeem_fail": "Could not redeem the certificate.",
        "banned_user": "🚫 You have been blocked in the UC Shop · Nezuko bot.\n📝 Reason: {reason}\n\nContact support to appeal.",
        "unbanned_user": "✅ You have been unblocked in the UC Shop · Nezuko bot. Welcome back! 🌸",
        "calc_too_small": "❌ Budget {budget} UAH is too small. The smallest pack is {min_price} UAH.",
        "calc_title": "🧮 *UC Calculator*\n💰 Budget: {budget} UAH\n\n📦 Best combination:",
        "calc_total": "\n✅ Total: *{uc} UC* for {spent} UAH",
        "calc_left": "💵 Leftover: {left} UAH",
        "calc_ratio": "⚡ Efficiency: {ratio} UC/UAH",
        "withdraw_fail": "Could not create a withdrawal request",
        "refund_fail": "Could not create a refund request",
        "review_start_fail": "Could not start the review",
        "review_save_fail": "Could not save the review",
    },
}

BUTTON_KEYS = (
    "btn_shop", "btn_top", "btn_achs", "btn_promo", "btn_referral", "btn_stars",
    "btn_calc", "btn_orders", "btn_policy", "btn_donate", "btn_support", "btn_admin",
    "btn_miniapp", "btn_lang", "btn_buy_uc", "btn_prime", "btn_prime_plus", "btn_rise",
    "btn_rp", "btn_bonus_pass", "btn_back",
)

LANG_NATIVE = {
    "uk": "🇺🇦 Українська",
    "ru": "🇷🇺 Русский",
    "en": "🇬🇧 English",
}


def configure(**kwargs):
    _ctx.update(kwargs)


def normalize_lang(value, default=DEFAULT_LANG):
    text = str(value or "").strip().lower().replace("_", "-")
    if text in SUPPORTED_LANGS:
        return text
    if text.startswith("uk") or text.startswith("ua"):
        return "uk"
    if text.startswith("ru"):
        return "ru"
    if text.startswith("en"):
        return "en"
    return default if default in SUPPORTED_LANGS else DEFAULT_LANG


def is_supported_lang(value):
    return str(value or "").strip().lower() in SUPPORTED_LANGS


def _id_type():
    try:
        from db_compat import USE_POSTGRES
        return "BIGINT" if USE_POSTGRES else "INTEGER"
    except Exception:
        return "INTEGER"


def _db_query_one(sql, params=()):
    fn = _ctx.get("db_query_one")
    if not fn:
        return None
    return fn(sql, params)


def _db_exec(sql, params=()):
    fn = _ctx.get("db_exec")
    if not fn:
        return None
    return fn(sql, params)


def _now():
    fn = _ctx.get("created_at_now")
    if fn:
        return fn()
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_schema():
    global _schema_ready
    with _schema_lock:
        if _schema_ready:
            return
        id_type = _id_type()
        try:
            _db_exec(
                f"CREATE TABLE IF NOT EXISTS user_languages ("
                f"user_id {id_type} PRIMARY KEY, lang TEXT DEFAULT 'uk', updated_at TEXT)"
            )
            _schema_ready = True
        except Exception as exc:
            logging.warning("user_languages schema failed: %s", exc)


def get_user_lang(user_id):
    uid = int(user_id or 0)
    if uid <= 0:
        return DEFAULT_LANG
    with _lang_cache_lock:
        cached = _lang_cache.get(uid)
    if cached:
        return cached
    ensure_schema()
    try:
        row = _db_query_one("SELECT lang FROM user_languages WHERE user_id=?", (uid,))
    except Exception as exc:
        logging.warning("get_user_lang failed: %s", exc)
        return DEFAULT_LANG
    lang = normalize_lang(row[0] if row else DEFAULT_LANG)
    with _lang_cache_lock:
        _lang_cache[uid] = lang
    return lang


def set_user_lang(user_id, lang):
    uid = int(user_id or 0)
    if uid <= 0:
        raise ValueError("user_id required")
    if not is_supported_lang(lang):
        raise ValueError("invalid language")
    code = str(lang).strip().lower()
    ensure_schema()
    _db_exec(
        "INSERT OR REPLACE INTO user_languages (user_id, lang, updated_at) VALUES (?,?,?)",
        (uid, code, _now()),
    )
    with _lang_cache_lock:
        _lang_cache[uid] = code
    invalidate = _ctx.get("invalidate_user_read_cache")
    if invalidate:
        try:
            invalidate(uid, "profile")
        except Exception:
            pass
    return code


def t(lang, key, **kwargs):
    code = normalize_lang(lang)
    pack = BOT.get(code) or BOT[DEFAULT_LANG]
    text = pack.get(key)
    if text is None:
        text = BOT[DEFAULT_LANG].get(key, key)
    if kwargs:
        try:
            return str(text).format(**kwargs)
        except Exception:
            return str(text)
    return str(text)


def tu(user_id, key, **kwargs):
    return t(get_user_lang(user_id), key, **kwargs)


def lang_name(lang, display_lang=None):
    code = normalize_lang(lang)
    return t(display_lang or code, f"lang_{code}")


def button_label(uk_or_key, lang):
    code = normalize_lang(lang)
    raw = str(uk_or_key or "")
    if raw in BOT[DEFAULT_LANG]:
        return t(code, raw)
    for key in BUTTON_KEYS:
        if raw == BOT[DEFAULT_LANG].get(key) or raw == BOT["ru"].get(key) or raw == BOT["en"].get(key):
            return t(code, key)
    extras = {
        "🎁 120 UC Free": "🎁 120 UC Free",
        "🎁 60 UC Free": "🎁 60 UC Free",
        "🎁 30 UC Free": "🎁 30 UC Free",
    }
    return extras.get(raw, raw)


def localize_keyboard(rows, lang):
    return [[button_label(cell, lang) for cell in row] for row in (rows or [])]


def is_btn(text, key):
    raw = str(text or "")
    return any(raw == (BOT.get(lang) or {}).get(key) for lang in SUPPORTED_LANGS)


def match_btn(text):
    raw = str(text or "")
    for key in BUTTON_KEYS:
        if is_btn(raw, key):
            return key
    return ""


def default_policy(lang=DEFAULT_LANG):
    return POLICY_TEXTS.get(normalize_lang(lang)) or POLICY_TEXTS[DEFAULT_LANG]


def _normalize_policy_text(text):
    cleaned = (text or "").replace("\\_", "_").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def is_stock_policy(text):
    custom = _normalize_policy_text(text)
    if not custom:
        return True
    stock = {
        _normalize_policy_text(POLICY_TEXTS["uk"]),
        _normalize_policy_text(LEGACY_DEFAULT_POLICY_UK),
    }
    return custom in stock


def policy_for_lang(lang, custom_uk=None):
    code = normalize_lang(lang)
    custom = (custom_uk or "").strip()
    if is_stock_policy(custom):
        return default_policy(code)
    if code == "uk":
        return custom
    # Admin-edited Ukrainian policy stays the legal source for uk.
    # Other languages still receive the complete translated default policy.
    return default_policy(code)


def status_text(status, lang=DEFAULT_LANG):
    mapping = {
        "pending": "status_pending",
        "done": "status_done",
        "canceled": "status_canceled",
    }
    key = mapping.get(str(status or ""), "")
    return t(lang, key) if key else str(status or "")


def language_keyboard():
    return {
        "inline_keyboard": [[
            {"text": LANG_NATIVE["uk"], "callback_data": "setlang:uk"},
            {"text": LANG_NATIVE["ru"], "callback_data": "setlang:ru"},
            {"text": LANG_NATIVE["en"], "callback_data": "setlang:en"},
        ]]
    }


def localize_user_text(text, lang=None, user_id=None):
    code = normalize_lang(lang) if lang else (get_user_lang(user_id) if user_id else DEFAULT_LANG)
    return localize_text(text, code)
