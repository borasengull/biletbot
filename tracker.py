import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright

URL = os.environ.get(
    "FILM_URL",
    "https://www.worldcinezone.com.tr/film.html?id=dune-col-gezegeni-bolum-uc",
)
TARGET_CINEMA = os.environ.get("TARGET_CINEMA", "Marmara Forum").lower()
SEEN_FILE = Path(os.environ.get("SEEN_FILE", "seen_sessions.json"))
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):[0-5]\d\b")


def send_telegram(text: str) -> None:
    api_url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode(
        {
            "chat_id": CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
    ).encode("utf-8")
    req = urllib.request.Request(api_url, data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def collect_sessions() -> list[dict]:
    found = []
    seen_keys = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        page.goto(URL, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(1500)

        # Sayfadaki tarih/gün sekmelerini varsa sırayla gez
        tabs = page.locator("button, a, [role='tab']").all()
        candidate_tabs = []
        for el in tabs:
            try:
                txt = (el.inner_text() or "").strip()
                if re.search(r"\b(Pzt|Sal|Çar|Per|Cum|Cmt|Paz|Bugün|Yarın|\d{1,2}\s+(Oca|Şub|Mar|Nis|May|Haz|Tem|Ağu|Eyl|Eki|Kas|Ara))\b", txt, re.I):
                    if len(txt) <= 25:
                        candidate_tabs.append(el)
            except Exception:
                continue

        def scrape_current_view(label_hint: str = "") -> None:
            # Salon filtre butonu varsa Marmara Forum IMAX'i dene
            body_text = page.locator("body").inner_text()
            lines = [line.strip() for line in body_text.splitlines() if line.strip()]

            # Seanslar bölümünü daralt
            in_cinema = False
            current_cinema = ""
            for i, line in enumerate(lines):
                low = line.lower()
                if "world cinezone" in low or "marmara forum" in low or "gordion" in low or "forum istanbul" in low or "fişekhane" in low:
                    current_cinema = line
                    in_cinema = TARGET_CINEMA in low
                    continue

                if in_cinema and TIME_RE.fullmatch(line):
                    context = " ".join(lines[i + 1 : i + 4])
                    if "imax" in context.lower() or "imax" in current_cinema.lower():
                        raw_id = f"{TARGET_CINEMA}|{label_hint}|{line}|{context}"
                        sid = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]
                        if sid not in seen_keys:
                            seen_keys.add(sid)
                            found.append(
                                {
                                    "id": sid,
                                    "day": label_hint,
                                    "time": line,
                                    "format": context,
                                }
                            )

        scrape_current_view("aktif-sekme")

        for tab in candidate_tabs[:10]:
            try:
                label = (tab.inner_text() or "").strip().replace("\n", " ")
                tab.click(timeout=3000)
                page.wait_for_timeout(1200)
                scrape_current_view(label)
            except Exception:
                continue

        browser.close()

    return found


def main() -> None:
    seen = json.loads(SEEN_FILE.read_text(encoding="utf-8")) if SEEN_FILE.exists() else []
    seen_ids = {item["id"] if isinstance(item, dict) else item for item in seen}

    current = collect_sessions()

    # İlk çalıştırmada mevcutları kaydedip spam yapmamak istersen burayı açabilirsin
    new_items = [item for item in current if item["id"] not in seen_ids]

    if not seen_ids and current:
        # İlk kurulum: mevcut seansları baseline olarak kaydet + tek özet mesaj gönder
        lines_msg = [f"• {x['day']} — <b>{x['time']}</b> ({x['format']})" for x in current[:20]]
        send_telegram(
            "🎬 <b>Takip Başladı</b>\n"
            "Dune: Çöl Gezegeni Bölüm Üç — Marmara Forum IMAX\n\n"
            + ("\n".join(lines_msg) if lines_msg else "Şu an kayıtlı seans bulunamadı.")
        )
    elif new_items:
        lines_msg = [f"• {x['day']} — <b>{x['time']}</b> ({x['format']})" for x in new_items]
        msg = (
            "🚨 <b>Yeni IMAX Seansı Açıldı!</b>\n"
            "Dune: Çöl Gezegeni Bölüm Üç — Marmara Forum IMAX\n\n"
            + "\n".join(lines_msg)
            + f'\n\n<a href="{URL}">Bilet / Seans Sayfası</a>'
        )
        send_telegram(msg)

    merged = { (x["id"] if isinstance(x, dict) else x): x for x in seen }
    for item in current:
        merged[item["id"]] = item

    SEEN_FILE.write_text(
        json.dumps(list(merged.values()), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
