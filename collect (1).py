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
import sys
import time

import requests

DAYS_BACK = int(os.environ.get("DAYS_BACK", "400"))      # kolik dní zpět stahovat (400 = i srovnání s loňskem)
TODAY = dt.date.today()
DATE_FROM = TODAY - dt.timedelta(days=DAYS_BACK)
OUT_FILE = os.environ.get("OUT_FILE", "marketing.json")


def env(name):
    v = os.environ.get(name, "").strip()
    return v or None


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- SmartEmailing
def collect_smartemailing():
    user, key = env("SMARTEMAILING_USER"), env("SMARTEMAILING_API_KEY")
    if not (user and key):
        log("SmartEmailing: přeskočeno (chybí SMARTEMAILING_USER / SMARTEMAILING_API_KEY)")
        return None
    url = "https://app.smartemailing.cz/api/v3/email-statistics/metrics"
    params = {
        "group_by": "email_statistic_id",
        "include": "context,conversions",
        "interaction_sources": "human,proxied",          # bez robotů
        "time_from": f"{DATE_FROM.isoformat()}T00:00:00Z",
        "time_to": f"{TODAY.isoformat()}T23:59:59Z",
    }
    rows, cursor = [], None
    while True:
        p = dict(params, **({"cursor": cursor} if cursor else {}))
        r = request_with_retry("GET", url, auth=(user, key), params=p, headers={"Content-Type": "application/json"})
        body = r.json()
        for b in body.get("data", []):
            m = b.get("metrics", {})
            delivery = m.get("delivery", {})
            inter = m.get("interactions", {})
            conv = (((inter.get("conversions") or {}).get("order") or {}).get("total") or {})
            rev = ((conv.get("revenue_in_base_currency") or {}).get("revenue") or {})
            revenue = rev.get("without_vat")
            if revenue is None and rev.get("with_vat") is not None:
                revenue = round(float(rev["with_vat"]) / 1.21, 2)   # SmartEmailing uvádí tržby s DPH → převod na bez DPH
            sent_at = ((b.get("timeframe") or {}).get("first_email_sent_at") or "")[:10]
            if not sent_at:
                continue
            delivered = delivery.get("delivered") or 0
            rows.append({
                "Datum": sent_at,
                "Kampaň": ((b.get("context") or {}).get("email_statistic") or {}).get("name") or f"Kampaň {b.get('dimensions', {}).get('email_statistic_id', '')}",
                "Trh": None,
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
    log(f"SmartEmailing: {len(rows)} kampaní")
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
    divisor = float(env("SKLIK_MONEY_DIVISOR") or 100)          # Sklik vrací částky v haléřích → /100 = Kč
    session = sklik_call("client.loginByToken", token)["session"]
    user = {"session": session}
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
                    rows.append({
                        "Datum": str(st.get("date"))[:10],
                        "Kampaň": camp.get("name") or f"Kampaň {camp.get('id')}",
                        "Trh": None,
                        "Zobrazení": st.get("impressions") or 0,
                        "Prokliky": st.get("clicks") or 0,
                        "Náklady": round((st.get("totalMoney") or 0) / divisor, 2),
                        "Konverze": st.get("conversions") or 0,
                        "Hodnota konverzí": round((st.get("conversionValue") or 0) / divisor, 2),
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


def upload_ftp(data: bytes):
    host, user, pwd = env("FTP_HOST"), env("FTP_USER"), env("FTP_PASSWORD")
    if not (host and user and pwd):
        log("FTP: přeskočeno (chybí FTP_HOST / FTP_USER / FTP_PASSWORD) - soubor je jen ke stažení v GitHubu")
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


def main():
    sheets, errors = {}, []
    for name, fn in [("Emailing", collect_smartemailing), ("Sklik", collect_sklik)]:
        try:
            rows = fn()
            if rows is not None:
                sheets[name] = rows
        except Exception as e:                                    # noqa: BLE001
            errors.append(f"{name}: {e}")
            log(f"CHYBA {name}: {e}")
    out = {"exported": dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "source": "GitHub Actions", "sheets": sheets}
    data = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(OUT_FILE, "wb") as f:
        f.write(data)
    log(f"Uloženo {OUT_FILE}: {', '.join(f'{k} ({len(v)})' for k, v in sheets.items()) or 'žádná data'}")
    if sheets:
        upload_ftp(data)
    if errors:
        sys.exit("Některé zdroje selhaly:\n" + "\n".join(errors))


if __name__ == "__main__":
    main()
