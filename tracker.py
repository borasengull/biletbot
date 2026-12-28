import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright

TARGETS_FILE = Path(os.environ.get("TARGETS_FILE", "targets.json"))
SEEN_FILE = Path(os.environ.get("SEEN_FILE", "seen_sessions.json"))
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):[0-5]\d\b")

WCZ_OTHER_CINEMAS = (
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

DUNE_TITLES = (
    "Dune: Çöl Gezegeni Bölüm Üç",
    "Dune: Part Three",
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


def make_session_id(source: str, cinema: str, day: str, time_str: str, fmt: str) -> str:
    raw_id = f"{source}|{cinema.lower()}|{day.lower()}|{time_str}|{fmt.lower()}"
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]


def wcz_is_cinema_header(low: str, target_cinema: str) -> str | None:
    if target_cinema in low and ("world cinezone" in low or "bakırköy" in low or len(low) < 60):
        return "target"
    for name in WCZ_OTHER_CINEMAS:
        if name in low and ("world cinezone" in low or len(low) < 60):
            return "other"
    if (
        low.startswith("gece yarısından sonra")
        or low.startswith("diğer filmler")
        or low.startswith("sık sorulan sorular")
    ):
        return "stop"
    return None


def wcz_extract_target_block(body_text: str, target_cinema: str, target_format: str) -> tuple[str, list[dict]]:
    lines = [line.strip() for line in body_text.splitlines() if line.strip()]
    in_target = False
    current_cinema = ""
    captured_lines = []
    sessions = []

    for i, line in enumerate(lines):
        low = line.lower()
        header_type = wcz_is_cinema_header(low, target_cinema)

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
                if any(k in low for k in WCZ_OTHER_CINEMAS) or any(k in context.lower() for k in WCZ_OTHER_CINEMAS):
                    continue
                if target_format in context.lower() or target_format in current_cinema.lower():
                    sessions.append({"time": line, "format": context})

    return "\n".join(captured_lines), sessions


def fetch_worldcinezone(browser, target: dict) -> list[dict]:
    found = []
    seen_keys = set()
    source = target["source"]
    cinema_display = target["cinema"]
    target_cinema = cinema_display.lower()
    target_format = target.get("format", "IMAX").lower()
    url = target["url"]

    page = browser.new_page(viewport={"width": 1366, "height": 900})
    try:
        page.goto(url, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(1500)

        for selector in [
            f"button:has-text('{cinema_display}')",
            f"a:has-text('{cinema_display}')",
            f"[role='tab']:has-text('{cinema_display}')",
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
            for s in raw_sessions:
                sid = make_session_id(source, cinema_display, label_hint, s["time"], s["format"])
                if sid not in seen_keys:
                    seen_keys.add(sid)
                    found.append(
                        {
                            "id": sid,
                            "source": source,
                            "cinema": cinema_display,
                            "day": label_hint,
                            "time": s["time"],
                            "format": s["format"],
                            "url": url,
                        }
                    )

        initial_body = page.locator("body").inner_text()
        prev_block, initial_sessions = wcz_extract_target_block(initial_body, target_cinema, target_format)
        record_view("aktif-sekme", prev_block, initial_sessions)
        prev_sig = "|".join(f"{s['time']}@{s['format']}" for s in initial_sessions)

        for tab in candidate_tabs[:10]:
            try:
                label = (tab.inner_text() or "").strip().replace("\n", " ")
                tab.click(timeout=3000)

                changed = False
                curr_block = ""
                curr_sessions = []
                for _ in range(6):
                    page.wait_for_timeout(500)
                    body_now = page.locator("body").inner_text()
                    curr_block, curr_sessions = wcz_extract_target_block(body_now, target_cinema, target_format)
                    if curr_block != prev_block:
                        changed = True
                        break

                if not changed:
                    continue

                curr_sig = "|".join(f"{s['time']}@{s['format']}" for s in curr_sessions)
                if curr_sig and curr_sig == prev_sig and label.lower() not in ("bugün", "aktif-sekme"):
                    continue

                prev_block = curr_block
                prev_sig = curr_sig
                record_view(label, curr_block, curr_sessions)
            except Exception:
                continue
    finally:
        page.close()

    return found


def dismiss_cookie_banner(page) -> None:
    selectors = [
        "button:has-text('Tümüne izin ver')",
        "button:has-text('Seçime izin ver')",
        "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
        "#onetrust-accept-btn-handler",
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=1500):
                loc.click(timeout=2500)
                page.wait_for_timeout(1200)
                break
        except Exception:
            continue

    try:
        page.evaluate(
            """() => {
                for (const id of ['CybotCookiebotDialog', 'CybotCookiebotDialogBodyUnderlay']) {
                    const el = document.getElementById(id);
                    if (el) el.remove();
                }
            }"""
        )
    except Exception:
        pass


def click_first_visible(page, text: str, max_try: int = 8, wait_ms: int = 2000) -> bool:
    candidates = page.get_by_text(text, exact=False)
    count = candidates.count()
    for idx in range(min(count, max_try)):
        el = candidates.nth(idx)
        try:
            if el.is_visible(timeout=1000):
                el.scroll_into_view_if_needed(timeout=1500)
                el.click(timeout=2500)
                page.wait_for_timeout(wait_ms)
                return True
        except Exception:
            continue
    return False


def fetch_paribu_cineverse(browser, targets: list[dict]) -> list[dict]:
    """Paribu Cineverse biletleme sayfasında salon ve Dune filmini seçip IMAX seanslarını okur."""
    found = []
    seen_keys = set()
    if not targets:
        return found

    url = targets[0]["url"]
    page = browser.new_page(viewport={"width": 1366, "height": 900})
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)
        dismiss_cookie_banner(page)
        page.wait_for_timeout(2500)

        for target in targets:
            source = target["source"]
            cinema_display = target["cinema"]
            target_format = target.get("format", "IMAX").lower()

            cinema_clicked = click_first_visible(page, cinema_display, wait_ms=2500)
            film_clicked = False
            for title in DUNE_TITLES:
                if click_first_visible(page, title, wait_ms=2500):
                    film_clicked = True
                    break

            imax_clicked = False
            for fmt_label in ("IMAX", "Imax"):
                try:
                    loc = page.get_by_text(fmt_label, exact=True).first
                    if loc.is_visible(timeout=800):
                        loc.click(timeout=1500)
                        page.wait_for_timeout(1500)
                        imax_clicked = True
                        break
                except Exception:
                    continue

            print(
                f"[Paribu] {cinema_display} -> salon: {cinema_clicked} | "
                f"Dune: {film_clicked} | IMAX filtresi: {imax_clicked}"
            )

            body_text = page.locator("body").inner_text()
            lines = [line.strip() for line in body_text.splitlines() if line.strip()]

            # Tarih sekmelerini topla
            day_tabs = []
            for loc in page.locator("button, [role='tab'], div, span").all():
                try:
                    txt = (loc.inner_text() or "").strip()
                    if (
                        len(txt) <= 24
                        and re.search(
                            r"\b(Bugün|Yarın|\d{1,2}\s+(Oca|Şub|Mar|Nis|May|Haz|Tem|Ağu|Eyl|Eki|Kas|Ara))\b",
                            txt,
                            re.I,
                        )
                        and loc.is_visible(timeout=400)
                    ):
                        day_tabs.append((txt, loc))
                except Exception:
                    continue

            snapshots = [("aktif", lines)]
            for label, loc in day_tabs[:6]:
                try:
                    loc.click(timeout=1800)
                    page.wait_for_timeout(1200)
                    snap_lines = [ln.strip() for ln in page.locator("body").inner_text().splitlines() if ln.strip()]
                    snapshots.append((label.replace("\n", " "), snap_lines))
                except Exception:
                    continue

            cinema_sessions = 0
            for day_label, snap_lines in snapshots:
                page_has_imax = any(target_format in ln.lower() for ln in snap_lines)
                for i, line in enumerate(snap_lines):
                    times_in_line = TIME_RE.findall(line)
                    if not times_in_line:
                        continue
                    # Saat içeren satırda 24 saatlik gerçek seans saatlerini al
                    for match in TIME_RE.finditer(line):
                        t_str = match.group(0)
                        context = " ".join(snap_lines[max(0, i - 3) : i + 3])
                        if imax_clicked or (target_format in context.lower()) or page_has_imax:
                            sid = make_session_id(source, cinema_display, day_label, t_str, "IMAX")
                            if sid not in seen_keys:
                                seen_keys.add(sid)
                                cinema_sessions += 1
                                found.append(
                                    {
                                        "id": sid,
                                        "source": source,
                                        "cinema": cinema_display,
                                        "day": day_label,
                                        "time": t_str,
                                        "format": target.get("format", "IMAX"),
                                        "url": url,
                                    }
                                )

            print(f"[Paribu] {cinema_display} IMAX seans sayısı: {cinema_sessions}")

            if cinema_sessions == 0:
                time_lines = [ln for ln in lines if TIME_RE.search(ln)]
                print(f"[Paribu debug] {cinema_display} saat içeren satırlar:", time_lines[:15])
                if not time_lines:
                    print(f"[Paribu debug] {cinema_display} son 15 satır:", lines[-15:])
    except Exception as e:
        print(f"[Paribu Cineverse uyarı] Sayfa okunamadı: {e}")
    finally:
        page.close()

    return found


def main() -> None:
    if not TARGETS_FILE.exists():
        raise FileNotFoundError(f"Hedef dosyası bulunamadı: {TARGETS_FILE}")

    targets = json.loads(TARGETS_FILE.read_text(encoding="utf-8"))
    seen = json.loads(SEEN_FILE.read_text(encoding="utf-8")) if SEEN_FILE.exists() else []
    seen_ids = {item["id"] if isinstance(item, dict) else item for item in seen}

    current = []
    wcz_targets = [t for t in targets if t.get("source") == "worldcinezone"]
    paribu_targets = [t for t in targets if t.get("source") == "paribu_cineverse"]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for t in wcz_targets:
            try:
                res = fetch_worldcinezone(browser, t)
                print(f"[WCZ] {t['cinema']}: {len(res)} seans bulundu.")
                current.extend(res)
            except Exception as e:
                print(f"[WCZ hata] {t['cinema']}: {e}")

        if paribu_targets:
            res_p = fetch_paribu_cineverse(browser, paribu_targets)
            print(f"[Paribu] Toplam {len(res_p)} seans bulundu.")
            current.extend(res_p)

        browser.close()

    new_items = [item for item in current if item["id"] not in seen_ids]

    if new_items:
        grouped: dict[str, list[dict]] = {}
        for item in new_items:
            key = f"{item['cinema']}"
            grouped.setdefault(key, []).append(item)

        blocks = []
        for cinema_name, items in grouped.items():
            lines_msg = [f"• {x['day']} — <b>{x['time']}</b> ({x['format']})" for x in items[:15]]
            link = items[0]["url"]
            blocks.append(
                f"🎬 <b>{cinema_name}</b>\n"
                + "\n".join(lines_msg)
                + f'\n<a href="{link}">Bilet / Seans Sayfası</a>'
            )

        header = "🚨 <b>Yeni IMAX Seansı Açıldı!</b>" if seen_ids else "🎬 <b>Çoklu Takip Güncellendi</b>"
        send_telegram(header + "\n\n" + "\n\n".join(blocks))

    merged = {(x["id"] if isinstance(x, dict) else x): x for x in seen}
    for item in current:
        merged[item["id"]] = item

    SEEN_FILE.write_text(
        json.dumps(list(merged.values()), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
