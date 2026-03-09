import asyncio
import csv
import json
import re
from urllib.parse import quote

from playwright.async_api import TimeoutError as PWTimeout, async_playwright

from ..browser import ensure_chrome_running
from ..config import CDP_URL, DETAIL_BASE, DETAIL_EXPORT_FIELDNAMES, FIELDNAMES, START_URL
from ..storage import SessionStore, now_iso
from .base import PlatformRunner

TABLE_ID = "ctl04_ctlGridAcikIslerListeDetail"
TABLE_SEL = f"table#{TABLE_ID}"
NEXT_BTN = "#ctl04_ctlDataPagerDetay_btnNext"
PAGE_INPUT = "#ctl04_ctlDataPagerDetay_txtCurrentPage"
SEARCH_BTN = "#ctl04_ctlAcikIsPageCommand_CommandItem_Search"

TR_TRANSLATION = str.maketrans(
    {
        "Ç": "c",
        "ç": "c",
        "Ğ": "g",
        "ğ": "g",
        "İ": "i",
        "I": "i",
        "ı": "i",
        "Ö": "o",
        "ö": "o",
        "Ş": "s",
        "ş": "s",
        "Ü": "u",
        "ü": "u",
    }
)


def clean(value: str) -> str:
    return " ".join((value or "").replace("\xa0", " ").split())


def normalize_lookup_text(value: str) -> str:
    value = clean(value).translate(TR_TRANSLATION).casefold()
    return re.sub(r"\s+", " ", value)


def build_detail_url(ui_id: str, isyeri_turu: str) -> str:
    return f"{DETAIL_BASE}?uiID={ui_id}&isyeriTuru={quote(isyeri_turu)}"


class IskurPlatform(PlatformRunner):
    name = "iskur"

    def __init__(self, store: SessionStore) -> None:
        self.store = store

    def prepare_session(self, session_id: str, session: dict) -> None:
        asyncio.run(self._prepare_async(session_id, session))

    def run_session(self, session_id: str, session: dict) -> None:
        asyncio.run(self._run_async(session_id, session))

    def supports_detail_collection(self) -> bool:
        return True

    def prepare_detail_collection(self, session_id: str, session: dict) -> None:
        asyncio.run(self._prepare_detail_async(session_id, session))

    def collect_details(self, session_id: str, session: dict) -> None:
        asyncio.run(self._collect_details_async(session_id, session))

    async def _prepare_async(self, session_id: str, session: dict) -> None:
        self.store.update_session(
            session_id,
            status="preparing_browser",
            message="Chrome hazırlanıyor ve İŞKUR sayfası açılıyor.",
        )

        launched_now = ensure_chrome_running()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)

            await page.goto(START_URL, wait_until="domcontentloaded")
            await page.bring_to_front()

            unsupported = session.get("unsupported_platforms", [])
            note = ""
            if unsupported:
                note = f" Şimdilik aktif olmayan platformlar: {', '.join(unsupported)}."

            self.store.update_session(
                session_id,
                status="awaiting_login",
                message="Açılan pencerede İŞKUR girişinizi yapın, sonra panelden aramayı başlatın." + note,
            )

    async def _run_async(self, session_id: str, session: dict) -> None:
        self.store.update_session(
            session_id,
            status="running",
            message="İŞKUR filtreleri hazırlanıyor.",
        )

        launched_now = ensure_chrome_running()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)

            await page.goto(START_URL, wait_until="domcontentloaded")
            await page.bring_to_front()
            await self._apply_search_form(page, session["preferences"])

            self.store.update_session(
                session_id,
                status="running",
                message="Arama formu dolduruldu. Sorgu gönderiliyor.",
            )

            await self._submit_search(page)

            output_path = self.store.csv_path(session_id, self.name)
            with output_path.open("w", newline="", encoding="utf-8") as handle:
                csv.DictWriter(handle, fieldnames=FIELDNAMES).writeheader()

            if await page.locator(TABLE_SEL).count() == 0:
                self.store.update_session(
                    session_id,
                    status="completed",
                    message="Sonuç tablosu oluşmadı. Sonuç bulunamadı veya sayfa yapısı değişti.",
                    results_count=0,
                )
                return

            await self._wait_grid(page)

            seen = set()
            max_pages = int(session["preferences"]["max_pages"])

            for page_index in range(1, max_pages + 1):
                rows = await self._extract_rows(page)
                new_count = 0

                with output_path.open("a", newline="", encoding="utf-8") as handle:
                    writer = csv.DictWriter(handle, fieldnames=FIELDNAMES)

                    for row in rows:
                        key = (row["ilan_no"], row["title"], row["employer"])
                        if key in seen:
                            continue

                        seen.add(key)
                        new_count += 1
                        writer.writerow({"ts": now_iso(), **row})

                self.store.update_session(
                    session_id,
                    status="running",
                    message=f"Sayfa {page_index} işlendi. Bu sayfada {new_count} yeni kayıt alındı.",
                    results_count=len(seen),
                )

                print(
                    f"[OK] Session {session_id} Sayfa {page_index} -> "
                    f"{len(rows)} satır. new={new_count} unique={len(seen)}"
                )

                if not await self._click_next(page):
                    print(f"[DONE] Session {session_id} Sonraki sayfa yok / son sayfa.")
                    break

            self.store.update_session(
                session_id,
                status="completed",
                message=f"İŞKUR araması tamamlandı. {len(seen)} benzersiz ilan kaydedildi.",
                results_count=len(seen),
            )

    async def _prepare_detail_async(self, session_id: str, session: dict) -> None:
        self.store.update_session(
            session_id,
            detail_status="preparing_browser",
            detail_message="Chrome hazırlanıyor ve İŞKUR giriş sayfası açılıyor.",
        )

        launched_now = ensure_chrome_running()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)
            await page.goto(START_URL, wait_until="domcontentloaded")
            await page.bring_to_front()

        self.store.update_session(
            session_id,
            detail_status="awaiting_login",
            detail_message="Açılan pencerede İŞKUR girişinizi yapın, ardından panelden detay toplamayı başlatın.",
        )

    async def _collect_details_async(self, session_id: str, session: dict) -> None:
        source_rows = self.store.read_results(session_id)
        detail_rows = [row for row in source_rows if clean(row.get("detail_url", ""))]
        detail_json_path = self.store.detail_json_path(session_id, self.name)
        detail_csv_path = self.store.detail_csv_path(session_id, self.name)

        self._write_detail_json(detail_json_path, [])
        self._reset_detail_csv(detail_csv_path)

        if not source_rows:
            self.store.update_session(
                session_id,
                detail_status="completed",
                detail_message="Bu session için önce arama sonuçları oluşturulmalı.",
                detail_results_count=0,
            )
            return

        if not detail_rows:
            self.store.update_session(
                session_id,
                detail_status="completed",
                detail_message="Seçili session içinde ziyaret edilecek detay bağlantısı bulunamadı.",
                detail_results_count=0,
            )
            return

        self.store.update_session(
            session_id,
            detail_status="running",
            detail_message=f"{len(detail_rows)} ilan için detay toplama başlatıldı.",
            detail_results_count=0,
        )

        launched_now = ensure_chrome_running()
        collected: list[dict] = []

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)
            try:
                await page.goto(START_URL, wait_until="domcontentloaded", timeout=30000)
            except PWTimeout:
                pass

            try:
                await page.bring_to_front()
            except Exception:
                pass

            for index, row in enumerate(detail_rows, start=1):
                label = clean(row.get("title", "")) or clean(row.get("ilan_no", "")) or f"İlan {index}"
                self.store.update_session(
                    session_id,
                    detail_status="running",
                    detail_message=f"{index}/{len(detail_rows)} işleniyor: {label}",
                    detail_results_count=len(collected),
                )

                record = await self._collect_detail_record(page, row)
                collected.append(record)
                self._append_detail_csv(detail_csv_path, record)
                self._write_detail_json(detail_json_path, collected)

                if record["detail_error"]:
                    message = f"{index}/{len(detail_rows)} işlendi, hata not edildi: {label}"
                else:
                    message = f"{index}/{len(detail_rows)} ilan detayı kaydedildi: {label}"

                self.store.update_session(
                    session_id,
                    detail_status="running",
                    detail_message=message,
                    detail_results_count=len(collected),
                )

        self.store.update_session(
            session_id,
            detail_status="completed",
            detail_message=f"İlan detayları tamamlandı. {len(collected)} kayıt JSON ve CSV olarak kaydedildi.",
            detail_results_count=len(collected),
        )

    async def _pick_page(self, browser, prefer_new: bool = False):
        for _ in range(20):
            if browser.contexts:
                context = browser.contexts[0]
                pages = list(context.pages)
                if prefer_new:
                    return await context.new_page()
                for page in reversed(pages):
                    try:
                        if START_URL.lower() in (page.url or "").lower():
                            return page
                    except Exception:
                        pass

                if pages:
                    return pages[-1]

            await asyncio.sleep(0.15)

        if browser.contexts:
            context = browser.contexts[0]
            return await context.new_page()

        return await browser.new_page()

    async def _wait_grid(self, page) -> None:
        await page.wait_for_selector(TABLE_SEL, state="visible", timeout=30000)
        await page.wait_for_selector(f"{TABLE_SEL} tr td", timeout=30000)

    async def _current_page_no(self, page) -> int:
        locator = page.locator(PAGE_INPUT)
        if await locator.count() == 0:
            return -1

        value = await locator.get_attribute("value")
        try:
            return int(value)
        except Exception:
            return -1

    async def _first_row_key(self, page) -> str:
        anchor = page.locator(f"{TABLE_SEL} tr td a").first
        if await anchor.count() == 0:
            return ""
        return clean(await anchor.inner_text())

    async def _parse_uiid_and_isyeri_from_row(self, tr) -> tuple[str, str]:
        anchor = tr.locator("td").first.locator("a").first
        if await anchor.count() == 0:
            return "", ""

        onclick = await anchor.get_attribute("onclick") or ""
        href = await anchor.get_attribute("href") or ""
        haystack = f"{onclick} {href}"

        match = re.search(r"PopupJobDetails\(\s*'(\d+)'\s*,\s*'([^']+)'\s*,", haystack)
        if not match:
            return "", ""

        return match.group(1), match.group(2)

    async def _extract_rows(self, page) -> list[dict]:
        rows = []
        trs = page.locator(f"{TABLE_SEL} tr")
        count = await trs.count()

        for index in range(count):
            tr = trs.nth(index)

            if await tr.locator("th").count() > 0:
                continue

            tds = tr.locator("td")
            if await tds.count() < 3:
                continue

            left = tds.nth(0)
            middle = tds.nth(1)
            right = tds.nth(2)

            title = clean(await left.locator("a").first.inner_text()) if await left.locator("a").count() else ""
            employer = (
                clean(await left.locator("span[id*='ctlIsverenDL']").first.inner_text())
                if await left.locator("span[id*='ctlIsverenDL']").count()
                else ""
            )
            workplace = clean(await middle.inner_text())

            ui_id, isyeri_turu = await self._parse_uiid_and_isyeri_from_row(tr)
            detail_url = build_detail_url(ui_id, isyeri_turu) if ui_id and isyeri_turu else ""

            ilan_no_visible = clean(await right.locator("a").first.inner_text()) if await right.locator("a").count() else ""
            ilan_no = ui_id or ilan_no_visible

            deadline = (
                clean(await right.locator("span[title='Son Başvuru Tarihi']").first.inner_text())
                if await right.locator("span[title='Son Başvuru Tarihi']").count()
                else ""
            )
            remaining = (
                clean(await right.locator("span[title='İlan Bitimine Kalan Süre']").first.inner_text())
                if await right.locator("span[title='İlan Bitimine Kalan Süre']").count()
                else ""
            )

            if not (ilan_no or title or employer):
                continue

            rows.append(
                {
                    "title": title,
                    "employer": employer,
                    "workplace": workplace,
                    "ilan_no": ilan_no,
                    "ilan_no_visible": ilan_no_visible,
                    "isyeri_turu": isyeri_turu,
                    "deadline": deadline,
                    "remaining": remaining,
                    "detail_url": detail_url,
                }
            )

        return rows

    async def _click_next(self, page) -> bool:
        button = page.locator(NEXT_BTN)
        if await button.count() == 0 or not await button.is_visible():
            return False

        before_page = await self._current_page_no(page)
        before_key = await self._first_row_key(page)

        await button.click()

        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except PWTimeout:
            pass

        try:
            await page.wait_for_function(
                """(payload) => {
                    const el = document.querySelector(payload.selector);
                    if (!el) return false;
                    const current = parseInt(el.value || "-1", 10);
                    return current !== payload.before && current > 0;
                }""",
                arg={"selector": PAGE_INPUT, "before": before_page},
                timeout=30000,
            )
        except PWTimeout:
            pass

        try:
            await page.wait_for_function(
                """(payload) => {
                    const el = document.querySelector(payload.selector);
                    if (!el) return false;
                    const current = (el.textContent || "").replace(/\\s+/g, " ").trim();
                    return current.length > 0 && current !== payload.before;
                }""",
                arg={"selector": f"{TABLE_SEL} tr td a", "before": before_key},
                timeout=30000,
            )
        except PWTimeout:
            pass

        await self._wait_grid(page)
        after_page = await self._current_page_no(page)
        return after_page != before_page and after_page > 0

    async def _read_select_options(self, page, selector: str) -> list[dict]:
        return await page.locator(f"{selector} option").evaluate_all(
            """(nodes) => nodes.map((node) => ({
                value: node.value,
                label: (node.textContent || "").trim()
            }))"""
        )

    async def _select_option_by_label(self, page, selector: str, label: str) -> None:
        if not label:
            return

        expected = normalize_lookup_text(label)
        options = await self._read_select_options(page, selector)
        if not options:
            raise RuntimeError(f"{selector} seçenekleri okunamadı.")

        chosen = None
        for option in options:
            option_label = normalize_lookup_text(option["label"])
            if option["value"] and option_label == expected:
                chosen = option
                break

        if not chosen:
            for option in options:
                option_label = normalize_lookup_text(option["label"])
                if option["value"] and expected and expected in option_label:
                    chosen = option
                    break

        if not chosen:
            raise RuntimeError(f"'{label}' değeri {selector} alanında bulunamadı.")

        await page.locator(selector).select_option(value=chosen["value"])

    async def _fill_text(self, page, selector: str, value: str) -> None:
        if not value:
            return

        locator = page.locator(selector)
        if await locator.count() == 0:
            return

        await locator.fill("")
        await locator.fill(value)

    async def _ensure_detail_area_open(self, page) -> None:
        details = page.locator("#detayliArama")
        if await details.count() == 0:
            return

        classes = await details.get_attribute("class") or ""
        if "in" in classes:
            return

        toggle = page.locator("a[data-target='#detayliArama']").first
        if await toggle.count() == 0:
            return

        await toggle.click()
        await page.wait_for_timeout(450)

    async def _apply_search_form(self, page, prefs: dict) -> None:
        if "kamu" in normalize_lookup_text(prefs["employer_type"]):
            radio = page.locator("#ctl04_kamuRadio")
        else:
            radio = page.locator("#ctl04_ozelSektorRadio")

        if await radio.count() and not await radio.is_checked():
            await radio.check()
            await page.wait_for_timeout(200)

        await self._fill_text(page, "#ctl04_ctlArananMetin2", prefs["search_text"])

        if prefs["city"]:
            before_count = await page.locator("#ctl04_ctlIlce option").count()
            await self._select_option_by_label(page, "#ctl04_ctlIl", prefs["city"])
            try:
                await page.wait_for_function(
                    """(payload) => document.querySelectorAll(payload.selector + " option").length > payload.before""",
                    arg={"selector": "#ctl04_ctlIlce", "before": before_count},
                    timeout=10000,
                )
            except PWTimeout:
                pass
            await page.wait_for_timeout(300)

        if prefs["district"]:
            await self._select_option_by_label(page, "#ctl04_ctlIlce", prefs["district"])

        needs_detail = bool(prefs["company"]) or normalize_lookup_text(prefs["listing_age"]) != normalize_lookup_text("Tümü")
        if needs_detail:
            await self._ensure_detail_area_open(page)

        if prefs["company"]:
            await self._fill_text(page, "#ctl04_ctlIsyeriUnvan", prefs["company"])

        if normalize_lookup_text(prefs["listing_age"]) != normalize_lookup_text("Tümü"):
            await self._select_option_by_label(page, "#ctl04_ctlIlanTarihi", prefs["listing_age"])

    async def _submit_search(self, page) -> None:
        button = page.locator(SEARCH_BTN)
        if await button.count() == 0:
            raise RuntimeError("İŞKUR arama butonu bulunamadı.")

        try:
            async with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
                await button.click()
        except PWTimeout:
            pass

        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except PWTimeout:
            pass

        await page.wait_for_timeout(1200)

    async def _collect_detail_record(self, page, row: dict) -> dict:
        record = {field: clean(row.get(field, "")) for field in FIELDNAMES}
        record["detail_source_url"] = record.get("detail_url", "")
        record["detail_collected_at"] = now_iso()
        record["detail_title"] = ""
        record["detail_text"] = ""
        record["detail_error"] = ""
        record["detail_fields"] = {}
        record["detail_sections"] = []

        if not record["detail_source_url"]:
            record["detail_error"] = "Detay bağlantısı yok."
            return record

        try:
            try:
                await page.goto(record["detail_source_url"], wait_until="domcontentloaded", timeout=30000)
            except PWTimeout:
                pass

            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except PWTimeout:
                pass

            await page.wait_for_timeout(600)

            raw = await self._extract_detail_payload(page)
            record["detail_title"] = clean(raw.get("title", ""))
            record["detail_text"] = clean(raw.get("bodyText", ""))
            record["detail_fields"] = self._normalize_detail_fields(raw)
            record["detail_sections"] = self._normalize_detail_sections(raw)

            if not record["detail_text"]:
                record["detail_text"] = self._build_detail_text(
                    record["detail_title"],
                    record["detail_fields"],
                    record["detail_sections"],
                )
        except Exception as exc:
            record["detail_error"] = str(exc)

        return record

    async def _extract_detail_payload(self, page) -> dict:
        return await page.evaluate(
            r"""() => {
                const clean = (value) => (value || "")
                    .replace(/\u00a0/g, " ")
                    .replace(/\s+/g, " ")
                    .trim();

                const addPair = (target, seen, label, value) => {
                    const cleanLabel = clean(label);
                    const cleanValue = clean(value);
                    if (!cleanLabel || !cleanValue) return;
                    const key = `${cleanLabel}::${cleanValue}`;
                    if (seen.has(key)) return;
                    seen.add(key);
                    target.push({ label: cleanLabel, value: cleanValue });
                };

                const pairs = [];
                const pairSeen = new Set();
                const rows = Array.from(document.querySelectorAll("tr"));

                for (const tr of rows) {
                    const cells = Array.from(tr.querySelectorAll(":scope > th, :scope > td"));
                    if (!cells.length) continue;
                    if (cells.every((cell) => cell.tagName === "TH")) continue;

                    const texts = cells
                        .map((cell) => clean(cell.innerText))
                        .filter((value) => value);

                    if (!texts.length) continue;

                    let matched = false;
                    for (let index = 0; index + 2 < texts.length; index += 1) {
                        if (texts[index + 1] === ":" && texts[index + 2]) {
                            addPair(pairs, pairSeen, texts[index], texts[index + 2]);
                            matched = true;
                            index += 2;
                        }
                    }

                    if (matched) continue;

                    if (texts.length % 2 === 0 && texts.length <= 6) {
                        for (let index = 0; index < texts.length; index += 2) {
                            addPair(pairs, pairSeen, texts[index], texts[index + 1]);
                        }
                    }
                }

                const common = {};
                const selectors = [
                    ["İlan Başlığı", ".pageMenuHeader nobr"],
                    ["İşveren", "#ctl01_ctlIsIlanBilgileri_ctlOrtIsverenUnvan"],
                    ["Yayınlanma Tarihi", "#ctl01_ctlIsIlanBilgileri_ctlResmiGazete"],
                    ["Görüntülenme Sayısı", "#ctl01_ctlIsIlanBilgileri_ctlGoruntulenmeSayisi"],
                    ["Başvuru Sayısı", "#ctl01_ctlIsIlanBilgileri_ctlBasvuruSayisi"],
                    ["Çalışma Şekli", "#ctl01_ctlIsIlanBilgileri_ctlCalismaSekli"],
                    ["Son Başvuru Tarihi", "#ctl01_ctlIsIlanBilgileri_ctlSonBasvuruTarihi"],
                    ["İşveren Statüsü", "#ctl01_ctlIsIlanBilgileri_ctlIsverenStatusu"],
                    ["Pozisyon", "#ctl01_ctlIsIlanBilgileri_ctlPozisyonSayisi"],
                    ["İş Tanımı", "#ctl01_ctlIsIlanBilgileri_ctlGenelSartlar"],
                    ["Nitelik ve Beceriler", "#ctl01_ctlIsIlanBilgileri_ctlGenelSartlar2"],
                    ["Çalışma Adresi", "#ctl01_ctlIsIlanBilgileri_ctlCalismaAdresi"],
                    ["İrtibat Ad Soyad", "#ctl01_ctlIsIlanBilgileri_ctlIrtibatAdiSoyadi"],
                    ["İrtibat Telefon", "#ctl01_ctlIsIlanBilgileri_ctlIrtibatTelefonNo"],
                    ["İrtibat E-posta", "#ctl01_ctlIsIlanBilgileri_ctlIrtibatEposta"]
                ];

                for (const [label, selector] of selectors) {
                    const node = document.querySelector(selector);
                    const value = clean(node ? node.innerText : "");
                    if (value) common[label] = value;
                }

                const sections = [];
                const sectionSeen = new Set();
                const sectionNodes = Array.from(document.querySelectorAll(
                    ".well.well-small, .SectionPanel, #ctl01_ctlBasvuruDetay_ctlPanelGenel"
                ));

                for (const node of sectionNodes) {
                    const text = clean(node.innerText);
                    if (!text || text.length < 12) continue;

                    const titleNode = node.querySelector(
                        "[style*='font-weight: bolder'], .pageMenuHeader, h1, h2, h3, h4, strong"
                    );
                    const title = clean(titleNode ? titleNode.innerText : "");
                    const key = `${title}::${text}`;
                    if (sectionSeen.has(key)) continue;
                    sectionSeen.add(key);
                    sections.push({ title, text });
                }

                return {
                    title: clean(document.title),
                    fields: pairs,
                    common,
                    sections,
                    bodyText: clean(document.body ? document.body.innerText : "")
                };
            }"""
        )

    def _normalize_detail_fields(self, raw: dict) -> dict[str, str]:
        fields: dict[str, str] = {}

        def add(label: str, value: str) -> None:
            clean_label = clean(label)
            clean_value = clean(value)
            if not clean_label or not clean_value:
                return

            previous = fields.get(clean_label)
            if not previous:
                fields[clean_label] = clean_value
                return

            existing_values = [part.strip() for part in previous.split(" | ")]
            if clean_value not in existing_values:
                fields[clean_label] = f"{previous} | {clean_value}"

        common = raw.get("common") or {}
        if isinstance(common, dict):
            for label, value in common.items():
                add(str(label), str(value))

        for item in raw.get("fields") or []:
            if not isinstance(item, dict):
                continue
            add(str(item.get("label", "")), str(item.get("value", "")))

        return fields

    def _normalize_detail_sections(self, raw: dict) -> list[dict]:
        sections = []
        seen = set()

        for item in raw.get("sections") or []:
            if not isinstance(item, dict):
                continue

            title = clean(str(item.get("title", "")))
            text = clean(str(item.get("text", "")))
            if not text:
                continue

            key = f"{title}::{text}"
            if key in seen:
                continue

            seen.add(key)
            sections.append({"title": title, "text": text})

        return sections

    def _build_detail_text(self, title: str, fields: dict[str, str], sections: list[dict]) -> str:
        parts = []
        if clean(title):
            parts.append(clean(title))

        for label, value in fields.items():
            parts.append(f"{label}: {value}")

        for section in sections:
            section_title = clean(section.get("title", ""))
            section_text = clean(section.get("text", ""))
            if not section_text:
                continue
            if section_title:
                parts.append(f"{section_title}: {section_text}")
            else:
                parts.append(section_text)

        return " | ".join(parts)

    def _reset_detail_csv(self, path) -> None:
        with path.open("w", newline="", encoding="utf-8") as handle:
            csv.DictWriter(handle, fieldnames=DETAIL_EXPORT_FIELDNAMES).writeheader()

    def _append_detail_csv(self, path, record: dict) -> None:
        with path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=DETAIL_EXPORT_FIELDNAMES)
            writer.writerow(
                {
                    **{field: record.get(field, "") for field in FIELDNAMES},
                    "detail_source_url": record.get("detail_source_url", ""),
                    "detail_collected_at": record.get("detail_collected_at", ""),
                    "detail_title": record.get("detail_title", ""),
                    "detail_text": record.get("detail_text", ""),
                    "detail_error": record.get("detail_error", ""),
                    "detail_fields_json": json.dumps(record.get("detail_fields", {}), ensure_ascii=False),
                    "detail_sections_json": json.dumps(record.get("detail_sections", []), ensure_ascii=False),
                }
            )

    def _write_detail_json(self, path, records: list[dict]) -> None:
        path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
