import os
import re
import time

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

load_dotenv()

API_KEY = os.getenv("PORKBUN_API_KEY", "").strip()
SECRET_KEY = os.getenv("PORKBUN_SECRET_KEY", "").strip()
API_BASE = "https://api.porkbun.com/api/json/v3"

DEFAULT_TLDS = ["com", "net", "org", "bet", "vip", "biz"]

# Отмечены галочками при открытии страницы, остальные зоны включаются вручную.
PRECHECKED_TLDS = ["com", "net", "org"]

app = Flask(__name__)


def _auth_payload(extra=None):
    payload = {"apikey": API_KEY, "secretapikey": SECRET_KEY}
    if extra:
        payload.update(extra)
    return payload


def _clean_brand(raw):
    """Нормализуем бренд: обрезаем пробелы, убираем протокол/зону, оставляем только имя."""
    value = (raw or "").strip().lower()
    if not value:
        return ""
    value = re.sub(r"^https?://", "", value)
    value = value.split("/")[0]
    # если человек вписал полный домен типа "brand.com" — берём только имя
    value = value.split(".")[0]
    value = re.sub(r"[^a-z0-9-]", "", value)
    return value


RATE_LIMIT_WAIT = 11  # секунд ждать, если упёрлись в лимит Porkbun
MAX_RETRIES = 3

# ---------------------------------------------------------------------------
# RDAP — быстрая проверка доступности через официальные реестры доменов.
# ---------------------------------------------------------------------------
IANA_RDAP_BOOTSTRAP = "https://data.iana.org/rdap/dns.json"

# Запасная карта на случай, если bootstrap-файл IANA недоступен.
RDAP_FALLBACK = {
    "com": "https://rdap.verisign.com/com/v1/",
    "net": "https://rdap.verisign.com/net/v1/",
    "org": "https://rdap.publicinterestregistry.org/rdap/",
    "bet": "https://rdap.nic.bet/",
    "vip": "https://rdap.nic.vip/",
    "biz": "https://rdap.nic.biz/",
}

_rdap_map = None  # кэш: tld -> базовый RDAP URL


def _load_rdap_map():
    """Скачиваем bootstrap IANA один раз и строим карту зона -> RDAP-сервер."""
    global _rdap_map
    if _rdap_map is not None:
        return _rdap_map

    mapping = dict(RDAP_FALLBACK)
    try:
        resp = requests.get(IANA_RDAP_BOOTSTRAP, timeout=15)
        data = resp.json()
        for service in data.get("services", []):
            tlds, urls = service[0], service[1]
            if not urls:
                continue
            base = urls[0]
            if not base.endswith("/"):
                base += "/"
            for tld in tlds:
                mapping[tld.lower()] = base
    except Exception:
        pass  # остаёмся на fallback-карте

    _rdap_map = mapping
    return _rdap_map


def rdap_check(domain, tld):
    """Проверяем доступность домена через RDAP. Быстро и без лимитов Porkbun.

    404 от реестра => домен свободен, 200 => занят.
    """
    base = _load_rdap_map().get(tld)
    if not base:
        return {"domain": domain, "status": "unknown", "message": f"нет RDAP для .{tld}"}

    url = f"{base}domain/{domain}"
    headers = {"Accept": "application/rdap+json"}
    try:
        resp = requests.get(url, headers=headers, timeout=15, allow_redirects=True)
    except requests.RequestException as exc:
        return {"domain": domain, "status": "error", "message": f"RDAP: {exc}"}

    if resp.status_code == 404:
        return {"domain": domain, "status": "available"}
    if resp.status_code == 200:
        return {"domain": domain, "status": "taken"}
    if resp.status_code == 429:
        return {"domain": domain, "status": "error", "message": "RDAP rate-limit"}
    return {"domain": domain, "status": "error", "message": f"RDAP HTTP {resp.status_code}"}


def _is_rate_limited(message):
    m = (message or "").lower()
    return "within" in m and "seconds used" in m or "rate" in m


def check_domain(domain, retries=MAX_RETRIES):
    """Проверяем один домен через Porkbun. Возвращаем dict со статусом.

    При упоре в rate-limit ждём и повторяем до `retries` раз.
    """
    url = f"{API_BASE}/domain/checkDomain/{domain}"

    for attempt in range(retries + 1):
        try:
            resp = requests.post(url, json=_auth_payload(), timeout=30)
        except requests.RequestException as exc:
            return {"domain": domain, "status": "error", "message": f"Сеть: {exc}"}

        try:
            data = resp.json()
        except ValueError:
            return {"domain": domain, "status": "error", "message": f"HTTP {resp.status_code}"}

        if data.get("status") == "SUCCESS":
            info = data.get("response", {}) or {}
            available = str(info.get("avail", "")).lower() == "yes"
            return {
                "domain": domain,
                "status": "available" if available else "taken",
                "price": info.get("price"),
                "regular_price": info.get("regularPrice"),
                "premium": str(info.get("premium", "no")).lower() == "yes",
            }

        message = data.get("message", "Неизвестная ошибка API")
        if _is_rate_limited(message) and attempt < retries:
            time.sleep(RATE_LIMIT_WAIT)
            continue

        return {"domain": domain, "status": "error", "message": message}

    return {"domain": domain, "status": "error", "message": "Превышено число попыток"}


@app.route("/")
def index():
    return render_template(
        "index.html", default_tlds=DEFAULT_TLDS, prechecked_tlds=PRECHECKED_TLDS
    )


@app.route("/api/config")
def config():
    return jsonify(
        {
            "keys_configured": bool(API_KEY and SECRET_KEY),
            "tlds": DEFAULT_TLDS,
            "prechecked": PRECHECKED_TLDS,
        }
    )


def _parse_brand_tld(body):
    brand = _clean_brand(body.get("brand", ""))
    tld = str(body.get("tld", "")).strip().lower().lstrip(".")
    return brand, tld


@app.route("/api/check", methods=["POST"])
def api_check():
    """Быстрая проверка доступности через RDAP (без лимитов Porkbun)."""
    body = request.get_json(silent=True) or {}
    brand, tld = _parse_brand_tld(body)

    if not brand:
        return jsonify({"error": "Пустой бренд"}), 400
    if not tld:
        return jsonify({"error": "Не указана зона"}), 400

    domain = f"{brand}.{tld}"
    result = rdap_check(domain, tld)
    result["brand"] = brand
    result["tld"] = tld
    return jsonify(result)


@app.route("/api/price", methods=["POST"])
def api_price():
    """Цена с Porkbun — вызываем только для свободных доменов."""
    if not (API_KEY and SECRET_KEY):
        return jsonify({"error": "API-ключи не заданы в .env"}), 400

    body = request.get_json(silent=True) or {}
    brand, tld = _parse_brand_tld(body)

    if not brand or not tld:
        return jsonify({"error": "Неверные данные"}), 400

    domain = f"{brand}.{tld}"
    result = check_domain(domain)
    result["brand"] = brand
    result["tld"] = tld
    return jsonify(result)


if __name__ == "__main__":
    if not (API_KEY and SECRET_KEY):
        print("[!] Внимание: PORKBUN_API_KEY / PORKBUN_SECRET_KEY не заданы в .env")
    print("Открой в браузере: http://127.0.0.1:5000")
    app.run(host="127.0.0.1", port=5000, debug=True)
