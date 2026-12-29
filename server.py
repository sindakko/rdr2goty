# Маленький сервер: отдаёт сайт и берёт библиотеку игр из Steam.
# На хостинге ключ задаётся переменной окружения STEAM_KEY.
# Для проверки у себя: python3 server.py и открыть http://localhost:8000
import html, json, os, re, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FOLDER = os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = os.path.join(FOLDER, "cache.json")   # жанры уже проверенных игр
MAX_GAMES = 60   # сколько самых наигранных и новых игр разбирать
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


def load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def game_info(appid, cache):
    """Жанры и категории из магазина Steam, метки игроков из SteamSpy."""
    info = cache.get(str(appid))
    if info is None or "image" not in info:
        try:
            answer = get_json("https://store.steampowered.com/api/appdetails",
                              {"appids": appid, "l": "english"})[str(appid)]
        except Exception:
            return None   # Steam не ответил: попробуем в следующий раз
        data = answer.get("data", {})
        ids = [c["id"] for c in data.get("categories", [])]
        info = cache[str(appid)] = {
            "type": data.get("type", ""),
            "image": data.get("header_image", ""),   # обложка
            "genres": [g["description"] for g in data.get("genres", [])],
            "multi": any(i in (1, 9, 38) for i in ids),
            "single": 2 in ids,
        }
        time.sleep(0.3)   # не заваливаем Steam запросами
    if info["type"] == "game" and "tags" not in info:
        try:
            tags = get_json("https://steamspy.com/api.php",
                            {"request": "appdetails", "appid": appid}).get("tags")
            info["tags"] = tags if isinstance(tags, dict) else {}
            time.sleep(1)   # SteamSpy разрешает один запрос в секунду
        except Exception as error:
            print("SteamSpy не ответил:", type(error).__name__)
    return info


def load_library(profile):
    key = read_key()
    if not key:
        raise ValueError("На сайте не задан ключ Steam (STEAM_KEY).")
    owned = get_json("https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/",
                     {"key": key, "steamid": find_steam_id(profile, key),
                      "include_appinfo": 1, "include_played_free_games": 1,
                      "format": "json"})["response"].get("games", [])
    if not owned:
        raise ValueError("Steam не показал игры. Открой в настройках приватности «Доступ к игровой информации».")

    by_time = sorted(owned, key=lambda g: g.get("playtime_forever", 0), reverse=True)
    unplayed = [g for g in by_time if not g.get("playtime_forever")]
    chosen = by_time[:MAX_GAMES - 20] + unplayed[:20] + by_time[MAX_GAMES - 20:]

    cache, result, seen = load_cache(), [], set()
    for game in chosen:
        if game["appid"] in seen or NOT_GAMES.search(game["name"]):
            continue
        info = game_info(game["appid"], cache)
        seen.add(game["appid"])
        if info and info["type"] == "game" and info["genres"]:
            result.append({"name": game["name"], "appid": game["appid"], "minutes": game.get("playtime_forever", 0), **info})
        if len(result) >= MAX_GAMES:
            break
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    return result


details_cache = {}   # номер игры -> (когда узнали, подробности)


def game_details(appid):
    """Описание, цена, трейлеры и отзывы из магазина Steam."""
    saved = details_cache.get(appid)
    if saved and time.time() - saved[0] < 3600:   # цена не старше часа
        return saved[1]
    data = get_json("https://store.steampowered.com/api/appdetails",
                    {"appids": appid, "l": "russian", "cc": "ru"})[appid].get("data")
    if not data:
        raise ValueError("Steam не отдал страницу этой игры.")
    reviews = get_json(f"https://store.steampowered.com/appreviews/{appid}",
                       {"json": 1, "language": "russian", "filter": "all",
                        "purchase_type": "all", "num_per_page": 6})
    price = data.get("price_overview")
    summary = reviews.get("query_summary", {})
    result = {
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
    details_cache[appid] = (time.time(), result)
    return result


class Handler(BaseHTTPRequestHandler):
    def send(self, code, content, kind):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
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
        if url.path == "/api/library":
            profile = urllib.parse.parse_qs(url.query).get("profile", [""])[0]
            try:
                code, body = 200, {"games": load_library(profile)}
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
