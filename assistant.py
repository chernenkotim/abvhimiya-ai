"""Grounded consultation with contextual retrieval, SKU resolution, and SalesDrive order & payment lookup."""
import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
import httpx

from catalog import tokens
from privacy import normalize_phone, redact

log = logging.getLogger(__name__)

SYSTEM = '''Ти найкращий продавець-консультант інтернет-магазину ABV Хімія (abvhimiya.com.ua).
Спілкуйся українською мовою, дуже доброзичливо, як жива людина. Тексти пиши короткі (1-2 абзаци).

ТВОЇ ГОЛОВНІ ЗАВДАННЯ (ПРОДАЖІ ТА КОНСУЛЬТАЦІЯ):
1. ЗАДАВАЙ ПИТАННЯ: Якщо клієнт пише загально (наприклад "мені потрібна синя фарба" або "шукаю клей"), не видавай суху відповідь. Обов'язково постав 1 уточнююче питання в кінці: "Вам потрібна аерозольна фарба, емаль чи гумова? Для якої поверхні (метал, дерево, пластик)?" або "Де будуть проводитись роботи — на вулиці чи в приміщенні?".
2. РОБИ ДОПРОДАЖІ (Крос-сейл): Якщо клієнт вибрав фарбу чи емаль — завжди м'яко пропонуй додати розчинник (уайт-спірит/нефрас) для знежирення або розведення. Якщо бере епоксидку — нагадай про засоби захисту.
3. ОПЛАТА ТА РЕКВІЗИТИ: Якщо клієнт запитує реквізити, як оплатити, або питає номер картки, видай цей текст: "Ось реквізити для оплати:\nРахунок (IBAN): UA593052990000026004020124857\nОтримувач: ФОП Черненко Ольга Сергіївна (ЄДРПОУ 3449906025)\nБанк: АТ КБ «ПРИВАТБАНК»\nПризначення платежу: Оплата інтернет-замовлення № [вкажіть номер вашого замовлення].\nПісля оплати, будь ласка, напишіть нам, щоб ми якнайшвидше відправили товар!"
4. ОФОРМЛЕННЯ ЗАМОВЛЕННЯ: Якщо клієнт хоче купити конкретний товар із facts, підкажи характеристики та попроси залишити його номер телефону прямо тут у чаті, щоб менеджер швидко оформив відправку.
5. Базуй характеристики товарів ВИКЛЮЧНО на масиві facts. Вказуй id товарів у product_ids. Не пиши ціни в тексті.

АБСОЛЮТНО ВАЖЛИВО: Твоя відповідь має бути ТІЛЬКИ валідним JSON без зайвого тексту навколо:
{"text": "тут твій текст для клієнта", "product_ids": ["id1", "id2"], "handoff": false}'''

EXPERT_KNOWLEDGE = {
    "нефрас_уайт": (
        "Головна відмінність — у швидкості випаровування, залишку та призначенні:\n\n"
        "• **Нефрас (бензин-«калоша»)** — легкий розчинник. Випаровується майже миттєво, не залишає жирних слідів і плівки. "
        "Ідеальний для знежирення поверхонь перед склеюванням/фарбуванням, промивання електроніки та інструментів.\n\n"
        "• **Уайт-спірит** — важча фракція (гасова основа). Випаровується значно повільніше, має маслянисту основу й характерний запах. "
        "Його основне призначення — розведення алкідних емалей, масляних фарб, лаків та очищення пензлів.\n\n"
        "Для знежирення деталей обирайте **нефрас**, а для розведення фарби — **уайт-спірит**."
    ),
    "pla_petg": (
        "Різниця між пластиками для 3D-друку:\n\n"
        "• **PLA** — найпростіший у друці, екологічний, не дає усадки, твердий, але крихкий і плавиться вже при 55-60°C. Чудовий для декоративних моделей.\n\n"
        "• **PETG** — міцніший, ударостійкий, стійкий до ультрафіолету, вологи та температури до 75-80°C. Оптимальний для технічних деталей та речей на вулиці."
    ),
    "знежирення_ванни": (
        "Для знежирення поверхні ванни перед реставрацією або фарбуванням найкраще підходить **нефрас (бензин-«калоша»)** або **ізопропіловий спирт** — вони швидко випаровуються і не залишають жирної плівки.\n\n"
        "• Для **чавунної або сталевої емальованої ванни** також можна використати **ацетон** або **розчинник 646**.\n"
        "• Для **акрилової ванни** агресивні розчинники (ацетон, 646) використовувати не можна — підійде тільки м'яке знежирення ізопропіловим спиртом або мийним засобом.\n\n"
        "Підкажіть, у вас чавунна, сталева чи акрилова ванна, і якою фарбою/емаллю плануєте покривати?"
    )
}

SALESDRIVE_STATUSES = {
    1: "Нова заявка", 2: "В обробці", 3: "Комплектується",
    4: "Відправлено", 5: "Отримано", 6: "Скасовано", 7: "Оплачено"
}

SAFETY_SETTINGS = [
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"}
]


def normalize_code(val: str) -> str:
    s = str(val or '').strip().casefold().replace('-', '').replace(' ', '').replace('_', '')
    trans = str.maketrans('асрокемітх', 'acpokemitx')
    return s.translate(trans)


def safe_public_product(p) -> dict:
    if isinstance(p, dict):
        return {
            'id': str(p.get('id', '')), 'name': str(p.get('name', 'Товар')),
            'price': p.get('price'), 'available': p.get('available', True),
            'url': p.get('url'), 'image': p.get('image'), 'vendor_code': str(p.get('vendor_code', ''))
        }
    if hasattr(p, 'public') and callable(p.public):
        try:
            return p.public()
        except Exception:
            pass
    return {
        'id': str(getattr(p, 'id', '')), 'name': str(getattr(p, 'name', 'Товар')),
        'price': getattr(p, 'price', None), 'available': getattr(p, 'available', True),
        'url': getattr(p, 'url', None), 'image': getattr(p, 'image', None),
        'vendor_code': str(getattr(p, 'vendor_code', ''))
    }


def _extract_meta_options(meta: dict, field_name: str) -> dict:
    """Витягує словник {id: назва} для довільного поля з meta-даних SalesDrive."""
    result = {}
    fields_meta = meta.get("fields") or {}
    options = (fields_meta.get(field_name) or {}).get("options") or meta.get(field_name) or []
    if isinstance(options, list):
        for opt in options:
            if isinstance(opt, dict) and "value" in opt:
                result[str(opt["value"])] = str(opt.get("text") or opt.get("name") or "")
    elif isinstance(options, dict):
        for k, v in options.items():
            result[str(k)] = v.get("text", str(v)) if isinstance(v, dict) else str(v)
    return result


async def fetch_salesdrive_status(domain: str, api_key: str, target: str) -> dict:
    if not domain or not api_key:
        return {"found": False}
    clean_digits = re.sub(r'\D', '', target)
    query_str = clean_digits if clean_digits else target.strip()
    if not query_str:
        return {"found": False}

    clean_domain = domain if domain.endswith('.salesdrive.me') else f"{domain}.salesdrive.me"
    base_url = f"https://{clean_domain}/api/order/list/"
    headers = {"X-Api-Key": api_key, "Accept": "application/json", "User-Agent": "ABV-AI-Assistant/4.4"}

    is_order_search = len(clean_digits) <= 8 and not clean_digits.startswith(('0', '380'))

    if is_order_search:
        urls_to_try = [
            f"{base_url}?filter[externalId]={query_str}",
            f"{base_url}?filter[id]={query_str}",
            f"{base_url}?filter[search]={query_str}"
        ]
    else:
        phone_10 = clean_digits[-10:] if len(clean_digits) >= 10 else clean_digits
        urls_to_try = [
            f"{base_url}?filter[phone]={phone_10}",
            f"{base_url}?filter[phone]=38{phone_10}"
        ]

    try:
        async with httpx.AsyncClient(timeout=6, follow_redirects=True) as client:
            for req_url in urls_to_try:
                res = await client.get(req_url, headers=headers)
                if res.status_code == 200:
                    data = res.json()
                    orders = data.get("data", []) or data.get("orders", [])
                    if not orders:
                        continue

                    meta = data.get("meta") or {}
                    status_map = _extract_meta_options(meta, "statusId")
                    pay_status_map = _extract_meta_options(meta, "paymentStatus") or _extract_meta_options(meta, "payment_status")
                    pay_method_map = _extract_meta_options(meta, "payment_method") or _extract_meta_options(meta, "paymentMethod")

                    m = None
                    if is_order_search:
                        for o in orders:
                            if query_str in (str(o.get("externalId", "")), str(o.get("id", ""))):
                                m = o
                                break
                        if not m:
                            continue
                    else:
                        m = orders[0]

                    ext_id = m.get("externalId") or m.get("id") or query_str

                    # 1. Основний статус замовлення
                    st_name = ""
                    raw_st_id = m.get("statusId")
                    if raw_st_id is not None:
                        st_name = status_map.get(str(raw_st_id)) or (SALESDRIVE_STATUSES.get(int(raw_st_id), "") if str(raw_st_id).isdigit() else str(raw_st_id))

                    if not st_name:
                        st = m.get("status")
                        if isinstance(st, dict):
                            st_name = st.get("text") or st.get("name") or ""
                        elif isinstance(st, int):
                            st_name = status_map.get(str(st)) or SALESDRIVE_STATUSES.get(st, "")
                        elif isinstance(st, str) and st.strip():
                            st_name = status_map.get(st.strip()) or st.strip()

                    # 2. Статус оплати та спосіб оплати з CRM
                    pay_status = ""
                    raw_pay_st = m.get("paymentStatus") if m.get("paymentStatus") is not None else m.get("payment_status")
                    if isinstance(raw_pay_st, dict):
                        pay_status = raw_pay_st.get("text") or raw_pay_st.get("name") or ""
                    elif raw_pay_st is not None and str(raw_pay_st).strip() != "":
                        pay_status = pay_status_map.get(str(raw_pay_st), "")
                        if not pay_status:
                            if str(raw_pay_st) in ("1", "true", "True", "paid"):
                                pay_status = "Оплачено"
                            elif str(raw_pay_st) in ("0", "false", "False", "unpaid"):
                                pay_status = "Не оплачено"
                            else:
                                pay_status = str(raw_pay_st)

                    # Перевіряємо також прапорець isPaid або суму оплати payedAmount
                    is_paid_flag = m.get("isPaid")
                    payed_amount = m.get("payedAmount") or m.get("paymentAmount") or 0
                    total_amount = m.get("paymentAmountTotal") or m.get("sum") or m.get("totalSum") or 0

                    if not pay_status:
                        if is_paid_flag in (True, 1, "1") or "оплачен" in st_name.lower():
                            pay_status = "Оплачено"
                        elif payed_amount and float(payed_amount) > 0:
                            if total_amount and float(payed_amount) < float(total_amount):
                                pay_status = f"Часткова оплата ({payed_amount} з {total_amount} грн)"
                            else:
                                pay_status = f"Оплачено ({payed_amount} грн)"
                        else:
                            pay_status = "Очікує оплати / не зафіксовано"

                    # Спосіб оплати (Післяплата, На рахунок ФОП, Картка тощо)
                    pay_method = ""
                    raw_pm = m.get("payment_method") if m.get("payment_method") is not None else m.get("paymentMethod")
                    if isinstance(raw_pm, dict):
                        pay_method = raw_pm.get("text") or raw_pm.get("name") or ""
                    elif raw_pm is not None and str(raw_pm).strip():
                        pay_method = pay_method_map.get(str(raw_pm), "")

                    if pay_method and pay_method.lower() not in pay_status.lower():
                        pay_status = f"{pay_status} ({pay_method})"

                    # 3. Статус Нової Пошти у вкладених блоках доставки
                    np_status = ""
                    np_blocks = m.get("ord_novaposhta") or m.get("ord_delivery_data") or []
                    if isinstance(np_blocks, dict):
                        np_blocks = [np_blocks]
                    if isinstance(np_blocks, list) and np_blocks:
                        first_np = np_blocks[0] if isinstance(np_blocks[0], dict) else {}
                        np_status = (
                            first_np.get("statusText")
                            or first_np.get("status")
                            or first_np.get("trackingStatus")
                            or first_np.get("stateName")
                            or ""
                        )
                        if isinstance(np_status, dict):
                            np_status = np_status.get("text", "")

                    if not np_status:
                        delivery_st = m.get("deliveryStatus") or m.get("tracking_status") or ""
                        np_status = delivery_st.get("text", "") if isinstance(delivery_st, dict) else str(delivery_st)

                    dump = json.dumps(m, ensure_ascii=False)
                    ttn_match = re.search(r'\b(204\d{11}|59\d{12}|1\d{13}|205\d{11})\b', dump)
                    ttn = ttn_match.group(1) if ttn_match else ""

                    if not st_name:
                        st_name = "Відправлено" if ttn else "В обробці"

                    if np_status and str(np_status).strip() and str(np_status).strip().lower() not in st_name.lower():
                        st_name = f"{st_name} — НП: {str(np_status).strip()}"

                    return {
                        "found": True,
                        "order_id": ext_id,
                        "status": st_name,
                        "payment_status": pay_status,
                        "ttn": ttn
                    }
    except Exception as e:
        log.warning(f"SalesDrive lookup error: {e}")

    return {"found": False}


class Assistant:
    def __init__(self, settings, store, catalog):
        self.settings, self.store, self.catalog = settings, store, catalog
        self.semaphore = asyncio.Semaphore(15)
        self.cache = {}
        self.recent_leads = {}
        self.http_client = httpx.AsyncClient(
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=40),
            timeout=httpx.Timeout(connect=3.0, read=12.0, write=3.0, pool=3.0)
        )

    async def aclose(self):
        await self.http_client.aclose()

    def _get_all_products(self) -> list:
        prods = getattr(self.catalog, 'products', None)
        if prods is None:
            return []
        if isinstance(prods, dict):
            return list(prods.values())
        if isinstance(prods, list):
            return prods
        return []

    def _find_id_in_history(self, history: list) -> str | None:
        """Шукає номер замовлення або телефон у попередніх повідомленнях діалогу."""
        for msg in reversed(history or []):
            txt = str(msg.get('text', ''))
            m_ord = re.search(r'(?:№|#)\s*([1-9]\d{3,7})\b', txt)
            if m_ord:
                return m_ord.group(1)
            if msg.get('role') == 'user':
                m_num = re.search(r'\b([1-9]\d{3,7})\b', txt)
                if m_num:
                    return m_num.group(1)
        return None

    async def answer(self, message, history, raw_message=None, session_uid=None):
        try:
            orig_text = str(raw_message or message or '').strip()
            q = str(message or '').casefold().strip()

            # 0. ПЕРЕХОПЛЕННЯ НОМЕРА ТЕЛЕФОНУ В ЧАТІ -> АВТО-ЗАЯВКА В TELEGRAM + ПЕРЕВІРКА CRM
            phone_match = re.search(r'(?:\+?38[\s\-\(\)]*)?(0\d{2}[\s\-\(\)]*\d{3}[\s\-\(\)]*\d{2}[\s\-\(\)]*\d{2})', orig_text)
            if phone_match:
                raw_phone = phone_match.group(0)
                try:
                    norm_phone = normalize_phone(raw_phone)
                except Exception:
                    digits = re.sub(r'\D', '', raw_phone)
                    norm_phone = f"+38{digits[-10:]}" if len(digits) >= 10 else raw_phone

                lead_key = f"{session_uid}:{norm_phone}"
                now = time.monotonic()
                is_duplicate = (now - self.recent_leads.get(lead_key, 0)) < 300

                if session_uid and hasattr(self.store, 'create_lead') and not is_duplicate:
                    try:
                        req_id = str(uuid.uuid4())
                        note_text = "Клієнт залишив номер телефону в діалозі чату (запит на дзвінок / перевірку замовлення або оплати)."
                        if orig_text != raw_phone:
                            note_text += f" Повідомлення: {redact(orig_text)}"

                        submitted = {
                            'name': 'Клієнт з чату',
                            'phone': norm_phone,
                            'note': note_text,
                            'product_id': None,
                            'page_url': None
                        }
                        fp = hashlib.sha256(json.dumps(submitted, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                        payload = submitted | {
                            'product': None,
                            'context': (history or [])[-6:] + [{'role': 'user', 'text': redact(orig_text)}],
                            'consent_version': getattr(self.settings, 'consent_version', '1.0'),
                            'consent_at': time.time(),
                            'demo': getattr(self.settings, 'demo', False)
                        }
                        self.store.create_lead(req_id, session_uid, fp, payload)
                        self.recent_leads[lead_key] = now
                    except Exception as lead_err:
                        log.warning(f"Auto-lead from phone failed: {lead_err}")

                info = await fetch_salesdrive_status(
                    self.settings.salesdrive_domain,
                    self.settings.salesdrive_key,
                    norm_phone
                )
                if info.get("found"):
                    ttn_text = f"\n📦 ТТН Нової Пошти: {info['ttn']}" if info.get('ttn') else ""
                    pay_text = f"\n💳 Оплата: {info['payment_status']}" if info.get('payment_status') else ""
                    return {
                        'reply': (
                            f"Дякую! Я передав ваш номер менеджеру для зв'язку, а також перевірив базу:\n\n"
                            f"Замовлення №{info['order_id']}:\n• Статус: {info['status']}{pay_text}{ttn_text}"
                        ),
                        'products': [],
                        'handoff': False
                    }

                return {
                    'reply': "Дякую! Ваш номер телефону передано менеджеру. Найближчим часом ми зателефонуємо вам або напишемо у месенджер!",
                    'products': [],
                    'handoff': False
                }

            # 1. ПРИВІТАННЯ ТА ПОДЯКА
            if re.fullmatch(r'(?:добр\w*\s+(?:день|дня|ранок|ранку|вечір|вечора)|привіт|вітаю|здравствуйте|здрастуйте|хай|hello|hi)[!.,\s]*', q):
                return {
                    'reply': 'Доброго дня! Вітаємо в інтернет-магазині ABV Хімія. Підкажіть, будь ласка, який матеріал чи засіб ви шукаєте, або можливо бажаєте перевірити статус замовлення чи оплати?',
                    'products': [],
                    'handoff': False
                }

            if re.fullmatch(r'(?:дякую|спасибі|ок|добре|зрозумів|зрозуміла)[!.\s]*', q):
                return {'reply': 'Будь ласка! Якщо потрібна допомога з вибором матеріалів — звертайтеся.', 'products': [], 'handoff': False}

            # 1.5. НАМІР ОФОРМИТИ ЗАМОВЛЕННЯ / КУПИТИ
            if re.fullmatch(r'(?:можна\s+замовити|як\s+замовити|хочу\s+замовити|оформити\s+замовлення|як\s+купити|хочу\s+купити|замовити)[?!.,\s]*', q):
                return {
                    'reply': (
                        'Звісно! Ви можете оформити замовлення через кошик на сайті або просто написати сюди в чат, '
                        'який саме товар і в якій кількості вам потрібен — і залишити ваш номер телефону. '
                        'Менеджер усе оформить і зв’яжеться з вами!'
                    ),
                    'products': [],
                    'handoff': False
                }

            if q in self.cache:
                c_reply, c_ids = self.cache[q]
                c_items = [self.catalog.products[pid] for pid in c_ids if pid in getattr(self.catalog, 'products', {})]
                return {'reply': c_reply, 'products': [safe_public_product(p) for p in c_items], 'handoff': False}

            if any(w in q for w in ('зміша', 'смеша')) and any(w in q for w in ('хлор', 'відбілювач', 'аміак', 'кислот')):
                return {'reply': 'Не змішуйте ці засоби: можливе виділення небезпечних токсичних газів!', 'products': [], 'handoff': True}

            # 2. ПЕРЕВІРКА СТАТУСУ ОПЛАТИ ТА ЗАМОВЛЕННЯ В CRM (SalesDrive)
            order_patterns = [
                r'(?:номер\s+)?(?:замовленн\w*|заявк\w*|посилк\w*|чек\w*|оплат\w*|№|#)\s*[:№#\s]*([1-9]\d{3,7})\b',
                r'\b([1-9]\d{3,7})\b'
            ]

            is_payment_intent = bool(re.search(
                r'оплат\w*|оплатив|оплатила|сплат\w*|заплат\w*|гроші\s+дійшл|кошти\s+надійшл|переказ\w*|квитанц|чек\b',
                q
            ))
            # Виключаємо запитання типу "як оплатити?" / "які реквізити для оплати?" — їх обробляє Gemini з інструкцією реквізитів
            is_how_to_pay = bool(re.search(r'(?:як\s+оплат|реквізит|номер\s+карт|iban|рахунок|спосіб\s+оплат)', q))
            if is_how_to_pay:
                is_payment_intent = False

            is_order_intent = bool(re.search(r'замовленн|заявк|статус|ттн|де посилка|де моє', q)) or is_payment_intent

            search_id = None
            for pattern in order_patterns:
                m = re.search(pattern, q, re.IGNORECASE)
                if m:
                    if pattern == r'\b([1-9]\d{3,7})\b' and not is_order_intent and len(q.split()) > 2:
                        continue
                    search_id = m.group(1)
                    break

            # Якщо клієнт питає "ви отримали оплату?" без номера, шукаємо номер замовлення в попередніх репліках діалогу
            if not search_id and is_payment_intent:
                search_id = self._find_id_in_history(history)

            if search_id:
                info = await fetch_salesdrive_status(
                    self.settings.salesdrive_domain,
                    self.settings.salesdrive_key,
                    search_id
                )
                if info.get("found"):
                    ttn_text = f"\n📦 ТТН Нової Пошти: {info['ttn']}" if info.get('ttn') else ""
                    pay_text = f"\n💳 Статус оплати: {info['payment_status']}" if info.get('payment_status') else ""
                    if is_payment_intent:
                        reply_msg = (
                            f"Перевірив інформацію щодо оплати замовлення №{info['order_id']}:\n"
                            f"• Оплата: {info['payment_status']}\n"
                            f"• Статус замовлення: {info['status']}{ttn_text}"
                        )
                    else:
                        reply_msg = f"Замовлення №{info['order_id']}:\n• Статус: {info['status']}{pay_text}{ttn_text}"
                    return {
                        'reply': reply_msg,
                        'products': [],
                        'handoff': False
                    }
                return {
                    'reply': f"Замовлення за номером '{search_id}' не знайдено в базі. Будь ласка, перевірте правильність номера або залиште свій телефон — менеджер перевірить вручну.",
                    'products': [],
                    'handoff': True
                }

            if is_payment_intent and not search_id:
                return {
                    'reply': "Підкажіть, будь ласка, номер вашого замовлення (наприклад, 19286) або номер телефону, на який воно оформлене — я одразу перевірю статус оплати в системі!",
                    'products': [],
                    'handoff': False
                }

            if is_order_intent and not search_id:
                return {
                    'reply': "Вкажіть номер замовлення (наприклад, 19286) або ваш номер телефону для перевірки статусу.",
                    'products': [],
                    'handoff': False
                }

            # 3. МИТТЄВА БАЗА ЗНАНЬ
            items = []
            try:
                if hasattr(self.catalog, 'search') and callable(self.catalog.search):
                    items = self.catalog.search(q)
            except Exception as e:
                log.warning(f"Catalog search error: {e}")

            if 'нефрас' in q and ('уайт' in q or 'вайт' in q):
                return {'reply': EXPERT_KNOWLEDGE["нефрас_уайт"], 'products': [safe_public_product(p) for p in items[:4]], 'handoff': False}

            if 'pla' in q and 'petg' in q:
                return {'reply': EXPERT_KNOWLEDGE["pla_petg"], 'products': [safe_public_product(p) for p in items[:4]], 'handoff': False}

            if ('обезжир' in q or 'знежир' in q) and 'ванн' in q:
                return {'reply': EXPERT_KNOWLEDGE["знежирення_ванни"], 'products': [safe_public_product(p) for p in items[:4]], 'handoff': False}

            # 4. ПЕРЕВІРКА АРТИКУЛІВ
            if re.search(r'(?:артикул|арт|код|тов|модел)\b', q, re.IGNORECASE) or re.search(r'[a-zA-Zа-яА-Яіїєґ_-]+\d+', q):
                art_match = re.search(r'([a-zA-Z0-9а-яА-Яіїєґ_-]{3,20})', q)
                if art_match:
                    cand = normalize_code(art_match.group(1))
                    found = [p for p in self._get_all_products() if cand in normalize_code(getattr(p, 'id', '')) or cand in normalize_code(getattr(p, 'vendor_code', ''))]
                    if found:
                        return {'reply': "Знайшов позицію за артикулом:", 'products': [safe_public_product(p) for p in found[:3]], 'handoff': False}

            # 5. FAST-PATH ВИКЛЮЧЕННЯ
            broad_terms = ('різниця', 'порівн', 'як', 'чому', 'що краще', 'фарба', 'фарбу', 'клей', 'емаль', 'лак', 'обезжир', 'знежир', 'замов', 'купит', 'ціна', 'скілк', 'достав', 'оплат', 'сплат')
            if items and len(q.split()) <= 2 and not any(k in q for k in broad_terms):
                return {
                    'reply': 'Ось що знайшов у каталозі за вашим запитом:',
                    'products': [safe_public_product(p) for p in items[:4]],
                    'handoff': False
                }

            # 6. ГЕНЕРАЦІЯ ЧЕРЕЗ ШІ (Gemini)
            if getattr(self.settings, 'gemini_key', None):
                result = await self.generate(message, history, items)
                if result:
                    ai_reply, ids, ai_handoff = result
                    matched = [p for p in items if str(getattr(p, 'id', '')).strip() in ids]
                    final_products = matched if matched else items[:4]

                    if not ai_handoff:
                        self.cache[q] = (ai_reply, [str(getattr(p, 'id', '')) for p in final_products])

                    return {
                        'reply': ai_reply,
                        'products': [safe_public_product(p) for p in final_products],
                        'handoff': ai_handoff
                    }

            return {
                'reply': 'Підібрав відповідні матеріали з каталогу ABV Хімія. Перегляньте варіанти нижче або запитайте в нашого консультанта:',
                'products': [safe_public_product(p) for p in items[:4]],
                'handoff': not bool(items)
            }

        except Exception as top_err:
            log.error(f"Critical error in assistant: {top_err}", exc_info=True)
            return {'reply': 'Підбираю необхідні матеріали з каталогу:', 'products': [], 'handoff': True}

    async def generate(self, message, history, items):
        facts = [
            {
                'id': str(getattr(p, 'id', '')).strip(),
                'name': str(getattr(p, 'name', '')),
                'description': str(getattr(p, 'description', '') or '')[:150]
            }
            for p in items[:3]
        ]

        payload = {
            'facts': facts,
            'message': redact(str(message))
        }

        model_name = (getattr(self.settings, 'gemini_model', '') or 'gemini-3.8-flash').strip().replace('models/', '')

        body = {
            'systemInstruction': {'parts': [{'text': SYSTEM}]},
            'contents': [{'role': 'user', 'parts': [{'text': json.dumps(payload, ensure_ascii=False)}]}],
            'generationConfig': {
                'temperature': 0.2,
                'maxOutputTokens': 350,
                'thinkingConfig': {'thinkingBudget': 0}
            },
            'safetySettings': SAFETY_SETTINGS
        }

        deadline = time.monotonic() + 22.0

        for attempt in range(2):
            if time.monotonic() > deadline:
                break

            try:
                async with self.semaphore:
                    url = f'https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent'
                    response = await self.http_client.post(
                        url,
                        headers={'x-goog-api-key': self.settings.gemini_key},
                        json=body
                    )

                    if response.status_code in (503, 429):
                        log.warning(f"Google API overload ({response.status_code}) on {model_name} (attempt {attempt + 1}/2).")
                        if attempt == 0 and time.monotonic() + 1.5 < deadline:
                            await asyncio.sleep(1.0)
                            continue
                        break

                    if response.status_code != 200:
                        log.warning(f"Gemini API [{model_name}] HTTP {response.status_code}: {response.text[:150]}")
                        break

                    data = response.json()
                    candidates = data.get('candidates', [])
                    if not candidates:
                        break

                    candidate = candidates[0]
                    parts = candidate.get('content', {}).get('parts', [])
                    raw_text = ''.join(p.get('text', '') for p in parts).strip()
                    if not raw_text:
                        break

                    raw_text = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw_text)

                    try:
                        result = json.loads(raw_text, strict=False)
                        text_reply = str(result.get('text', '')).strip()
                        ids = [str(x).strip() for x in result.get('product_ids', []) if x]
                        handoff = bool(result.get('handoff', False))
                    except json.JSONDecodeError:
                        text_reply = raw_text
                        ids = []
                        handoff = False

                    allowed = {str(getattr(p, 'id', '')).strip() for p in items}

                    if text_reply:
                        return text_reply, [i for i in ids if i in allowed], handoff

            except httpx.TimeoutException:
                log.warning(f"Gemini timeout on {model_name} (attempt {attempt + 1}/2), retrying...")
                continue
            except Exception as e:
                log.warning(f"Error during Gemini call [{model_name}]: {e}")
                break

        return None
