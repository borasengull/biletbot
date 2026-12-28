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

OTHER_CINEMAS = (
    "gordion",
    "forum istanbul",
    "fişekhane",
    "fisekhane",
    "çamlık",
    "camlik",
    "aydın",
    "aydin",
)

EMPTY_MARKERS = (
    "seans bulunamadı",
    "seans yok",
    "gösterim bulunmuyor",
    "no showtimes",
)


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


def is_cinema_header(low: str) -> str | None:
    if TARGET_CINEMA in low and ("world cinezone" in low or "bakırköy" in low or len(low) < 60):
        return "target"
    for name in OTHER_CINEMAS:
        if name in low and ("world cinezone" in low or len(low) < 60):
            return "other"
    if (
        low.startswith("gece yarısından sonra")
        or low.startswith("diğer filmler")
        or low.startswith("sık sorulan sorular")
    ):
        return "stop"
    return None


def extract_target_block_text(body_text: str) -> tuple[str, list[dict]]:
    lines = [line.strip() for line in body_text.splitlines() if line.strip()]
    in_target = False
    current_cinema = ""
    captured_lines = []
    sessions = []

    for i, line in enumerate(lines):
        low = line.lower()
        header_type = is_cinema_header(low)

        if header_type == "target":
            current_cinema = line
            in_target = True
            captured_lines.append(line)
            continue
        if header_type in ("other", "stop"):
            in_target = False
            current_cinema = ""
            continue

        if in_target:
            captured_lines.append(line)
            if TIME_RE.fullmatch(line):
                context = " ".join(lines[i + 1 : i + 4])
                if any(k in low for k in OTHER_CINEMAS) or any(k in context.lower() for k in OTHER_CINEMAS):
                    continue
                if "imax" in context.lower() or "imax" in current_cinema.lower():
                    sessions.append({"time": line, "format": context})

    return "\n".join(captured_lines), sessions


def collect_sessions() -> list[dict]:
    found = []
    seen_keys = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        page.goto(URL, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(1500)

        # Salon filtresinden Marmara Forum'u seçmeyi dene
        for selector in [
            "button:has-text('Marmara Forum')",
            "a:has-text('Marmara Forum')",
            "[role='tab']:has-text('Marmara Forum')",
        ]:
            try:
                loc = page.locator(selector).first
                if loc.is_visible(timeout=1500):
                    loc.click(timeout=2000)
                    page.wait_for_timeout(1000)
                    break
            except Exception:
                continue

        tabs = page.locator("button, a, [role='tab']").all()
        candidate_tabs = []
        for el in tabs:
            try:
                txt = (el.inner_text() or "").strip()
                if (
                    re.search(
                        r"\b(Pzt|Sal|Çar|Per|Cum|Cmt|Paz|Bugün|Yarın|\d{1,2}\s+(Oca|Şub|Mar|Nis|May|Haz|Tem|Ağu|Eyl|Eki|Kas|Ara))\b",
                        txt,
                        re.I,
                    )
                    and len(txt) <= 25
                ):
                    candidate_tabs.append(el)
            except Exception:
                continue

        def record_view(label_hint: str, block_text: str, raw_sessions: list[dict]) -> None:
            low_block = block_text.lower()
            if not raw_sessions or any(m in low_block for m in EMPTY_MARKERS):
                return

            # Sekme bazlı saat+format imzası (gün etiketi dahil değil, kopya tespiti için)
            signature = "|".join(f"{s['time']}@{s['format']}" for s in raw_sessions)
            for s in raw_sessions:
                raw_id = f"{TARGET_CINEMA}|{label_hint}|{s['time']}|{s['format']}"
                sid = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]
                if sid not in seen_keys:
                    seen_keys.add(sid)
                    found.append(
                        {
                            "id": sid,
                            "day": label_hint,
                            "time": s["time"],
                            "format": s["format"],
                            "sig": signature,
                        }
                    )

        initial_body = page.locator("body").inner_text()
        prev_block, initial_sessions = extract_target_block_text(initial_body)
        record_view("aktif-sekme", prev_block, initial_sessions)
        prev_sig = "|".join(f"{s['time']}@{s['format']}" for s in initial_sessions)

        for tab in candidate_tabs[:10]:
            try:
                label = (tab.inner_text() or "").strip().replace("\n", " ")
                tab.click(timeout=3000)

                # İçeriğin gerçekten değişip değişmediğini kısa aralıklarla kontrol et
                changed = False
                curr_block = ""
                curr_sessions = []
                for _ in range(6):
                    page.wait_for_timeout(500)
                    body_now = page.locator("body").inner_text()
                    curr_block, curr_sessions = extract_target_block_text(body_now)
                    curr_sig = "|".join(f"{s['time']}@{s['format']}" for s in curr_sessions)
                    if curr_block != prev_block:
                        changed = True
                        break

                if not changed:
                    continue

                # Önceki sekmenin birebir aynı seans listesi yeni güne kopyalanmışsa atla
                curr_sig = "|".join(f"{s['time']}@{s['format']}" for s in curr_sessions)
                if curr_sig and curr_sig == prev_sig and label.lower() not in ("bugün", "aktif-sekme"):
                    continue

                prev_block = curr_block
                prev_sig = curr_sig
                record_view(label, curr_block, curr_sessions)
            except Exception:
                continue

        browser.close()

    return found


def main() -> None:
    seen = json.loads(SEEN_FILE.read_text(encoding="utf-8")) if SEEN_FILE.exists() else []
    seen_ids = {item["id"] if isinstance(item, dict) else item for item in seen}

    current = collect_sessions()
    new_items = [item for item in current if item["id"] not in seen_ids]

    if not seen_ids and current:
        lines_msg = [f"• {x['day']} — <b>{x['time']}</b> ({x['format']})" for x in current[:20]]
        send_telegram(
            "🎬 <b>Takip Başladı</b>\n"
            "Dune: Çöl Gezegeni Bölüm Üç — Marmara Forum IMAX\n\n"
            + "\n".join(lines_msg)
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

    merged = {(x["id"] if isinstance(x, dict) else x): x for x in seen}
    for item in current:
        merged[item["id"]] = item

    SEEN_FILE.write_text(
        json.dumps(list(merged.values()), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
