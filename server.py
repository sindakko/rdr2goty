# Маленький сервер: отдаёт сайт и берёт библиотеку игр из Steam.
# На хостинге ключ задаётся переменной окружения STEAM_KEY.
# Для проверки у себя: python3 server.py и открыть http://localhost:8000
import gzip, html, json, os, re, threading, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FOLDER = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", 8000))
SITE = os.environ.get("RENDER_EXTERNAL_URL", f"http://localhost:{PORT}")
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


def game_details(appid):
    """Описание, цена, трейлеры и отзывы из магазина Steam."""
    saved = details_cache.get(appid)
    if saved and time.time() - saved[0] < 3600:   # цена не старше часа
        return saved[1]
    # описание и отзывы запрашиваем отдельно: если одно не пришло, покажем другое
    problems = []
    # если игры нет в российском магазине, берём страницу из другой страны
    data, country = None, ""
    try:
        for country in ("ru", "kz", "us"):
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
        details_cache[appid] = (time.time(), result)
    return result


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
                code, body = 200, game_details(appid)
            except ValueError as error:
                code, body = 400, {"error": str(error)}
            except Exception as error:
                print("Ошибка:", type(error).__name__)
                code, body = 502, {"error": "Steam не отвечает. Попробуй чуть позже."}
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
