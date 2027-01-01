# Маленький сервер: отдаёт сайт и берёт библиотеку игр из Steam.
# На хостинге ключ задаётся переменной окружения STEAM_KEY.
# Для проверки у себя: python3 server.py и открыть http://localhost:8000
import gzip, html, json, os, random, re, threading, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FOLDER = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", 8000))
# свой домен задаётся переменной SITE_URL на Render, например https://example.ru
SITE = (os.environ.get("SITE_URL") or os.environ.get("RENDER_EXTERNAL_URL", f"http://localhost:{PORT}")).rstrip("/")
OPENID = "https://steamcommunity.com/openid/login"   # вход через Steam
# тестовые и пробные версии, которые Steam тоже кладёт в библиотеку
NOT_GAMES = re.compile(r"test server|public test|sneak peek|playtest|dedicated server|soundtrack|\bdemo\b|\bbeta\b", re.I)


def login_address():
    any_user = "http://specs.openid.net/auth/2.0/identifier_select"
    return OPENID + "?" + urllib.parse.urlencode({
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.mode": "checkid_setup",
        "openid.return_to": SITE + "/auth",
        "openid.realm": SITE,
        "openid.identity": any_user,
        "openid.claimed_id": any_user,
    })


def check_login(query):
    """Переспрашивает у Steam, настоящий ли вход. Возвращает номер игрока."""
    params = dict(urllib.parse.parse_qsl(query))
    params["openid.mode"] = "check_authentication"
    with urllib.request.urlopen(OPENID, urllib.parse.urlencode(params).encode(), timeout=15) as answer:
        valid = "is_valid:true" in answer.read().decode()
    found = re.fullmatch(r"https://steamcommunity\.com/openid/id/(\d{17})",
                         params.get("openid.claimed_id", ""))
    return found.group(1) if valid and found else ""


def read_key():
    if os.environ.get("STEAM_KEY"):
        return os.environ["STEAM_KEY"].strip()
    try:
        with open(os.path.join(FOLDER, "key.txt"), encoding="utf-8-sig") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def get_json(url, params):
    address = url + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(address, timeout=15) as answer:
        return json.load(answer)


def find_steam_id(text, key):
    """Принимает ссылку на профиль, имя из ссылки или 17 цифр."""
    name = text.strip().rstrip("/").split("/")[-1]
    if re.fullmatch(r"\d{17}", name):
        return name
    answer = get_json("https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/",
                      {"key": key, "vanityurl": name})["response"]
    if answer.get("success") != 1:
        raise ValueError("Профиль не найден. Проверь ссылку.")
    return answer["steamid"]


info_cache = {}              # номер игры -> метки, жанры, обложка
spy_lock = threading.Lock()  # SteamSpy разрешает один запрос в секунду


def game_info(appid):
    """Метки игроков из SteamSpy, а если их нет, жанры из магазина Steam."""
    if appid in info_cache:
        return info_cache[appid]
    info = {"tags": {}, "genres": [],
            "image": f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg"}
    try:
        with spy_lock:
            data = get_json("https://steamspy.com/api.php",
                            {"request": "appdetails", "appid": appid})
            time.sleep(1)
        if isinstance(data.get("tags"), dict):
            info["tags"] = data["tags"]
        info["genres"] = [g.strip() for g in (data.get("genre") or "").split(",") if g.strip()]
    except Exception as error:
        print("SteamSpy не ответил:", type(error).__name__)
    if not info["tags"]:
        try:
            data = get_json("https://store.steampowered.com/api/appdetails",
                            {"appids": appid, "l": "english"})[str(appid)].get("data", {})
        except Exception:
            return None   # попробуем в следующий раз
        info["genres"] = [g["description"] for g in data.get("genres", [])] or info["genres"]
        info["image"] = data.get("header_image") or info["image"]
    info_cache[appid] = info
    return info


def player_card(steam_id, key):
    """Имя и аватар игрока. None, если Steam их не отдал."""
    try:
        data = get_json("https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/",
                        {"key": key, "steamids": steam_id})["response"]["players"][0]
        return {"name": data.get("personaname", ""), "avatar": data.get("avatarmedium", "")}
    except Exception:
        return None


def load_library(profile):
    """Номер игрока, его имя с аватаром и все игры: сначала самые наигранные."""
    key = read_key()
    if not key:
        raise ValueError("На сайте не задан ключ Steam (STEAM_KEY).")
    steam_id = find_steam_id(profile, key)
    owned = get_json("https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/",
                     {"key": key, "steamid": steam_id,
                      "include_appinfo": 1, "include_played_free_games": 1,
                      "format": "json"})["response"].get("games", [])
    if not owned:
        raise ValueError("Steam не показал игры. Открой в настройках приватности «Доступ к игровой информации».")
    owned.sort(key=lambda g: g.get("playtime_forever", 0), reverse=True)
    # last — когда играл в последний раз; Steam сообщает это не всегда (тогда 0)
    games = [{"appid": g["appid"], "name": g["name"],
              "minutes": g.get("playtime_forever", 0),
              "recent": g.get("playtime_2weeks", 0),   # за последние две недели
              "last": g.get("rtime_last_played", 0)}
             for g in owned if not NOT_GAMES.search(g["name"])]
    return steam_id, player_card(steam_id, key), games


rating_cache = {}   # номер игры -> (когда узнали, отзывы)


def game_rating(appid):
    """Сколько отзывов в Steam всего и сколько из них положительных (на всех языках)."""
    saved = rating_cache.get(appid)
    if saved and time.time() - saved[0] < 3600:
        return saved[1]
    try:
        summary = get_json(f"https://store.steampowered.com/appreviews/{appid}",
                           {"json": 1, "language": "all", "purchase_type": "steam",
                            "num_per_page": 0})["query_summary"]
        result = {"positive": summary["total_positive"], "total": summary["total_reviews"]}
    except Exception as error:
        print("Рейтинг не загрузился:", type(error).__name__)
        return None
    rating_cache[appid] = (time.time(), result)
    return result


def achievements(steam_id, appid):
    """Сколько достижений получено. None, если Steam этого не показывает."""
    try:
        data = get_json("https://api.steampowered.com/ISteamUserStats/GetPlayerAchievements/v1/",
                        {"key": read_key(), "steamid": steam_id, "appid": appid})
        done = [a.get("achieved", 0) for a in data["playerstats"]["achievements"]]
    except Exception:
        return None
    return {"done": sum(done), "total": len(done)} if done else None


details_cache = {}   # номер игры -> (когда узнали, подробности)


def reason(error):
    print("Ошибка Steam:", error)
    code = getattr(error, "code", None)
    if code == 429:
        return "слишком много запросов, попробуй через 5 минут"
    return f"ошибка {code}" if code else "Steam не ответил"


def game_details(appid, region="ru"):
    """Описание, цена, трейлеры и отзывы из магазина Steam."""
    saved = details_cache.get((appid, region))
    if saved and time.time() - saved[0] < 3600:   # цена не старше часа
        return saved[1]
    # описание и отзывы запрашиваем отдельно: если одно не пришло, покажем другое
    problems = []
    # если игры нет в российском магазине, берём страницу из другой страны
    data, country = None, ""
    try:
        for country in dict.fromkeys((region, "ru", "kz", "us")):
            data = get_json("https://store.steampowered.com/api/appdetails",
                            {"appids": appid, "l": "russian", "cc": country})[appid].get("data")
            if data:
                break
        if not data:
            problems.append("У этой игры больше нет страницы в магазине Steam.")
    except Exception as error:
        problems.append(f"Описание не загрузилось: {reason(error)}.")
    try:
        reviews = get_json(f"https://store.steampowered.com/appreviews/{appid}",
                           {"json": 1, "language": "russian", "filter": "all",
                            "purchase_type": "all", "num_per_page": 6})
    except Exception as error:
        reviews = {}
        problems.append(f"Отзывы не загрузились: {reason(error)}.")
    data = data or {}
    price = data.get("price_overview")
    summary = reviews.get("query_summary", {})
    result = {
        "problems": problems,
        "found": bool(data),
        "name": data.get("name", ""),
        "image": data.get("header_image", ""),
        "released": (data.get("release_date") or {}).get("date", ""),
        "genres": [g["description"] for g in data.get("genres", [])],
        "country": country,
        "description": html.unescape(data.get("short_description", "")),
        "free": data.get("is_free", False),
        "price": price and {"now": price.get("final_formatted", ""),
                            "full": price.get("initial_formatted", ""),
                            "discount": price.get("discount_percent", 0)},
        "videos": [{"name": m.get("name", ""), "image": m.get("thumbnail", ""),
                    "url": m.get("hls_h264", "")}
                   for m in data.get("movies", [])[:4] if m.get("hls_h264")],
        "screenshots": [p["path_thumbnail"] for p in data.get("screenshots", [])[:4]],
        "positive": summary.get("total_positive", 0),
        "total": summary.get("total_reviews", 0),
        "reviews": [{"text": r.get("review", "")[:600], "up": r.get("voted_up", False),
                     "hours": round(r.get("author", {}).get("playtime_forever", 0) / 60)}
                    for r in reviews.get("reviews", [])],
    }
    if not problems:   # неполный ответ не запоминаем
        details_cache[(appid, region)] = (time.time(), result)
    return result


# ---------- Discover: каталог магазина Steam ----------
# Берётся обычный поиск магазина (тот же, что на store.steampowered.com/search).
# Это не документированный интерфейс: если Steam поменяет разметку, разбор придётся поправить.
REGIONS = ("ru", "kz", "us", "de")
SORTS = {"popular": {"filter": "topsellers"}, "popularnew": {"filter": "popularnew"},
         "rating": {"sort_by": "Reviews_DESC"}, "new": {"sort_by": "Released_DESC"},
         "price": {"sort_by": "Price_ASC"}, "any": {}}
ADULT = {"sexual content", "hentai", "nudity", "nsfw"}   # сайтом пользуются и дети
store_lock = threading.Lock()   # по одному запросу, чтобы магазин не заблокировал
store_last = 0.0
page_cache = {}                 # параметры -> (когда взяли, всего, игры)
tag_cache = [0, []]             # когда взяли, список меток


def all_tags():
    """Метки магазина с номерами: английское и русское названия."""
    if tag_cache[1] and time.time() - tag_cache[0] < 86400:
        return tag_cache[1]
    english = get_json("https://store.steampowered.com/tagdata/populartags/english", {})
    try:
        russian = {t["tagid"]: t["name"] for t in
                   get_json("https://store.steampowered.com/tagdata/populartags/russian", {})}
    except Exception:
        russian = {}
    tag_cache[:] = [time.time(), [{"id": t["tagid"], "en": t["name"],
                                   "ru": russian.get(t["tagid"], t["name"])} for t in english]]
    return tag_cache[1]


def text_of(row, name):
    found = re.search(r'class="[^"]*(?<![\w-])' + name + r'(?![\w-])[^"]*"[^>]*>(.*?)<', row, re.S)
    return html.unescape(found.group(1)).strip() if found else ""


def release_date(text):
    for pattern in ("%d %b, %Y", "%b %d, %Y", "%b %Y"):
        try:
            return time.strftime("%Y-%m-%d", time.strptime(text, pattern))
        except ValueError:
            pass
    return ""


def parse_rows(markup):
    """Разбирает строки поиска. Чего в строке нет, то остаётся пустым, а не придумывается."""
    games = []
    for row in re.findall(r'<a\b[^>]*search_result_row[^>]*>.*?</a>', markup, re.S):
        appid = re.search(r'data-ds-appid="(\d+)"', row)
        name = text_of(row, "title")
        if not appid or not name:
            continue
        tags = re.search(r'data-ds-tagids="\[([\d,]*)\]"', row)
        image = re.search(r'<img[^>]*\bsrc="(https://[^"]+)"', row)
        tip = re.search(r'data-tooltip-html="([^"]*)"', row)
        review = re.search(r"(\d+)% of the ([\d,]+) user reviews", html.unescape(tip.group(1))) if tip else None
        value = re.search(r'data-price-final="(\d+)"', row)
        discount = re.search(r'data-discount="(\d+)"', row)
        price = text_of(row, "discount_final_price")
        free = price.lower().startswith("free")
        released = text_of(row, "search_released")
        games.append({
            "appid": int(appid.group(1)), "name": name,
            "image": html.unescape(image.group(1)) if image else "",
            "tags": [int(t) for t in tags.group(1).split(",") if t] if tags else [],
            "released": release_date(released),
            "percent": int(review.group(1)) if review else None,
            "reviews": int(review.group(2).replace(",", "")) if review else 0,
            "free": free,
            "price": "" if free else price,
            "full": text_of(row, "discount_original_price"),
            "discount": int(discount.group(1)) if discount else 0,
            "value": 0 if free else int(value.group(1)) if value and price else None,
        })
    return games


def store_page(params):
    """Одна страница поиска (50 игр). Помнится полчаса."""
    global store_last
    key = urllib.parse.urlencode(sorted(params.items()))
    saved = page_cache.get(key)
    if saved and time.time() - saved[0] < 1800:
        return saved[1], saved[2]
    with store_lock:
        wait = store_last + 0.4 - time.time()
        if wait > 0:
            time.sleep(wait)
        store_last = time.time()
        data = get_json("https://store.steampowered.com/search/results/", params)
    if data.get("success") != 1:
        raise ValueError("Steam не отдал каталог.")
    markup = data.get("results_html", "")
    games, total = parse_rows(markup), int(data.get("total_count") or 0)
    if "search_result_row" in markup and not games:
        raise ValueError("Steam изменил страницу поиска, каталог не разобрать.")
    if len(page_cache) >= 300:
        page_cache.pop(next(iter(page_cache)), None)
    page_cache[key] = (time.time(), total, games)
    return total, games


def catalog(query):
    """Игры каталога по фильтрам. Все фильтры действуют одновременно."""
    def text(name):
        return query.get(name, [""])[0]

    def number(name):
        return int(text(name)) if re.fullmatch(r"\d{1,9}", text(name)) else 0

    region = text("cc") if text("cc") in REGIONS else "ru"
    params = {"query": "", "infinite": 1, "count": 50, "category1": 998,   # только игры
              "cc": region, "l": "english", **SORTS.get(text("sort"), {})}
    if text("term").strip():
        params["term"] = text("term").strip()[:80]
    tags = [t for t in text("tags").split(",") if re.fullmatch(r"\d{1,7}", t)][:4]
    if tags:
        params["tags"] = ",".join(tags)
    price = text("price")
    if price == "free":
        params["maxprice"] = "free"
    elif number("price"):
        params["maxprice"] = number("price")
    try:
        adult = {t["id"] for t in all_tags() if t["en"].lower() in ADULT}
    except Exception:
        adult = set()
    adult |= {12095, 9130, 6650, 24904}   # те же метки, если список не загрузился
    min_percent, min_reviews = number("percent"), number("reviews")
    max_reviews, since = number("maxreviews"), number("since")

    def fits(game):
        if adult & set(game["tags"]):
            return False
        if min_percent and (game["percent"] is None or game["percent"] < min_percent):
            return False
        if game["reviews"] < min_reviews or (max_reviews and game["reviews"] > max_reviews):
            return False
        if since and game["released"][:4] < str(since):
            return False
        if price == "free":
            return game["free"]
        if number("price"):   # цена должна быть известна и не выше выбранной
            return game["value"] is not None and game["value"] <= number("price") * 100
        return True

    start, found, seen, total = number("start"), [], set(), 0
    if text("random"):        # случайная страница: сначала узнаём, сколько всего игр
        total, _ = store_page({**params, "start": 0})
        span = min(total, number("span") or total)
        start = random.randrange(0, max(1, span - 49))
    for _ in range(4):        # не больше четырёх страниц за один запрос
        total, games = store_page({**params, "start": start})
        for game in games:
            if game["appid"] not in seen and fits(game):
                seen.add(game["appid"])
                found.append(game)
        start += 50
        if len(found) >= 24 or start >= total or not games:
            break
    return {"games": found, "next": start if start < total else None, "total": total, "cc": region}


class Handler(BaseHTTPRequestHandler):
    def send(self, code, content, kind):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        # картинку браузер может запомнить на сутки, остальное всегда свежее
        self.send_header("Cache-Control", "max-age=86400" if kind == "image/png" else "no-cache")
        # сжимаем страницу и ответы, чтобы сайт открывался быстрее
        packed = "gzip" in self.headers.get("Accept-Encoding", "")
        if packed and kind != "image/png" and len(content) > 1000:
            content = gzip.compress(content, 6)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def redirect(self, address):
        self.send_response(302)
        self.send_header("Location", address)
        self.end_headers()

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/":
            with open(os.path.join(FOLDER, "index.html"), "rb") as f:
                return self.send(200, f.read(), "text/html")
        if url.path in ("/icon.png", "/favicon.ico", "/apple-touch-icon.png"):
            with open(os.path.join(FOLDER, "icon.png"), "rb") as f:
                return self.send(200, f.read(), "image/png")
        if url.path == "/login":
            return self.redirect(login_address())
        if url.path == "/auth":
            try:
                steam_id = check_login(url.query)
            except Exception:
                steam_id = ""
            return self.redirect("/?id=" + steam_id if steam_id else "/?error=login")
        if url.path == "/api/game":
            appid = urllib.parse.parse_qs(url.query).get("id", [""])[0]
            try:
                if not re.fullmatch(r"\d{1,9}", appid):
                    raise ValueError("Неверный номер игры.")
                region = urllib.parse.parse_qs(url.query).get("cc", ["ru"])[0]
                code, body = 200, game_details(appid, region if region in REGIONS else "ru")
            except ValueError as error:
                code, body = 400, {"error": str(error)}
            except Exception as error:
                print("Ошибка:", type(error).__name__)
                code, body = 502, {"error": "Steam не отвечает. Попробуй чуть позже."}
            return self.send(code, json.dumps(body).encode(), "application/json")
        if url.path in ("/api/catalog", "/api/tags"):
            try:
                body = (catalog(urllib.parse.parse_qs(url.query)) if url.path == "/api/catalog"
                        else {"tags": all_tags()})
                code = 200
            except Exception as error:
                print("Каталог:", type(error).__name__, error)
                code, body = 502, {"error": f"Каталог не загрузился: {reason(error)}."}
            return self.send(code, json.dumps(body).encode(), "application/json")
        if url.path == "/api/achievements":
            query = urllib.parse.parse_qs(url.query)
            steam_id, appid = query.get("steamid", [""])[0], query.get("id", [""])[0]
            found = None
            if re.fullmatch(r"\d{17}", steam_id) and re.fullmatch(r"\d{1,9}", appid):
                found = achievements(steam_id, appid)
            return self.send(200, json.dumps({"achievements": found}).encode(), "application/json")
        if url.path == "/api/rating":
            appid = urllib.parse.parse_qs(url.query).get("id", [""])[0]
            found = game_rating(appid) if re.fullmatch(r"\d{1,9}", appid) else None
            return self.send(200, json.dumps({"rating": found}).encode(), "application/json")
        if url.path == "/api/info":
            ids = urllib.parse.parse_qs(url.query).get("ids", [""])[0].split(",")[:5]
            found = {i: game_info(int(i)) for i in ids if re.fullmatch(r"\d{1,9}", i)}
            body = {"info": {i: info for i, info in found.items() if info}}
            return self.send(200, json.dumps(body).encode(), "application/json")
        if url.path == "/api/library":
            profile = urllib.parse.parse_qs(url.query).get("profile", [""])[0]
            try:
                steam_id, player, games = load_library(profile)
                code, body = 200, {"steamid": steam_id, "player": player, "games": games}
            except ValueError as error:
                code, body = 400, {"error": str(error)}
            except Exception as error:
                print("Ошибка:", type(error).__name__)
                code, body = 502, {"error": "Не получилось связаться со Steam. Проверь интернет и ключ."}
            return self.send(code, json.dumps(body).encode(), "application/json")
        self.send(404, b"Not found", "text/plain")   # key.txt наружу не отдаётся

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print("Сайт работает:", SITE)
    host = "0.0.0.0" if "PORT" in os.environ else "127.0.0.1"
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()
