"""
Sběr marketingových dat pro dashboard Tikaro.
Běží na GitHubu (GitHub Actions) jednou týdně, výsledek nahraje přes FTP na web.

Každý zdroj se spustí jen tehdy, když má vyplněné přístupové údaje (GitHub → Settings → Secrets).
Výsledek: marketing.json ve formátu, kterému rozumí dashboard:
  {"exported": "...", "sheets": {"Emailing": [...], "Sklik": [...], ...}}
"""
import datetime as dt
import ftplib
import io
import json
import os
import re
import sys
import time

import requests

DAYS_BACK = int(os.environ.get("DAYS_BACK", "400"))      # kolik dní zpět stahovat (400 = i srovnání s loňskem)
TODAY = dt.date.today()
DATE_FROM = TODAY - dt.timedelta(days=DAYS_BACK)
OUT_FILE = os.environ.get("OUT_FILE", "marketing.json")


def iso_date(v):
    """Datum z API → 'YYYY-MM-DD' (Sklik posílá '20251103', SmartEmailing '2026-12-01T08:00:00+01:00')."""
    digits = "".join(ch for ch in str(v or "")[:10] if ch.isdigit())
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}" if len(digits) >= 8 else None


MARKET_RE = __import__("re").compile(r"^\s*(CZ|SK|PL|HU|DE|AT)(?=[\s_\-|])", __import__("re").I)


def market_from_name(name):
    """Trh z názvu kampaně, např. 'SK_B2B_ALL_Provoz Vánoce' → 'SK'."""
    m = MARKET_RE.match(name or "")
    return m.group(1).upper() if m else None


def env(name):
    v = os.environ.get(name, "").strip()
    return v or None


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- SmartEmailing
SE_TYPES = {"newsletter": "Kampaň", "automation": "Automatizace", "autoresponder": "Autoresponder",
            "trigger_action": "Automatizace", "custom_email": "API e-mail", "transactional_email": "Transakční", "opt_in_email": "Opt-in"}
NAME_TAG_RE = __import__("re").compile(r"^[A-Z0-9][A-Z0-9\-]{1,11}$")


def tags_from_name(name):
    """Štítky z názvu typu 'CZ_B2C_TIK_Singles Day_11/2026' → ['B2C', 'TIK'] (krátké části velkými písmeny)."""
    parts = [p.strip() for p in (name or "").split("_")]
    if len(parts) < 3 or not market_from_name(name):
        return []
    return [p for p in parts[1:-1] if NAME_TAG_RE.match(p)]


def collect_smartemailing():
    user, key = env("SMARTEMAILING_USER"), env("SMARTEMAILING_API_KEY")
    if not (user and key):
        log("SmartEmailing: přeskočeno (chybí SMARTEMAILING_USER / SMARTEMAILING_API_KEY)")
        return None
    url = "https://app.smartemailing.cz/api/v3/email-statistics/metrics"
    params = {
        "group_by": "email_statistic_id,time:day",          # kampaň × den (automatizace posílají průběžně)
        "include": "context,conversions",
        "interaction_sources": "human,proxied",               # bez robotů
        "time_from": f"{DATE_FROM.isoformat()}T00:00:00Z",
        "time_to": f"{TODAY.isoformat()}T23:00:00Z",
    }
    rows, cursor = [], None
    while True:
        p = dict(params, **({"cursor": cursor} if cursor else {}))
        r = request_with_retry("GET", url, auth=(user, key), params=p, headers={"Content-Type": "application/json"})
        body = r.json()
        for b in body.get("data", []):
            dims = b.get("dimensions") or {}
            ctx = b.get("context") or {}
            es, sender, auto = ctx.get("email_statistic") or {}, ctx.get("sender") or {}, ctx.get("automation") or {}
            m = b.get("metrics", {})
            delivery, inter = m.get("delivery", {}), m.get("interactions", {})
            conv = (((inter.get("conversions") or {}).get("order") or {}).get("total") or {})
            rev = ((conv.get("revenue_in_base_currency") or {}).get("revenue") or {})
            revenue = rev.get("without_vat")
            if revenue is None and rev.get("with_vat") is not None:
                revenue = round(float(rev["with_vat"]) / 1.21, 2)   # tržby s DPH → bez DPH
            day = iso_date(dims.get("time:day") or (b.get("timeframe") or {}).get("first_email_sent_at"))
            if not day:
                continue
            name = (es.get("name") or f"E-mail {dims.get('email_statistic_id', '')}").strip()
            if auto.get("name") and auto["name"].strip() not in name:
                name = f"{auto['name'].strip()} – {name}"
            tags = list(dict.fromkeys([*(auto.get("labels") or []), *tags_from_name(name)]))
            delivered = delivery.get("delivered") or 0
            rows.append({
                "Datum": day,
                "ID": dims.get("email_statistic_id") or es.get("id"),
                "Kampaň": name,
                "Typ": SE_TYPES.get(es.get("type"), es.get("type") or ""),
                "Odesílatel": (sender.get("from") or "").strip().lower(),
                "Odesílatel jméno": (sender.get("name") or "").strip(),
                "Štítky": ", ".join(tags),
                "Trh": market_from_name(name),
                "Odesláno": delivery.get("sent") or delivery.get("attempted") or delivered,
                "Doručeno": delivered,
                "Otevření": ((inter.get("opens") or {}).get("unique")) or 0,
                "Prokliky": ((inter.get("clicks") or {}).get("unique")) or 0,
                "Odhlášení": ((inter.get("unsubscribes") or {}).get("total")) or 0,
                "Objednávky": conv.get("number_of_conversions") or 0,
                "Tržby": revenue or 0,
            })
        meta = body.get("meta") or {}
        if meta.get("has_more") and meta.get("cursor"):
            cursor = meta["cursor"]
        else:
            break
    log(f"SmartEmailing: {len({r['ID'] for r in rows})} e-mailů, {len(rows)} řádků (e-mail × den)")
    return rows


# ---------------------------------------------------------------- společné pro účty s trhem
def parse_accounts(value):
    """'123:CZ, 456:SK' → [('123','CZ'), ('456','SK')]; trh je nepovinný."""
    out = []
    for part in (value or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        acc, _, mk = part.partition(":")
        out.append((acc.strip(), mk.strip().upper() or None))
    return out


def date_windows(days=30):
    start = DATE_FROM
    while start <= TODAY:
        end = min(start + dt.timedelta(days=days - 1), TODAY)
        yield start, end
        start = end + dt.timedelta(days=1)


# ---------------------------------------------------------------- Meta Ads
def meta_action(items, types):
    """Z pole actions / action_values vybere první dostupný typ nákupu."""
    by = {a.get("action_type"): float(a.get("value") or 0) for a in (items or [])}
    for t in types:
        if t in by:
            return by[t]
    return 0.0


PURCHASE_TYPES = ["omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase"]


PARTIAL_ERRORS = []      # chyby jednotlivých účtů - ostatní data se uloží, workflow jen nahlásí chybu


def meta_token_info(ver, token):
    """Pro log: komu token patří a jaká má oprávnění (token samotný se nevypisuje)."""
    try:
        me = requests.get(f"https://graph.facebook.com/{ver}/me", params={"access_token": token, "fields": "id,name"}, timeout=30).json()
        perms = requests.get(f"https://graph.facebook.com/{ver}/me/permissions", params={"access_token": token}, timeout=30).json()
        granted = [x.get("permission") for x in perms.get("data", []) if x.get("status") == "granted"]
        who = me.get("name") or (me.get("error") or {}).get("message", "?")
        accs = requests.get(f"https://graph.facebook.com/{ver}/me/assigned_ad_accounts",
                            params={"access_token": token, "fields": "account_id,name,business{name}", "limit": 100}, timeout=30).json()
        seen = [f"{a.get('account_id')} „{a.get('name')}“" + (f" ({(a.get('business') or {}).get('name')})" if a.get('business') else "")
                for a in accs.get("data", [])]
        return f"{who}; oprávnění: {', '.join(granted) or 'žádná'}\n    vidí reklamní účty: {'; '.join(seen) or 'žádné'}"
    except Exception as e:                                        # noqa: BLE001
        return f"nepodařilo se ověřit ({e})"


def meta_account_rows(ver, acc_id, market, token):
    rows = []
    try:
        nm = requests.get(f"https://graph.facebook.com/{ver}/{acc_id}", params={"access_token": token, "fields": "name"}, timeout=30).json().get("name")
    except Exception:                                             # noqa: BLE001
        nm = None
    acc_label = f"{nm} ({acc_id.replace('act_', '')})" if nm else acc_id.replace("act_", "")
    for since, until in date_windows(30):                        # po 30 dnech, ať dotaz nevyprší
        url = f"https://graph.facebook.com/{ver}/{acc_id}/insights"
        params = {
            "access_token": token, "level": "campaign", "time_increment": 1, "limit": 500,
            "fields": "campaign_id,campaign_name,spend,impressions,clicks,reach,actions,action_values",
            "time_range": json.dumps({"since": since.isoformat(), "until": until.isoformat()}),
        }
        while url:
            body = request_with_retry("GET", url, params=params).json()
            for d in body.get("data", []):
                name = d.get("campaign_name") or f"Kampaň {d.get('campaign_id')}"
                rows.append({
                    "Datum": iso_date(d.get("date_start")),
                    "Kampaň": name,
                    "Trh": market or market_from_name(name),
                    "Zobrazení": int(d.get("impressions") or 0),
                    "Prokliky": int(d.get("clicks") or 0),
                    "Náklady": round(float(d.get("spend") or 0), 2),
                    "Konverze": meta_action(d.get("actions"), PURCHASE_TYPES),
                    "Hodnota konverzí": round(meta_action(d.get("action_values"), PURCHASE_TYPES) / 1.21, 2),  # Meta posílá s DPH
                    "Dosah": int(d.get("reach") or 0),
                    "Účet": acc_label,
                })
            url = (body.get("paging") or {}).get("next")          # další stránka už obsahuje všechny parametry
            params = None
    return rows


def collect_meta():
    # META_TOKEN může obsahovat i víc tokenů oddělených čárkou (např. jeden pro každé firemní portfolio)
    tokens = [t for t in re.split(r"[\s,;]+", env("META_TOKEN") or "") if t]
    accounts = parse_accounts(env("META_AD_ACCOUNTS"))
    if not (tokens and accounts):
        log("Meta Ads: přeskočeno (chybí META_TOKEN / META_AD_ACCOUNTS)")
        return None
    ver = env("META_API_VERSION") or "v25.0"
    for i, t in enumerate(tokens, 1):
        log(f"Meta token {i}: {meta_token_info(ver, t)}")
    rows, ok = [], 0
    for acc, market in accounts:
        acc_id = acc if acc.startswith("act_") else f"act_{acc}"
        last = None
        for i, t in enumerate(tokens, 1):
            try:
                got = meta_account_rows(ver, acc_id, market, t)
                rows += got
                ok += 1
                log(f"  {acc_id}: {len(got)} řádků (token {i})")
                last = None
                break
            except Exception as e:                                # noqa: BLE001
                last = e
        if last:
            for i, t in enumerate(tokens, 1):
                try:
                    info = requests.get(f"https://graph.facebook.com/{ver}/{acc_id}", timeout=30, params={
                        "access_token": t, "fields": "name,account_status,owner,business{id,name}"}).json()
                    if "error" in info:
                        log(f"    token {i} o účtu {acc_id}: {info['error'].get('message')}")
                    else:
                        b = info.get("business") or {}
                        log(f"    token {i} o účtu {acc_id}: „{info.get('name')}“, vlastník {b.get('name') or '?'} (ID {b.get('id') or info.get('owner')}), stav {info.get('account_status')}")
                except Exception as e:                            # noqa: BLE001
                    log(f"    token {i} o účtu {acc_id}: {e}")
            msg = f"Meta Ads {acc_id}: žádný token nemá přístup - {last}"
            log("CHYBA " + msg)
            PARTIAL_ERRORS.append(msg)
    if not ok:
        raise RuntimeError("žádný reklamní účet se nepodařilo načíst (viz výše)")
    log(f"Meta Ads: {len(rows)} řádků (kampaň × den) z {ok}/{len(accounts)} účtů")
    return rows


# ---------------------------------------------------------------- GA4
GA4_METRICS = ["sessions", "totalUsers", "newUsers", "engagedSessions", "keyEvents", "ecommercePurchases", "purchaseRevenue"]


def ga4_token(creds_json):
    """Přístup do GA4: buď servisní účet (JSON klíč), nebo vlastní Google účet přes refresh token (OAuth)."""
    rt = env("GA4_REFRESH_TOKEN")
    if rt:
        r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
            "grant_type": "refresh_token", "refresh_token": rt,
            "client_id": env("GA4_CLIENT_ID"), "client_secret": env("GA4_CLIENT_SECRET")})
        if r.status_code >= 400:
            raise RuntimeError(f"GA4 přihlášení (refresh token) selhalo: HTTP {r.status_code}: {r.text[:200]}")
        return r.json()["access_token"]
    from google.oauth2 import service_account
    from google.auth.transport.requests import Request
    info = json.loads(creds_json)
    creds = service_account.Credentials.from_service_account_info(info, scopes=["https://www.googleapis.com/auth/analytics.readonly"])
    creds.refresh(Request())
    return creds.token


# ---------------------------------------------------------------- Ceny a konkurence
HEUREKA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "cs-CZ,cs;q=0.9,en;q=0.6",
}


def decrypt(blob: bytes, passphrase: str) -> bytes:
    import base64
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    env_ = json.loads(blob)
    b = lambda k: base64.b64decode(env_[k])
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=b("salt"), iterations=int(env_["iter"])).derive(passphrase.encode("utf-8"))
    return AESGCM(key).decrypt(b("iv"), b("ct"), None)


def previous_sheet(name):
    """Řádky listu z minulého (zašifrovaného) souboru v repozitáři - kvůli historii cen."""
    path = os.path.join("data", env("PUBLIC_FILENAME") or "marketing.enc.json")
    if not (os.path.exists(path) and env("DATA_KEY")):
        return []
    try:
        with open(path, "rb") as f:
            return json.loads(decrypt(f.read(), env("DATA_KEY"))).get("sheets", {}).get(name, []) or []
    except Exception as e:                                        # noqa: BLE001
        log(f"  historie {name}: nelze načíst ({e})")
        return []


def feed_products(include_ids=()):
    """Naše produkty z Heureka feedu (jen vybrané typy brandu)."""
    import xml.etree.ElementTree as ET
    url = env("PRICE_FEED_URL") or "https://www.tikaro.cz/xml/cs_zbozi_heureka.xml"
    types = {t.strip().upper() for t in (env("PRICE_BRAND_TYPES") or "OPP,OPS").split(",") if t.strip()}
    root = ET.fromstring(request_with_retry("GET", url).content)
    out = []
    for it in root.iter("SHOPITEM"):
        import html as htmlmod
        g = lambda tag: htmlmod.unescape((it.findtext(tag) or "").strip())
        params = {(p.findtext("PARAM_NAME") or "").strip().lower(): (p.findtext("VAL") or "").strip() for p in it.findall("PARAM")}
        btype = params.get("typ brandu", "")
        if types and btype.upper() not in types and (it.findtext("ITEM_ID") or "").strip() not in include_ids:
            continue
        try:
            price = float(g("PRICE_VAT").replace(",", "."))
        except ValueError:
            continue
        out.append({"id": g("ITEM_ID"), "name": g("PRODUCTNAME") or g("PRODUCT"), "ean": g("EAN"), "price": price,
                    "url": g("URL"), "brand": g("MANUFACTURER"), "btype": btype, "category": g("CATEGORYTEXT")})
    log(f"Feed: {len(out)} produktů s typem brandu {', '.join(sorted(types))}" + (" + ručně vybrané ze zbozi-mapa.csv" if include_ids else ""))
    return out


def zbozi_slugs(name):
    """Odhad adres produktu na Zboží.cz z našeho názvu (Zboží tvoří adresu z názvu bez diakritiky)."""
    import unicodedata
    base = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower().replace("&", " a ")
    out = []
    for brand in (base, re.sub(r"^ag\b", "ag foods", base)):
        for w in (brand, re.sub(r"\b1000 ?g\b", "1 kg", brand), re.sub(r"(\d)\s*(g|kg|ml|l|ks)\b", r"\1 \2", brand),
                  re.sub(r"\b1000 ?ml\b", "1 l", brand)):
            slug = re.sub(r"[^a-z0-9]+", "-", w).strip("-")
            if slug and slug not in out:
                out.append(slug)
    return out[:6]


def zbozi_next_offers(page):
    """Zboží.cz (Next.js): nabídky jsou v <script id="__NEXT_DATA__"> jako objekty s offerId, price (v haléřích) a shop.name."""
    m = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return []
    found = []

    def walk(o):
        if isinstance(o, dict):
            shop = o.get("shop")
            if "offerId" in o and isinstance(shop, dict) and shop.get("name") and isinstance(o.get("price"), (int, float)):
                found.append((shop["name"], o["price"] / 100, o.get("productId")))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(data)
    if not found:
        return []
    # jen nabídky hlavního produktu stránky (ne „podobné produkty“): produkt, u kterého je Tikaro, jinak nejčastější
    pids = [pid for n, _, pid in found if "tikaro" in n.lower()] or [pid for _, _, pid in found]
    main = max(set(pids), key=pids.count)
    return [(n, pr) for n, pr, pid in found if pid == main]


def zbozi_offers(page):
    """Nabídky obchodů ze stránky produktu na Zboží.cz → [(obchod, cena)]."""
    import html as htmlmod
    offers = zbozi_next_offers(page)
    if offers:
        return offers
    for blk in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S):     # 1) strukturovaná data
        try:
            data = json.loads(htmlmod.unescape(blk))
        except ValueError:
            continue
        for d in data if isinstance(data, list) else [data]:
            off = (d or {}).get("offers") if isinstance(d, dict) else None
            items = off if isinstance(off, list) else ((off or {}).get("offers") or [off] if isinstance(off, dict) else [])
            for o in items if isinstance(items, list) else [items]:
                if isinstance(o, dict) and isinstance(o.get("seller"), dict) and o.get("price") is not None:
                    offers.append((o["seller"].get("name"), float(str(o["price"]).replace(",", "."))))
    if offers:
        return offers
    for m in re.finditer(r'"(?:shopName|shop_name|shopTitle)"\s*:\s*"([^"]{2,80})"(.{0,600}?)"(?:price|minPrice|priceVat|price_vat)"\s*:\s*"?(\d+(?:\.\d+)?)', page, re.S):   # 2) vložený JSON
        offers.append((m.group(1), float(m.group(3))))
    if offers:
        return offers
    # 3) z viditelného textu: řádek s názvem obchodu (xxx.cz) a nejbližší cena „123 Kč“
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page, flags=re.S)
    lines = [htmlmod.unescape(x).strip() for x in re.sub(r"<[^>]+>", "\n", text).split("\n")]
    lines = [x for x in lines if x]
    seen = set()
    for i, ln in enumerate(lines):
        m = re.fullmatch(r"([A-Za-z0-9ÁČĎÉĚÍŇÓŘŠŤÚŮÝŽáčďéěíňóřšťúůýž][\w\-ÁČĎÉĚÍŇÓŘŠŤÚŮÝŽáčďéěíňóřšťúůýž]*(?:\.[\w\-]+)*\.(?:cz|sk|com|eu|net|shop|store))", ln)
        if not m or m.group(1).lower() in seen:
            continue
        for nxt in lines[i + 1:i + 10]:
            pm = re.fullmatch(r"(\d{1,3}(?:[  ]\d{3})*|\d+)(?:,(\d{1,2}))?\s*Kč", nxt)
            if pm:
                seen.add(m.group(1).lower())
                offers.append((m.group(1), float(re.sub(r"\D", "", pm.group(1)) + "." + (pm.group(2) or "0"))))
                break
    return offers


def zbozi_diag(page):
    """Krátká diagnostika do logu, když stránka nabídky má, ale skript je nepřečetl."""
    i = page.lower().find("tikaro")
    snip = re.sub(r"\s+", " ", page[max(0, i - 250):i + 250]) if i >= 0 else ""
    return (f"ld+json {len(re.findall('application/ld\\+json', page))}, __NEXT_DATA__ {'ano' if '__NEXT_DATA__' in page else 'ne'}, "
            f"délka {len(page)}; okolí „Tikaro“: {snip[:500]}")


def zbozi_map():
    """Ručně doplněné adresy: soubor zbozi-mapa.csv v repozitáři, řádky „artikl;adresa na Zboží“."""
    m = {}
    if os.path.exists("zbozi-mapa.csv"):
        for ln in open("zbozi-mapa.csv", encoding="utf-8-sig"):
            ln = ln.strip()
            if not ln or ln.startswith("#") or ";" not in ln:
                continue
            a, u = [x.strip() for x in ln.split(";", 1)]
            if a and u.startswith("http"):
                base, _, q = u.partition("?")
                m[a] = base + ("?" + q if q.startswith("varianta=") else "")   # varianta produktu zůstává
    return m


def collect_zbozi(prods, today, hist):
    if (env("ZBOZI_SCRAPE") or "1") == "0":
        return []
    manual = zbozi_map()
    known = {str(r.get("Artikl")): r.get("URL") for r in hist if r.get("Zdroj") == "Zboží" and r.get("URL")}   # adresy nalezené dřív
    sess, rows, found, missing, diag_done = requests.Session(), [], 0, [], False
    codes, no_tikaro = {}, 0
    for p in prods:
        cands = [manual[p["id"]]] if p["id"] in manual else ([known[p["id"]]] if p["id"] in known else []) + \
                ([f"https://www.zbozi.cz/vyrobek/{s}/" for s in zbozi_slugs(p["name"])] if env("ZBOZI_GUESS") == "1" else [])   # odhad adres se neosvědčil
        hit = None
        for url in dict.fromkeys(cands):
            try:
                r = sess.get(url, headers=HEUREKA_HEADERS, timeout=30)
            except Exception:                                     # noqa: BLE001
                continue
            time.sleep(1.2)                                       # šetrně
            codes[r.status_code] = codes.get(r.status_code, 0) + 1
            if r.status_code in (403, 429):
                log(f"  Zboží: HTTP {r.status_code} - přístup omezen, končím")
                PARTIAL_ERRORS.append(f"Zboží.cz: HTTP {r.status_code}")
                return rows
            if r.status_code != 200 or "/vyrobek/" not in r.url:
                continue
            page = r.text
            if p["id"] in manual or "tikaro" in page.lower():      # jistota, že jde o náš produkt
                hit = (r.url, page)
                break
            no_tikaro += 1
        if not hit:
            missing.append(p)
            continue
        offers = [(s_, pr) for s_, pr in zbozi_offers(hit[1]) if s_ and "tikaro" not in s_.lower()]
        if not offers and not diag_done:
            log(f"  Zboží diagnostika ({p['name']}): {zbozi_diag(hit[1])}")
            diag_done = True
        found += 1
        best = {}
        for shop, price in offers:
            best[shop] = min(price, best.get(shop, price))
        for shop, price in best.items():
            rows.append({"Datum": today, "Artikl": p["id"], "Produkt": p["name"], "EAN": p["ean"], "Obchod": shop, "Cena": price,
                         "URL": hit[0], "Výrobce": p["brand"], "Typ brandu": p["btype"], "Zdroj": "Zboží"})
    log(f"  Zboží: nalezeno {found}/{len(prods)} produktů, {len(rows)} cen konkurence; odpovědi serveru: "
        + ", ".join(f"HTTP {k}× {v}" for k, v in sorted(codes.items())) + (f"; stránek bez Tikara {no_tikaro}" if no_tikaro else "")
        + f"; ručně přiřazeno {sum(1 for p in prods if p['id'] in manual)}")
    if missing:
        log(f"  Zboží: nenalezeno {len(missing)} – doplň do zbozi-mapa.csv (artikl;adresa), např.: "
            + "; ".join(f"{m['id']} {m['name']}" for m in missing[:12]) + (" …" if len(missing) > 12 else ""))
    return rows


def heureka_offers(sess, ean):
    """Nabídky na Heurece podle EAN. Vrací (stav, seznam (obchod, cena), url produktu)."""
    import html as htmlmod
    r = sess.get("https://www.heureka.cz/", params={"h[fraze]": ean}, headers=HEUREKA_HEADERS, timeout=30, allow_redirects=True)
    if r.status_code in (403, 429) or "captcha" in r.text[:5000].lower():
        return f"blokováno (HTTP {r.status_code})", [], None
    if r.status_code >= 400:
        return f"HTTP {r.status_code}", [], None
    page, url = r.text, r.url
    # výsledek hledání → odkaz na detail produktu
    if "h[fraze]" in url or "h%5Bfraze%5D" in url:
        m = re.search(r'href="(https://[a-z0-9\-]+\.heureka\.cz/[^"?#]+/)"', page)
        if not m:
            return "nenalezeno", [], None
        url = m.group(1)
        r = sess.get(url, headers=HEUREKA_HEADERS, timeout=30)
        if r.status_code >= 400:
            return f"detail HTTP {r.status_code}", [], url
        page = r.text
    offers = []
    for blk in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(htmlmod.unescape(blk))
        except ValueError:
            continue
        for d in data if isinstance(data, list) else [data]:
            if not isinstance(d, dict) or "Product" not in str(d.get("@type")):
                continue
            off = d.get("offers") or {}
            for o in off if isinstance(off, list) else ([off] + list(off.get("offers") or []) if isinstance(off, dict) else []):
                if not isinstance(o, dict):
                    continue
                seller = (o.get("seller") or {}).get("name") if isinstance(o.get("seller"), dict) else None
                price = o.get("price") or o.get("lowPrice")
                if price is None:
                    continue
                offers.append((seller or "Heureka – nejnižší cena", float(str(price).replace(",", "."))))
    if not offers:
        return "bez cen ve stránce", [], url
    return "ok", offers, url


def merchant_benchmarks(prods, today):
    """Google Merchant Center - srovnávací cena (průměr ostatních obchodů na Googlu) pro naše produkty."""
    mid = re.sub(r"\D", "", env("MERCHANT_ID") or "")
    if not mid:
        log("  Google (Merchant Center): přeskočeno (chybí MERCHANT_ID)")
        return []
    if not env("GA4_REFRESH_TOKEN"):
        log("  Google (Merchant Center): chybí GA4_REFRESH_TOKEN")
        return []
    country = (env("MERCHANT_COUNTRY") or "CZ").upper()
    token = ga4_token(None)
    hdr = {"Authorization": f"Bearer {token}"}
    base = "https://merchantapi.googleapis.com"
    query = ("SELECT offer_id, title, price, benchmark_price, report_country_code "
             "FROM price_competitiveness_product_view")

    def search():
        out, page = [], None
        while True:
            body = {"query": query, "pageSize": 1000}
            if page:
                body["pageToken"] = page
            r = requests.post(f"{base}/reports/v1/accounts/{mid}/reports:search", json=body, headers=hdr, timeout=60)
            if r.status_code >= 400:
                return None, r
            j = r.json()
            out += [x.get("priceCompetitivenessProductView") or {} for x in j.get("results", [])]
            page = j.get("nextPageToken")
            if not page:
                return out, r

    res, r = search()
    if res is None and r.status_code in (401, 403) and "regist" in r.text.lower():
        # Merchant API chce jednou „zaregistrovat“ projekt Google Cloud k účtu Merchant Center
        reg = requests.post(f"{base}/accounts/v1/accounts/{mid}/developerRegistration:registerGcp", headers=hdr, timeout=60,
                            json={"developerEmail": env("MERCHANT_DEV_EMAIL") or ""})
        log(f"  Google (Merchant Center): registrace projektu → HTTP {reg.status_code} {reg.text[:200] if reg.status_code >= 400 else ''}")
        res, r = search()
    if res is None:
        log(f"  Google (Merchant Center): CHYBA HTTP {r.status_code}: {r.text[:400]}")
        PARTIAL_ERRORS.append(f"Merchant Center: HTTP {r.status_code}")
        return []
    by_id = {p["id"]: p for p in prods}
    micros = lambda x: float((x or {}).get("amountMicros") or 0) / 1e6
    rows, matched = [], 0
    for v in res:
        if str(v.get("reportCountryCode") or "").upper() != country:
            continue
        p = by_id.get(str(v.get("offerId") or ""))
        bench = micros(v.get("benchmarkPrice"))
        if not p or bench <= 0:
            continue
        matched += 1
        rows.append({"Datum": today, "Artikl": p["id"], "Produkt": p["name"], "EAN": p["ean"], "Obchod": "Google – průměr konkurence",
                     "Cena": round(bench, 2), "URL": "https://www.google.com/search?tbm=shop&q=" + requests.utils.quote(p["ean"] or p["name"]),
                     "Výrobce": p["brand"], "Typ brandu": p["btype"], "Zdroj": "Merchant Center"})
    log(f"  Google (Merchant Center): srovnávací cena u {matched}/{len(prods)} našich produktů (v reportu {len(res)} produktů)")
    return rows


def collect_competitors():
    if (env("PRICE_MONITOR") or "1") == "0":
        log("Konkurence: vypnuto (PRICE_MONITOR=0)")
        return None
    prods = feed_products(include_ids=set(zbozi_map()))
    today = TODAY.isoformat()
    rows = [{"Datum": today, "Artikl": p["id"], "Produkt": p["name"], "EAN": p["ean"], "Obchod": "Tikaro", "Cena": p["price"],
             "URL": p["url"], "Výrobce": p["brand"], "Typ brandu": p["btype"], "Zdroj": "feed"} for p in prods]
    keep_from = (TODAY - dt.timedelta(days=int(env("PRICE_HISTORY_DAYS") or 182))).isoformat()
    hist = [r for r in previous_sheet("Konkurence") if keep_from <= str(r.get("Datum")) < today]
    rows += collect_zbozi(prods, today, hist)
    rows += merchant_benchmarks(prods, today)
    # Heureka - ze serveru blokuje (HTTP 403), proto výchozí vypnuto; zapnout secretem HEUREKA_SCRAPE=1
    sess, stats, blocked, found = requests.Session(), {}, False, 0
    for i, p in enumerate([p for p in prods if p["ean"]] if env("HEUREKA_SCRAPE") == "1" else []):
        try:
            state, offers, url = heureka_offers(sess, p["ean"])
        except Exception as e:                                    # noqa: BLE001
            state, offers, url = f"chyba {type(e).__name__}", [], None
        stats[state.split(" (")[0]] = stats.get(state.split(" (")[0], 0) + 1
        if state.startswith("blokováno"):
            if i < 3:
                time.sleep(5)
                continue
            blocked = True
            log(f"  Heureka: {state} - automatické čtení zablokovala, zkoušet dál nemá smysl")
            break
        for shop, price in offers:
            if shop.strip().lower() in ("tikaro", "tikaro.cz", "www.tikaro.cz"):
                continue
            rows.append({"Datum": today, "Artikl": p["id"], "Produkt": p["name"], "EAN": p["ean"], "Obchod": shop, "Cena": price,
                         "URL": url, "Výrobce": p["brand"], "Typ brandu": p["btype"], "Zdroj": "Heureka"})
        found += bool(offers)
        time.sleep(1.5)                                           # šetrně, ať Heureku nezahlcujeme
    if stats:
        log(f"  Heureka: produkty s cenami {found}/{len(prods)}; stavy: " + ", ".join(f"{k} {v}" for k, v in stats.items()))
    # historie: předchozí týdny (max. 26) zůstávají, dnešek se přepíše
    log(f"Konkurence: {len(rows)} cen dnes + {len(hist)} z historie" + (" (Heureka blokuje)" if blocked else ""))
    return hist + rows


def collect_google_ads():
    """Google Ads: data ukládá Google Ads skript do soukromého GitHub repozitáře (složka gads/, jeden soubor na účet)."""
    repo, tok = env("GADS_REPO"), env("GADS_REPO_TOKEN")
    if not (repo and tok):
        log("Google Ads: přeskočeno (chybí GADS_REPO / GADS_REPO_TOKEN)")
        return None
    repo = re.sub(r"^https?://github\.com/", "", repo.strip()).strip("/")
    hdr = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    files = request_with_retry("GET", f"https://api.github.com/repos/{repo}/contents/gads", headers=hdr).json()
    rates, rows = None, []
    num = lambda x: float(str(x).replace(",", ".")) if x not in (None, "") else 0.0
    for f in files if isinstance(files, list) else []:
        if not f.get("name", "").endswith(".json"):
            continue
        data = request_with_retry("GET", f"https://api.github.com/repos/{repo}/contents/{f['path']}",
                                  headers=dict(hdr, Accept="application/vnd.github.raw")).json()
        cur = str(data.get("currency") or "CZK").upper()
        k = 1.0
        if cur != "CZK":                                      # dashboard počítá Google Ads v Kč
            rates = rates or cnb_rates()
            k = rates.get(cur) or 1.0
        for d in data.get("rows", []):
            rows.append({
                "Datum": iso_date(d.get("date")), "Kampaň": d.get("campaign") or "(bez názvu)",
                "Trh": data.get("market") or market_from_name(d.get("campaign") or ""),
                "Zobrazení": int(num(d.get("impr"))), "Prokliky": int(num(d.get("clicks"))),
                "Náklady": round(num(d.get("cost")) * k, 2), "Konverze": round(num(d.get("conv")), 2),
                "Hodnota konverzí": round(num(d.get("value")) * k, 2),
                "Účet": f"{data.get('accountName') or 'Google Ads'} ({data.get('account') or ''})",
            })
        log(f"  Google Ads {f['name']}: {len(data.get('rows', []))} řádků, měna {cur}, export {data.get('exported')}")
    if not rows:
        raise RuntimeError(f"v repozitáři {repo} (složka gads/) nejsou žádná data - proběhl už Google Ads skript?")
    log(f"Google Ads: {len(rows)} řádků (kampaň × den)")
    return rows


def collect_ga4():
    creds, props = env("GA4_CREDENTIALS"), parse_accounts(env("GA4_PROPERTY_IDS"))
    if not ((creds or env("GA4_REFRESH_TOKEN")) and props):
        log("GA4: přeskočeno (chybí GA4_REFRESH_TOKEN nebo GA4_CREDENTIALS / GA4_PROPERTY_IDS)")
        return None
    token = ga4_token(creds)
    rows = []
    prop_names = {}
    try:   # pro kontrolu: ke kterým službám GA4 má přihlášený účet přístup (ID služby se nepovažují za tajná)
        summ = requests.get("https://analyticsadmin.googleapis.com/v1beta/accountSummaries", timeout=30,
                            headers={"Authorization": f"Bearer {token}"}, params={"pageSize": 200}).json()
        if "error" in summ:
            log(f"GA4 dostupné služby: nelze zjistit ({summ['error'].get('message', '')[:150]})")
        else:
            for a in summ.get("accountSummaries", []):
                for ps in a.get("propertySummaries", []):
                    prop_names[ps.get("property", "").split("/")[-1]] = ps.get("displayName")
            lst = [f"{ps.get('property', '').split('/')[-1]} „{ps.get('displayName')}“ (účet {a.get('displayName')})"
                   for a in summ.get("accountSummaries", []) for ps in a.get("propertySummaries", [])]
            log("GA4 dostupné služby: " + ("; ".join(lst) or "žádné"))
    except Exception as e:                                        # noqa: BLE001
        log(f"GA4 dostupné služby: nelze zjistit ({e})")
    for prop, market in props:
        prop = prop.strip().replace("properties/", "")
        try:   # měna, ve které GA4 služba počítá tržby (CZK / EUR / PLN)
            cur = requests.get(f"https://analyticsadmin.googleapis.com/v1beta/properties/{prop}", timeout=30,
                               headers={"Authorization": f"Bearer {token}"}).json().get("currencyCode") or "CZK"
        except Exception:                                         # noqa: BLE001
            cur = "CZK"
        url = f"https://analyticsdata.googleapis.com/v1beta/properties/{prop}:runReport"
        offset = 0
        while True:
            body = {
                "dateRanges": [{"startDate": DATE_FROM.isoformat(), "endDate": TODAY.isoformat()}],
                "dimensions": [{"name": "date"}, {"name": "sessionDefaultChannelGroup"}],
                "metrics": [{"name": m} for m in GA4_METRICS],
                "limit": 100000, "offset": offset, "keepEmptyRows": False,
            }
            res = request_with_retry("POST", url, json=body, headers={"Authorization": f"Bearer {token}"}).json()
            data = res.get("rows") or []
            for r in data:
                dims = [d.get("value") for d in r.get("dimensionValues", [])]
                vals = [float(m.get("value") or 0) for m in r.get("metricValues", [])]
                v = dict(zip(GA4_METRICS, vals))
                rows.append({
                    "Datum": iso_date(dims[0]),
                    "Kanál": dims[1] or "(neurčeno)",
                    "Trh": market,
                    "Relace": int(v["sessions"]), "Uživatelé": int(v["totalUsers"]), "Noví uživatelé": int(v["newUsers"]),
                    "Zapojené relace": int(v["engagedSessions"]), "Klíčové události": round(v["keyEvents"], 2),
                    "Nákupy": int(v["ecommercePurchases"]), "Tržby": round(v["purchaseRevenue"], 2), "Měna": cur,
                    "Účet": prop_names.get(prop) or f"GA4 {prop}",
                })
            offset += len(data)
            if not data or offset >= int(res.get("rowCount") or 0):
                break
    log(f"GA4: {len(rows)} řádků (den × kanál) z {len(props)} webů")
    return rows


# ---------------------------------------------------------------- Sklik
SKLIK_URL = "https://api.sklik.cz/drak/json/v5/"


class SklikTooMuchData(RuntimeError):
    pass


def sklik_call(method, *params):
    r = request_with_retry("POST", SKLIK_URL + method, json=list(params), ok_codes=(406,))
    body = r.json()
    status = int(body.get("status", 0))
    if status not in (200, 206):
        msg = f"Sklik {method}: {status} {body.get('statusMessage')} {body.get('diagnostics')}"
        if status == 406 and "too much data" in str(body.get("statusMessage", "")).lower():
            raise SklikTooMuchData(msg)
        raise RuntimeError(msg)
    return body


def collect_sklik():
    token = env("SKLIK_TOKEN")
    if not token:
        log("Sklik: přeskočeno (chybí SKLIK_TOKEN)")
        return None
    divisor = float(env("SKLIK_MONEY_DIVISOR") or 100)          # náklady Sklik vrací v haléřích → /100 = Kč
    value_divisor = float(env("SKLIK_VALUE_DIVISOR") or 1)      # hodnotu konverzí vrací už v Kč (ověřeno na datech)
    session = sklik_call("client.loginByToken", token)["session"]
    user = {"session": session}
    acc_name = env("SKLIK_ACCOUNT_NAME") or ""
    if not acc_name:
        try:   # přihlašovací jméno účtu, aby bylo v dashboardu vidět, odkud data jsou
            info = sklik_call("client.get", user)
            user["session"] = info.get("session", user["session"])
            acc_name = (info.get("user") or {}).get("username") or ""
        except Exception:                                         # noqa: BLE001
            acc_name = ""
    acc_name = acc_name or "Sklik"
    cols = ["id", "name", "impressions", "clicks", "totalMoney", "conversions", "conversionValue"]
    data_limit = int(env("SKLIK_DATA_LIMIT") or 5000)            # Sklik: max. počet hodnot (kampaně × dny) na jeden požadavek
    window = 30                                                   # report po 30 dnech
    rows = []
    start = DATE_FROM
    while start <= TODAY:
        end = min(start + dt.timedelta(days=window - 1), TODAY)
        days = (end - start).days + 1
        rep = sklik_call("campaigns.createReport", user,
                         {"dateFrom": start.isoformat(), "dateTo": end.isoformat()},
                         {"statGranularity": "daily"})
        user["session"] = rep.get("session", user["session"])
        report_id, total, offset = rep["reportId"], int(rep.get("totalCount") or 0), 0
        limit = max(1, min(100, data_limit // (days + 1)))       # kolik kampaní naráz, aby se vešly do limitu
        while offset < max(total, 1):
            try:
                page = sklik_call("campaigns.readReport", user, report_id,
                                  {"offset": offset, "limit": limit, "displayColumns": cols})
            except SklikTooMuchData:
                if limit == 1:
                    raise
                limit = max(1, limit // 2)                        # pořád moc → zmenšit dávku a zkusit znovu
                log(f"  Sklik: menší dávka ({limit} kampaní)")
                continue
            user["session"] = page.get("session", user["session"])
            items = page.get("report") or []
            for camp in items:
                for st in camp.get("stats") or []:
                    if not any(st.get(k) for k in ("impressions", "clicks", "totalMoney")):
                        continue
                    day = iso_date(st.get("date"))
                    if not day:
                        continue
                    name = camp.get("name") or f"Kampaň {camp.get('id')}"
                    rows.append({
                        "Datum": day,
                        "Kampaň": name,
                        "Trh": market_from_name(name),
                        "Zobrazení": st.get("impressions") or 0,
                        "Prokliky": st.get("clicks") or 0,
                        "Náklady": round((st.get("totalMoney") or 0) / divisor, 2),
                        "Konverze": st.get("conversions") or 0,
                        "Hodnota konverzí": round((st.get("conversionValue") or 0) / value_divisor, 2),
                        "Účet": acc_name,
                    })
            if not items:
                break
            offset += limit
        start = end + dt.timedelta(days=1)
    log(f"Sklik: {len(rows)} řádků (kampaň × den)")
    return rows


# ---------------------------------------------------------------- společné
def request_with_retry(method, url, ok_codes=(), **kw):
    for attempt in range(5):
        r = requests.request(method, url, timeout=60, **kw)
        if r.status_code == 429:                                  # příliš mnoho požadavků → počkat
            wait = int(r.headers.get("Retry-After", "10"))
            log(f"  limit API, čekám {wait} s…")
            time.sleep(min(wait, 120))
            continue
        if r.status_code >= 400 and r.status_code not in ok_codes:
            raise RuntimeError(f"{method} {url} → HTTP {r.status_code}: {r.text[:300]}")
        return r
    raise RuntimeError(f"{method} {url}: limit API se nepodařilo překonat")


def encrypt(data: bytes, passphrase: str) -> bytes:
    """AES-256-GCM, klíč z hesla přes PBKDF2-SHA256. Dashboard umí totéž rozšifrovat v prohlížeči."""
    import base64
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    salt, iv, iters = os.urandom(16), os.urandom(12), 250_000
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iters).derive(passphrase.encode("utf-8"))
    ct = AESGCM(key).encrypt(iv, data, None)
    b64 = lambda x: base64.b64encode(x).decode("ascii")
    return json.dumps({"v": 1, "alg": "AES-GCM", "kdf": "PBKDF2-SHA256", "iter": iters,
                       "salt": b64(salt), "iv": b64(iv), "ct": b64(ct)}).encode("utf-8")


def publish_encrypted(data: bytes):
    key = env("DATA_KEY")
    if not key:
        log("Zveřejnění: přeskočeno (chybí DATA_KEY)")
        return
    os.makedirs("data", exist_ok=True)
    path = os.path.join("data", env("PUBLIC_FILENAME") or "marketing.enc.json")
    with open(path, "wb") as f:
        f.write(encrypt(data, key))
    log(f"Zašifrováno do {path} - workflow ho uloží do repozitáře, odkud si ho dashboard načte")


def upload_ftp(data: bytes):
    host, user, pwd = env("FTP_HOST"), env("FTP_USER"), env("FTP_PASSWORD")
    if not (host and user and pwd):
        log("FTP: nepoužívá se")
        return
    folder, name = env("FTP_DIR") or "", env("FTP_FILENAME") or OUT_FILE
    last = None
    for cls in (ftplib.FTP_TLS, ftplib.FTP):                     # nejdřív šifrovaně, případně bez šifrování
        try:
            ftp = cls(host, timeout=60)
            ftp.login(user, pwd)
            if isinstance(ftp, ftplib.FTP_TLS):
                ftp.prot_p()
            if folder:
                ftp.cwd(folder)
            ftp.storbinary(f"STOR {name}.tmp", io.BytesIO(data))
            try:
                ftp.delete(name)
            except ftplib.error_perm:
                pass
            ftp.rename(f"{name}.tmp", name)                       # výměna naráz - web nikdy nevidí poloviční soubor
            ftp.quit()
            log(f"FTP: nahráno {folder}/{name} ({len(data)//1024} kB, {cls.__name__})")
            return
        except Exception as e:                                    # noqa: BLE001
            last = e
            log(f"FTP ({cls.__name__}) se nepovedlo: {e}")
    raise RuntimeError(f"FTP upload selhal: {last}")


_RATES = None


def cnb_rates():
    """{měna: Kč za 1 jednotku} z ČNB, stažené jednou za běh."""
    global _RATES
    if _RATES is None:
        _RATES = {x["Měna"]: x["Kurz"] for x in collect_rates(quiet=True)}
    return _RATES


def collect_rates(quiet=False):
    """Aktuální kurzy ČNB (Kč za 1 jednotku měny) - dashboard s nimi přepočítá „Vše“ na Kč."""
    try:
        r = request_with_retry("GET", "https://www.cnb.cz/cs/financni-trhy/devizovy-trh/kurzy-devizoveho-trhu/kurzy-devizoveho-trhu/denni_kurz.txt")
    except Exception as e:                                        # noqa: BLE001
        try:                                                      # ČNB nedostupná → kurzy ECB
            j = requests.get("https://api.frankfurter.app/latest", params={"from": "CZK"}, timeout=30).json()
            rows = [{"Měna": "CZK", "Kurz": 1, "Datum": j.get("date", "")}] + [
                {"Měna": c, "Kurz": round(1 / v, 6), "Datum": j.get("date", "")} for c, v in (j.get("rates") or {}).items() if v]
            if len(rows) > 1:
                if not quiet:
                    log(f"Kurzy: ČNB nedostupná ({type(e).__name__}), použity kurzy ECB ({j.get('date')}): "
                        + ", ".join(f"{x['Měna']} {x['Kurz']}" for x in rows if x["Měna"] in ("EUR", "PLN", "HUF")))
                return rows
        except Exception:                                         # noqa: BLE001
            pass
        prev = previous_sheet("Kurzy")                            # ani ECB → kurzy z minulého týdne
        if prev:
            if not quiet:
                log(f"Kurzy ČNB: nedostupné ({type(e).__name__}), použity kurzy z minulého běhu ({prev[0].get('Datum')})")
            return prev
        raise
    lines = r.content.decode("utf-8", "replace").splitlines()
    day = lines[0].split(" ")[0] if lines else ""
    rows = [{"Měna": "CZK", "Kurz": 1, "Datum": day}]
    for ln in lines[2:]:
        parts = ln.split("|")
        if len(parts) == 5:
            amount, code, rate = parts[2], parts[3], parts[4]
            rows.append({"Měna": code, "Kurz": round(float(rate.replace(",", ".")) / float(amount), 6), "Datum": day})
    if not quiet:
        log(f"Kurzy ČNB ({day}): " + ", ".join(f"{x['Měna']} {x['Kurz']}" for x in rows if x["Měna"] in ("EUR", "PLN", "HUF")))
    return rows


def main():
    sheets, errors = {}, []
    for name, fn in [("Emailing", collect_smartemailing), ("Sklik", collect_sklik), ("Meta Ads", collect_meta), ("GA4", collect_ga4), ("Google Ads", collect_google_ads), ("Konkurence", collect_competitors), ("Kurzy", collect_rates)]:
        try:
            rows = fn()
            if rows is not None:
                sheets[name] = rows
        except Exception as e:                                    # noqa: BLE001
            errors.append(f"{name}: {e}")
            log(f"CHYBA {name}: {e}")
    out = {"exported": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "source": "GitHub Actions", "sheets": sheets}
    data = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(OUT_FILE, "wb") as f:
        f.write(data)
    log(f"Uloženo {OUT_FILE}: {', '.join(f'{k} ({len(v)})' for k, v in sheets.items()) or 'žádná data'}")
    if sheets:
        publish_encrypted(data)
        upload_ftp(data)
    errors += [e for e in PARTIAL_ERRORS if not any(e in x for x in errors)]
    if errors:
        sys.exit("Některé zdroje selhaly:\n" + "\n".join(errors))


if __name__ == "__main__":
    main()
