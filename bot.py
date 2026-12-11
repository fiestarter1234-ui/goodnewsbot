"""Бот хороших новостей для Telegram-канала.

Запускается по расписанию в GitHub Actions. Берёт свежие статьи из RSS
сайтов с хорошими новостями, просит Gemini выбрать самые интересные
и написать короткий пост на русском, и публикует его в канал.

Если ключа Gemini нет или он не сработал, публикует заголовок и ссылку.

Нужны переменные окружения (секреты репозитория):
  TELEGRAM_BOT_TOKEN   токен бота от @BotFather
  TELEGRAM_CHANNEL_ID  @имя_канала или числовой id вида -100...
  GEMINI_API_KEY       ключ из Google AI Studio (необязательно)

Необязательные настройки:
  POSTS_PER_RUN  сколько новостей публиковать за один запуск (по умолчанию 1)
  GEMINI_MODEL   какую модель Gemini использовать
  DRY_RUN        если "1", ничего не публикует, только показывает в логе
"""

import email.utils
import html
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
FEEDS_FILE = os.path.join(ROOT, "feeds.txt")
STATE_FILE = os.path.join(ROOT, "posted.json")
TRUSTED_FILE = os.path.join(ROOT, "trusted_sources.txt")

MAX_AGE_DAYS = 4          # статьи старше этого не берём
MAX_CANDIDATES = 80       # сколько кандидатов показываем Gemini
PER_FEED = 4              # не больше стольких статей с одной ленты, чтобы было разнообразие
STATE_LIMIT = 1000        # сколько ссылок помним, чтобы не повторяться
AHEAD = 2                 # сколько постов Gemini пишет про запас на следующие запуски
QUEUE_MAX_AGE = 6 * 3600  # запасной пост старше 6 часов выбрасываем

# Темы идут по кругу: каждый второй пост про науку, между ними
# животные и природа, медицина, добрые поступки людей.
# Темы идут по кругу, чтобы канал был интересен разным людям:
# наука (с космосом) примерно треть постов, космос 1 раз из 9,
# две одинаковые темы подряд не бывают.
TOPIC_CYCLE = [
    "космос",
    "животные",
    "наука и открытия",
    "добрые истории про людей",
    "медицина и здоровье",
    "природа и экология",
    "наука и открытия",
    "технологии и изобретения",
    "добрые истории про людей",
]
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 GoodNewsBot/1.0"
)
DEFAULT_MODELS = ["gemini-flash-latest", "gemini-flash-lite-latest", "gemini-2.5-flash", "gemini-2.0-flash"]


def log(*args):
    print(*args, flush=True)


# ---------- RSS ----------

def http_get(url, timeout=25, referer=None):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def strip_tags(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def child_text(el, *names):
    for ch in el:
        if local(ch.tag) in names and (ch.text or "").strip():
            return ch.text.strip()
    return ""


def parse_date(value):
    if not value:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        dt = None
    if dt is None:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_feed(data, source_name):
    items = []
    root = ET.fromstring(data)
    for el in root.iter():
        name = local(el.tag)
        if name not in ("item", "entry"):
            continue
        title = strip_tags(child_text(el, "title"))
        link = child_text(el, "link") if name == "item" else ""
        if not link:
            for ch in el:
                if local(ch.tag) == "link":
                    href = ch.attrib.get("href")
                    rel = ch.attrib.get("rel", "alternate")
                    if href and rel == "alternate":
                        link = href
                        break
                    if not link and (ch.text or "").strip():
                        link = ch.text.strip()
        summary = strip_tags(child_text(el, "description", "summary", "content"))[:600]
        date = parse_date(child_text(el, "pubdate", "published", "updated", "date"))
        # В Google News у каждой статьи своё издание: берём его имя
        # и убираем его из хвоста заголовка ("Заголовок - Издание").
        outlet = strip_tags(child_text(el, "source"))
        outlet_url = ""
        for ch in el:
            if local(ch.tag) == "source":
                outlet_url = ch.attrib.get("url", "")
        if outlet and title.endswith(" - " + outlet):
            title = title[: -len(outlet) - 3].strip()
        if summary.startswith(title):
            summary = ""
        images = []
        for ch in el.iter():
            tag = local(ch.tag)
            url = ch.attrib.get("url", "")
            if tag in ("content", "thumbnail") and url:
                if ch.attrib.get("medium", "image") == "image" or ch.attrib.get("type", "").startswith("image"):
                    images.append(url)
            elif tag == "enclosure" and url and ch.attrib.get("type", "").startswith("image"):
                images.append(url)
            elif tag in ("description", "encoded", "content", "summary") and ch.text:
                images += [html.unescape(u) for u in
                           re.findall(r'<img[^>]+src=["\'](https?://[^"\']+)', ch.text)]
        if title and link.startswith("http"):
            items.append({
                "title": title,
                "link": link.strip(),
                "summary": summary,
                "date": date,
                "source": outlet or source_name,
                "source_url": outlet_url,
                "feed": source_name,
                "images": images,
            })
    return items


def load_feeds():
    feeds = []
    with open(FEEDS_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "|" in line:
                name, url = [p.strip() for p in line.split("|", 1)]
            else:
                url = line
                name = urllib.parse.urlparse(url).netloc.replace("www.", "")
            feeds.append((name, url))
    return feeds


def load_trusted():
    domains = set()
    with open(TRUSTED_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip().lower()
            if line:
                domains.add(line.replace("www.", ""))
    return domains


def is_trusted(item, trusted):
    """Сайты из feeds.txt проверены вручную. Статьи из Google News
    пропускаем, только если издание есть в trusted_sources.txt."""
    host = urllib.parse.urlparse(item["link"]).netloc.lower()
    if host != "news.google.com":
        return True
    src = urllib.parse.urlparse(item.get("source_url", "")).netloc.lower().replace("www.", "")
    return any(src == d or src.endswith("." + d) for d in trusted)


def collect_items():
    trusted = load_trusted()
    all_items = []
    for name, url in load_feeds():
        try:
            raw = parse_feed(http_get(url), name)
            items = [it for it in raw if is_trusted(it, trusted)]
            log(f"OK   {name}: {len(items)} из {len(raw)} статей от проверенных изданий")
            all_items.extend(items)
        except Exception as e:  # один сломанный сайт не должен ронять бота
            log(f"FAIL {name}: {e}")
    return all_items


# ---------- Память о том, что уже публиковали ----------

def norm_link(link):
    p = urllib.parse.urlparse(link)
    return (p.netloc.replace("www.", "") + p.path).rstrip("/").lower()


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"posted": []}


def save_state(state):
    state["posted"] = state["posted"][-STATE_LIMIT:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
        f.write("\n")


def pick_candidates(items, state):
    seen = (set(state.get("posted", [])) | set(state.get("skipped", []))
            | {norm_link(q["link"]) for q in state.get("queue", [])})
    seen_titles = set()
    now = datetime.now(timezone.utc)
    fresh = []
    for it in items:
        key = norm_link(it["link"])
        tkey = it["title"].lower()
        if key in seen or tkey in seen_titles:
            continue
        if it["date"] and now - it["date"] > timedelta(days=MAX_AGE_DAYS):
            continue
        seen_titles.add(tkey)
        fresh.append(it)
    far_past = datetime(1970, 1, 1, tzinfo=timezone.utc)
    fresh.sort(key=lambda x: x["date"] or far_past, reverse=True)
    # Берём понемногу из каждой ленты по кругу, чтобы новости
    # были из разных стран, а не только из одной большой ленты.
    by_feed = {}
    for it in fresh:
        by_feed.setdefault(it["feed"], []).append(it)
    result = []
    for rnd in range(PER_FEED):
        for feed_items in by_feed.values():
            if rnd < len(feed_items):
                result.append(feed_items[rnd])
    return result[:MAX_CANDIDATES]


# ---------- Gemini ----------

PROMPT = """Ты редактор Telegram-канала с хорошими новостями со всего мира.
Цель канала: чтобы люди читали и у них поднималось настроение. Негатива
в жизни и так хватает, поэтому здесь только светлые и тёплые истории.
Аудитория русскоязычная. Ниже список свежих статей на разных языках.

Темы канала чередуются, чтобы было интересно разным людям:
- космос: открытия о планетах и звёздах, космические миссии;
- наука и открытия: биология, физика, археология, удивительные факты
  о мире (НЕ космос);
- медицина и здоровье: новые лекарства и методы лечения, успехи врачей;
- животные: спасение, редкие виды, исследования поведения животных;
- природа и экология: восстановление лесов, рек, океанов, чистая энергия;
- технологии и изобретения: полезные изобретения и новые технологии;
- добрые истории про людей: помощь, добрые поступки, рекорды,
  достижения и победы обычных людей.

Нужно {n} постов строго по этим темам и в этом порядке:
{plan}
Для каждого поста выбери самую интересную и радостную новость на эту тему.
Если на какую-то тему подходящей новости нет, возьми близкую тему,
но не космос: космоса должно быть немного. Не ставь подряд два поста
на одну тему.
Научные новости бери в первую очередь из научных изданий
(ScienceDaily, Phys.org, NASA, ESA, New Atlas, Science News, N+1 и т.п.).

Строго НЕ подходят:
- хорошее на фоне беды: выжившие в катастрофах, войне, терактах,
  преступлениях, смерти, тяжёлые болезни, похороны, трагедии;
- политика, выборы, войны, санкции, экономика, курсы валют, бизнес;
- реклама, скидки, подборки товаров, гороскопы, рецепты, советы;
- светская хроника и новости про одну знаменитость;
- повторы одной и той же темы.
- жёлтая пресса и кликбейт: сенсации без доказательств, "чудо-лекарства",
  "учёные доказали" без названия исследования, слухи, "по словам
  пользователей соцсетей", розыгрыши, сатира, первоапрельские шутки;
- непроверенные истории из соцсетей без подтверждения издания.
Бери только реальные события, о которых сообщает само издание:
кто, что, где сделал, с конкретными именами, местами или организациями.
Если сомневаешься, правда ли это или поднимет ли новость настроение,
не бери её.

Важно разнообразие стран: старайся брать новости из разных стран
и частей света, а не только из США и Великобритании.
{recent}
Для каждой выбранной новости напиши пост на русском:
- topic: тема из списка выше, которой соответствует пост;
- country: страна, где это произошло, по-русски (например "Япония");
  если это весь мир или непонятно, напиши "Мир";
- title: короткий цепкий заголовок, до 90 символов, без кавычек и эмодзи;
- text: 2-4 предложения простым, живым и тёплым языком: что случилось
  и почему это хорошо; для науки объясни открытие так, чтобы понял
  человек без специального образования;
- emoji: одно подходящее эмодзи;
- important: true, если это по-настоящему важная новость (крупное научное
  открытие, прорыв в медицине, большое событие для страны или мира),
  и false, если это лёгкая, милая или небольшая история (животные,
  забавный случай, местная добрая история).
Пиши только то, что есть в статье, ничего не выдумывай.

Ответь строго JSON вида:
{{"posts": [{{"index": <номер статьи>, "topic": "...", "country": "...", "emoji": "...", "important": true, "title": "...", "text": "..."}}]}}

Статьи:
{articles}
"""


def gemini_request(model, key, prompt):
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{model}:generateContent")
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read())
    text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
    return json.loads(text)


def ask_gemini(candidates, n, recent_countries, topics=None):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        log("Ключа GEMINI_API_KEY нет, публикую без ИИ.")
        return None
    articles = "\n\n".join(
        f"[{i}] {c['title']}\nИсточник: {c['source']}\n{c['summary'][:400]}"
        for i, c in enumerate(candidates)
    )
    recent = ""
    if recent_countries:
        recent = ("В последних постах уже были: " + ", ".join(recent_countries[-6:])
                  + ". Если есть хорошие варианты, возьми другую страну.\n")
    topics = topics or ["наука и открытия"] * n
    plan = "\n".join(f"  пост {i + 1}: {t}" for i, t in enumerate(topics[:n]))
    prompt = PROMPT.format(n=n, articles=articles, recent=recent, plan=plan)
    models = [os.environ["GEMINI_MODEL"]] if os.environ.get("GEMINI_MODEL") else DEFAULT_MODELS
    for model in models:
        for attempt in range(2):
            try:
                result = gemini_request(model, key, prompt)
                posts = []
                for p in result.get("posts", []):
                    idx = int(p["index"])
                    if 0 <= idx < len(candidates) and p.get("title") and p.get("text"):
                        posts.append((candidates[idx], p))
                if posts:
                    log(f"Gemini ({model}) выбрал {len(posts)} новост(и).")
                    return posts[:n]
                log(f"Gemini ({model}) вернул пустой ответ.")
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:300]
                log(f"Gemini ({model}) ошибка {e.code}: {detail}")
                if e.code in (400, 401, 403, 404):
                    break  # эта модель или ключ не подходят, пробуем следующую
            except Exception as e:
                log(f"Gemini ({model}) сбой: {e}")
            time.sleep(5)
    log("Gemini не помог, публикую без ИИ.")
    return None


# ---------- Оформление поста ----------

def format_ai_post(item, p):
    emoji = (p.get("emoji") or "🌍").strip()[:4]
    country = (p.get("country") or "").strip()
    head = f"📍 {html.escape(country)}\n" if country else ""
    return (
        f"{head}{emoji} <b>{html.escape(p['title'].strip())}</b>\n\n"
        f"{html.escape(p['text'].strip())}\n\n"
        f'<a href="{html.escape(item.get("page") or item["link"], quote=True)}">Источник: {html.escape(item["source"])}</a>'
    )


def format_plain_post(item):
    return (
        f"🌍 <b>{html.escape(item['title'])}</b>\n\n"
        f'<a href="{html.escape(item.get("page") or item["link"], quote=True)}">Читать: {html.escape(item["source"])}</a>'
    )


# ---------- Картинки ----------

BAD_IMAGE = re.compile(r"newsletter|signup|leaderboard|banner|logo|icon|avatar|sprite|placeholder|default|blank|pixel|\.svg|\.gif", re.I)


def image_key(url):
    """Ключ для сравнения картинок: одна и та же картинка часто лежит
    в разных размерах (photo-1024x768.jpg, photo.ab12cd34.webp и photo.jpg)."""
    path = urllib.parse.urlparse(url).path.lower()
    folder, _, name = path.rpartition("/")
    # Папка с длинным номером (/403033/) обычно хранит одну картинку в разных размерах.
    if re.search(r"/\d{5,}$", folder):
        return folder
    name = re.sub(r"\.(jpe?g|png|webp|avif)$", "", name)
    name = re.sub(r"\.[0-9a-f]{6,}$", "", name)
    name = re.sub(r"[-_.](\d{2,4}x\d{2,4}|scaled|large|medium|small|thumb\w*|\d{3,4}w?)$", "", name)
    return name


def resolve_google_news(url):
    """Ссылка Google News ведёт на переходник. Узнаём настоящий адрес статьи,
    чтобы взять с неё картинку и дать в посте прямую ссылку."""
    if urllib.parse.urlparse(url).netloc != "news.google.com":
        return url
    art_id = urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1]
    try:
        page = http_get(f"https://news.google.com/rss/articles/{art_id}", timeout=20).decode("utf-8", "replace")
        sig = re.search(r'data-n-a-sg="([^"]+)"', page)
        ts = re.search(r'data-n-a-ts="([^"]+)"', page)
        if not (sig and ts):
            log("Google News: не нашёл подпись для расшифровки ссылки.")
            return url
        inner = ["garturlreq",
                 [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None,
                   None, None, 0, 1], "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
                 art_id, int(ts.group(1)), sig.group(1)]
        req_data = [[["Fbv4je", json.dumps(inner), None, "generic"]]]
        body = "f.req=" + urllib.parse.quote(json.dumps(req_data))
        req = urllib.request.Request(
            "https://news.google.com/_/DotsSplashUi/data/batchexecute",
            data=body.encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                     "User-Agent": USER_AGENT},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode("utf-8", "replace")
        parsed = json.loads(text.split("\n\n")[1])
        real = json.loads(parsed[0][2])[1]
        if real.startswith("http"):
            log(f"Google News: настоящая ссылка {real}")
            return real
    except Exception as e:
        log(f"Google News: не смог узнать настоящую ссылку: {e}")
    return url


def page_images(link):
    """Картинки со страницы статьи: og:image, twitter:image,
    а если их нет, то крупные картинки из самой статьи."""
    if urllib.parse.urlparse(link).netloc == "news.google.com":
        log("Картинку не ищу: ссылка Google News не расшифровалась.")
        return []
    try:
        raw = http_get(link, timeout=20)[:3_000_000].decode("utf-8", errors="replace")
    except Exception as e:
        log(f"Сайт не отдал страницу для картинки: {e}")
        return []
    found = []
    for m in re.finditer(r"<meta[^>]+>", raw, re.I):
        tag = m.group(0)
        if re.search(r'(property|name)=["\'](og:image(:secure_url)?|twitter:image(:src)?)["\']', tag, re.I):
            c = re.search(r'content=["\']([^"\']+)', tag, re.I)
            if c:
                found.append(urllib.parse.urljoin(link, html.unescape(c.group(1))))
    # Запасной путь: картинки из текста статьи (в том числе ленивая загрузка).
    body = raw
    art = re.search(r"<article.*?</article>", raw, re.S | re.I)
    if art:
        body = art.group(0)
    extra = []
    for tag in re.findall(r"<img[^>]+>", body, re.I):
        srcset = re.search(r'(?:data-)?srcset=["\']([^"\']+)', tag, re.I)
        if srcset:
            best, best_w = None, 0
            for part in srcset.group(1).split(","):
                bits = part.strip().split()
                if not bits:
                    continue
                w = int(re.sub(r"\D", "", bits[1]) or 0) if len(bits) > 1 and bits[1].endswith("w") else 1
                if w >= best_w:
                    best, best_w = bits[0], w
            if best:
                extra.append(best)
                continue
        src = re.search(r'(?:data-src|data-lazy-src|data-original|src)=["\']([^"\']+)', tag, re.I)
        if src and not src.group(1).startswith("data:"):
            extra.append(src.group(1))
    for u in extra[:6]:
        found.append(urllib.parse.urljoin(link, html.unescape(u)))
    if not found:
        log("На странице статьи не нашлось ни одной картинки.")
    return found


def size_variants(url):
    """Если в адресе явно задан маленький размер (?w=300, -300x200.jpg,
    __social_share), пробуем и вариант покрупнее."""
    out = []
    p = urllib.parse.urlparse(url)
    if p.query and re.search(r"(^|&)(w|width|h|height|resize|fit|size)=", p.query):
        out.append(p._replace(query="").geturl())
    big = re.sub(r"-\d{2,4}x\d{2,4}(\.(jpe?g|png|webp))$", r"\1", url)
    if big != url:
        out.append(big)
    if "__social_share/" in url:
        out.append(url.replace("__social_share/", "__fit_large/"))
    return out


def pick_images(item, limit=10):
    result, keys = [], set()
    for url in page_images(item.get("page") or item["link"]) + item.get("images", [])[:3]:
        url = url.strip()
        if url.startswith("//"):
            url = "https:" + url
        if not url.startswith("http") or BAD_IMAGE.search(url):
            continue
        key = image_key(url)
        if key in keys:
            continue
        keys.add(key)
        result.append(url)
        result += [v for v in size_variants(url) if v not in result]
        if len(result) >= limit:
            break
    return result[:limit]


# ---------- Telegram ----------

def tg_call(method, params, files=None):
    """Запрос к Telegram. files = {"имя": (имя_файла, байты)} отправляются как файлы."""
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    url = f"https://api.telegram.org/bot{token}/{method}"
    if files:
        boundary = "----goodnews" + os.urandom(8).hex()
        parts = []
        for k, v in params.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        for k, (fname, data) in files.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                         f"Content-Type: application/octet-stream\r\n\r\n".encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(url, data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(params).encode())
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        data = json.loads(e.read() or b"{}")
    return data


def download_image(url, referer):
    """Скачиваем картинку сами: многие сайты не отдают её серверам Telegram,
    поэтому отправляем Telegram уже готовый файл."""
    try:
        data = http_get(url, timeout=30, referer=referer)
    except Exception as e:
        log(f"Не скачал картинку {url}: {e}")
        return None
    if len(data) < 5000 or len(data) > 9_500_000:
        log(f"Картинка не подходит по размеру ({len(data)} байт): {url}")
        return None
    head = data[:16]
    if head.startswith(b"\xff\xd8"):
        ext = "jpg"
    elif head.startswith(b"\x89PNG"):
        ext = "png"
    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        ext = "webp"
    else:
        log(f"Это не картинка jpg/png/webp: {url}")
        return None
    return (f"image.{ext}", data)


def fit_caption(text, limit=1000):
    """Подпись к фото в Telegram не длиннее 1024 символов (без HTML-тегов)."""
    plain_len = len(html.unescape(re.sub(r"<[^>]+>", "", text)))
    if plain_len <= limit:
        return text
    head, _, tail = text.rpartition("\n\n")   # tail = ссылка на источник
    body = head
    while len(html.unescape(re.sub(r"<[^>]+>", "", body + "\n\n" + tail))) > limit - 1 and " " in body:
        body = body.rsplit(" ", 1)[0]
    return body.rstrip(" ,.;:") + "…\n\n" + tail


TARGET_WIDTH = 1280   # под ширину ленты Telegram
MIN_GOOD_WIDTH = 600


def image_size(data):
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:
        return (0, 0)


def trim_borders(im):
    """Срезает однотонные поля вокруг картинки (чёрные, белые и т.п.),
    которые сайты часто добавляют в картинки для соцсетей."""
    from PIL import Image, ImageChops
    small = im.copy()
    small.thumbnail((400, 400))
    sw, sh = small.size
    px = small.load()
    corners = [px[0, 0], px[sw - 1, 0], px[0, sh - 1], px[sw - 1, sh - 1]]
    box = None
    for c in corners:
        bg = Image.new("RGB", small.size, c)
        r, g, b_ = ImageChops.difference(small, bg).split()
        diff = ImageChops.lighter(ImageChops.lighter(r, g), b_).point(lambda v: 255 if v > 12 else 0)
        b = diff.getbbox()
        if b and (box is None or (b[2] - b[0]) * (b[3] - b[1]) < (box[2] - box[0]) * (box[3] - box[1])):
            box = b
    if not box:
        return im
    bw, bh = box[2] - box[0], box[3] - box[1]
    # Режем, только если поля заметные, а содержимое осталось крупным.
    if bw * bh > 0.92 * sw * sh or bw < 0.35 * sw or bh < 0.35 * sh:
        return im
    k = im.width / sw
    pad = 2  # чуть заходим внутрь, чтобы не осталось тонкой линии рамки
    cut = (int((box[0] + pad) * k), int((box[1] + pad) * k),
           int((box[2] - pad) * k), int((box[3] - pad) * k))
    log(f"Срезал поля: было {im.size}, стало {(cut[2] - cut[0], cut[3] - cut[1])}")
    return im.crop(cut)


def fit_for_telegram(data):
    """Подгоняет картинку под ширину ленты Telegram: срезает однотонные поля,
    обрезает по центру до горизонтального формата (от 4:3 до 2:1)
    и делает шириной 1280 px. Ничего не растягивает по одной оси."""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        im = Image.open(io.BytesIO(data)).convert("RGB")
        im = trim_borders(im)
        w, h = im.size
        if w / h < 4 / 3:  # квадратная или вертикальная: обрезаем до 4:3
            nh = round(w * 3 / 4)
            top = int((h - nh) * 0.4)  # чуть выше центра: там обычно главное
            im = im.crop((0, top, w, top + nh))
        elif w / h > 2:  # слишком длинная полоса: обрезаем до 2:1
            nw = h * 2
            left = (w - nw) // 2
            im = im.crop((left, 0, left + nw, h))
        w, h = im.size
        if w != TARGET_WIDTH and (w < TARGET_WIDTH or w > 2560):
            im = im.resize((TARGET_WIDTH, round(h * TARGET_WIDTH / w)), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=90)
        return ("image.jpg", out.getvalue())
    except Exception as e:
        log(f"Не смог обработать картинку: {e}")
        return None


def get_files(images, link):
    """Скачивает варианты картинок, для каждой выбирает самый крупный размер,
    берёт до 2 разных картинок и подгоняет их под ширину ленты.
    Вторая картинка нужна только крупная: мелкие обычно от соседних статей."""
    groups = {}   # ключ картинки -> (ширина, файл)
    order = []
    for u in images or []:
        f = download_image(u, link)
        if not f:
            continue
        w, h = image_size(f[1])
        key = image_key(u)
        # варианты размера одной картинки считаем одной картинкой
        for k in list(groups):
            if k == key or any(image_key(v) == k for v in size_variants(u)):
                key = k
                break
        if key not in groups:
            order.append(key)
        if key not in groups or w > groups[key][0]:
            groups[key] = (w, f)
        if len(order) >= 3 and all(groups[k][0] >= TARGET_WIDTH for k in order):
            break
    if not order:
        if images:
            log("Ни одна картинка не скачалась, пост уйдёт текстом.")
        else:
            log("Картинок не нашлось, пост уйдёт текстом.")
        return []
    main = order[0]
    if groups[main][0] < MIN_GOOD_WIDTH:
        bigger = [k for k in order if groups[k][0] >= MIN_GOOD_WIDTH * 1.3]
        if bigger:
            main = bigger[0]
    chosen = [main]
    for k in order:
        if k != main and groups[k][0] >= MIN_GOOD_WIDTH and len(groups[k][1][1]) >= 60_000:
            chosen.append(k)
            break
    files = []
    for k in chosen:
        w, f = groups[k]
        log(f"Картинка {w} px шириной")
        files.append(fit_for_telegram(f[1]) or f)
    return files


def send_telegram(text, files):
    chat_id = os.environ["TELEGRAM_CHANNEL_ID"].strip()
    base = {"chat_id": chat_id, "disable_notification": "true"}  # без звука
    caption = fit_caption(text)

    if len(files) >= 2:
        media = [{"type": "photo", "media": "attach://p0", "caption": caption, "parse_mode": "HTML"},
                 {"type": "photo", "media": "attach://p1"}]
        data = tg_call("sendMediaGroup", {**base, "media": json.dumps(media)},
                       {"p0": files[0], "p1": files[1]})
        if data.get("ok"):
            log("Отправил альбом из 2 фото.")
            return
        log(f"Альбом не прошёл ({data.get('description')}), пробую одно фото.")
    for f in files:
        data = tg_call("sendPhoto", {**base, "caption": caption, "parse_mode": "HTML"}, {"photo": f})
        if data.get("ok"):
            log("Отправил с фото.")
            return
        log(f"Фото не прошло ({data.get('description')}).")
    # Без картинки: просто текст, без превью ссылки на иностранном языке.
    data = tg_call("sendMessage", {**base, "text": text, "parse_mode": "HTML",
                                   "link_preview_options": json.dumps({"is_disabled": True})})
    if not data.get("ok"):
        raise RuntimeError(f"Telegram не принял сообщение: {data.get('description')}")
    log("Отправил текстом.")


# ---------- Главное ----------

def publish(state, post, dry_run):
    """Публикует пост. Лёгкая новость без картинки пропускается:
    без фото она неинтересна. Важная новость может выйти и текстом."""
    link, text, images = post["link"], post["text"], post.get("images") or []
    log("-" * 40 + "\n" + text)
    log(f"Тема: {post.get('topic') or '?'}, важная: {'да' if post.get('important') else 'нет'}")
    log("Картинки: " + (", ".join(images) if images else "нет"))
    files = get_files(images, post.get("page") or link)
    for f in files:
        log(f"Картинка готова: {image_size(f[1])}, {len(f[1]) // 1024} КБ")
    if not files and not post.get("important"):
        log("Пропускаю: новость лёгкая, а хорошей картинки к ней нет.")
        if not dry_run:
            state["skipped"] = (state.get("skipped", []) + [norm_link(link)])[-STATE_LIMIT:]
        return False
    if dry_run:
        log("(пробный запуск: пост ушёл бы в канал)")
        return False
    post_at = int(os.environ.get("POST_AT", "0") or 0)
    if post_at and post_at > time.time():
        wait = post_at - time.time()
        log(f"Пост готов, отправлю ровно в срок (через {int(wait)} с).")
        time.sleep(wait)
    send_telegram(text, files)
    state["slot"] = state.get("slot", 0) + 1
    state["last_post"] = time.time()
    state.setdefault("posted", []).append(norm_link(link))
    if post.get("country"):
        state["countries"] = (state.get("countries", []) + [post["country"]])[-20:]
    return True


def take_from_queue(state, want_topic=None):
    """Готовые посты, которые Gemini написал заранее в прошлый раз.
    Так один запрос к Gemini даёт сразу несколько постов, и бесплатного
    лимита хватает даже при публикации каждые полчаса.
    Сначала берём пост той темы, чья сейчас очередь."""
    now = time.time()
    used = set(state.get("posted", [])) | set(state.get("skipped", []))
    queue = [q for q in state.get("queue", [])
             if now - q.get("made", 0) < QUEUE_MAX_AGE and norm_link(q["link"]) not in used]
    state["queue"] = queue
    if not queue:
        return None
    for i, q in enumerate(queue):
        if want_topic and q.get("topic") == want_topic:
            return queue.pop(i)
    return queue.pop(0)


def make_posts(state, count):
    """Ищет свежие новости и пишет count постов (через Gemini или без него)."""
    candidates = pick_candidates(collect_items(), state)
    log(f"Новых кандидатов: {len(candidates)}")
    if not candidates:
        log("Свежих новостей пока нет, попробую в следующий раз.")
        return []
    slot = state.get("slot", 0)
    topics = [TOPIC_CYCLE[(slot + i) % len(TOPIC_CYCLE)] for i in range(count)]
    log("Темы следующих постов: " + ", ".join(topics))
    posts = []
    chosen = ask_gemini(candidates, count, state.get("countries", []), topics)
    if chosen:
        for item, p in chosen:
            item["page"] = resolve_google_news(item["link"])
            posts.append({"link": item["link"], "page": item["page"],
                          "text": format_ai_post(item, p), "country": p.get("country", ""),
                          "topic": p.get("topic", ""), "important": bool(p.get("important")),
                          "images": pick_images(item), "made": time.time()})
    else:
        # Без ИИ берём только с сайтов хороших новостей: там всё уже
        # отобрано людьми, а Google News без фильтра может дать что угодно.
        curated = [c for c in candidates
                   if urllib.parse.urlparse(c["link"]).netloc != "news.google.com"]
        if not curated:
            log("Без ИИ нечего публиковать: нет свежих статей с сайтов хороших новостей.")
        for c in curated[:count]:
            posts.append({"link": c["link"], "text": format_plain_post(c), "country": "",
                          "topic": "", "important": False, "images": pick_images(c),
                          "made": time.time()})
    return posts


def test_image(url):
    """Проверка картинки для одной статьи: python bot.py --test-image URL"""
    item = {"link": url, "images": []}
    item["page"] = resolve_google_news(url)
    urls = pick_images(item)
    global fit_for_telegram
    real_fit = fit_for_telegram

    def fit_and_show(data):
        log(f"Исходник: {image_size(data)}, {len(data) // 1024} КБ")
        show_preview(data, "RAW")
        return real_fit(data)
    fit_for_telegram = fit_and_show
    log("Кандидаты: " + ("\n  ".join([""] + urls) if urls else "нет"))
    for f in get_files(urls, item["page"]):
        log(f"Картинка готова: {image_size(f[1])}, {len(f[1]) // 1024} КБ")
        show_preview(f[1], "OUT")


def show_preview(data, tag):
    """Для проверки: маленькая копия картинки в логе (base64)."""
    try:
        import base64
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        im.thumbnail((640, 640))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=70)
        log(f"PREVIEW-{tag} " + base64.b64encode(buf.getvalue()).decode() + " PREVIEW-END")
    except Exception as e:
        log(f"Без превью: {e}")


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--test-image":
        return test_image(sys.argv[2])
    dry_run = os.environ.get("DRY_RUN", "").strip() in ("1", "true", "yes")
    n = max(1, int(os.environ.get("POSTS_PER_RUN", "1") or 1))

    if not dry_run:
        missing = [k for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL_ID") if not os.environ.get(k, "").strip()]
        if missing:
            log("Не хватает секретов: " + ", ".join(missing))
            log("Добавь их в Settings → Secrets and variables → Actions.")
            sys.exit(1)

    state = load_state()
    gap = int(os.environ.get("MIN_GAP_MINUTES", "0") or 0)
    if gap and time.time() - state.get("last_post", 0) < gap * 60:
        log(f"Последний пост был меньше {gap} минут назад, жду следующего раза.")
        return
    sent = 0
    rounds = 0
    max_rounds = 1 if dry_run else 2  # не больше двух запросов к Gemini за запуск
    while sent < n:
        want = TOPIC_CYCLE[state.get("slot", 0) % len(TOPIC_CYCLE)]
        q = take_from_queue(state, want)
        if q:
            log("Беру пост из запаса.")
            if publish(state, q, dry_run):
                sent += 1
                time.sleep(3)
            continue
        if rounds >= max_rounds:
            if sent < n and not dry_run:
                log("Подходящей новости с картинкой не нашлось, в этот раз ничего не публикую.")
            break
        rounds += 1
        fresh = make_posts(state, n - sent + AHEAD)
        if not fresh:
            break
        state["queue"] = state.get("queue", []) + fresh

    if not dry_run:
        save_state(state)
    log(f"Готово. Опубликовано: {sent}" + (" (пробный запуск)" if dry_run else ""))


if __name__ == "__main__":
    main()
