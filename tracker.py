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


def click_card_by_text(page, needle: str, wait_ms: int = 2000) -> bool:
    clicked = page.evaluate(
        """(targetText) => {
            const needle = targetText.toLowerCase();
            const candidates = Array.from(document.querySelectorAll('div, li, button, a, label'));
            let best = null;
            let bestLen = Infinity;
            for (const el of candidates) {
                const txt = (el.innerText || '').trim();
                const low = txt.toLowerCase();
                if (!low.includes(needle)) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 120 || r.height < 40 || txt.length > 350) continue;
                if (txt.length < bestLen) {
                    best = el;
                    bestLen = txt.length;
                }
            }
            if (!best) return false;
            best.scrollIntoView({ block: 'center' });
            best.click();
            return true;
        }""",
        needle,
    )
    if clicked:
        page.wait_for_timeout(wait_ms)
    return bool(clicked)


def get_right_panel_container_and_days(page) -> tuple[str, list[dict]]:
    return page.evaluate(
        """() => {
            const candidates = Array.from(document.querySelectorAll('div, section, aside'));
            let headerEl = null;
            for (const el of candidates) {
                const t = (el.innerText || '').trim();
                const r = el.getBoundingClientRect();
                if (r.x > 650 && t === 'Tarih ve Seans Seçimi') {
                    headerEl = el;
                    break;
                }
            }

            let container = null;
            if (headerEl) {
                let p = headerEl.parentElement;
                for (let i = 0; i < 6 && p; i++) {
                    const r = p.getBoundingClientRect();
                    const t = (p.innerText || '').trim();
                    if (r.width > 220 && r.height > 200 && t.length > 80 && t.length < 5000) {
                        container = p;
                        break;
                    }
                    p = p.parentElement;
                }
            }

            if (!container) {
                const rightBlocks = candidates
                    .filter((el) => {
                        const r = el.getBoundingClientRect();
                        const t = (el.innerText || '').trim();
                        return r.x > 750 && r.width > 200 && r.height > 200 && t.length > 80 && t.length < 5000;
                    })
                    .sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
                container = rightBlocks[0] || null;
            }

            if (!container) return ['', []];

            const cr = container.getBoundingClientRect();
            const dayPattern = /^\\d{1,2}\\s+(Oca|Şub|Mar|Nis|May|Haz|Tem|Ağu|Eyl|Eki|Kas|Ara|Aralık)(\\s+(Pzt|Sal|Çar|Per|Cum|Cmt|Paz|Pazartesi|Salı|Çarşamba|Perşembe|Cuma|Cumartesi|Pazar))?$/i;
            const days = [];
            const seenLabels = new Set();

            const els = Array.from(container.querySelectorAll('button, div, a, label'));
            for (const el of els) {
                const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                if (!dayPattern.test(txt)) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 45 || r.width > 220 || r.height < 30 || r.height > 140) continue;
                if (r.top - cr.top > 260) continue;
                // En dar (yaprak) tarih kutusunu al
                const hasChildDay = Array.from(el.querySelectorAll('*')).some((ch) => {
                    const ct = (ch.innerText || '').trim().replace(/\\s+/g, ' ');
                    return ct === txt && ch !== el;
                });
                if (hasChildDay) continue;
                if (!seenLabels.has(txt)) {
                    seenLabels.add(txt);
                    days.push({ label: txt, x: r.left + r.width / 2, y: r.top + r.height / 2 });
                }
            }
            days.sort((a, b) => a.x - b.x);
            return [container.innerText || '', days];
        }"""
    )


def extract_imax_from_right_panel(
    page, source: str, cinema_display: str, day_label: str, url: str, target_format: str, seen_keys: set
) -> list[dict]:
    items = []
    panel_data = page.evaluate(
        """(targetFmt) => {
            const candidates = Array.from(document.querySelectorAll('div, section, aside'));
            let headerEl = null;
            for (const el of candidates) {
                const t = (el.innerText || '').trim();
                const r = el.getBoundingClientRect();
                if (r.x > 650 && t === 'Tarih ve Seans Seçimi') {
                    headerEl = el;
                    break;
                }
            }

            let container = null;
            if (headerEl) {
                let p = headerEl.parentElement;
                for (let i = 0; i < 6 && p; i++) {
                    const r = p.getBoundingClientRect();
                    const t = (p.innerText || '').trim();
                    if (r.width > 220 && r.height > 200 && t.length > 80 && t.length < 5000) {
                        container = p;
                        break;
                    }
                    p = p.parentElement;
                }
            }
            if (!container) return [];

            const cr = container.getBoundingClientRect();
            const fmtRegex = /\\b(IMAX|GOLD\\s*CLASS|4DX|SCREENX|STARIUM|D-BOX|MPX|KYTECH|2D|3D)\\b/i;

            // Format başlıklarının dikey konumlarını topla
            const formatMarkers = [];
            const allEls = Array.from(container.querySelectorAll('div, span, p, img, svg, [aria-label], [title]'));
            for (const el of allEls) {
                const r = el.getBoundingClientRect();
                if (r.height === 0 || r.width === 0) continue;
                const meta = [
                    el.innerText || '',
                    el.getAttribute('alt') || '',
                    el.getAttribute('aria-label') || '',
                    el.getAttribute('title') || '',
                    el.getAttribute('src') || '',
                ].join(' ').replace(/\\s+/g, ' ').trim();
                if (!meta || meta.length > 120) continue;
                const m = meta.match(fmtRegex);
                if (m) {
                    const fmtName = m[1].toUpperCase().replace(/\\s+/g, ' ');
                    const alty = /ALTY/i.test(meta) ? ' ALTY' : '';
                    formatMarkers.push({
                        top: r.top,
                        bottom: r.bottom,
                        fmt: `${fmtName}${alty}`.trim(),
                    });
                }
            }

            const entries = [];
            const timeEls = Array.from(container.querySelectorAll('button, a, span, div')).filter((el) => {
                if (el.children.length > 1) return false;
                const t = (el.innerText || '').trim();
                if (!/^([01]?\\d|2[0-3]):[0-5]\\d$/.test(t)) return false;
                const r = el.getBoundingClientRect();
                return r.top - cr.top > 110;
            });

            for (const el of timeEls) {
                const t = (el.innerText || '').trim();
                const r = el.getBoundingClientRect();
                const cy = r.top + r.height / 2;

                // Bu saatin üstünde kalan en yakın format başlığını bul
                let bestFmt = '';
                let bestDist = Infinity;
                for (const fm of formatMarkers) {
                    if (fm.top <= cy + 8) {
                        const dist = cy - fm.top;
                        if (dist < bestDist) {
                            bestDist = dist;
                            bestFmt = fm.fmt;
                        }
                    }
                }

                // Aynı satırdaki/karttaki format rozeti varsa öncelik ver
                let rowFmt = '';
                let p = el.parentElement;
                for (let i = 0; i < 3 && p && p !== container; i++) {
                    const pMeta = Array.from(p.querySelectorAll('img, svg, [aria-label], [title], span')).map((m) =>
                        `${m.innerText || ''} ${m.getAttribute('alt') || ''} ${m.getAttribute('aria-label') || ''} ${m.getAttribute('title') || ''} ${m.getAttribute('src') || ''}`
                    ).join(' ');
                    const rm = pMeta.match(fmtRegex);
                    if (rm) {
                        rowFmt = rm[1].toUpperCase().replace(/\\s+/g, ' ');
                        break;
                    }
                    p = p.parentElement;
                }

                const finalFmt = rowFmt || bestFmt || '';
                if (finalFmt.toLowerCase().includes(targetFmt)) {
                    entries.push({ time: t, fmt: finalFmt });
                }
            }
            return entries;
        }""",
        target_format,
    )

    for entry in panel_data:
        t_str = entry.get("time", "")
        fmt = entry.get("fmt", "IMAX")
        if not t_str:
            continue
        sid = make_session_id(source, cinema_display, day_label, t_str, fmt)
        if sid not in seen_keys:
            seen_keys.add(sid)
            items.append(
                {
                    "id": sid,
                    "source": source,
                    "cinema": cinema_display,
                    "day": day_label,
                    "time": t_str,
                    "format": fmt,
                    "url": url,
                }
            )
    return items


def fetch_paribu_cineverse(browser, targets: list[dict]) -> list[dict]:
    found = []
    seen_keys = set()
    if not targets:
        return found

    url = targets[0]["url"]
    page = browser.new_page(viewport={"width": 1440, "height": 960})
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)
        dismiss_cookie_banner(page)
        page.wait_for_timeout(2000)

        for target in targets:
            source = target["source"]
            cinema_display = target["cinema"]
            target_format = target.get("format", "IMAX").lower()

            film_clicked = False
            for title in DUNE_TITLES:
                if click_card_by_text(page, title, wait_ms=1500):
                    film_clicked = True
                    break

            cinema_clicked = click_card_by_text(page, cinema_display, wait_ms=2200)
            if not cinema_clicked:
                short_name = cinema_display.replace("Paribu Cineverse", "").strip()
                cinema_clicked = click_card_by_text(page, short_name, wait_ms=2200)

            _, day_info = get_right_panel_container_and_days(page)
            day_labels = [d["label"] for d in day_info]
            cinema_items = []

            if day_info:
                for d in day_info[:7]:
                    try:
                        page.mouse.click(d["x"], d["y"])
                        page.wait_for_timeout(1300)
                        cinema_items.extend(
                            extract_imax_from_right_panel(
                                page, source, cinema_display, d["label"], url, target_format, seen_keys
                            )
                        )
                    except Exception:
                        continue
            else:
                cinema_items.extend(
                    extract_imax_from_right_panel(
                        page, source, cinema_display, "Aktif Gün", url, target_format, seen_keys
                    )
                )

            print(
                f"[Paribu] {cinema_display} -> film: {film_clicked} | salon: {cinema_clicked} | "
                f"günler: {day_labels} | IMAX: {len(cinema_items)}"
            )
            found.extend(cinema_items)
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
