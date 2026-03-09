import asyncio
import csv
import json
import re
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from playwright.async_api import TimeoutError as PWTimeout, async_playwright

from ..browser import ensure_chrome_running
from ..config import CDP_URL, DETAIL_EXPORT_FIELDNAMES, FIELDNAMES
from ..storage import SessionStore, now_iso
from .base import PlatformRunner

KARIYER_LIST_URL = "https://www.kariyer.net/is-ilanlari"


def clean(value: str) -> str:
    return " ".join((value or "").replace("\xa0", " ").split())


def build_page_url(url: str, page_no: int) -> str:
    if page_no <= 1:
        return url

    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    parts = path.split("/")
    slug = parts[-1] if parts else ""
    match = re.match(r"^(.*)-(\d+)$", slug)
    if match:
        parts[-1] = f"{match.group(1)}-{page_no}"
    elif slug:
        parts[-1] = f"{slug}-{page_no}"

    params = parse_qs(parsed.query)
    params.pop("sayfa", None)
    params["cp"] = [str(page_no)]
    query = urlencode({k: v[0] for k, v in params.items()})
    return urlunparse(parsed._replace(path="/".join(parts), query=query))


class KariyerPlatform(PlatformRunner):
    name = "kariyer"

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
            message="Chrome hazırlanıyor ve Kariyer.net sayfası açılıyor.",
        )

        launched_now = ensure_chrome_running()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)
            await page.goto(KARIYER_LIST_URL, wait_until="domcontentloaded", timeout=30000)
            await page.bring_to_front()

        self.store.update_session(
            session_id,
            status="awaiting_login",
            message="Kariyer.net hazır. Arama için giriş şart değil; detay toplayacaksanız bu oturumda giriş yapın.",
        )

    async def _run_async(self, session_id: str, session: dict) -> None:
        self.store.update_session(
            session_id,
            status="running",
            message="Kariyer.net araması başlatılıyor.",
        )

        launched_now = ensure_chrome_running()

        prefs = session["preferences"]
        city = prefs.get("city", "")
        search_text = prefs.get("search_text", "")
        max_pages = int(prefs.get("max_pages", 500))

        output_path = self.store.csv_path(session_id, self.name)
        with output_path.open("w", newline="", encoding="utf-8") as handle:
            csv.DictWriter(handle, fieldnames=FIELDNAMES).writeheader()

        seen = set()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)

            self.store.update_session(
                session_id,
                status="running",
                message="Arama formu dolduruluyor.",
            )

            await self._do_search(page, city, search_text, session_id)

            for page_index in range(1, max_pages + 1):
                if page_index > 1:
                    url = await self._get_page_url(page, page_index) or build_page_url(page.url, page_index)
                    self.store.update_session(
                        session_id,
                        status="running",
                        message=f"Sayfa {page_index} yükleniyor.",
                        results_count=len(seen),
                    )
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    except PWTimeout:
                        pass
                    await page.bring_to_front()
                    try:
                        await page.wait_for_load_state("networkidle", timeout=10000)
                    except PWTimeout:
                        pass
                    await self._wait_for_challenge(page, session_id)

                rows = await self._extract_rows(page)
                if not rows:
                    print(f"[DONE] Session {session_id} Sayfa {page_index} -> Sonuç yok, durduruluyor.")
                    break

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
                    message=f"Sayfa {page_index} işlendi. {new_count} yeni kayıt.",
                    results_count=len(seen),
                )

                print(
                    f"[OK] Session {session_id} Sayfa {page_index} -> "
                    f"{len(rows)} satır. new={new_count} unique={len(seen)}"
                )

                if new_count == 0:
                    print(f"[DONE] Session {session_id} Yeni kayıt yok, durduruluyor.")
                    break

        self.store.update_session(
            session_id,
            status="completed",
            message=f"Kariyer.net araması tamamlandı. {len(seen)} benzersiz ilan kaydedildi.",
            results_count=len(seen),
        )

    async def _prepare_detail_async(self, session_id: str, session: dict) -> None:
        self.store.update_session(
            session_id,
            detail_status="preparing_browser",
            detail_message="Chrome hazırlanıyor ve Kariyer.net açılıyor.",
        )

        launched_now = ensure_chrome_running()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)
            try:
                await page.goto(KARIYER_LIST_URL, wait_until="domcontentloaded", timeout=30000)
            except PWTimeout:
                pass
            await page.bring_to_front()
            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except PWTimeout:
                pass

            await self._wait_for_challenge(page, session_id, detail_mode=True)
            logged_in = await self._is_logged_in(page)

        if logged_in:
            message = "Kariyer.net oturumu doğrulandı. Panelden detay toplamayı başlatabilirsiniz."
        else:
            message = (
                "Açılan pencerede Kariyer.net girişinizi yapın ve profil menüsünün göründüğünü doğrulayın, "
                "ardından detay toplamayı başlatın."
            )

        self.store.update_session(
            session_id,
            detail_status="awaiting_login",
            detail_message=message,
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
            detail_message=f"{len(detail_rows)} Kariyer.net ilanı için detay toplama başlatıldı.",
            detail_results_count=0,
        )

        launched_now = ensure_chrome_running()
        collected: list[dict] = []

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)
            try:
                await page.goto(KARIYER_LIST_URL, wait_until="domcontentloaded", timeout=30000)
            except PWTimeout:
                pass
            await page.bring_to_front()
            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except PWTimeout:
                pass

            await self._wait_for_challenge(page, session_id, detail_mode=True)
            if not await self._is_logged_in(page):
                raise RuntimeError(
                    "Kariyer.net oturumu doğrulanamadı. Detay toplamadan önce platforma giriş yapıp tekrar deneyin."
                )

            for index, row in enumerate(detail_rows, start=1):
                label = clean(row.get("title", "")) or clean(row.get("ilan_no", "")) or f"İlan {index}"
                self.store.update_session(
                    session_id,
                    detail_status="running",
                    detail_message=f"{index}/{len(detail_rows)} işleniyor: {label}",
                    detail_results_count=len(collected),
                )

                record = await self._collect_detail_record(page, row, session_id)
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
            detail_message=f"Kariyer.net ilan detayları tamamlandı. {len(collected)} kayıt JSON ve CSV olarak kaydedildi.",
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
                        if "kariyer.net" in (page.url or "").lower():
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

    async def _is_challenge_active(self, page) -> bool:
        return await page.evaluate(r"""() => {
            const sels = ['#px-captcha', '._pxCaptcha', '[id*="px-captcha"]', '[class*="px-captcha"]'];
            for (const sel of sels) {
                const el = document.querySelector(sel);
                if (el && el.offsetParent !== null) return true;
            }
            return false;
        }""")

    async def _wait_for_challenge(self, page, session_id: str, *, detail_mode: bool = False) -> None:
        if not await self._is_challenge_active(page):
            return

        if detail_mode:
            self.store.update_session(
                session_id,
                detail_status="running",
                detail_message="Robot doğrulaması algılandı. Lütfen Chrome penceresinde doğrulamayı tamamlayın.",
            )
        else:
            self.store.update_session(
                session_id,
                status="running",
                message="Robot doğrulaması algılandı. Lütfen Chrome penceresinde doğrulamayı tamamlayın.",
            )

        while await self._is_challenge_active(page):
            await asyncio.sleep(2)

        await page.wait_for_timeout(500)

    async def _is_logged_in(self, page) -> bool:
        return await page.evaluate(
            r"""() => {
                const visible = (selector) => {
                    const node = document.querySelector(selector);
                    if (!node || node.offsetParent === null) return false;
                    const text = (node.innerText || node.textContent || "").replace(/\s+/g, " ").trim();
                    return Boolean(text) || Boolean(node.querySelector("img"));
                };

                return visible('[data-test="main-menu-profile-container"] [data-test="main-menu-dropdown-trigger"]')
                    || visible('[data-test="main-menu-profile-name"]')
                    || visible('[data-test="main-menu-mobile-profile-image-container"]');
            }"""
        )

    async def _wait_for_detail_ready(self, page, session_id: str) -> None:
        selectors = [
            '[data-test="job-title"]',
            '[data-test="company-name"]',
            '[data-test="company-location"]',
            '[data-test="qualifications-and-job-description"]',
            ".job-detail-container-description",
            ".job-detail-body",
        ]

        try:
            await page.wait_for_function(
                """(selectors) => selectors.some((selector) => {
                    const node = document.querySelector(selector);
                    if (!node) return false;
                    const text = (node.innerText || node.textContent || "").replace(/\\s+/g, " ").trim();
                    return text.length > 0;
                })""",
                arg=selectors,
                timeout=15000,
            )
        except PWTimeout:
            await self._wait_for_challenge(page, session_id, detail_mode=True)

    async def _collect_detail_record(self, page, row: dict, session_id: str) -> dict:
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

            await page.bring_to_front()

            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except PWTimeout:
                pass

            await self._wait_for_challenge(page, session_id, detail_mode=True)
            await self._wait_for_detail_ready(page, session_id)

            if not await self._is_logged_in(page):
                raise PermissionError("Kariyer.net oturumu doğrulanamadı veya oturum kapanmış görünüyor.")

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
        except PermissionError:
            raise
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

                const toText = (node) => clean(node ? node.innerText : "");

                const firstText = (selectors) => {
                    for (const selector of selectors) {
                        const text = toText(document.querySelector(selector));
                        if (text) return text;
                    }
                    return "";
                };

                const fields = [];
                const fieldSeen = new Set();
                const addField = (label, value) => {
                    const cleanLabel = clean(label);
                    const cleanValue = clean(value);
                    if (!cleanLabel || !cleanValue) return;
                    const key = `${cleanLabel}::${cleanValue}`;
                    if (fieldSeen.has(key)) return;
                    fieldSeen.add(key);
                    fields.push({ label: cleanLabel, value: cleanValue });
                };

                const title = firstText(['[data-test="job-title"]', "h1"]);
                addField("Pozisyon", title);
                addField("Şirket", firstText([
                    '[data-test="company-name"]',
                    '[data-test="job-detail-company-card-large-name"]',
                    '[data-test="company-title"]',
                ]));
                addField("Konum", firstText(['[data-test="company-location"]', ".company-location"]));

                const featureItems = Array.from(document.querySelectorAll(".job-feature-item"))
                    .map((node) => toText(node))
                    .filter(Boolean);
                if (featureItems.length) {
                    addField("Özellikler", featureItems.join(" | "));
                }

                addField("Başvuru Sayısı", firstText([".job-application-count"]));
                addField("Şirket Etkileşimi", firstText([".job-application-view-day"]));

                const datedNode = document.querySelector(".job-container[closingdate], .job-container[lastpublishdate]");
                if (datedNode) {
                    addField("Son Yayın Tarihi", datedNode.getAttribute("lastpublishdate") || "");
                    addField("Kapanış Tarihi", datedNode.getAttribute("closingdate") || "");
                }

                addField("İlan Özeti", firstText([
                    '[data-test="qualifications-and-job-description"]',
                    ".job-detail-container-description",
                ]));

                const alignmentTitles = Array.from(document.querySelectorAll(".aligment-container .alignment-title"));
                for (const node of alignmentTitles) {
                    let valueNode = node.nextElementSibling;
                    while (valueNode && !valueNode.classList.contains("alignment-value")) {
                        valueNode = valueNode.nextElementSibling;
                    }
                    const label = toText(node).replace(/^•\s*/, "");
                    addField(label, toText(valueNode));
                }

                addField("Şirket Hakkında", firstText([
                    '[data-test="job-detail-company-card-large-about-us"]',
                    ".card-detail-about",
                ]));

                const companyStats = Array.from(document.querySelectorAll(
                    '[data-test="job-detail-company-card-large-statistic-item"], .card-detail-header-statistic-item'
                ))
                    .map((node) => toText(node))
                    .filter(Boolean);
                if (companyStats.length) {
                    addField("Şirket İstatistikleri", companyStats.join(" | "));
                }

                addField("Maaş Aralığı", firstText([".job-detail-salary-box span"]));
                addField("Maaş Açıklaması", firstText([".job-detail-salary-description"]));

                const sections = [];
                const sectionSeen = new Set();
                const addSection = (titleValue, textValue) => {
                    const cleanTitle = clean(titleValue);
                    const cleanText = clean(textValue);
                    if (!cleanText || cleanText.length < 20) return;
                    const key = `${cleanTitle}::${cleanText}`;
                    if (sectionSeen.has(key)) return;
                    sectionSeen.add(key);
                    sections.push({ title: cleanTitle, text: cleanText });
                };

                const sectionConfigs = [
                    [".job-container", "h2, h3"],
                    [".aligment-container", "h2, h3, header h2"],
                    [".job-detail-company-card-detail", "h3, h4"],
                    [".job-detail-salary", "h3"],
                ];

                for (const [selector, titleSelector] of sectionConfigs) {
                    const nodes = Array.from(document.querySelectorAll(selector));
                    for (const node of nodes) {
                        addSection(toText(node.querySelector(titleSelector)), toText(node));
                    }
                }

                const contentRoot = document.querySelector("main.job-detail-container, main.job-main-box, main") || document.body;

                return {
                    title,
                    fields,
                    sections,
                    bodyText: toText(contentRoot),
                };
            }"""
        )

    def _normalize_detail_fields(self, raw: dict) -> dict[str, str]:
        fields: dict[str, str] = {}

        for item in raw.get("fields") or []:
            if not isinstance(item, dict):
                continue

            label = clean(str(item.get("label", "")))
            value = clean(str(item.get("value", "")))
            if not label or not value:
                continue

            existing = fields.get(label, "")
            if not existing:
                fields[label] = value
                continue

            values = [part.strip() for part in existing.split(" | ")]
            if value not in values:
                fields[label] = f"{existing} | {value}"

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

    async def _do_search(self, page, city: str, search_text: str, session_id: str) -> None:
        await page.goto(KARIYER_LIST_URL, wait_until="domcontentloaded", timeout=30000)
        await page.bring_to_front()
        try:
            await page.wait_for_load_state("networkidle", timeout=10000)
        except PWTimeout:
            pass
        await self._wait_for_challenge(page, session_id)

        # Fill position field (free text, no dropdown selection needed)
        if search_text:
            pos_input = page.locator('[data-test="position-search-input"] input').first
            if await pos_input.count():
                await pos_input.click()
                await pos_input.fill("")
                await pos_input.fill(search_text)
                await page.wait_for_timeout(400)
                await pos_input.press("Escape")
                await page.wait_for_timeout(200)

        # Fill city field as free text and close autocomplete without selecting
        if city:
            city_input = page.locator('[data-test="location-search-input"] input').first
            if await city_input.count():
                await city_input.click()
                await city_input.fill("")
                await city_input.fill(city)
                await page.wait_for_timeout(400)
                await city_input.press("Escape")
                await page.wait_for_timeout(200)

        # Click search button
        search_btn = page.locator('[data-test="search-job-button"]').first
        if await search_btn.count() == 0:
            search_btn = page.locator('[data-test="search-button"]').first

        if await search_btn.count():
            try:
                async with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
                    await search_btn.click()
            except PWTimeout:
                pass

        await page.bring_to_front()
        try:
            await page.wait_for_load_state("networkidle", timeout=10000)
        except PWTimeout:
            pass
        await self._wait_for_challenge(page, session_id)

    async def _get_page_url(self, page, page_no: int) -> str | None:
        return await page.evaluate(
            """(pageNo) => {
                const toAbs = (href) => {
                    try {
                        return new URL(href, window.location.href).href;
                    } catch {
                        return null;
                    }
                };

                const containers = Array.from(document.querySelectorAll(
                    '[data-test="ad-pagination"], nav[aria-label*="pagination" i], nav[aria-label*="sayfa" i], [class*="pagination"]'
                ));

                const links = (containers.length ? containers : [document])
                    .flatMap((root) => Array.from(root.querySelectorAll('a[href]')))
                    .map((anchor) => ({
                        href: toAbs(anchor.getAttribute('href') || ''),
                        text: (anchor.textContent || '').trim(),
                    }))
                    .filter((item) => item.href);

                const byText = links.find((item) => item.text === String(pageNo));
                if (byText) return byText.href;

                const byCp = links.find((item) => {
                    try {
                        return new URL(item.href).searchParams.get('cp') === String(pageNo);
                    } catch {
                        return false;
                    }
                });
                if (byCp) return byCp.href;

                const byPath = links.find((item) => {
                    try {
                        return new URL(item.href).pathname.endsWith(`-${pageNo}`);
                    } catch {
                        return false;
                    }
                });
                if (byPath) return byPath.href;

                return null;
            }""",
            page_no,
        )

    async def _extract_rows(self, page) -> list[dict]:
        raw = await page.evaluate(r"""() => {
            const results = [];
            const seen = new Set();
            const anchors = Array.from(document.querySelectorAll('a[href*="/is-ilani/"]'));

            for (const anchor of anchors) {
                const href = anchor.href || '';
                if (!href.includes('/is-ilani/')) continue;
                if (seen.has(href)) continue;
                seen.add(href);

                const idMatch = href.match(/-(\d+)\/?(?:\?|#|$)/);
                const ilan_no = idMatch ? idMatch[1] : '';

                const card = anchor.closest('article')
                    || anchor.closest('[data-test*="job"]')
                    || anchor.closest('[data-test*="advertisement"]')
                    || anchor.closest('[class*="job-ad"]')
                    || anchor.closest('[class*="jobAd"]')
                    || anchor.parentElement;

                if (!card) continue;

                let title = '';
                for (const el of [
                    card.querySelector('[data-test*="position"]'),
                    card.querySelector('[data-test*="title"]'),
                    card.querySelector('[data-test*="job-name"]'),
                    card.querySelector('h2'),
                    card.querySelector('h3'),
                    card.querySelector('[class*="position"]'),
                    card.querySelector('[class*="title"]'),
                ]) {
                    if (el) { title = (el.textContent || '').replace(/\s+/g, ' ').trim(); break; }
                }
                if (!title) title = (anchor.textContent || '').replace(/\s+/g, ' ').trim();

                let employer = '';
                for (const el of [
                    card.querySelector('[data-test*="employer"]'),
                    card.querySelector('[data-test*="company"]'),
                    card.querySelector('[class*="employer"]'),
                    card.querySelector('[class*="company"]'),
                    card.querySelector('[class*="firm"]'),
                ]) {
                    if (el) { employer = (el.textContent || '').replace(/\s+/g, ' ').trim(); break; }
                }

                let workplace = '';
                for (const el of [
                    card.querySelector('[data-test*="city"]'),
                    card.querySelector('[data-test*="location"]'),
                    card.querySelector('[class*="city"]'),
                    card.querySelector('[class*="location"]'),
                    card.querySelector('[class*="place"]'),
                ]) {
                    if (el) { workplace = (el.textContent || '').replace(/\s+/g, ' ').trim(); break; }
                }

                let isyeri_turu = '';
                for (const el of [
                    card.querySelector('[data-test*="work-model"]'),
                    card.querySelector('[data-test*="workModel"]'),
                    card.querySelector('[class*="work-model"]'),
                    card.querySelector('[class*="workModel"]'),
                ]) {
                    if (el) { isyeri_turu = (el.textContent || '').replace(/\s+/g, ' ').trim(); break; }
                }

                let deadline = '';
                for (const el of [
                    card.querySelector('[data-test*="date"]'),
                    card.querySelector('[data-test*="time"]'),
                    card.querySelector('time'),
                    card.querySelector('[class*="date"]'),
                    card.querySelector('[class*="time"]'),
                ]) {
                    if (el) { deadline = (el.textContent || '').replace(/\s+/g, ' ').trim(); break; }
                }

                if (!title && !employer) continue;
                results.push({ title, employer, workplace, ilan_no, isyeri_turu, deadline, detail_url: href });
            }
            return results;
        }""")

        return [
            {
                "title": clean(row.get("title", "")),
                "employer": clean(row.get("employer", "")),
                "workplace": clean(row.get("workplace", "")),
                "ilan_no": row.get("ilan_no", ""),
                "ilan_no_visible": row.get("ilan_no", ""),
                "isyeri_turu": clean(row.get("isyeri_turu", "")),
                "deadline": clean(row.get("deadline", "")),
                "remaining": "",
                "detail_url": row.get("detail_url", ""),
            }
            for row in raw
        ]
